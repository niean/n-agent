"""隔离预检单测：目标归属解析、资源清单、写前阻断判定与身份快照校验。

纯宿主单测：不调用真实 docker 与网络，命令执行器与 HTTP 自检均注入假实现。
T2 接线用例以命令记录桩替换 docker / docker/restart.sh / node /
result_report，在临时副本仓库中执行真实 shell 脚本，全程不触达真实环境。
"""
import http.server
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "e2e_isolation", Path(__file__).with_name("e2e_isolation.py")
)
iso = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(iso)

SHARED_PROJECT = "n-agent"
SHARED_VOLUME = "n-agent_data"
DEDICATED_PROJECT = "n-agent-e2e-20261222-100000-abc123"
RUN_ID = "20261222-100000-abc123"


def fake_runner(outputs):
    calls = []

    def run(cmd):
        calls.append(list(cmd))
        key = tuple(cmd)
        assert key in outputs, "预检发出未预期命令: %s" % (cmd,)
        out = outputs[key]
        if isinstance(out, Exception):
            raise out
        return out

    run.calls = calls
    return run


def dedicated_outputs(
    project,
    containers,
    mounts=None,
    label_project=None,
    compose_file=None,
    project_dir=None,
):
    """构造只读命令输出。

    containers: [(name, [ports]), ...]；label_project 覆盖容器标签中的项目名；
    compose_file/project_dir 使输出键携带钉定参数。
    """
    ctx = {"compose_project": project, "compose_file": compose_file, "project_dir": project_dir}
    ps_entries = [
        {
            "Name": name,
            "Labels": {"com.docker.compose.project": label_project or project},
            "Publishers": [{"PublishedPort": port} for port in ports],
        }
        for name, ports in containers
    ]
    inspect_entries = [
        {
            "Name": name,
            "Id": "cid-" + name,
            "Mounts": (mounts or {}).get(
                name, [{"Name": "%s_data" % project, "RW": True}]
            ),
        }
        for name, _ports in containers
    ]
    outputs = {
        tuple(iso._compose_command("config", ctx)): json.dumps({"name": project}),
        tuple(iso._compose_command("ps", ctx)): json.dumps(ps_entries),
    }
    if containers:
        outputs[("docker", "inspect") + tuple(c[0] for c in containers)] = json.dumps(
            inspect_entries
        )
    return outputs


def make_config(outputs, **overrides):
    config = {
        "run_id": RUN_ID,
        "base_url": "http://127.0.0.1:8123",
        "compose_project": DEDICATED_PROJECT,
        "shared_projects": [SHARED_PROJECT],
        "shared_volumes": [SHARED_VOLUME],
        # T18 正向所有权（与 environment.sh 接线同构）：声明 compose 项目为
        # 本轮自有重建目标（owned），本轮声明共享配置写并声明已核对端点。
        "owned_projects": [DEDICATED_PROJECT],
        "write_kinds": ["provider_activation"],
        "provider_endpoint": "http://127.0.0.1:9001",
        "delivery_endpoint": "http://127.0.0.1:9002",
        # T22 端点自证显式 ACK（与 environment.sh 默认接线同构）：guard 时点
        # 先于套件内 fake provider 激活，注册表回读无法命中声明端点。
        "endpoint_self_attested_ack": True,
        "runner": fake_runner(outputs),
        "http_get": lambda url: None,
    }
    config.update(overrides)
    return config


def exclusive_manifest():
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(DEDICATED_PROJECT + "-n-agent-1", [8123])]
    )
    return iso.build_manifest(RUN_ID, iso.resolve_targets(make_config(outputs)))


def shared_manifest():
    outputs = dedicated_outputs(SHARED_PROJECT, [(SHARED_PROJECT + "-n-agent-1", [8123])])
    config = make_config(
        outputs, compose_project=SHARED_PROJECT, base_url="http://127.0.0.1:8123"
    )
    return iso.build_manifest(RUN_ID, iso.resolve_targets(config))


# (a) 目标解析：base_url + compose 项目/容器/卷 解析出资源清单
def test_resolve_and_manifest_exclusive():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    config = make_config(outputs)
    targets = iso.resolve_targets(config)

    assert targets["compose_project"] == {
        "declared": DEDICATED_PROJECT,
        "actual": DEDICATED_PROJECT,
    }
    assert targets["containers"] == [container]
    assert targets["container_ids"] == ["cid-" + container]
    assert targets["volumes"] == [
        {"name": DEDICATED_PROJECT + "_data", "type": "volume", "writable": True}
    ]
    assert targets["http_target"]["published_ports"] == [8123]
    assert targets["http_target"]["url"] == "http://127.0.0.1:8123"
    assert targets["provider_endpoint"] == "http://127.0.0.1:9001"
    assert targets["delivery_endpoint"] == "http://127.0.0.1:9002"
    assert targets["errors"] == []
    # 预检只发出宿主只读命令
    for cmd in config["runner"].calls:
        assert cmd[0] == "docker" and cmd[1] in ("compose", "inspect")

    manifest = iso.build_manifest(RUN_ID, targets)
    assert manifest["run_id"] == RUN_ID
    for field in (
        "http_target",
        "compose_project",
        "containers",
        "volumes",
        "provider_endpoint",
        "delivery_endpoint",
        "errors",
    ):
        assert field in manifest
    assert manifest["environment"] == iso.ENV_EXCLUSIVE
    assert manifest["conclusion"] == iso.ISOLATED
    assert manifest["errors"] == []


# 只读白名单按位置判定：跳过取值旗标后首个位置 token 必须是 ps/config
def test_default_runner_rejects_non_read_only_commands():
    with pytest.raises(RuntimeError):
        iso.default_runner(["docker", "compose", "rm", "ps"])
    with pytest.raises(RuntimeError):
        iso.default_runner(["docker", "rm", "-f", "some-container"])
    # 旗标在前的真实形态下，rm -f ps 的首个位置 token 仍是 rm，必须拒绝
    write_cmd = ["docker", "compose", "-p", SHARED_PROJECT, "rm", "-f", "ps"]
    assert iso._is_read_only_command(write_cmd) is False
    with pytest.raises(RuntimeError):
        iso.default_runner(write_cmd)


# 旗标在前的真实命令形态（-p 为根命令旗标）被白名单放行
def test_read_only_whitelist_accepts_flags_first_compose_shape():
    assert (
        iso._is_read_only_command(
            ["docker", "compose", "-p", DEDICATED_PROJECT, "ps", "--format", "json"]
        )
        is True
    )
    assert (
        iso._is_read_only_command(
            [
                "docker", "compose", "-p", DEDICATED_PROJECT,
                "-f", "docker/docker-compose.yml", "config", "--format", "json",
            ]
        )
        is True
    )


# compose 上下文钉定：显式 -p/-f/--project-directory 后声明项目可成立
def test_compose_context_pinning_passes_declared_project():
    outputs = dedicated_outputs(
        DEDICATED_PROJECT,
        [(DEDICATED_PROJECT + "-n-agent-1", [8123])],
        compose_file="docker/docker-compose.yml",
        project_dir="docker",
    )
    config = make_config(
        outputs,
        compose_file="docker/docker-compose.yml",
        project_dir="docker",
    )
    targets = iso.resolve_targets(config)
    compose_cmds = [cmd for cmd in config["runner"].calls if cmd[1] == "compose"]
    assert compose_cmds, "钉定后仍须发出 compose 只读命令"
    for cmd in compose_cmds:
        assert cmd[cmd.index("-p") + 1] == DEDICATED_PROJECT
        assert cmd[cmd.index("-f") + 1] == "docker/docker-compose.yml"
        assert cmd[cmd.index("--project-directory") + 1] == "docker"
    assert targets["compose_project"]["actual"] == DEDICATED_PROJECT
    manifest = iso.build_manifest(RUN_ID, targets)
    assert manifest["conclusion"] == iso.ISOLATED


# base_url 无显式端口时按 scheme 映射默认端口参与归属匹配
def test_base_url_without_port_uses_scheme_default():
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(DEDICATED_PROJECT + "-n-agent-1", [80])]
    )
    config = make_config(outputs, base_url="http://127.0.0.1")
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATED


# 命令失败必须留下逐命令错误证据，且结论 fail-closed 不判隔离成功
def test_command_failure_records_error_and_fails_closed():
    outputs = {
        tuple(iso._compose_command("config", {"compose_project": DEDICATED_PROJECT})): json.dumps(
            {"name": DEDICATED_PROJECT}
        ),
        tuple(iso._compose_command("ps", {"compose_project": DEDICATED_PROJECT})): RuntimeError(
            "Cannot connect to the Docker daemon"
        ),
    }
    config = make_config(outputs)
    targets = iso.resolve_targets(config)
    assert targets["errors"], "命令失败必须留下证据"
    assert targets["errors"][0]["command"] == [
        "docker", "compose", "-p", DEDICATED_PROJECT, "ps", "--format", "json"
    ]
    manifest = iso.build_manifest(RUN_ID, targets)
    assert manifest["errors"]
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("归属无法核实" in reason for reason in manifest["reasons"])
    result = iso.verify_identity(manifest, targets)
    assert result["matched"] is False
    assert result["conclusion"] == iso.REVERIFY_REQUIRED
    assert result["errors"], "verify 结论须携带命令错误证据"
    assert "部分失败的解析结果" in result["reason"]


# (b1) base_url 指向非本轮登记目标 -> isolation_failure
def test_base_url_not_owned_by_declared_project_is_isolation_failure():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    config = make_config(outputs, base_url="http://127.0.0.1:8000")
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("非本轮登记目标" in reason for reason in manifest["reasons"])


# (b2) compose 项目不匹配 -> isolation_failure
def test_compose_project_mismatch_is_isolation_failure():
    outputs = dedicated_outputs(
        DEDICATED_PROJECT,
        [(SHARED_PROJECT + "-n-agent-1", [8123])],
        label_project=SHARED_PROJECT,
    )
    config = make_config(outputs)
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("项目不匹配" in reason for reason in manifest["reasons"])


# (b3) 共享卷出现写挂载 -> isolation_failure；只读挂载不阻断
def test_shared_volume_write_mount_blocks_but_read_only_mount_passes():
    container = DEDICATED_PROJECT + "-n-agent-1"
    write_outputs = dedicated_outputs(
        DEDICATED_PROJECT,
        [(container, [8123])],
        mounts={container: [{"Name": SHARED_VOLUME, "RW": True}]},
    )
    write_manifest = iso.build_manifest(
        RUN_ID, iso.resolve_targets(make_config(write_outputs))
    )
    assert write_manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert write_manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("共享卷" in reason for reason in write_manifest["reasons"])

    ro_outputs = dedicated_outputs(
        DEDICATED_PROJECT,
        [(container, [8123])],
        mounts={container: [{"Name": SHARED_VOLUME, "RW": False}]},
    )
    ro_manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(make_config(ro_outputs)))
    assert ro_manifest["conclusion"] == iso.ISOLATED


# (c) run_id/端口不同不足以判定隔离：同一共享项目下换 run_id 和端口仍是隔离失败
def test_run_id_and_port_difference_do_not_prove_isolation():
    for run_id, port in (
        ("20261222-100001-aaa111", 8001),
        ("20261222-100002-bbb222", 8002),
    ):
        outputs = dedicated_outputs(
            SHARED_PROJECT, [(SHARED_PROJECT + "-n-agent-1", [port])]
        )
        config = make_config(
            outputs,
            run_id=run_id,
            compose_project=SHARED_PROJECT,
            base_url="http://127.0.0.1:%d" % port,
        )
        manifest = iso.build_manifest(run_id, iso.resolve_targets(config))
        assert manifest["run_id"] == run_id
        assert manifest["conclusion"] == iso.ISOLATION_FAILURE


# (d1) 共享配置写在共享/归属未知环境一律拒绝
def test_shared_config_writes_rejected_on_shared_environment():
    manifest = shared_manifest()
    for kind in ("provider_activation", "compose_override", "evaluation_config_restore"):
        verdict = iso.classify_write({"kind": kind}, manifest)
        assert verdict["verdict"] == "reject"
        assert verdict["conclusion"] == iso.ISOLATION_FAILURE


# (d2) 已证明独占的专用实例允许共享配置写
def test_shared_config_writes_allowed_on_exclusive_environment():
    manifest = exclusive_manifest()
    for kind in ("provider_activation", "compose_override", "evaluation_config_restore"):
        verdict = iso.classify_write({"kind": kind}, manifest)
        assert verdict["verdict"] == "allow"
        assert verdict["conclusion"] is None


# (d3) run 作用域写需同时证明独占、调度消费范围受限且无真实投递
def test_run_scoped_write_requires_all_proofs():
    manifest = exclusive_manifest()
    base = {
        "kind": "run_scoped",
        "name": "ledger-e2e-row",
        "exclusive": True,
        "scheduler_scoped": True,
        "no_real_delivery": True,
    }
    assert iso.classify_write(base, manifest)["verdict"] == "allow"
    for missing in ("exclusive", "scheduler_scoped", "no_real_delivery"):
        target = {key: value for key, value in base.items() if key != missing}
        verdict = iso.classify_write(target, manifest)
        assert verdict["verdict"] == "reject"
        assert verdict["conclusion"] == iso.ISOLATION_FAILURE
    # truthy 但非 True 的值不构成证明
    verdict = iso.classify_write(dict(base, exclusive="yes"), manifest)
    assert verdict["verdict"] == "reject"
    assert verdict["conclusion"] == iso.ISOLATION_FAILURE


# (d4) e2e- 前缀不构成授权
def test_e2e_prefix_alone_does_not_authorize_run_scoped_write():
    target = {
        "kind": "run_scoped",
        "name": "e2e-only-resource",
        "exclusive": True,
        "scheduler_scoped": True,
        "no_real_delivery": True,
    }
    verdict = iso.classify_write(target, shared_manifest())
    assert verdict["verdict"] == "reject"
    assert verdict["conclusion"] == iso.ISOLATION_FAILURE
    assert "e2e-" in verdict["reason"]


def test_unknown_write_kind_rejected_by_default():
    verdict = iso.classify_write({"kind": "mystery-op"}, exclusive_manifest())
    assert verdict["verdict"] == "reject"
    assert verdict["conclusion"] == iso.ISOLATION_FAILURE


# (b 补充) dependency_missing 是独立结论：命令成功但专用实例确实不存在
def test_dependency_missing_is_independent_conclusion():
    outputs = dedicated_outputs(DEDICATED_PROJECT, [])
    config = make_config(outputs)
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["errors"] == []
    assert manifest["environment"] == iso.ENV_ABSENT
    assert manifest["conclusion"] == iso.DEPENDENCY_MISSING
    verdict = iso.classify_write({"kind": "provider_activation"}, manifest)
    assert verdict["verdict"] == "reject"
    assert verdict["conclusion"] == iso.DEPENDENCY_MISSING
    assert verdict["conclusion"] != iso.ISOLATION_FAILURE


# (e) 身份快照一致则通过；run_id 不参与身份比较
def test_identity_match_and_run_id_independent():
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(DEDICATED_PROJECT + "-n-agent-1", [8123])]
    )
    targets = iso.resolve_targets(make_config(outputs))
    manifest_a = iso.build_manifest("run-a", targets)
    manifest_b = iso.build_manifest("run-b", targets)
    assert iso.verify_identity(manifest_a, targets)["matched"] is True
    assert iso.verify_identity(manifest_b, targets)["matched"] is True
    result = iso.verify_identity(manifest_a, targets)
    assert result["conclusion"] == iso.ISOLATED
    assert result["errors"] == []


# (e) 重建前后身份快照不一致 -> 要求重新验证
def test_identity_drift_requires_reverification():
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(DEDICATED_PROJECT + "-n-agent-1", [8123])]
    )
    targets = iso.resolve_targets(make_config(outputs))
    manifest = iso.build_manifest(RUN_ID, targets)

    drifted_volumes = dict(targets)
    drifted_volumes["volumes"] = targets["volumes"] + [
        {"name": SHARED_VOLUME, "writable": True}
    ]
    result = iso.verify_identity(manifest, drifted_volumes)
    assert result["matched"] is False
    assert result["conclusion"] == iso.REVERIFY_REQUIRED
    assert result["drift"]

    drifted_containers = dict(targets)
    drifted_containers["containers"] = targets["containers"] + ["extra-container"]
    result = iso.verify_identity(manifest, drifted_containers)
    assert result["matched"] is False
    assert result["conclusion"] == iso.REVERIFY_REQUIRED


# (f) 失败报告允许写本地独占脱敏文件，即使环境未证明隔离
def test_failure_report_write_allowed_on_shared_environment():
    verdict = iso.classify_write(
        {"kind": "report", "name": "isolation-failure-report"}, shared_manifest()
    )
    assert verdict["verdict"] == "allow"
    assert verdict["conclusion"] is None


def test_read_only_check_needs_no_authorization():
    verdict = iso.classify_write(
        {"kind": "read_only", "name": "compose-ps"}, shared_manifest()
    )
    assert verdict["verdict"] == "allow"
    assert verdict["conclusion"] is None


# CLI 退出码契约：0=isolated，2=isolation_failure，3=dependency_missing，4=用法错误
def test_cli_exit_0_isolated(capsys):
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(DEDICATED_PROJECT + "-n-agent-1", [8123])]
    )
    code = iso.main(
        [
            "guard",
            "--run-id", RUN_ID,
            "--base-url", "http://127.0.0.1:8123",
            "--compose-project", DEDICATED_PROJECT,
            "--shared-projects", SHARED_PROJECT,
            "--shared-volumes", SHARED_VOLUME,
            "--owned-projects", DEDICATED_PROJECT,
        ],
        runner=fake_runner(outputs),
        http_get=lambda url: None,
    )
    assert code == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["conclusion"] == iso.ISOLATED
    assert manifest["errors"] == []


def test_cli_exit_2_isolation_failure(capsys):
    outputs = dedicated_outputs(SHARED_PROJECT, [(SHARED_PROJECT + "-n-agent-1", [8123])])
    code = iso.main(
        [
            "guard",
            "--run-id", RUN_ID,
            "--base-url", "http://127.0.0.1:8123",
            "--compose-project", SHARED_PROJECT,
            "--shared-projects", SHARED_PROJECT,
            "--shared-volumes", SHARED_VOLUME,
        ],
        runner=fake_runner(outputs),
        http_get=lambda url: None,
    )
    assert code == 2
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE


def test_cli_exit_3_dependency_missing(capsys):
    outputs = dedicated_outputs(DEDICATED_PROJECT, [])
    code = iso.main(
        [
            "guard",
            "--run-id", RUN_ID,
            "--base-url", "http://127.0.0.1:8123",
            "--compose-project", DEDICATED_PROJECT,
        ],
        runner=fake_runner(outputs),
        http_get=lambda url: None,
    )
    assert code == 3
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["conclusion"] == iso.DEPENDENCY_MISSING


def test_cli_usage_error_exits_4(capsys):
    with pytest.raises(SystemExit) as excinfo:
        iso.main(["guard", "--run-id", RUN_ID])
    assert excinfo.value.code == iso.USAGE_EXIT
    assert "usage:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# T2 接线用例：run.sh / environment.sh / 子套件直跑的预检接线与重启封口。
# 沙箱以命令记录桩替换 docker、docker/restart.sh、node 与 result_report，
# 在临时副本仓库中执行真实 shell 脚本，全程不触达真实环境；所有 docker
# 调用被记录，用于断言启动、激活、恢复及外部写次数均为零。
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = REPO_ROOT / "tests" / "e2e"
WIRING_DEDICATED = "n-agent-e2e-wiring"
WIRING_CONTAINER = WIRING_DEDICATED + "-n-agent-1"

DOCKER_STUB = r'''#!/usr/bin/env python3
"""命令记录桩：仿真 guard/verify 只读命令与环境初始化只读查询，记录全部调用。"""
import json
import os
import sys

log_path = os.environ["DOCKER_STUB_LOG"]
argv = sys.argv[1:]


def record(entry):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


record({"docker": argv, "cpn": os.environ.get("COMPOSE_PROJECT_NAME", "")})

if not argv:
    sys.exit(2)

project = os.environ.get("DOCKER_STUB_GUARD_PROJECT", "n-agent")
containers = json.loads(os.environ.get("DOCKER_STUB_GUARD_CONTAINERS", "[]"))
mounts = json.loads(os.environ.get("DOCKER_STUB_GUARD_MOUNTS", "[]"))
drift = os.environ.get("DOCKER_STUB_DRIFT", "")
if drift and os.path.exists(drift):
    containers = [list(c) for c in containers] + [["intruder-extra-1", 8123]]


def stub_container_id():
    """容器实例 ID：基线 stub-cid-1；flip 标记存在时为本轮重建实例；handover
    标记存在时为易手后的外部实例（T22 两段式身份注入）。"""
    cid = os.environ.get("DOCKER_STUB_CONTAINER_ID", "stub-cid-1")
    flip = os.environ.get("DOCKER_STUB_ID_FLIP", "")
    if flip and os.path.exists(flip):
        cid = os.environ.get("DOCKER_STUB_CONTAINER_ID_FLIPPED", "stub-cid-2")
    handover = os.environ.get("DOCKER_STUB_ID_HANDOVER", "")
    if handover and os.path.exists(handover):
        cid = os.environ.get("DOCKER_STUB_CONTAINER_ID_HANDOVER", "stub-cid-3")
    return cid

if argv[0] == "compose":
    if "--environment" in argv:
        cf = os.environ.get("COMPOSE_FILE", "")
        print(("COMPOSE_FILE=" + cf) if cf else "OTHER=value")
        sys.exit(0)
    if "config" in argv:
        print(json.dumps({"name": project}))
        sys.exit(0)
    if "ps" in argv:
        print(json.dumps([
            {"Name": name,
             "Labels": {"com.docker.compose.project": project},
             "Publishers": [{"PublishedPort": port}
                            for port in ([ports] if isinstance(ports, int)
                                         else ports)]}
            for name, ports in containers
        ]))
        sys.exit(0)
    sys.exit(int(os.environ.get("DOCKER_STUB_COMPOSE_RC", "0")))

if argv[0] == "inspect":
    if "--format" in argv:
        with open(os.environ["DOCKER_STUB_INSPECT"], encoding="utf-8") as fixture:
            data = json.load(fixture)
        fmt = argv[argv.index("--format") + 1]
        if "{{json .Mounts}}" in fmt:
            print(json.dumps(data["Mounts"]))
        else:
            print(data["Name"])
        sys.exit(0)
    names = list(argv[1:])
    cid = stub_container_id()
    print(json.dumps(
        [{"Name": name, "Mounts": mounts, "Id": cid} for name in names]))
    sys.exit(0)

if argv[0] == "exec":
    rest = argv[1:]
    env_names = []
    while rest and rest[0] == "-e":
        env_names.append(rest[1])
        rest = rest[2:]
    record({"exec": {"env": env_names, "container": rest[0] if rest else "",
                     "argv": rest[1:] if rest else []}})
    if rest and rest[0] == "test" and len(rest) == 3:
        sys.exit(0)
    sys.exit(int(os.environ.get("DOCKER_STUB_EXEC_RC", "0")))

sys.exit(2)
'''

RESTART_STUB = """#!/usr/bin/env bash
# 重启记录桩：记录 COMPOSE_PROJECT_NAME 钉定目标；注入 DOCKER_STUB_DRIFT
# 时创建漂移标记，供 docker 桩在重启后返回漂移资源；注入 DOCKER_STUB_ID_
# FLIP 时创建实例 ID 翻转标记（force-recreate 换新实例，T22 两段式身份）。
if [ -n "${DOCKER_STUB_DRIFT:-}" ]; then
  : > "$DOCKER_STUB_DRIFT"
fi
if [ -n "${DOCKER_STUB_ID_FLIP:-}" ]; then
  : > "$DOCKER_STUB_ID_FLIP"
fi
python3 - "$DOCKER_STUB_LOG" <<'PY'
import json
import os
import sys

entry = {"restart": True,
         "cpn": os.environ.get("COMPOSE_PROJECT_NAME", "")}
with open(sys.argv[1], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
PY
"""

NODE_STUB = "#!/usr/bin/env bash\nexit 0\n"

SUITE_STUB = """#!/usr/bin/env bash
suite="$(basename "$0" .sh)"
printf '{"suite":"%s"}\\n' "$(basename "$0")" >> "$DOCKER_STUB_LOG"
# run.sh T12 调度契约：子套件把 report/checklist/results 写进调度预登记目录
# （N_AGENT_E2E_EXPECTED_REPORT_DIR），评估/对账套件带入口必需检查项
# （原三项 / 线上会话对账，与真实套件冻结清单同构）；无预登记目录时只记录。
d="${N_AGENT_E2E_EXPECTED_REPORT_DIR:-}"
if [ -n "$d" ]; then
  mkdir -p "$d"
  extra=""
  case "$suite" in
    evaluation_e2e)
      extra=',{"check_id":"recon-ledger-results","required":true,"category":"评估证据"},{"check_id":"experiment-replay","required":true,"category":"评估证据"},{"check_id":"unlinked-real-run-projection","required":true,"category":"评估证据"}' ;;
    evaluation_reconciliation)
      extra=',{"check_id":"online-session-reconciliation","required":true,"category":"评估对账"}' ;;
  esac
  printf '[{"check_id":"%s-core","required":true,"category":"功能"}%s]\\n' "$suite" "$extra" > "$d/items.json"
  python3 "$(dirname "$0")/e2e_verdicts.py" freeze --suite "$suite" \\
    --run-id "${N_AGENT_E2E_RUN_ID:-run}" --items "$d/items.json" > "$d/checklist.json"
  python3 - "$suite" "$d" "${N_AGENT_E2E_RUN_ID:-run}" <<'PYREC'
import json, sys

suite, d, run_id = sys.argv[1], sys.argv[2], sys.argv[3]
with open(d + "/items.json", encoding="utf-8") as fh:
    items = json.load(fh)
records = [{"parent_run_id": run_id, "run_id": run_id,
            "check_id": item["check_id"], "case_id": item["check_id"],
            "attempt": 1, "status": "PASS", "reason": "",
            "exit_code": 0, "target": {}} for item in items]
with open(d + "/results.json", "w", encoding="utf-8") as fh:
    json.dump(records, fh, ensure_ascii=False)
PYREC
  printf '{"run_id":"%s","suite":"%s","exit_code":0,"cases":[]}\\n' \\
    "${N_AGENT_E2E_RUN_ID:-run}" "$suite" > "$d/report.json"
fi
"""

# 恢复身份校验驱动：文件名必须是 environment.sh 不重启的入口名，
# 以便覆盖 EXIT 恢复路径而不触发环境层重启分支。
RESTORE_DRIVER = """#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/environment.sh"
e2e_isolation_preflight
e2e_environment default "$0" "$@"
# 只有身份复核通过才会执行到这里；按注入模拟本轮期间的目标漂移。
if [ -n "${DOCKER_STUB_DRIFT:-}" ]; then : > "$DOCKER_STUB_DRIFT"; fi
"""

# 环境层重启封口驱动：非保留入口名触发 environment.sh 的重启分支。
RESTART_SEAL_DRIVER = """#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/environment.sh"
e2e_isolation_preflight
e2e_environment default "$0" "$@"
printf '%s\\n' '{"driver":"inner"}' >> "$DOCKER_STUB_LOG"
"""

# T22 易手检测驱动：重启封口基线重 derive 后模拟实例易手（新实例 ID 未再
# 封口），清理阶段 write-lock 复核必须拦截并登记遗留资源。
HANDOVER_DRIVER = """#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/environment.sh"
e2e_isolation_preflight
e2e_environment default "$0" "$@"
if [ -n "${DOCKER_STUB_ID_HANDOVER:-}" ]; then
  : > "$DOCKER_STUB_ID_HANDOVER"
fi
"""


class _ProbeHandler(http.server.BaseHTTPRequestHandler):
    """健康探测桩：任何 GET 都返回 200，用于证明健康不能授权写入。"""

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def _write_executable(path, content):
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def docker_write_indices(records):
    """docker 层写操作记录下标（guard/verify 只读命令之外的全部调用）。"""
    return [i for i, r in enumerate(records)
            if r.get("docker")
            and not iso._is_read_only_command(["docker"] + list(r["docker"]))]


def guard_compose_indices(records):
    """guard/verify 发出的钉定 compose 只读命令下标。"""
    return [i for i, r in enumerate(records)
            if r.get("docker") and r["docker"][0] == "compose"
            and "-p" in r["docker"]]


def env_init_indices(records):
    """environment.sh 环境初始化（compose config --environment）下标。"""
    return [i for i, r in enumerate(records)
            if r.get("docker") and r["docker"][:2] == ["compose", "config"]
            and "--environment" in r["docker"]]


def restart_indices(records):
    return [i for i, r in enumerate(records) if "restart" in r]


def suite_indices(records):
    return [i for i, r in enumerate(records) if "suite" in r]


class WiringSandbox:
    """run.sh / environment.sh / 子套件直跑共用的隔离沙箱。"""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.bin = tmp_path / "stub-bin"
        self.bin.mkdir(parents=True)
        # 只暴露 pytest 使用的解释器，避免启动系统 Python 或引入宿主 PATH。
        (self.bin / "python3").symlink_to(sys.executable)
        _write_executable(self.bin / "docker", DOCKER_STUB)
        _write_executable(self.bin / "node", NODE_STUB)
        self.log = tmp_path / "stub-log"
        self.repo = tmp_path / "code" / "repo"
        self.e2e = self.repo / "tests" / "e2e"
        self.e2e.mkdir(parents=True)
        docker_dir = self.repo / "docker"
        docker_dir.mkdir()
        (docker_dir / "docker-compose.yml").write_text(
            "services: {}\n", encoding="utf-8")
        _write_executable(docker_dir / "restart.sh", RESTART_STUB)
        for name in ("environment.sh", "e2e_isolation.py", "new_run_id.sh"):
            shutil.copy2(E2E_DIR / name, self.e2e / name)

    def install_run_sh(self):
        self.write_script("cleanup_test_data.sh", """
echo '{"pre_cleanup":true}' >> "$DOCKER_STUB_LOG"
exit "${STUB_CLEANUP_RC:-0}"
""")
        shutil.copy2(E2E_DIR / "run.sh", self.e2e / "run.sh")
        for name in ("conversations.sh", "artifacts.sh", "otel_e2e.sh",
                     "evaluation_e2e.sh", "evaluation_reconciliation.sh"):
            _write_executable(self.e2e / name, SUITE_STUB)
        # T4 调度器改用真实报告与判定工具（run.sh 调 e2e_verdicts CLI 统一判定、
        # result_report aggregate 发布父报告）；aggregate 依赖 trace_report。
        for name in ("result_report.py", "trace_report.py", "tempo_query.py",
                     "e2e_verdicts.py"):
            shutil.copy2(E2E_DIR / name, self.e2e / name)

    def install_scripts(self, *names):
        for name in names:
            shutil.copy2(E2E_DIR / name, self.e2e / name)

    def write_script(self, name, content):
        _write_executable(self.e2e / name, content)

    def env(self, *, dedicated=WIRING_DEDICATED, project=None,
            containers=None, base_url=None, mounts=None,
            shared_volumes=None, extra=None):
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
            "DOCKER_STUB_LOG": str(self.log),
            "DOCKER_STUB_GUARD_PROJECT": project or dedicated or "n-agent",
            "DOCKER_STUB_GUARD_CONTAINERS": json.dumps(containers or []),
            "DOCKER_STUB_GUARD_MOUNTS": json.dumps(mounts or []),
        }
        if dedicated is not None:
            env["N_AGENT_E2E_COMPOSE_PROJECT"] = dedicated
        if base_url:
            env["N_AGENT_E2E_BASE_URL"] = base_url
        if shared_volumes:
            env["N_AGENT_E2E_SHARED_VOLUMES"] = shared_volumes
        if extra:
            env.update(extra)
        return env

    def run(self, script, args=(), *, env):
        return subprocess.run(
            ["bash", str(self.e2e / script), *args],
            env=env, capture_output=True, text=True, timeout=120)

    def records(self):
        if not self.log.exists():
            return []
        out = []
        for line in self.log.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                out.append({"raw": line})
        return out

    def manifests(self):
        reports = self.repo / "locals" / "e2e-reports"
        out = []
        if reports.is_dir():
            for d in sorted(reports.iterdir()):
                m = d / "isolation-manifest.json"
                if m.is_file():
                    out.append(
                        (d, json.loads(m.read_text(encoding="utf-8"))))
        return out


def _assert_no_writes_or_business(records):
    """共享/未知拒绝路径：启动、激活、恢复及外部写次数均为零。"""
    assert restart_indices(records) == [], "禁止任何重建"
    assert suite_indices(records) == [], "禁止任何业务套件"
    assert not [r for r in records if "exec" in r], "禁止任何容器内执行"
    assert not [r for r in records if "result_report" in r], "禁止报告写入"
    assert env_init_indices(records) == [], "禁止进入环境初始化"
    assert docker_write_indices(records) == [], "docker 层写操作必须为零"


class TestRunShIsolationWiring:
    """run.sh 预检接线：guard 早于环境初始化与重建，重启封口与身份复核。"""

    def _positive_env(self, sandbox, *, extra=None):
        return sandbox.env(containers=[[WIRING_CONTAINER, 8201]],
                           extra=extra)

    def test_guard_runs_before_env_init_and_restart_allows_suites(
            self, tmp_path):
        sandbox = WiringSandbox(tmp_path)
        sandbox.install_run_sh()
        result = sandbox.run("run.sh", ("all",),
                             env=self._positive_env(sandbox))
        assert result.returncode == 0, result.stderr

        records = sandbox.records()
        guard = guard_compose_indices(records)
        env_init = env_init_indices(records)
        restarts = restart_indices(records)
        suites = suite_indices(records)
        assert len(restarts) == 1
        assert guard and env_init and suites
        # 顺序：guard 预检 -> 环境初始化 -> 重启 -> 身份复核 -> 业务套件
        assert guard[0] < env_init[0] < restarts[0]
        verify_after = [i for i in guard if i > restarts[0]]
        assert verify_after, "重启后必须发出身份复核只读命令"
        cleanups = [i for i, row in enumerate(records) if row.get("pre_cleanup")]
        assert len(cleanups) == 1
        assert verify_after[0] < cleanups[0] < suites[0]
        assert [r["suite"] for r in records if "suite" in r] == [
            "conversations.sh", "artifacts.sh", "otel_e2e.sh"]
        # 重启钉定到预检已证明专用的目标
        assert records[restarts[0]]["cpn"] == WIRING_DEDICATED
        # docker 层写操作只允许出现在全部套件结束之后的恢复阶段
        assert not [i for i in docker_write_indices(records)
                    if i < suites[-1]]

        manifests = sandbox.manifests()
        assert len(manifests) == 1
        report_dir, manifest = manifests[0]
        assert manifest["run_id"] == report_dir.name
        assert manifest["environment"] == iso.ENV_EXCLUSIVE
        assert manifest["conclusion"] == iso.ISOLATED
        # T22：manifest 落容器实例 ID；端点事实来源留痕（delivery 与已证明
        # base_url 同源 → ok；provider 自证 + 默认接线 ACK）
        assert manifest["container_ids"] == ["stub-cid-1"]
        assert manifest["endpoint_states"]["delivery"] == "ok"
        assert manifest["endpoint_self_attested_ack"] is True
        reverify = json.loads(
            (report_dir / "isolation-reverify.json").read_text("utf-8"))
        assert reverify["matched"] is True
        assert reverify["rebuild_evidence"] == []

    def test_cleanup_failure_blocks_single_suite(self, tmp_path):
        sandbox = WiringSandbox(tmp_path)
        sandbox.install_run_sh()
        env = self._positive_env(sandbox, extra={"STUB_CLEANUP_RC": "1"})
        result = sandbox.run("run.sh", ("conversations",), env=env)
        assert result.returncode == 2
        assert "cleanup_test_data.sh" in result.stderr
        assert not suite_indices(sandbox.records())
        report, _ = sandbox.manifests()[0]
        assert "cleanup_test_data.sh" in (report / "execution-faults.jsonl").read_text()

    def test_shared_target_blocks_before_env_init_and_restart(self, tmp_path):
        sandbox = WiringSandbox(tmp_path)
        sandbox.install_run_sh()
        env = sandbox.env(dedicated="n-agent", project="n-agent",
                          containers=[["n-agent-n-agent-1", 8201]])
        result = sandbox.run("run.sh", ("all",), env=env)
        assert result.returncode == 2
        _assert_no_writes_or_business(sandbox.records())
        assert not any(row.get("pre_cleanup") for row in sandbox.records())
        manifests = sandbox.manifests()
        assert len(manifests) == 1
        _, manifest = manifests[0]
        assert manifest["conclusion"] == iso.ISOLATION_FAILURE
        assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
        assert manifest["reasons"]

    def test_unknown_ownership_blocks_before_env_init_and_restart(
            self, tmp_path):
        sandbox = WiringSandbox(tmp_path)
        sandbox.install_run_sh()
        env = sandbox.env(dedicated=None, project="n-agent",
                          containers=[["n-agent-n-agent-1", 8201]])
        result = sandbox.run("run.sh", ("all",), env=env)
        assert result.returncode == 2
        _assert_no_writes_or_business(sandbox.records())
        _, manifest = sandbox.manifests()[0]
        assert manifest["conclusion"] == iso.ISOLATION_FAILURE
        assert any("归属未知" in reason for reason in manifest["reasons"])

    def test_proven_absent_dedicated_registers_dependency_missing(
            self, tmp_path):
        sandbox = WiringSandbox(tmp_path)
        sandbox.install_run_sh()
        env = sandbox.env(containers=[], base_url="http://127.0.0.1:1")
        result = sandbox.run("run.sh", ("all",), env=env)
        assert result.returncode == 3
        _assert_no_writes_or_business(sandbox.records())
        _, manifest = sandbox.manifests()[0]
        assert manifest["conclusion"] == iso.DEPENDENCY_MISSING

    def test_health_probe_alone_cannot_authorize_writes(self, tmp_path):
        sandbox = WiringSandbox(tmp_path)
        sandbox.install_run_sh()
        server = http.server.HTTPServer(("127.0.0.1", 0), _ProbeHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = sandbox.env(
                containers=[],
                base_url="http://127.0.0.1:%d" % server.server_address[1])
            result = sandbox.run("run.sh", ("all",), env=env)
        finally:
            server.shutdown()
            server.server_close()
        # base_url 可达但无容器归属：健康探测不能授权，按隔离失败处理
        assert result.returncode == 2
        _assert_no_writes_or_business(sandbox.records())
        _, manifest = sandbox.manifests()[0]
        assert manifest["conclusion"] == iso.ISOLATION_FAILURE
        assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
        assert any("非本轮登记目标" in reason for reason in manifest["reasons"])

    def test_identity_drift_after_restart_stops_business_writes(
            self, tmp_path):
        sandbox = WiringSandbox(tmp_path)
        sandbox.install_run_sh()
        marker = sandbox.tmp / "drift-marker"
        result = sandbox.run("run.sh", ("all",), env=self._positive_env(
            sandbox, extra={"DOCKER_STUB_DRIFT": str(marker)}))
        assert result.returncode == 2
        records = sandbox.records()
        assert len(restart_indices(records)) == 1, "重启已执行"
        assert suite_indices(records) == [], "身份漂移后禁止业务写入"
        manifests = sandbox.manifests()
        assert len(manifests) == 1
        report_dir, _ = manifests[0]
        reverify = json.loads(
            (report_dir / "isolation-reverify.json").read_text("utf-8"))
        assert reverify["matched"] is False
        assert reverify["conclusion"] == iso.REVERIFY_REQUIRED
        # 恢复阶段同样失权：跳过 force-recreate 并登记遗留资源
        leftover = json.loads(
            (report_dir / "isolation-leftover.json").read_text("utf-8"))
        assert leftover["matched"] is False


@pytest.mark.parametrize("script", [
    "conversations.sh", "artifacts.sh", "otel_e2e.sh",
    "evaluation_e2e.sh", "evaluation_reconciliation.sh"])
def test_direct_run_entries_reuse_preflight_and_block_shared_target(
        tmp_path, script):
    """子套件直跑入口复用同一预检：显式共享目标在首个外部写前阻断。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.install_scripts(script)
    env = sandbox.env(dedicated="n-agent", project="n-agent",
                      containers=[["n-agent-n-agent-1", 8201]])
    result = sandbox.run(script, env=env)
    assert result.returncode == 2, result.stdout + result.stderr
    _assert_no_writes_or_business(sandbox.records())
    manifests = sandbox.manifests()
    assert len(manifests) == 1
    assert manifests[0][1]["conclusion"] == iso.ISOLATION_FAILURE


def test_conversations_direct_run_preflight_rebuild_then_business(tmp_path):
    """直跑正例：预检通过 -> 重建 -> 身份复核 -> 业务执行，run_id 全链复用。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.install_scripts("conversations.sh")
    fixture = sandbox.tmp / "inspect-fixture.json"
    mounts = [{"Type": "bind", "Source": str(sandbox.repo.parent),
               "Destination": "/workspace-code", "Mode": "rw", "RW": True,
               "Propagation": "rprivate"}]
    fixture.write_text(
        json.dumps({"Name": "n-agent-n-agent-1", "Mounts": mounts}),
        encoding="utf-8")
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "DOCKER_STUB_INSPECT": str(fixture),
    })
    result = sandbox.run("conversations.sh", env=env)
    assert result.returncode == 0, result.stdout + result.stderr

    records = sandbox.records()
    guard = guard_compose_indices(records)
    env_init = env_init_indices(records)
    restarts = restart_indices(records)
    suite_inspects = [i for i, r in enumerate(records)
                      if r.get("docker") and r["docker"][0] == "inspect"
                      and "--format" in r["docker"]]
    guard_inspects = [i for i, r in enumerate(records)
                      if r.get("docker") and r["docker"][0] == "inspect"
                      and "--format" not in r["docker"]]
    assert len(restarts) == 1
    # 顺序：guard 预检 -> 环境初始化 -> 重建 -> 身份复核 -> 业务 inspect
    assert guard and env_init and suite_inspects
    assert guard[0] < env_init[0] < restarts[0]
    assert [i for i in guard if i > restarts[0]], "重建后必须身份复核"
    assert [i for i in guard_inspects if i > restarts[0]]
    assert suite_inspects[0] > restarts[0]
    assert records[restarts[0]]["cpn"] == WIRING_DEDICATED

    execs = [r["exec"] for r in records if "exec" in r
             and r["exec"]["argv"] and r["exec"]["argv"][0] == "python"]
    assert len(execs) == 1
    argv = execs[0]["argv"]
    assert argv[0] == "python"

    manifests = sandbox.manifests()
    assert len(manifests) == 1
    report_dir, manifest = manifests[0]
    assert manifest["run_id"] == report_dir.name
    assert manifest["conclusion"] == iso.ISOLATED
    # outer/inner 复用同一 run_id 与报告目录（Runner 报告嵌套同一目录）
    assert Path(argv[argv.index("--report-dir") + 1]).name == report_dir.name


def test_environment_restore_skips_recreate_on_manifest_drift(tmp_path):
    """EXIT 恢复：manifest 漂移时不盲目 force-recreate，登记遗留资源。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("conversations.sh", RESTORE_DRIVER)
    marker = sandbox.tmp / "drift-marker"
    status_file = sandbox.tmp / "restore-status"
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "DOCKER_STUB_DRIFT": str(marker),
        "N_AGENT_E2E_RESTORE_STATUS_FILE": str(status_file),
    })
    result = sandbox.run("conversations.sh", env=env)
    assert result.returncode == 1
    assert status_file.read_text("utf-8") == "FAIL\n"
    records = sandbox.records()
    assert docker_write_indices(records) == [], "恢复重建必须被跳过"
    assert restart_indices(records) == []
    manifests = sandbox.manifests()
    assert len(manifests) == 1
    report_dir, _ = manifests[0]
    leftover = json.loads(
        (report_dir / "isolation-leftover.json").read_text("utf-8"))
    assert leftover["matched"] is False
    assert leftover["conclusion"] == iso.REVERIFY_REQUIRED


def test_environment_restore_recreates_after_identity_match(tmp_path):
    """EXIT 恢复：身份一致时按原行为 force-recreate，并钉定专用目标。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("conversations.sh", RESTORE_DRIVER)
    status_file = sandbox.tmp / "restore-status"
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "N_AGENT_E2E_RESTORE_STATUS_FILE": str(status_file),
    })
    result = sandbox.run("conversations.sh", env=env)
    assert result.returncode == 0, result.stderr
    assert status_file.read_text("utf-8") == "PASS\n"
    ups = [r for r in sandbox.records()
           if r.get("docker") and r["docker"][:2] == ["compose", "up"]]
    assert len(ups) == 1, "身份一致时保留既有恢复重建行为"
    assert ups[0]["cpn"] == WIRING_DEDICATED


def test_environment_restart_seal_blocks_on_identity_drift(tmp_path):
    """环境层重启分支：启动后身份复核漂移即停写，内层业务不执行。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("driver.sh", RESTART_SEAL_DRIVER)
    marker = sandbox.tmp / "drift-marker"
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]],
                      extra={"DOCKER_STUB_DRIFT": str(marker)})
    result = sandbox.run("driver.sh", env=env)
    assert result.returncode == 2
    records = sandbox.records()
    assert len(restart_indices(records)) == 1
    assert not [r for r in records if "driver" in r], "内层业务未放行"
    manifests = sandbox.manifests()
    assert len(manifests) == 1
    report_dir, _ = manifests[0]
    reverify = json.loads(
        (report_dir / "isolation-restart-reverify.json").read_text("utf-8"))
    assert reverify["matched"] is False


def test_environment_restart_seal_passes_identity_then_runs_inner(tmp_path):
    """环境层重启分支：身份复核通过才放行内层业务。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("driver.sh", RESTART_SEAL_DRIVER)
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]])
    result = sandbox.run("driver.sh", env=env)
    assert result.returncode == 0, result.stderr
    records = sandbox.records()
    assert len(restart_indices(records)) == 1
    assert [r for r in records if "driver" in r], "内层业务已放行"
    manifests = sandbox.manifests()
    assert len(manifests) == 1
    report_dir, _ = manifests[0]
    reverify = json.loads(
        (report_dir / "isolation-restart-reverify.json").read_text("utf-8"))
    assert reverify["matched"] is True


def test_rebuild_rebases_identity_baseline(tmp_path):
    """T22 两段式身份：重启后实例 ID 变化记 rebuild_evidence 并随重建重
    derive 基线（不卡死正常 restart 流程），后续复核以新基线锁定。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.install_run_sh()
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "DOCKER_STUB_ID_FLIP": str(sandbox.tmp / "id-flip"),
        "DOCKER_STUB_CONTAINER_ID_FLIPPED": "stub-cid-rebuilt",
    })
    result = sandbox.run("run.sh", ("all",), env=env)
    assert result.returncode == 0, result.stderr
    report_dir = sandbox.manifests()[0][0]
    reverify = json.loads(
        (report_dir / "isolation-reverify.json").read_text("utf-8"))
    assert reverify["matched"] is True
    assert reverify["conclusion"] == iso.ISOLATED
    assert [e["field"] for e in reverify["rebuild_evidence"]] == \
        ["container_ids"]
    baseline = json.loads(
        (report_dir / "isolation-restart-baseline.json").read_text("utf-8"))
    assert baseline["container_ids"] == ["stub-cid-rebuilt"]
    assert baseline["conclusion"] == iso.ISOLATED


def test_container_handover_after_rebase_blocks_restore(tmp_path):
    """T22 易手检测：重建基线重 derive 后实例再次易手（ID 未再封口），
    清理阶段 write-lock 复核拦截，跳过恢复重建并登记遗留资源。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("driver.sh", HANDOVER_DRIVER)
    status_file = sandbox.tmp / "restore-status"
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "DOCKER_STUB_ID_FLIP": str(sandbox.tmp / "id-flip"),
        "DOCKER_STUB_CONTAINER_ID_FLIPPED": "stub-cid-rebuilt",
        "DOCKER_STUB_ID_HANDOVER": str(sandbox.tmp / "id-handover"),
        "DOCKER_STUB_CONTAINER_ID_HANDOVER": "stub-cid-intruder",
        "N_AGENT_E2E_RESTORE_STATUS_FILE": str(status_file),
    })
    result = sandbox.run("driver.sh", env=env)
    assert result.returncode == 1
    assert status_file.read_text("utf-8") == "FAIL\n"
    assert docker_write_indices(sandbox.records()) == [], "易手后禁止恢复重建"
    report_dir = sandbox.manifests()[0][0]
    baseline = json.loads(
        (report_dir / "isolation-restart-baseline.json").read_text("utf-8"))
    assert baseline["container_ids"] == ["stub-cid-rebuilt"]
    leftover = json.loads(
        (report_dir / "isolation-leftover.json").read_text("utf-8"))
    assert leftover["matched"] is False
    assert leftover["conclusion"] == iso.REVERIFY_REQUIRED
    assert [d["field"] for d in leftover["drift"]] == ["container_ids"]


# 评估套件受控恢复重建驱动：文件名取自 environment.sh 不重启的入口名单，
# 按修复后 evaluation_e2e.sh cleanup 的序列回放——write-lock 复核、本轮
# 受控恢复重建（force-recreate 换新实例 ID）、rebuild-allowed 封口重
# derive 基线；cleanup 复核漂移即停写（不重建、不重 derive），父入口
# EXIT write-lock 复核随新基线放行，外部易手仍拒绝恢复。
RESTORE_REBASE_DRIVER = """#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/environment.sh"
e2e_isolation_preflight
e2e_environment default "$0" "$@"
if [ -n "${DOCKER_STUB_ID_HANDOVER:-}" ]; then : > "$DOCKER_STUB_ID_HANDOVER"; fi
if ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \\
    "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-cleanup-reverify.json"; then
  echo "cleanup verify drift" >&2
  exit 2
fi
if [ -n "${DOCKER_STUB_ID_FLIP:-}" ]; then : > "$DOCKER_STUB_ID_FLIP"; fi
(cd "$(dirname "$0")/../../docker" && docker compose up -d --force-recreate \\
  --no-deps --wait n-agent) || { echo "restore recreate failed" >&2; exit 1; }
if ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \\
    "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-restore-reverify.json"; then
  echo "restore rebase failed" >&2
  exit 2
fi
"""


def test_suite_restore_rebuild_rebases_baseline(tmp_path):
    """基线交接（正常重建）：套件受控恢复重建后 rebuild-allowed 封口重
    derive 基线，父入口 EXIT write-lock 复核随新基线放行，恢复重建照常
    执行（回归 20261230-224507 报告判定 PASS 但入口退出 1）。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("conversations.sh", RESTORE_REBASE_DRIVER)
    status_file = sandbox.tmp / "restore-status"
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "DOCKER_STUB_ID_FLIP": str(sandbox.tmp / "id-flip"),
        "DOCKER_STUB_CONTAINER_ID_FLIPPED": "stub-cid-rebuilt",
        "N_AGENT_E2E_RESTORE_STATUS_FILE": str(status_file),
    })
    result = sandbox.run("conversations.sh", env=env)
    assert result.returncode == 0, result.stderr
    assert status_file.read_text("utf-8") == "PASS\n"
    report_dir = sandbox.manifests()[0][0]
    restore_reverify = json.loads(
        (report_dir / "isolation-restore-reverify.json").read_text("utf-8"))
    assert restore_reverify["matched"] is True
    assert restore_reverify["conclusion"] == iso.ISOLATED
    assert [e["field"] for e in restore_reverify["rebuild_evidence"]] == \
        ["container_ids"]
    assert restore_reverify["rebuild_evidence"][0]["after"] == \
        ["stub-cid-rebuilt"]
    baseline = json.loads(
        (report_dir / "isolation-restart-baseline.json").read_text("utf-8"))
    assert baseline["container_ids"] == ["stub-cid-rebuilt"]
    leftover = json.loads(
        (report_dir / "isolation-leftover.json").read_text("utf-8"))
    assert leftover["matched"] is True
    ups = [r for r in sandbox.records()
           if r.get("docker") and r["docker"][:2] == ["compose", "up"]]
    assert len(ups) == 2, "套件恢复重建与父入口 EXIT 恢复重建各执行一次"
    assert {r["cpn"] for r in ups} == {WIRING_DEDICATED}


def test_external_handover_before_cleanup_blocks_rebase(tmp_path):
    """基线交接（外部漂移）：cleanup 复核前实例已易手时，write-lock 复核
    漂移即停写——不执行恢复重建、不重 derive 基线（isolation-restore-
    reverify 与基线文件不存在），父入口 EXIT 复核同样拒绝恢复。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("conversations.sh", RESTORE_REBASE_DRIVER)
    status_file = sandbox.tmp / "restore-status"
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "DOCKER_STUB_ID_HANDOVER": str(sandbox.tmp / "id-handover"),
        "DOCKER_STUB_CONTAINER_ID_HANDOVER": "stub-cid-intruder",
        "N_AGENT_E2E_RESTORE_STATUS_FILE": str(status_file),
    })
    result = sandbox.run("conversations.sh", env=env)
    assert result.returncode != 0
    assert status_file.read_text("utf-8") == "FAIL\n"
    report_dir = sandbox.manifests()[0][0]
    assert not (report_dir / "isolation-restore-reverify.json").exists()
    assert not (report_dir / "isolation-restart-baseline.json").exists()
    leftover = json.loads(
        (report_dir / "isolation-leftover.json").read_text("utf-8"))
    assert leftover["matched"] is False
    assert leftover["conclusion"] == iso.REVERIFY_REQUIRED
    assert [d["field"] for d in leftover["drift"]] == ["container_ids"]
    assert docker_write_indices(sandbox.records()) == [], \
        "外部易手后禁止任何恢复重建"


def test_owned_shared_conflict_ack_wiring(tmp_path):
    """T22 owned∩shared 冲突接线：写轮次未确认 guard 写前阻断（退出码 2），
    N_AGENT_E2E_OWNED_CONFLICT_ACK=1 后放行且清单留痕。"""
    blocked = WiringSandbox(tmp_path)
    blocked.install_run_sh()
    env = blocked.env(
        dedicated="n-agent", project="n-agent",
        containers=[["n-agent-n-agent-1", 8201]],
        extra={"N_AGENT_E2E_OWNED_PROJECT": "n-agent"})
    result = blocked.run("run.sh", ("all",), env=env)
    assert result.returncode == 2
    _assert_no_writes_or_business(blocked.records())
    _, manifest = blocked.manifests()[0]
    assert manifest["ownership_conflict"] is True
    assert manifest["owned_conflict_ack"] is False
    assert any("N_AGENT_E2E_OWNED_CONFLICT_ACK" in r
               for r in manifest["reasons"])

    acked = WiringSandbox(tmp_path / "acked")
    acked.install_run_sh()
    acked_env = acked.env(
        dedicated="n-agent", project="n-agent",
        containers=[["n-agent-n-agent-1", 8201]],
        extra={"N_AGENT_E2E_OWNED_PROJECT": "n-agent",
               "N_AGENT_E2E_OWNED_CONFLICT_ACK": "1"})
    acked_result = acked.run("run.sh", ("all",), env=acked_env)
    assert acked_result.returncode == 0, acked_result.stderr
    _, acked_manifest = acked.manifests()[0]
    assert acked_manifest["ownership_conflict"] is True
    assert acked_manifest["owned_conflict_ack"] is True
    assert acked_manifest["conclusion"] == iso.ISOLATED


# ---- AC17 注入矩阵：共享卷与错误 Compose 项目（全量 + 直跑逐个入口） ----

SHARED_VOLUME_NAME = "n-agent_data"


def test_run_sh_shared_volume_write_mount_blocks(tmp_path):
    """run.sh 全量入口注入共享卷写挂载：首个外部写前隔离失败，零写。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.install_run_sh()
    env = sandbox.env(
        containers=[[WIRING_CONTAINER, 8201]],
        mounts=[{"Name": SHARED_VOLUME_NAME, "RW": True}],
        shared_volumes=SHARED_VOLUME_NAME)
    result = sandbox.run("run.sh", ("all",), env=env)
    assert result.returncode == 2
    _assert_no_writes_or_business(sandbox.records())
    manifests = sandbox.manifests()
    assert len(manifests) == 1
    _, manifest = manifests[0]
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("共享卷" in reason for reason in manifest["reasons"])

    # 同一注入形态换成只读挂载：接线层不得误伤，正例路径放行
    ro_sandbox = WiringSandbox(tmp_path / "ro")
    ro_sandbox.install_run_sh()
    ro_env = ro_sandbox.env(
        containers=[[WIRING_CONTAINER, 8201]],
        mounts=[{"Name": SHARED_VOLUME_NAME, "RW": False}],
        shared_volumes=SHARED_VOLUME_NAME)
    ro_result = ro_sandbox.run("run.sh", ("all",), env=ro_env)
    assert ro_result.returncode == 0, ro_result.stderr
    ro_manifests = ro_sandbox.manifests()
    assert len(ro_manifests) == 1
    _, ro_manifest = ro_manifests[0]
    assert ro_manifest["conclusion"] == iso.ISOLATED
    assert {"name": SHARED_VOLUME_NAME, "type": "volume", "writable": False} in \
        ro_manifest["volumes"]
    assert len(restart_indices(ro_sandbox.records())) == 1


def test_run_sh_wrong_compose_project_blocks(tmp_path):
    """run.sh 全量入口注入错误项目：声明专用但实际归属共享项目，零写。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.install_run_sh()
    # 声明专用项目，但桩内容器标签/compose config 实际项目为共享项目
    env = sandbox.env(dedicated=WIRING_DEDICATED, project="n-agent",
                      containers=[["n-agent-n-agent-1", 8201]])
    result = sandbox.run("run.sh", ("all",), env=env)
    assert result.returncode == 2
    _assert_no_writes_or_business(sandbox.records())
    manifests = sandbox.manifests()
    assert len(manifests) == 1
    _, manifest = manifests[0]
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("项目不匹配" in reason for reason in manifest["reasons"])
    assert manifest["compose_project"] == {
        "declared": WIRING_DEDICATED, "actual": "n-agent"}


@pytest.mark.parametrize("script", [
    "conversations.sh", "artifacts.sh", "otel_e2e.sh",
    "evaluation_e2e.sh", "evaluation_reconciliation.sh"])
@pytest.mark.parametrize("injection", ["shared_volume", "wrong_project"])
def test_direct_run_injection_matrix_blocks_before_any_write(
        tmp_path, script, injection):
    """直跑入口逐个注入共享卷/错误项目：均在首个外部写前隔离失败。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.install_scripts(script)
    if injection == "shared_volume":
        env = sandbox.env(
            containers=[[WIRING_CONTAINER, 8201]],
            mounts=[{"Name": SHARED_VOLUME_NAME, "RW": True}],
            shared_volumes=SHARED_VOLUME_NAME)
    else:
        env = sandbox.env(project="n-agent",
                          containers=[["n-agent-n-agent-1", 8201]])
    result = sandbox.run(script, env=env)
    assert result.returncode == 2, result.stdout + result.stderr
    _assert_no_writes_or_business(sandbox.records())
    manifests = sandbox.manifests()
    assert len(manifests) == 1
    _, manifest = manifests[0]
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    if injection == "shared_volume":
        assert any("共享卷" in reason for reason in manifest["reasons"])
    else:
        assert any("项目不匹配" in reason for reason in manifest["reasons"])


# ---------------------------------------------------------------------------
# T18 隔离预检正向所有权验证（spec 第 2 节"隔离能力归属"条款）：
# (a) bind mount 宿主路径进共享卷比对（前缀匹配同构命名卷）；
# (b) HTTP 目标 host 归一化仅允许本机回环；
# (c) 声明写轮次而 Provider/投递端点未核对或为空 → 写入前阻断；
# (e) isolated 须正向证据齐全：owned 三态（owned 放行 / shared 拒绝 /
#     排除清单外的未知项目拒绝），排除式声明仅作额外失败信号。
# ---------------------------------------------------------------------------

# (a) bind mount 精确命中共享宿主路径 → isolation_failure（盲区修复）
def test_bind_mount_shared_host_path_blocks():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(container, [8123])],
        mounts={container: [
            {"Type": "bind", "Source": "/srv/n-agent-shared", "RW": True}]})
    config = make_config(outputs, shared_volumes=["/srv/n-agent-shared"])
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("共享卷" in reason for reason in manifest["reasons"])
    assert {"name": "/srv/n-agent-shared", "type": "bind", "writable": True} \
        in manifest["volumes"]


# (a) bind mount 宿主路径前缀匹配（共享目录下的子路径同判共享）；
#     非共享 bind mount 不阻断且记录进清单
def test_bind_mount_prefix_match_blocks_and_own_bind_recorded():
    container = DEDICATED_PROJECT + "-n-agent-1"
    inner_outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(container, [8123])],
        mounts={container: [
            {"Type": "bind", "Source": "/srv/n-agent-shared/inner.db", "RW": True}]})
    inner_manifest = iso.build_manifest(
        RUN_ID, iso.resolve_targets(make_config(
            inner_outputs, shared_volumes=["/srv/n-agent-shared"])))
    assert inner_manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert any("共享卷" in reason for reason in inner_manifest["reasons"])

    own_outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(container, [8123])],
        mounts={container: [
            {"Type": "bind", "Source": "/opt/own-data", "RW": True}]})
    own_manifest = iso.build_manifest(
        RUN_ID, iso.resolve_targets(make_config(own_outputs)))
    assert own_manifest["conclusion"] == iso.ISOLATED
    assert {"name": "/opt/own-data", "type": "bind", "writable": True} \
        in own_manifest["volumes"]


# (b) base_url host 非本机回环 → isolation_failure（端口归属匹配不放行）
def test_non_loopback_base_url_is_isolation_failure():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8201])])
    config = make_config(outputs, base_url="http://10.0.0.5:8201")
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("回环" in reason for reason in manifest["reasons"])


# (b) 本机回环形态全部放行（127/8、localhost、[::1]）
def test_loopback_base_url_variants_allowed():
    container = DEDICATED_PROJECT + "-n-agent-1"
    for url in ("http://127.0.0.1:8123", "http://localhost:8123",
                "http://[::1]:8123"):
        outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
        manifest = iso.build_manifest(
            RUN_ID, iso.resolve_targets(make_config(outputs, base_url=url)))
        assert manifest["conclusion"] == iso.ISOLATED, url


# (c) 写轮次端点为空 → 写入前阻断，不判 isolated
def test_write_round_with_missing_endpoints_blocked():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    config = make_config(
        outputs, provider_endpoint=None, delivery_endpoint=None)
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("端点" in reason for reason in manifest["reasons"])


# (c) 写轮次端点 host 非本机回环 → 归属无法核实，写入前阻断
def test_write_round_with_foreign_endpoint_blocked():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    config = make_config(
        outputs, provider_endpoint="http://10.0.0.9:9001",
        delivery_endpoint="http://127.0.0.1:9002")
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE


# (c) 无写轮次：端点未核对记 endpoint_unverified，不阻断只读检查
def test_read_only_round_records_endpoint_unverified():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    config = make_config(
        outputs, write_kinds=[], provider_endpoint=None,
        delivery_endpoint=None)
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATED
    assert manifest["endpoint_verification"] == "endpoint_unverified"


# (c) 端点核对通过（本机回环且两端点齐备）→ 写轮次放行并记 verified；
# guard 时点先于套件内 fake provider 激活，注册表回读无法命中声明端点，
# 默认接线按自证 + 显式 ACK 放行并在清单留痕（T22 端点事实来源升级）
def test_verified_endpoints_allow_write_round():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(make_config(outputs)))
    assert manifest["conclusion"] == iso.ISOLATED
    assert manifest["endpoint_verification"] == "verified"
    assert manifest["endpoint_states"]["provider"] == "self_attested"
    assert manifest["endpoint_self_attested_ack"] is True
    assert manifest["ownership"] == "owned"


# (e) owned 三态之一：显式声明 owned 且与实际一致 → 放行（覆盖共享同名场景；
# 本轮自有卷不在共享清单，挂载使用非共享卷名）。owned∩shared 交集冲突按
# T22 显式化：写轮次须 N_AGENT_E2E_OWNED_CONFLICT_ACK 确认（本地实跑路径
# 保持放行），清单留痕 ownership_conflict。
def test_owned_declaration_allows_shared_named_project():
    container = SHARED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(
        SHARED_PROJECT, [(container, [8123])],
        mounts={container: [{"Name": "n-agent-owned-vol", "RW": True}]})
    config = make_config(
        outputs, compose_project=SHARED_PROJECT,
        owned_projects=[SHARED_PROJECT], base_url="http://127.0.0.1:8123",
        owned_conflict_ack=True)
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATED
    assert manifest["ownership"] == "owned"
    assert manifest["ownership_conflict"] is True
    assert manifest["owned_conflict_ack"] is True


# (e) owned 三态之二：命中共享清单且未声明 owned → isolation_failure
def test_shared_project_without_owned_declaration_rejected():
    manifest = shared_manifest()
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["ownership"] == "shared"


# (e) owned 三态之三：排除清单被清空（哨兵）而项目未声明 owned → 归属未知
# 拒绝（"声明为 none 即可授权"路径废弃：授权不得依赖排除式声明）
def test_project_outside_shared_list_without_owned_rejected():
    outputs = dedicated_outputs(
        SHARED_PROJECT, [(SHARED_PROJECT + "-n-agent-1", [8123])])
    config = make_config(
        outputs, compose_project=SHARED_PROJECT,
        shared_projects=["none"], owned_projects=[],
        base_url="http://127.0.0.1:8123")
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING
    assert manifest["ownership"] == "unknown"
    assert any("归属未知" in reason for reason in manifest["reasons"])


# (c 补充) classify_write 写前阻断：端点未核对的独占清单拒绝共享配置写
def test_shared_config_write_requires_verified_endpoints():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    config = make_config(
        outputs, write_kinds=[], provider_endpoint=None,
        delivery_endpoint=None)
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["environment"] == iso.ENV_EXCLUSIVE
    verdict = iso.classify_write({"kind": "provider_activation"}, manifest)
    assert verdict["verdict"] == "reject"
    assert verdict["conclusion"] == iso.ISOLATION_FAILURE
    assert "端点" in verdict["reason"]


# CLI：guard 接受 --owned-projects/--write-kinds 并写入清单正向核对字段
def test_cli_guard_accepts_owned_and_write_kinds(capsys):
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(DEDICATED_PROJECT + "-n-agent-1", [8123])])
    code = iso.main(
        [
            "guard",
            "--run-id", RUN_ID,
            "--base-url", "http://127.0.0.1:8123",
            "--compose-project", DEDICATED_PROJECT,
            "--shared-projects", SHARED_PROJECT,
            "--owned-projects", DEDICATED_PROJECT,
            "--write-kinds", "provider_activation",
            "--provider-endpoint", "http://127.0.0.1:9001",
            "--delivery-endpoint", "http://127.0.0.1:9002",
            "--endpoint-self-attested-ack",
        ],
        runner=fake_runner(outputs),
        http_get=lambda url: None,
    )
    assert code == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["conclusion"] == iso.ISOLATED
    assert manifest["ownership"] == "owned"
    assert manifest["owned_projects"] == [DEDICATED_PROJECT]
    assert manifest["write_kinds"] == ["provider_activation"]
    assert manifest["endpoint_verification"] == "verified"
    assert manifest["endpoint_self_attested_ack"] is True


# ---------------------------------------------------------------------------
# T22 第二轮整改（spec 第 2 节修订条款 + 正向所有权条款）：
# (1) verify fail-closed：解析失败不得返回匹配；
# (2) 容器实例 ID 两段式身份：重建前允许 ID 变化记 rebuild_evidence，写前/
#     清理复核锁定 ID 与基线一致；owned 声明绑定本轮重建事实（基线随重建
#     重 derive）；
# (3) owned∩shared 交集冲突显式化：manifest 告警 + N_AGENT_E2E_OWNED_
#     CONFLICT_ACK 写前确认门（保持本地实跑路径，不直接拒绝）；
# (4) 端点事实来源升级：缺实际运行配置事实 → self_attested（写轮次须显式
#     ACK），provider 注册表回读 / delivery 与已证明 base_url 同源 → ok；
# (5) docker.sock 可写挂载 manifest volumes 条目加 warning（硬校验缺口归 T30）。
# ---------------------------------------------------------------------------


# (T22-1) 解析失败不得返回匹配：快照全同 + errors 非空 → REVERIFY_REQUIRED
def test_verify_identical_snapshot_with_errors_fails_closed():
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(DEDICATED_PROJECT + "-n-agent-1", [8123])]
    )
    targets = iso.resolve_targets(make_config(outputs))
    manifest = iso.build_manifest(RUN_ID, targets)
    errored = dict(targets)
    errored["errors"] = [{"command": ["docker", "compose", "ps"], "error": "boom"}]
    result = iso.verify_identity(manifest, errored)
    assert result["matched"] is False
    assert result["conclusion"] == iso.REVERIFY_REQUIRED
    assert result["errors"] == errored["errors"]
    assert result["drift"] == []


# (T22-2) resolve 采集容器实例 Id 进快照字段；manifest 落 container_ids
def test_resolve_collects_container_instance_ids():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    targets = iso.resolve_targets(make_config(outputs))
    assert targets["container_ids"] == ["cid-" + container]
    manifest = iso.build_manifest(RUN_ID, targets)
    assert manifest["container_ids"] == ["cid-" + container]
    assert iso._identity_snapshot(manifest)["container_ids"] == \
        ["cid-" + container]
    assert iso._current_snapshot(targets)["container_ids"] == \
        ["cid-" + container]


# (T22-3) 重建前比对允许实例 ID 变化：记 rebuild_evidence 而非 drift
def test_verify_container_id_change_is_rebuild_evidence_not_drift():
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(DEDICATED_PROJECT + "-n-agent-1", [8123])]
    )
    targets = iso.resolve_targets(make_config(outputs))
    manifest = iso.build_manifest(RUN_ID, targets)
    rebuilt = dict(targets)
    rebuilt["container_ids"] = ["cid-rebuilt-instance"]
    result = iso.verify_identity(manifest, rebuilt)
    assert result["matched"] is True
    assert result["conclusion"] == iso.ISOLATED
    assert result["drift"] == []
    assert result["rebuild_evidence"] == [{
        "field": "container_ids",
        "before": ["cid-" + DEDICATED_PROJECT + "-n-agent-1"],
        "after": ["cid-rebuilt-instance"],
    }]


# (T22-4) 写入前/清理复核锁定实例 ID：与基线不一致即漂移（疑似易手）
def test_verify_write_lock_container_id_change_is_drift():
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(DEDICATED_PROJECT + "-n-agent-1", [8123])]
    )
    targets = iso.resolve_targets(make_config(outputs))
    manifest = iso.build_manifest(RUN_ID, targets)
    handover = dict(targets)
    handover["container_ids"] = ["cid-intruder-instance"]
    result = iso.verify_identity(manifest, handover, write_lock=True)
    assert result["matched"] is False
    assert result["conclusion"] == iso.REVERIFY_REQUIRED
    assert [d["field"] for d in result["drift"]] == ["container_ids"]
    assert result["rebuild_evidence"] == []


# (T22-5) classify_write 写前 ID 锁定：调用方提供当前 ID 时必须与基线一致
def test_classify_write_locks_container_instance_ids():
    manifest = exclusive_manifest()
    good = {"kind": "provider_activation",
            "container_ids": manifest["container_ids"]}
    assert iso.classify_write(good, manifest)["verdict"] == "allow"
    handover = {"kind": "provider_activation", "container_ids": ["cid-other"]}
    verdict = iso.classify_write(handover, manifest)
    assert verdict["verdict"] == "reject"
    assert verdict["conclusion"] == iso.ISOLATION_FAILURE
    assert "易手" in verdict["reason"]
    run_scoped = {
        "kind": "run_scoped", "name": "ledger-row",
        "exclusive": True, "scheduler_scoped": True, "no_real_delivery": True,
        "container_ids": ["cid-other"],
    }
    assert iso.classify_write(run_scoped, manifest)["verdict"] == "reject"
    # 未提供当前 ID 时不做锁定比对（既有调用形态不受影响）
    assert iso.classify_write(
        {"kind": "provider_activation"}, manifest)["verdict"] == "allow"


# (T22-6) owned∩shared 交集冲突显式化：无写轮次仅告警；写轮次须 ACK 放行
def test_owned_shared_conflict_requires_explicit_ack_for_writes():
    container = SHARED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(
        SHARED_PROJECT, [(container, [8123])],
        mounts={container: [{"Name": "n-agent-owned-vol", "RW": True}]})
    overrides = {
        "compose_project": SHARED_PROJECT,
        "owned_projects": [SHARED_PROJECT],
        "base_url": "http://127.0.0.1:8123",
    }
    warn_manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(
        make_config(outputs, write_kinds=[], **overrides)))
    assert warn_manifest["conclusion"] == iso.ISOLATED
    assert warn_manifest["ownership"] == "owned"
    assert warn_manifest["ownership_conflict"] is True
    assert warn_manifest["owned_conflict_ack"] is False
    assert any("N_AGENT_E2E_OWNED_CONFLICT_ACK" in r
               for r in warn_manifest["reasons"])

    blocked = iso.build_manifest(
        RUN_ID, iso.resolve_targets(make_config(outputs, **overrides)))
    assert blocked["conclusion"] == iso.ISOLATION_FAILURE
    assert blocked["conclusion"] != iso.DEPENDENCY_MISSING
    assert any("写入前阻断" in r for r in blocked["reasons"])

    acked = iso.build_manifest(RUN_ID, iso.resolve_targets(
        make_config(outputs, owned_conflict_ack=True, **overrides)))
    assert acked["conclusion"] == iso.ISOLATED
    assert acked["ownership_conflict"] is True
    assert acked["owned_conflict_ack"] is True

    # classify_write 冲突门：未确认拒绝，确认后放行（与端点门同模式）
    verdict = iso.classify_write({"kind": "provider_activation"}, warn_manifest)
    assert verdict["verdict"] == "reject"
    assert verdict["conclusion"] == iso.ISOLATION_FAILURE
    assert iso.classify_write(
        {"kind": "provider_activation"}, acked)["verdict"] == "allow"


# (T22-7) 端点缺实际运行配置事实 → self_attested（不再是 ok），写轮次未
# ACK 时写前阻断
def test_endpoint_without_running_config_fact_is_self_attested():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    config = make_config(outputs, endpoint_self_attested_ack=False)
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["endpoint_states"]["provider"] == "self_attested"
    assert manifest["endpoint_states"]["delivery"] == "self_attested"
    assert manifest["endpoint_verification"] == "endpoint_unverified"
    assert manifest["endpoint_self_attested_ack"] is False
    assert manifest["endpoint_evidence"]["provider_registry_ok"] is False
    assert manifest["endpoint_evidence"]["delivery_matches_base_url"] is False
    assert manifest["conclusion"] == iso.ISOLATION_FAILURE
    assert manifest["conclusion"] != iso.DEPENDENCY_MISSING


# (T22-8) 实际运行配置核对命中 → ok（无需 ACK）：provider 注册表回读命中
# 声明端点 + delivery 与已证明归属的 base_url 同源
def test_running_config_fact_upgrades_endpoints_to_ok():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(DEDICATED_PROJECT, [(container, [8123])])
    registry_body = json.dumps([
        {"base_url": "http://127.0.0.1:9001", "is_active": True},
        {"base_url": "https://ark.example.com/v3", "is_active": False},
    ])

    def http_get(url):
        if url == "http://127.0.0.1:8123/chat/providers":
            return {"status": 200, "body": registry_body}
        return {"status": 200, "body": ""}

    config = make_config(
        outputs, delivery_endpoint="http://127.0.0.1:8123",
        endpoint_self_attested_ack=False, http_get=http_get)
    manifest = iso.build_manifest(RUN_ID, iso.resolve_targets(config))
    assert manifest["endpoint_states"]["provider"] == "ok"
    assert manifest["endpoint_states"]["delivery"] == "ok"
    assert manifest["endpoint_verification"] == "verified"
    assert manifest["conclusion"] == iso.ISOLATED
    evidence = manifest["endpoint_evidence"]
    assert evidence["provider_registry_ok"] is True
    assert evidence["provider_declared_in_registry"] is True
    assert evidence["delivery_matches_base_url"] is True


# (T22-9) docker.sock 可写挂载：manifest volumes 条目加 warning 字段
# （本轮不做硬校验，缺口登记 spec-261219 完整沙箱，归 T30）
def test_docker_sock_writable_mount_records_warning():
    container = DEDICATED_PROJECT + "-n-agent-1"
    outputs = dedicated_outputs(
        DEDICATED_PROJECT, [(container, [8123])],
        mounts={container: [
            {"Type": "bind", "Source": "/var/run/docker.sock", "RW": True}]})
    manifest = iso.build_manifest(
        RUN_ID, iso.resolve_targets(make_config(outputs)))
    entries = [v for v in manifest["volumes"]
               if v["name"] == "/var/run/docker.sock"]
    assert len(entries) == 1
    assert entries[0]["writable"] is True
    assert "docker.sock" in entries[0]["warning"]
    assert manifest["conclusion"] == iso.ISOLATED


# ---------------------------------------------------------------------------
# T18(d) base_url 单一来源绑定：预检后导出已验证 URL（N_AGENT_E2E_VERIFIED_
# BASE_URL），执行端经 e2e_resolve_base_url 解析；套件旋钮仅作回退且必须与
# 预检一致，漂移即非零退出。
# ---------------------------------------------------------------------------

BASE_URL_RESOLVE_DRIVER = """#!/usr/bin/env bash
set -uo pipefail
source "$(dirname "$0")/environment.sh"
e2e_isolation_preflight
resolved="$(e2e_resolve_base_url "${N_AGENT_EVAL_E2E_BASE_URL:-}")" || exit $?
printf 'RESOLVED=%s\\n' "$resolved"
"""


def test_base_url_single_source_resolves_verified_url(tmp_path):
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("driver.sh", BASE_URL_RESOLVE_DRIVER)
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]])
    result = sandbox.run("driver.sh", env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RESOLVED=http://127.0.0.1:8201" in result.stdout


def test_base_url_knob_matching_preflight_passes(tmp_path):
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("driver.sh", BASE_URL_RESOLVE_DRIVER)
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "N_AGENT_EVAL_E2E_BASE_URL": "http://127.0.0.1:8201"})
    result = sandbox.run("driver.sh", env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RESOLVED=http://127.0.0.1:8201" in result.stdout


def test_base_url_knob_drift_from_preflight_fails(tmp_path):
    """双旋钮发散：套件回退 URL 与预检地址不一致 → 非零退出。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.write_script("driver.sh", BASE_URL_RESOLVE_DRIVER)
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "N_AGENT_EVAL_E2E_BASE_URL": "http://127.0.0.1:9999"})
    result = sandbox.run("driver.sh", env=env)
    assert result.returncode == 2, result.stdout + result.stderr


# ---------------------------------------------------------------------------
# T20(a) guard 失败分级：dependency_missing(3) 先落最小产物（冻结清单 +
# 独立检查执行 + BLOCKED verdict + result.md 骨架）再非零退出；
# isolation_failure(2) 维持立即退出（误配下继续运行有写错目标风险）。
# ---------------------------------------------------------------------------

def test_dependency_missing_leaves_blocked_artifacts(tmp_path):
    sandbox = WiringSandbox(tmp_path)
    sandbox.install_run_sh()
    env = sandbox.env(containers=[], base_url="http://127.0.0.1:1")
    result = sandbox.run("run.sh", ("all",), env=env)
    assert result.returncode == 3
    _assert_no_writes_or_business(sandbox.records())
    manifests = sandbox.manifests()
    assert len(manifests) == 1
    report_dir, manifest = manifests[0]
    assert manifest["conclusion"] == iso.DEPENDENCY_MISSING
    # 冻结清单：含阻断依赖项；沙箱内无数据集，kb-precheck 不纳入
    checklist = json.loads(
        (report_dir / "checklist.json").read_text("utf-8"))
    ids = {item["check_id"] for item in checklist["items"]}
    assert "isolation-dependency" in ids
    assert "kb-precheck" not in ids
    # 独立检查结果：阻断依赖项按 SKIP(dependency_missing) 落盘
    results = json.loads((report_dir / "results.json").read_text("utf-8"))
    by_id = {record["check_id"]: record for record in results}
    assert by_id["isolation-dependency"]["status"] == "SKIP"
    assert by_id["isolation-dependency"]["reason"] == "dependency_missing"
    # BLOCKED verdict（v3 单层判定，无双层字段）
    verdict = json.loads((report_dir / "verdict.json").read_text("utf-8"))
    assert verdict["verdict"] == "BLOCKED"
    assert verdict["schema_version"] == 3
    for legacy in ("delivery_verdict", "e2e_verdict", "layers", "scope"):
        assert legacy not in verdict
    assert (report_dir / "report.json").is_file()
    # result.md 骨架：单一结论，无双层判定行
    skeleton = (report_dir / "result.md").read_text("utf-8")
    assert "BLOCKED" in skeleton
    assert "delivery=" not in skeleton


def test_isolation_failure_exit_stays_immediate_without_blocked_artifacts(
        tmp_path):
    """isolation_failure(2) 维持立即退出：不落 BLOCKED verdict 产物。"""
    sandbox = WiringSandbox(tmp_path)
    sandbox.install_run_sh()
    env = sandbox.env(dedicated="n-agent", project="n-agent",
                      containers=[["n-agent-n-agent-1", 8201]])
    result = sandbox.run("run.sh", ("all",), env=env)
    assert result.returncode == 2
    manifests = sandbox.manifests()
    assert len(manifests) == 1
    report_dir, _ = manifests[0]
    assert not (report_dir / "verdict.json").exists()
    assert not (report_dir / "results.json").exists()


# ---------------------------------------------------------------------------
# T20(b) 延期项转正探针：只升不降（SKIP→执行单向，禁止执行→SKIP 回退）。
# 依赖标识缺失 → SKIP(dependency_missing)；存在 → 调用真实检查探针，探针
# 未接线或未通过 → FAIL（禁止回退 SKIP 掩盖 stale-freeze）。
# ---------------------------------------------------------------------------

PROBE_DRIVER = """#!/usr/bin/env bash
set -uo pipefail
source "$(dirname "$0")/environment.sh"
probe_pass() { return 0; }
probe_fail() { return 1; }
record_stub() { # <check_id> <status> <expected> <actual> <reason>
  printf '%s|%s|%s\\n' "$1" "$2" "$5" >> "$PROBE_LOG"
}
e2e_deferred_probe record_stub probe-a MISSING_DEP "exp-a" probe_pass
e2e_deferred_probe record_stub probe-b SET_DEP "exp-b" probe_pass
e2e_deferred_probe record_stub probe-c SET_DEP "exp-c" probe_fail
e2e_deferred_probe record_stub probe-d SET_DEP "exp-d" e2e_probe_not_wired
"""


def test_deferred_probe_upgrade_only_semantics(tmp_path):
    sandbox = WiringSandbox(tmp_path)
    log = sandbox.tmp / "probe-log"
    sandbox.write_script("driver.sh", PROBE_DRIVER)
    env = sandbox.env(containers=[[WIRING_CONTAINER, 8201]], extra={
        "PROBE_LOG": str(log), "SET_DEP": "1"})
    result = sandbox.run("driver.sh", env=env)
    assert result.returncode == 0, result.stderr
    lines = [line.split("|") for line in log.read_text("utf-8").splitlines()]
    statuses = {line[0]: line[1] for line in lines}
    reasons = {line[0]: line[2] for line in lines}
    # 依赖缺失 → SKIP(dependency_missing)，预期声明保持
    assert statuses["probe-a"] == "SKIP"
    assert reasons["probe-a"] == "dependency_missing"
    # 依赖声明而探针成功 → 探针自行落盘，框架不产生回退记录
    assert "probe-b" not in statuses
    # 依赖声明而探针未通过 / 未接线 → FAIL，禁止回退 SKIP
    assert statuses["probe-c"] == "FAIL"
    assert "禁止回退 SKIP" in reasons["probe-c"]
    assert statuses["probe-d"] == "FAIL"
    assert "禁止回退 SKIP" in reasons["probe-d"]


def test_evaluation_e2e_deferred_probes_wired():
    """五个延期项经 e2e_deferred_probe 接线，依赖标识旋钮显式声明。"""
    content = (E2E_DIR / "evaluation_e2e.sh").read_text(encoding="utf-8")
    for check_id, marker in (
        ("vision-positive-dedicated", "N_AGENT_E2E_DEDICATED_VISION"),
        ("task-terminal-dedicated", "N_AGENT_E2E_DEDICATED_TASK_TERMINAL"),
        ("slot-rerun-delivery", "N_AGENT_E2E_D135_DELIVERY_WIRED"),
        ("business-terminal-wiring", "N_AGENT_E2E_D136_TERMINAL_WIRED"),
        ("real-side-effect-target", "N_AGENT_E2E_SIDE_EFFECT_ADAPTER"),
    ):
        assert marker in content, "缺少依赖标识旋钮: %s" % marker
        assert "e2e_deferred_probe record_check %s" % check_id in content, \
            "延期项未接转正探针: %s" % check_id
    # 只升不降：静态 SKIP 登记路径删除（执行→SKIP 回退禁止）
    assert "record_check vision-positive-dedicated SKIP" not in content
    assert "record_check task-terminal-dedicated SKIP" not in content


# T18(d) 补充：evaluation_e2e.sh 的 BASE_URL 经单一来源解析函数获取
def test_evaluation_e2e_base_url_uses_single_source():
    content = (E2E_DIR / "evaluation_e2e.sh").read_text(encoding="utf-8")
    assert "BASE_URL=\"$(e2e_resolve_base_url" in content
    assert 'BASE_URL="${N_AGENT_EVAL_E2E_BASE_URL:-' not in content


# ---------------------------------------------------------------------------
# T5 套件脚本判定收口段沙箱：从套件脚本源码提取真实判定调用段
# （verdict_blob= 起至 if/case 配对结束），以临时冻结清单与结果记录驱动
# 真实 e2e_verdicts CLI，核对套件名、v3 清单、suite-verdict.json 单一结论
# 与 0/3/2 退出码映射。业务与外部依赖由调用方预置状态承载，不触 Docker。
# ---------------------------------------------------------------------------

# 各套件脚本判定收口段的变量名约定：报告目录变量 / 基线退出码变量 / 收口
# 后最终退出码变量。
SEGMENT_VARS = {
    "conversations.sh": {"dir_var": "EXPECTED_REPORT_DIR",
                         "base_var": "result", "final_var": "final_rc"},
    "artifacts.sh": {"dir_var": "REPORT_DIR",
                     "base_var": "suite_rc", "final_var": "final_rc"},
    "otel_e2e.sh": {"dir_var": "REPORT_DIR",
                      "base_var": "result", "final_var": "result"},
    "evaluation_e2e.sh": {"dir_var": "REPORT_DIR",
                          "base_var": "final_rc", "final_var": "final_rc"},
}

SEGMENT_RUN_ID = "20261228-120000-abc123"


def extract_verdict_segment(source: str, script_name: str = "") -> str:
    """提取脚本中真实的判定收口段（verdict_blob= 起至块配对闭合）。"""
    match = re.search(r"^[ \t]*verdict_blob=", source, re.M)
    assert match, f"{script_name}: 缺少判定收口段起点 verdict_blob="
    depth = 0
    seen_block = False
    lines = []
    for line in source[match.start():].splitlines():
        lines.append(line)
        for token in re.findall(r"\b(if|fi|case|esac)\b", line):
            if token in ("if", "case"):
                depth += 1
                seen_block = True
            else:
                depth -= 1
        if seen_block and depth == 0:
            break
    assert depth == 0, f"{script_name}: 判定收口段块配对未闭合"
    return "\n".join(lines)


def run_verdict_segment(tmp_path, script_name, *, suite, items, records,
                        base_rc, extra_env=None):
    """在沙箱中执行指定套件脚本的真实判定收口段。

    使用真实 tests/e2e 目录作为 SCRIPT_DIR（真实 e2e_verdicts CLI），清单
    经 freeze CLI 冻结到临时报告目录，结果记录预写后驱动收口段。返回
    (subprocess 结果, 报告目录路径)。

    子进程使用显式最小 env（PATH/HOME/TMPDIR + extra_env 显式注入变量），
    不继承宿主 N_AGENT_*/PARENT_SUITE 等环境变量，保证收口段行为只由
    驱动脚本与注入变量决定。
    """
    import sys

    vars_ = SEGMENT_VARS[script_name]
    source = (E2E_DIR / script_name).read_text(encoding="utf-8")
    segment = extract_verdict_segment(source, script_name)
    report_dir = tmp_path / "report"
    report_dir.mkdir(parents=True)
    items_path = tmp_path / "items.json"
    items_path.write_text(json.dumps(items, ensure_ascii=False),
                          encoding="utf-8")
    checklist_path = report_dir / "checklist.json"
    with open(checklist_path, "w", encoding="utf-8") as fh:
        subprocess.run(
            [sys.executable, str(E2E_DIR / "e2e_verdicts.py"), "freeze",
             "--suite", suite, "--run-id", SEGMENT_RUN_ID,
             "--items", str(items_path)],
            stdout=fh, check=True)
    (report_dir / "results.json").write_text(
        json.dumps(records, ensure_ascii=False), encoding="utf-8")
    driver = tmp_path / "verdict-driver.sh"
    driver.write_text(
        "#!/usr/bin/env bash\n"
        "set -uo pipefail\n"
        f"SCRIPT_DIR={json.dumps(str(E2E_DIR))}\n"
        f"{vars_['dir_var']}={json.dumps(str(report_dir))}\n"
        f"{vars_['base_var']}={base_rc}\n"
        f"{segment}\n"
        f"printf 'FINAL_RC=%s\\n' \"${vars_['final_var']}\"\n",
        encoding="utf-8")
    # 收口段实测仅依赖 PATH（python3/bash）与临时目录；HOME 兜底避免个别
    # 解释器无 HOME 告警。其余宿主变量（N_AGENT_*/PARENT_SUITE 等）一律不透传。
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "TMPDIR": str(tmp_path),
    }
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(["bash", str(driver)], env=env, capture_output=True,
                          text=True, timeout=120)
    return proc, report_dir


def assert_segment_verdict(proc, report_dir, *, suite, expected_rc,
                           expected_verdict):
    """核对收口段最终退出码与 suite-verdict.json 的 v3 单一结论。"""
    match = re.search(r"^FINAL_RC=(\d+)$", proc.stdout, re.M)
    assert match, f"缺少 FINAL_RC 输出: {proc.stdout} {proc.stderr}"
    assert int(match.group(1)) == expected_rc, (
        f"退出码应为 {expected_rc}: {proc.stdout} {proc.stderr}")
    blob = json.loads(
        (report_dir / "suite-verdict.json").read_text(encoding="utf-8"))
    assert blob["verdict"] == expected_verdict, blob
    assert blob["schema_version"] == 3
    for legacy in ("delivery_verdict", "e2e_verdict", "layers", "scope"):
        assert legacy not in blob, f"禁止双层残留字段: {legacy}"
    checklist = json.loads(
        (report_dir / "checklist.json").read_text(encoding="utf-8"))
    assert checklist["suite"] == suite
    assert checklist["schema_version"] == 3
    for item in checklist["items"]:
        assert "layer" not in item, f"冻结清单项不得携带 layer: {item}"
    return blob


def segment_case(suite, *, status):
    """构造判定收口段用例的清单项与结果记录（PASS/FAIL/BLOCKED 三态）。

    BLOCKED 态：清单项声明 dependencies + expected_skip，记录按预期声明
    SKIP(dependency_missing) 落盘，判定向上汇总为 BLOCKED（契约码 3）。
    """
    run_id = SEGMENT_RUN_ID
    record_status = "SKIP" if status == "BLOCKED" else status
    if status == "BLOCKED":
        items = [{"check_id": f"{suite}-core", "required": True,
                  "category": "功能", "dependencies": ["dedicated-instance"],
                  "expected_skip": {"status": "SKIP",
                                    "reason": "dependency_missing"}}]
        reason = "dependency_missing"
    else:
        items = [{"check_id": f"{suite}-core", "required": True,
                  "category": "功能"}]
        reason = "" if status == "PASS" else "断言失败"
    records = [{"parent_run_id": run_id, "run_id": run_id,
                "check_id": item["check_id"], "case_id": item["check_id"],
                "attempt": 1, "status": record_status, "reason": reason,
                "target": {}} for item in items]
    return items, records


def test_restore_rejects_handover_between_verify_and_guard(tmp_path):
    baseline = tmp_path / "isolation-restart-baseline.json"
    original = {"container_ids": ["original"]}
    baseline.write_text(json.dumps(original))
    script = """
source "$1"
e2e_isolation_run() {
    if [ "$1" = verify ]; then
        echo '{"matched":true,"rebuild_evidence":[{"field":"container_ids","before":["original"],"after":["rebuilt"]}]}'
    else
        echo '{"container_ids":["external"]}'
    fi
}
e2e_isolation_verify "$2" "$3"
"""
    env = dict(os.environ, N_AGENT_E2E_REPORT_DIR=str(tmp_path))
    result = subprocess.run(
        ["bash", "-c", script, "test", str(Path(__file__).with_name("environment.sh")),
         str(baseline), str(tmp_path / "isolation-restore-reverify.json")], env=env,
    )
    assert result.returncode == 2
    assert json.loads(baseline.read_text()) == original

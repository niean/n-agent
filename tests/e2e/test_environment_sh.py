"""Exercise the E2E environment lifecycle with Docker/restart stubs."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def sandbox(tmp_path):
    repo = tmp_path / "repo with spaces"
    scripts = repo / "tests/e2e"
    scripts.mkdir(parents=True)
    shutil.copy2(ROOT / "tests/e2e/environment.sh", scripts)
    docker_dir = repo / "docker"
    docker_dir.mkdir()
    (docker_dir / "docker-compose.yml").write_text("services: {}\n")
    (docker_dir / "restart.sh").write_text('echo "restart" >> "$TEST_LOG"\n')
    bins = tmp_path / "bin"
    bins.mkdir()
    docker = bins / "docker"
    docker.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
if args == ["compose", "config", "--environment"]:
    print("COMPOSE_FILE=" + os.environ["COMPOSE_FILE"] if os.environ.get("COMPOSE_FILE") else "OTHER=value")
    sys.exit(0)
files = os.environ.get("COMPOSE_FILE", "").split(":")
overlay = pathlib.Path(files[-1])
entry = {"args": args, "files": files}
if overlay.suffix == ".json":
    entry["overlay"] = json.loads(overlay.read_text())
with open(os.environ["TEST_LOG"], "a") as f:
    f.write(json.dumps(entry) + "\\n")
sys.exit(int(os.environ.get("RESTORE_RC", "0")) if args[:2] == ["compose", "up"] else 0)
''')
    docker.chmod(0o755)
    log = tmp_path / "log"
    env = {**os.environ, "PATH": f"{bins}:{os.environ['PATH']}", "TEST_LOG": str(log)}
    env.pop("COMPOSE_FILE", None)
    env.pop("N_AGENT_E2E_ENVIRONMENT", None)
    return scripts, log, env


def run_case(sandbox, mode="default", rc=0, restore_rc=0, compose_file=None):
    scripts, log, env = sandbox
    script = scripts / "case.sh"
    script.write_text(f'''#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/environment.sh"
e2e_environment {mode} "$0" "$@"
# A nested suite must reuse the environment without another restart/restore.
e2e_environment {mode} "$0" "$@"
docker record-test
exit {rc}
''')
    env["RESTORE_RC"] = str(restore_rc)
    if compose_file:
        env["COMPOSE_FILE"] = compose_file
    result = subprocess.run(["bash", str(script)], env=env, text=True, capture_output=True)
    entries = log.read_text().splitlines()
    records = [json.loads(line) for line in entries if line.startswith("{")]
    return result, entries, records


def test_default_disables_evolution_and_restores_once(sandbox):
    result, entries, records = run_case(sandbox)
    assert result.returncode == 0, result.stderr
    assert entries.count("restart") == 1
    test, restore = records
    assert test["overlay"]["services"]["n-agent"]["environment"] == {
        "N_AGENT_SKILLS_BACKGROUND_REVIEW_ENABLED": "false",
        "N_AGENT_SKILLS_CURATOR_ENABLED": "false",
    }
    assert restore["args"] == ["compose", "up", "-d", "--force-recreate", "--no-deps", "--wait", "n-agent"]
    assert restore["files"] == test["files"][:-1]
    assert not Path(test["files"][-1]).exists()


def test_dedicated_case_can_enable_review(sandbox):
    result, _, records = run_case(sandbox, mode="skill-evolution")
    assert result.returncode == 0, result.stderr
    assert records[0]["overlay"]["services"]["n-agent"]["environment"]["N_AGENT_SKILLS_BACKGROUND_REVIEW_ENABLED"] == "true"


@pytest.mark.parametrize("rc,restore_rc,expected", [(7, 0, 7), (0, 9, 1), (7, 9, 7)])
def test_failure_status_and_restore_failure(sandbox, rc, restore_rc, expected):
    result, _, records = run_case(sandbox, rc=rc, restore_rc=restore_rc)
    assert result.returncode == expected
    assert len(records) == 2
    if restore_rc:
        assert "failed to restore" in result.stderr


def test_existing_compose_selection_survives(sandbox):
    result, _, records = run_case(sandbox, compose_file="custom.yml:telemetry.yml")
    assert result.returncode == 0, result.stderr
    assert [Path(p).name for p in records[1]["files"]] == ["custom.yml", "telemetry.yml"]


@pytest.mark.parametrize("name", ["run.sh", "artifacts.sh", "conversations.sh", "otel_e2e.sh", "evaluation_reconciliation.sh"])
def test_every_entry_uses_default_isolation(name):
    source = (ROOT / "tests/e2e" / name).read_text()
    assert 'e2e_environment default "$0"' in source


def test_invalid_suite_does_not_touch_docker(sandbox):
    scripts, log, env = sandbox
    shutil.copy2(ROOT / "tests/e2e/run.sh", scripts)
    result = subprocess.run(["bash", str(scripts / "run.sh"), "invalid-suite"], env=env, text=True, capture_output=True)
    assert result.returncode == 2
    assert not log.exists()


def test_migration_entry_reuses_docker_isolation():
    source = (ROOT / "tests/migrate/config-bundle.sh").read_text()
    assert '/../e2e/environment.sh"' in source
    assert 'e2e_environment default "$0"' in source


@pytest.mark.parametrize('rc,restore_rc,status,expected',[(0,0,'PASS',0),(7,0,'PASS',7),(0,9,'FAIL',1),(7,9,'FAIL',7)])
def test_optional_restore_status_is_atomic_and_preserves_exit(sandbox,rc,restore_rc,status,expected):
    scripts,log,env=sandbox
    marker=scripts/'restore-status'
    env['N_AGENT_E2E_RESTORE_STATUS_FILE']=str(marker)
    result,_,_=run_case(sandbox,rc=rc,restore_rc=restore_rc)
    assert result.returncode==expected
    assert marker.read_text()==status+'\n'
    assert marker.stat().st_mode & 0o777==0o600
    assert not list(scripts.glob('restore-status.tmp.*'))


# ---------------------------------------------------------------------------
# T5 dependency_missing 阻断兜底（从 guard 入口验证最终退出码）：仅 evaluate
# 退出码 3 且 JSON 为 v3 BLOCKED 才发布阻断报告；独立检查失败、空/坏 JSON、
# 错误版本、结论或码不符均不得发布阻断报告，且按 isolation_failure(2) 收口。
# ---------------------------------------------------------------------------

PREFLIGHT_DRIVER = '''#!/usr/bin/env bash
set -uo pipefail
source "$(dirname "$0")/environment.sh"
e2e_isolation_preflight
echo "PREFLIGHT_OK"
'''

GUARD_STUB = '''#!/usr/bin/env python3
import json, os, sys
# 最小 guard 桩：输出资源清单并按 GUARD_RC 退出（默认 dependency_missing=3）
print(json.dumps({"http_target": {"url": "http://127.0.0.1:8201"}}))
sys.exit(int(os.environ.get("GUARD_RC", "3")))
'''

KB_CHECKER_FAIL_STUB = '#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n'

# 判定器桩：evaluate 按 VERDICT_STUB_MODE 产出异常判定；freeze 及 real 模式
# 委托真实 e2e_verdicts.py（REAL_VERDICTS_BIN 环境变量指向真实模块）。
VERDICTS_STUB = '''#!/usr/bin/env python3
import json, os, subprocess, sys
mode = os.environ.get("VERDICT_STUB_MODE", "real")
args = sys.argv[1:]
blobs = {
    "empty": (None, 0),
    "badjson": ("not-json{", 3),
    "v2": ({"schema_version": 2, "verdict": "BLOCKED",
            "e2e_verdict": "BLOCKED", "delivery_verdict": "NOT_EVALUATED"}, 3),
    "code-mismatch": ({"schema_version": 3, "verdict": "BLOCKED"}, 0),
    "verdict-mismatch": ({"schema_version": 3, "verdict": "PASS"}, 3),
    "missing-schema-version": ({"verdict": "BLOCKED"}, 3),
}
if mode != "real" and args and args[0] == "evaluate":
    blob, rc = blobs[mode]
    if isinstance(blob, str):
        print(blob)
    elif blob is not None:
        print(json.dumps(blob))
    sys.exit(rc)
sys.exit(subprocess.run(
    [sys.executable, os.environ["REAL_VERDICTS_BIN"], *args]).returncode)
'''


def preflight_sandbox(tmp_path, *, dataset=False, stub_mode=None):
    scripts = tmp_path / "repo" / "tests" / "e2e"
    scripts.mkdir(parents=True)
    shutil.copy2(ROOT / "tests/e2e/environment.sh", scripts / "environment.sh")
    shutil.copy2(ROOT / "tests/e2e/e2e_verdicts.py", scripts / "e2e_verdicts.py")
    (scripts / "e2e_isolation.py").write_text(GUARD_STUB, encoding="utf-8")
    if stub_mode:
        (scripts / "e2e_verdicts.py").write_text(VERDICTS_STUB, encoding="utf-8")
    if dataset:
        dataset_dir = tmp_path / "repo" / "evaluations" / "datasets" / "kb-smoke-v1"
        dataset_dir.mkdir(parents=True)
        (dataset_dir / "manifest.json").write_text("{}", encoding="utf-8")
        (scripts / "evaluation_kb_checker.py").write_text(
            KB_CHECKER_FAIL_STUB, encoding="utf-8")
    driver = scripts / "preflight-driver.sh"
    driver.write_text(PREFLIGHT_DRIVER, encoding="utf-8")
    report_dir = tmp_path / "blocked-report"
    env = {
        **os.environ,
        "N_AGENT_E2E_RUN_ID": "20261228-120000-abc123",
        "N_AGENT_E2E_REPORT_DIR": str(report_dir),
        "REAL_VERDICTS_BIN": str(ROOT / "tests/e2e/e2e_verdicts.py"),
    }
    env.pop("N_AGENT_E2E_ENVIRONMENT", None)
    if stub_mode:
        env["VERDICT_STUB_MODE"] = stub_mode
    return scripts / "preflight-driver.sh", report_dir, env


def run_preflight(tmp_path, **kwargs):
    driver, report_dir, env = preflight_sandbox(tmp_path, **kwargs)
    result = subprocess.run(["bash", str(driver)], env=env, text=True,
                            capture_output=True, timeout=120)
    return result, report_dir


def test_dependency_block_publishes_single_blocked_verdict(tmp_path):
    result, report_dir = run_preflight(tmp_path)
    assert result.returncode == 3, result.stdout + result.stderr
    # 两个 JSON 写同一 v3 判定：单一 BLOCKED 结论，无双层字段
    blob = json.loads((report_dir / "verdict.json").read_text("utf-8"))
    assert blob["verdict"] == "BLOCKED"
    assert blob["schema_version"] == 3
    for legacy in ("delivery_verdict", "e2e_verdict", "layers", "scope"):
        assert legacy not in blob
    report = json.loads((report_dir / "report.json").read_text("utf-8"))
    assert report["verdict"] == blob["verdict"]
    assert report["schema_version"] == 3
    # Markdown 仅一个结论，保留资源指引
    skeleton = (report_dir / "result.md").read_text("utf-8")
    assert "- 判定: BLOCKED" in skeleton
    assert "delivery=" not in skeleton
    assert "isolation-manifest.json" in skeleton
    assert "results.json" in skeleton


def test_kb_precheck_failure_never_publishes_blocked_report(tmp_path):
    result, report_dir = run_preflight(tmp_path, dataset=True)
    # kb-precheck 独立检查失败 → 判定 FAIL（rc 2）→ 不得伪报阻断
    assert result.returncode == 2, result.stdout + result.stderr
    for name in ("verdict.json", "report.json", "result.md"):
        assert not (report_dir / name).exists(), f"{name} 不应发布"


@pytest.mark.parametrize("stub_mode", [
    "empty", "badjson", "v2", "code-mismatch", "verdict-mismatch",
    "missing-schema-version"])
def test_malformed_verdict_never_publishes_blocked_report(tmp_path, stub_mode):
    result, report_dir = run_preflight(tmp_path, stub_mode=stub_mode)
    # 空/坏 JSON、错误版本、结论或码不符：按 isolation_failure(2) 收口
    assert result.returncode == 2, result.stdout + result.stderr
    for name in ("verdict.json", "report.json", "result.md"):
        assert not (report_dir / name).exists(), f"{name} 不应发布: {stub_mode}"


@pytest.mark.parametrize("override, expected", [
    ({}, "n-agent n-agent 1"),
    ({"N_AGENT_E2E_COMPOSE_PROJECT": "other"}, "other - -"),
    ({"N_AGENT_E2E_OWNED_CONFLICT_ACK": "0"}, "n-agent n-agent 0"),
    ({"N_AGENT_E2E_BASE_URL": "http://localhost:9000"}, "- - -"),
])
def test_workspace_ownership_preflight(sandbox, override, expected):
    scripts, _, env = sandbox
    local = scripts.parents[1] / "locals"
    local.mkdir()
    (local / "e2e-project").write_text("owned-shared n-agent\n")
    env = {k: v for k, v in env.items() if not k.startswith("N_AGENT_E2E_")}
    result = subprocess.run(["bash", "-euc", """
        source ./environment.sh
        e2e_isolation_run() { echo '{}'; }
        e2e_isolation_preflight
        echo "${COMPOSE_PROJECT_NAME:--} ${N_AGENT_E2E_OWNED_PROJECT:--} ${N_AGENT_E2E_OWNED_CONFLICT_ACK:--}"
    """], cwd=scripts, env={**env, **override, "N_AGENT_E2E_RUN_ID": "probe"},
        capture_output=True, text=True, check=True)
    assert result.stdout.strip() == expected

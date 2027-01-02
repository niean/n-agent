"""宿主单测：conversations.sh 宿主编排脚本。

通过 PATH 中的 docker stub 提供受控 inspect / exec，执行真实 shell 分支；
不 import Runner 的解析函数。每个测试自建独立 inspect fixture，不共享固定文件。
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import test_e2e_isolation as wiring

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_SOURCE = REPO_ROOT / "tests" / "e2e" / "conversations.sh"
CONTAINER_NAME = "n-agent-n-agent-1"
BASE_URL_DEFAULT = "http://127.0.0.1:8201"
SECRET_NAMES = [
    "N_AGENT_E2E_BROWSER_PASSWORD",
    "N_AGENT_E2E_JUDGE_BASE_URL",
    "N_AGENT_E2E_JUDGE_API_KEY",
    "N_AGENT_E2E_JUDGE_MODEL",
]

DOCKER_STUB = r"""#!/usr/bin/env python3
import json
import os
import pathlib
import sys

log_path = os.environ.get("DOCKER_STUB_LOG", "")


def record(line):
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


argv = sys.argv[1:]
if not argv:
    sys.exit(2)

if argv[0] == "inspect":
    if "--format" in argv:
        record("inspect")
        fixture = os.environ.get("DOCKER_STUB_INSPECT", "")
        data = json.loads(pathlib.Path(fixture).read_text(encoding="utf-8"))
        fmt = argv[argv.index("--format") + 1]
        if "{{json .Mounts}}" in fmt:
            print(json.dumps(data["Mounts"]))
        else:
            print(data["Name"])
    else:
        # 隔离预检/身份复核的整体 inspect（无 --format）：输出 JSON 数组
        record("guard-inspect")
        mounts = json.loads(os.environ.get("DOCKER_STUB_GUARD_MOUNTS", "[]"))
        print(json.dumps(
            [{"Name": name, "Mounts": mounts} for name in argv[1:]]))
    sys.exit(0)

if argv[0] == "exec":
    env_names = []
    rest = argv[1:]
    while rest and rest[0] == "-e":
        env_names.append(rest[1])
        rest = rest[2:]
    if not rest or rest[0].startswith("-"):
        record("exec-bad-flags " + json.dumps(rest))
        sys.exit(2)
    container = rest[0]
    command = rest[1:]
    record("exec " + json.dumps({"env": env_names, "container": container,
                                 "argv": command}))
    if command and command[0] == "python":
        sys.exit(int(os.environ.get("DOCKER_STUB_EXEC_RC", "0")))
    if command and command[0] == "test" and len(command) == 3:
        checks = json.loads(os.environ.get("DOCKER_STUB_CHECKS", "{}"))
        flag, path = command[1], command[2]
        ok = checks.get(path, {}).get(flag, False)
        if not ok:
            # 目录内新建路径（如预检生成的运行报告目录）：宿主 mkdir -p 已
            # 真实创建，桩按"已登记可写目录的前缀包含"放行。
            for base, flags in checks.items():
                if (flags.get("-d") and flags.get("-w")
                        and path.startswith(base.rstrip("/") + "/")):
                    ok = True
                    break
        sys.exit(0 if ok else 1)
    sys.exit(2)

if argv[0] == "compose":
    if len(argv) > 1 and argv[1] == "-p":
        # 隔离预检/身份复核的钉定只读命令：单独记录，不进套件 compose 记录
        record("guard-compose " + json.dumps({"argv": argv[1:]}))
        if "config" in argv:
            print(json.dumps({"name":
                              os.environ.get("DOCKER_STUB_GUARD_PROJECT",
                                             "n-agent")}))
        elif "ps" in argv:
            guard_project = os.environ.get("DOCKER_STUB_GUARD_PROJECT", "n-agent")
            guard_containers = json.loads(
                os.environ.get("DOCKER_STUB_GUARD_CONTAINERS", "[]"))
            print(json.dumps([
                {"Name": name,
                 "Labels": {"com.docker.compose.project": guard_project},
                 "Publishers": [{"PublishedPort": port}
                                for port in ([ports] if isinstance(ports, int)
                                             else ports)]}
                for name, ports in guard_containers]))
        sys.exit(0)
    record("compose " + json.dumps({"argv": argv[1:],
                                    "compose_file":
                                    os.environ.get("COMPOSE_FILE", "")}))
    cf = os.environ.get("COMPOSE_FILE", "")
    for part in cf.split(":"):
        if part.endswith("override.json"):
            override = pathlib.Path(part)
            if override.exists():
                record("compose-override "
                       + override.read_text(encoding="utf-8"))
    if "--environment" in argv:
        print(("COMPOSE_FILE=" + os.environ.get("COMPOSE_FILE", ""))
              if os.environ.get("COMPOSE_FILE") else "OTHER=value")
    sys.exit(0)

sys.exit(2)
"""

RESTART_STUB = """#!/usr/bin/env bash
echo "restart" >> "$DOCKER_STUB_LOG"
"""


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _mount(source, destination, rw=True):
    return {
        "Type": "bind",
        "Source": str(source),
        "Destination": destination,
        "Mode": "rw" if rw else "ro",
        "RW": rw,
        "Propagation": "rprivate",
    }


class Sandbox:
    """每次测试独立构建：含空格仓库、docker stub、独立 inspect fixture。"""

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.bin_dir = tmp_path / "stub bin"
        self.bin_dir.mkdir(parents=True)
        (self.bin_dir / "python3").symlink_to(sys.executable)
        _write_executable(self.bin_dir / "docker", DOCKER_STUB)
        self.log = tmp_path / "docker-stub.log"
        self._fixture_seq = 0

    def make_repo(self, repo: Path) -> Path:
        (repo / "tests" / "e2e" / "conversations").mkdir(parents=True)
        shutil.copy2(SCRIPT_SOURCE, repo / "tests" / "e2e" / "conversations.sh")
        shutil.copy2(SCRIPT_SOURCE.with_name("environment.sh"), repo / "tests" / "e2e" / "environment.sh")
        shutil.copy2(SCRIPT_SOURCE.with_name("evaluation_reconciliation.sh"),
                     repo / "tests" / "e2e" / "evaluation_reconciliation.sh")
        # T2 预检接线：预检 helper 依赖同目录的 e2e_isolation.py 与 new_run_id.sh
        shutil.copy2(SCRIPT_SOURCE.with_name("e2e_isolation.py"),
                     repo / "tests" / "e2e" / "e2e_isolation.py")
        shutil.copy2(SCRIPT_SOURCE.with_name("new_run_id.sh"),
                     repo / "tests" / "e2e" / "new_run_id.sh")
        (repo / "docker").mkdir(parents=True)
        _write_executable(repo / "docker" / "restart.sh", RESTART_STUB)
        return repo

    def inspect_fixture(self, mounts) -> Path:
        self._fixture_seq += 1
        fixture = self.tmp_path / f"inspect-{self._fixture_seq}.json"
        fixture.write_text(json.dumps(
            {"Name": CONTAINER_NAME, "Mounts": list(mounts)}), encoding="utf-8")
        return fixture

    def run(self, repo: Path, args, *, inspect_file, checks=None,
            rebuilt="1", exec_rc="0", extra_env=None,
            script="conversations.sh"):
        env = {
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "DOCKER_STUB_LOG": str(self.log),
            "N_AGENT_E2E_ENVIRONMENT": "default",
            "DOCKER_STUB_INSPECT": str(inspect_file),
            "DOCKER_STUB_CHECKS": json.dumps(checks or {}),
            "DOCKER_STUB_EXEC_RC": exec_rc,
            # T2 预检接线：入口在业务前必须通过只读隔离预检
            # （专用目标声明 + docker 桩返回匹配的容器/端口）
            "N_AGENT_E2E_COMPOSE_PROJECT": "n-agent-e2e-test",
            "N_AGENT_E2E_BASE_URL": BASE_URL_DEFAULT,
            "DOCKER_STUB_GUARD_PROJECT": "n-agent-e2e-test",
            "DOCKER_STUB_GUARD_CONTAINERS": json.dumps(
                [["n-agent-e2e-test-n-agent-1", 8201]]),
            "DOCKER_STUB_GUARD_MOUNTS": "[]",
        }
        if rebuilt is not None:
            env["N_AGENT_E2E_REBUILT"] = rebuilt
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(repo / "tests" / "e2e" / script), *args],
            env=env, capture_output=True, text=True, timeout=60)

    def log_lines(self):
        if not self.log.exists():
            return []
        return self.log.read_text(encoding="utf-8").splitlines()

    def exec_records(self):
        records = []
        for line in self.log_lines():
            if line.startswith("exec "):
                records.append(json.loads(line[len("exec "):]))
        return records

    def runner_execs(self):
        """最终 Runner 调用（argv[0]==python），过滤容器内 test 核验。"""
        return [r for r in self.exec_records()
                if r["argv"] and r["argv"][0] == "python"]


def _host_run_id(repo: Path) -> str:
    """直跑预检生成的运行报告目录名（run_id）。"""
    manifests = sorted((repo / "locals" / "e2e-reports").glob(
        "*/isolation-manifest.json"))
    assert manifests, "预检必须已生成资源清单"
    return manifests[0].parent.name


def _writable_checks(*container_paths):
    checks = {}
    for path in container_paths:
        checks[str(path)] = {"-d": True, "-r": True, "-w": True}
    return checks


@pytest.fixture
def sandbox(tmp_path):
    return Sandbox(tmp_path)


class TestContainerPathResolution:
    """宿主路径 -> 容器路径转换：组件包含、最长匹配、权限校验。"""

    def test_space_containing_repo_succeeds_with_argv_array(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "github.com" / "niean" / "my repo")
        (repo / "locals" / "e2e-reports").mkdir(parents=True)
        inspect_file = sandbox.inspect_fixture([_mount(code_root, "/workspace-code")])
        container_repo = "/workspace-code/github.com/niean/my repo"
        checks = _writable_checks(
            container_repo, f"{container_repo}/locals/e2e-reports")

        result = sandbox.run(repo, [], inspect_file=inspect_file, checks=checks)

        assert result.returncode == 0, result.stderr
        execs = sandbox.runner_execs()
        assert len(execs) == 1
        argv = execs[0]["argv"]
        # 含空格路径必须作为独立 argv 元素存在（数组传递，非字符串拼接）
        assert argv[0] == "python"
        assert argv[1] == f"{container_repo}/tests/e2e/conversations_runner.py"
        assert argv[2:] == [
            "--dataset-dir", f"{container_repo}/tests/e2e/conversations",
            "--report-dir",
            f"{container_repo}/locals/e2e-reports/{_host_run_id(repo)}",
            "--base-url", BASE_URL_DEFAULT, "--keep",
        ]
        assert execs[0]["env"] == []
        assert execs[0]["container"] == CONTAINER_NAME

    def test_sibling_directory_prefix_rejected(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        code_root.mkdir()
        # 兄弟目录共享字符串前缀，但不是组件包含关系
        repo = sandbox.make_repo(tmp_path / "code root-evil" / "my repo")
        (repo / "locals" / "e2e-reports").mkdir(parents=True)
        inspect_file = sandbox.inspect_fixture([_mount(code_root, "/workspace-code")])

        result = sandbox.run(repo, [], inspect_file=inspect_file)

        assert result.returncode != 0
        assert sandbox.exec_records() == []

    def test_symlink_escape_rejected(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        code_root.mkdir()
        outside = sandbox.make_repo(tmp_path / "outside base" / "my repo")
        (outside / "locals" / "e2e-reports").mkdir(parents=True)
        # 挂载树内的符号链接指向挂载外的真实仓库
        link = code_root / "linked repo"
        link.symlink_to(outside)
        inspect_file = sandbox.inspect_fixture([_mount(code_root, "/workspace-code")])

        result = subprocess.run(
            ["bash", str(link / "tests" / "e2e" / "conversations.sh")],
            env={
                "PATH": f"{sandbox.bin_dir}:/usr/bin:/bin",
                "DOCKER_STUB_LOG": str(sandbox.log),
                "DOCKER_STUB_INSPECT": str(inspect_file),
                "DOCKER_STUB_CHECKS": "{}",
                "N_AGENT_E2E_REBUILT": "1",
            },
            capture_output=True, text=True, timeout=60)

        assert result.returncode != 0
        assert sandbox.exec_records() == []

    def test_no_mount_rejected(self, sandbox, tmp_path):
        repo = sandbox.make_repo(tmp_path / "code root" / "my repo")
        (repo / "locals" / "e2e-reports").mkdir(parents=True)
        inspect_file = sandbox.inspect_fixture(
            [_mount(tmp_path / "unrelated root", "/elsewhere")])

        result = sandbox.run(repo, [], inspect_file=inspect_file)

        assert result.returncode != 0
        assert sandbox.exec_records() == []

    def test_nested_mount_shadowing_longest_wins(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "my repo")
        reports = repo / "locals" / "e2e-reports"
        reports.mkdir(parents=True)
        # 嵌套挂载：repo/locals 单独挂载，遮蔽外层 /workspace-code
        inspect_file = sandbox.inspect_fixture([
            _mount(code_root, "/workspace-code"),
            _mount(repo / "locals", "/app-repo-locals"),
        ])
        container_repo = "/workspace-code/my repo"
        checks = _writable_checks(container_repo, "/app-repo-locals/e2e-reports")

        result = sandbox.run(repo, [], inspect_file=inspect_file, checks=checks)

        assert result.returncode == 0, result.stderr
        argv = sandbox.runner_execs()[0]["argv"]
        assert argv[1] == f"{container_repo}/tests/e2e/conversations_runner.py"
        # 报告目录必须走嵌套挂载（最长匹配）下的运行目录，
        # 不能默认 <container_repo>/locals
        assert argv[argv.index("--report-dir") + 1] == \
            f"/app-repo-locals/e2e-reports/{_host_run_id(repo)}"

    def test_orchestrated_run_dir_nests_runner_report(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "my repo")
        # run.sh 编排：N_AGENT_E2E_REPORT_DIR 指向单次运行目录（报告根内的子目录）
        run_dir = repo / "locals" / "e2e-reports" / "20261218-235617-d4aceb"
        run_dir.mkdir(parents=True)
        inspect_file = sandbox.inspect_fixture([_mount(code_root, "/workspace-code")])
        container_repo = "/workspace-code/my repo"
        checks = _writable_checks(
            container_repo,
            f"{container_repo}/locals/e2e-reports",
            f"{container_repo}/locals/e2e-reports/20261218-235617-d4aceb")

        result = sandbox.run(repo, [], inspect_file=inspect_file, checks=checks,
                             extra_env={"N_AGENT_E2E_REPORT_DIR": str(run_dir)})

        assert result.returncode == 0, result.stderr
        argv = sandbox.runner_execs()[0]["argv"]
        # 编排模式：Runner 报告必须嵌套进运行目录，不落报告根顶层
        assert argv[argv.index("--report-dir") + 1] == \
            f"{container_repo}/locals/e2e-reports/20261218-235617-d4aceb"

    def test_manifest_under_separate_mount(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "my repo")
        # 清单在报告根内，但报告根自身是嵌套挂载（与仓库不同 Mount）
        manifest = repo / "locals" / "e2e-reports" / "run-1" / "manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("{}", encoding="utf-8")
        inspect_file = sandbox.inspect_fixture([
            _mount(code_root, "/workspace-code", rw=False),
            _mount(repo / "locals" / "e2e-reports", "/mnt manifests", rw=False),
        ])
        checks = _writable_checks(
            "/workspace-code/my repo", "/mnt manifests/run-1/manifest.json")

        result = sandbox.run(
            repo, ["--cleanup-only", str(manifest)],
            inspect_file=inspect_file, checks=checks)

        assert result.returncode == 0, result.stderr
        argv = sandbox.runner_execs()[0]["argv"]
        assert argv == [
            "python",
            "/workspace-code/my repo/tests/e2e/conversations_runner.py",
            "--cleanup-only", "/mnt manifests/run-1/manifest.json",
        ]

    def test_readonly_report_mount_rejected(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "my repo")
        (repo / "locals" / "e2e-reports").mkdir(parents=True)
        inspect_file = sandbox.inspect_fixture([
            _mount(code_root, "/workspace-code"),
            _mount(repo / "locals", "/app-repo-locals", rw=False),
        ])
        # 即便容器内 test -w 通过，挂载只读标志也必须拒绝
        checks = _writable_checks(
            "/workspace-code/my repo", "/app-repo-locals/e2e-reports")

        result = sandbox.run(repo, [], inspect_file=inspect_file, checks=checks)

        assert result.returncode != 0
        assert sandbox.exec_records() == []

    def test_missing_report_dir_created_on_host_first(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "my repo")
        (repo / "locals").mkdir(parents=True)
        inspect_file = sandbox.inspect_fixture([_mount(code_root, "/workspace-code")])
        container_repo = "/workspace-code/my repo"
        checks = _writable_checks(
            container_repo, f"{container_repo}/locals/e2e-reports")

        result = sandbox.run(repo, [], inspect_file=inspect_file, checks=checks)

        assert result.returncode == 0, result.stderr
        assert (repo / "locals" / "e2e-reports").is_dir()


class TestOrchestrationSuitePassthrough:
    """T24/D155：编排模式必须向容器内 Runner 透传套件名。

    Runner 把套件名编入业务会话 ID（e2e-{run_id}-{suite}-{case_id}），
    不同子套件共用父轮 run_id 时不再共享业务会话身份；直跑不透传。
    """

    def _orch_repo(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "my repo")
        # 编排收口依赖 e2e_verdicts.py（freeze/evaluate），拷入沙箱仓库
        shutil.copy2(REPO_ROOT / "tests" / "e2e" / "e2e_verdicts.py",
                     repo / "tests" / "e2e" / "e2e_verdicts.py")
        run_id = "20261218-235617-d4aceb"
        run_dir = repo / "locals" / "e2e-reports" / run_id
        # Runner exec rc=0（桩不产生报告）：预置最小 report.json 供收口判定
        #（reconciliation.passed 供对账套件收口判定）。
        run_dir.mkdir(parents=True)
        (run_dir / "report.json").write_text(json.dumps({
            "run_id": run_id, "cases": [], "cleanup": {"failed": []},
            "reconciliation": {"passed": True}}), encoding="utf-8")
        inspect_file = sandbox.inspect_fixture(
            [_mount(code_root, "/workspace-code")])
        container_repo = "/workspace-code/my repo"
        checks = _writable_checks(
            container_repo,
            f"{container_repo}/locals/e2e-reports",
            f"{container_repo}/locals/e2e-reports/{run_id}")
        return repo, inspect_file, checks, run_id, run_dir

    def test_orchestrated_run_passes_default_suite_name(
            self, sandbox, tmp_path):
        repo, inspect_file, checks, run_id, run_dir = self._orch_repo(
            sandbox, tmp_path)
        result = sandbox.run(
            repo, [], inspect_file=inspect_file, checks=checks,
            extra_env={"N_AGENT_E2E_EXPECTED_REPORT_DIR": str(run_dir),
                       "N_AGENT_E2E_RUN_ID": run_id})
        assert result.returncode == 0, result.stderr
        execs = sandbox.runner_execs()
        assert execs
        # 宿主未导出 N_AGENT_E2E_SUITE_NAME 时按缺省套件名 conversations
        # 显式传值（编排模式必须带套件维度，不依赖宿主导出）。
        assert "N_AGENT_E2E_SUITE_NAME=conversations" in execs[0]["env"]

    def test_orchestrated_recon_suite_name_forwarded(
            self, sandbox, tmp_path):
        repo, inspect_file, checks, run_id, run_dir = self._orch_repo(
            sandbox, tmp_path)
        result = sandbox.run(
            repo, [], inspect_file=inspect_file, checks=checks,
            extra_env={"N_AGENT_E2E_EXPECTED_REPORT_DIR": str(run_dir),
                       "N_AGENT_E2E_RUN_ID": run_id,
                       "N_AGENT_E2E_SUITE_NAME": "evaluation_reconciliation"})
        assert result.returncode == 0, result.stderr
        execs = sandbox.runner_execs()
        assert execs
        assert ("N_AGENT_E2E_SUITE_NAME=evaluation_reconciliation"
                in execs[0]["env"])


class TestShellArguments:
    """参数解析、互斥、restart 时序、密钥注入与退出码透传。"""

    def _ok_repo(self, sandbox, tmp_path):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "my repo")
        (repo / "locals" / "e2e-reports").mkdir(parents=True)
        inspect_file = sandbox.inspect_fixture([_mount(code_root, "/workspace-code")])
        container_repo = "/workspace-code/my repo"
        checks = _writable_checks(
            container_repo, f"{container_repo}/locals/e2e-reports")
        return repo, inspect_file, checks, container_repo

    def test_replay_forwards_only_keep_base_url(self, sandbox, tmp_path):
        repo, inspect_file, checks, container_repo = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(
            repo,
            ["--only", "cli-weather-chat,task-artifact-chat", "--keep",
             "--base-url", "http://127.0.0.1:9999"],
            inspect_file=inspect_file, checks=checks)

        assert result.returncode == 0, result.stderr
        argv = sandbox.runner_execs()[0]["argv"]
        # 精确断言：基础参数之后按出现顺序透传
        report_value = f"{container_repo}/locals/e2e-reports/{_host_run_id(repo)}"
        assert argv[:7] == [
            "python",
            f"{container_repo}/tests/e2e/conversations_runner.py",
            "--dataset-dir", f"{container_repo}/tests/e2e/conversations",
            "--report-dir", report_value,
            "--base-url",
        ]
        tail = argv[argv.index(report_value) + 1:]
        assert tail == [
            "--base-url", "http://127.0.0.1:9999",
            "--only", "cli-weather-chat,task-artifact-chat",
            "--keep",
        ]

    def test_explicit_cleanup_reaches_container(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)
        result = sandbox.run(repo, [], inspect_file=inspect_file, checks=checks,
                             extra_env={"N_AGENT_E2E_KEEP": "0"})
        assert result.returncode == 0, result.stderr
        runner = sandbox.runner_execs()[0]
        assert "--keep" not in runner["argv"]
        assert "N_AGENT_E2E_KEEP=0" in runner["env"]

    def test_replay_forwards_max_retries(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(repo, ["--max-retries", "0"],
                             inspect_file=inspect_file, checks=checks)

        assert result.returncode == 0, result.stderr
        argv = sandbox.runner_execs()[0]["argv"]
        assert argv[-2:] == ["--max-retries", "0"]

    def test_max_retries_non_numeric_exit_2(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(repo, ["--max-retries", "abc"],
                             inspect_file=inspect_file, checks=checks)

        assert result.returncode == 2
        assert sandbox.exec_records() == []

    def test_replay_forwards_parallel(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(repo, ["--parallel", "3"],
                             inspect_file=inspect_file, checks=checks)

        assert result.returncode == 0, result.stderr
        argv = sandbox.runner_execs()[0]["argv"]
        assert argv[-2:] == ["--parallel", "3"]

    def test_parallel_non_numeric_exit_2(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(repo, ["--parallel", "abc"],
                             inspect_file=inspect_file, checks=checks)

        assert result.returncode == 2
        assert sandbox.exec_records() == []

    def test_parallel_zero_exit_2(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(repo, ["--parallel", "0"],
                             inspect_file=inspect_file, checks=checks)

        assert result.returncode == 2
        assert sandbox.exec_records() == []

    def test_cleanup_only_missing_value_exit_2(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(repo, ["--cleanup-only"],
                             inspect_file=inspect_file, checks=checks)

        assert result.returncode == 2
        assert sandbox.log_lines() == []

    @pytest.mark.parametrize("extra", [["--only", "a"], ["--keep"],
                                       ["--base-url", "http://x:1"],
                                       ["--max-retries", "1"],
                                       ["--parallel", "2"]])
    def test_cleanup_only_conflicts_exit_2(self, sandbox, tmp_path, extra):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)
        manifest = repo / "locals" / "e2e-reports" / "run-1" / "manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("{}", encoding="utf-8")

        result = sandbox.run(repo, ["--cleanup-only", str(manifest), *extra],
                             inspect_file=inspect_file, checks=checks)

        assert result.returncode == 2
        assert sandbox.exec_records() == []

    def test_unknown_arg_exit_2(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(repo, ["--bogus"],
                             inspect_file=inspect_file, checks=checks)

        assert result.returncode == 2
        assert sandbox.log_lines() == []

    def test_cleanup_only_never_restarts_and_passthrough_rc(self, sandbox, tmp_path):
        repo, inspect_file, checks, container_repo = self._ok_repo(sandbox, tmp_path)
        manifest = repo / "locals" / "e2e-reports" / "run-1" / "manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("{}", encoding="utf-8")
        checks.update(_writable_checks(
            f"{container_repo}/locals/e2e-reports/run-1/manifest.json"))
        # 密钥文件存在也不能在 cleanup-only 下加载（分流在密钥加载之前）
        (repo / "locals" / "e2e-secrets.env").write_text(
            "N_AGENT_E2E_JUDGE_API_KEY=top-secret-value\n", encoding="utf-8")

        result = sandbox.run(
            repo, ["--cleanup-only", str(manifest)],
            inspect_file=inspect_file, checks=checks,
            rebuilt=None, exec_rc="3")

        assert result.returncode == 3
        lines = sandbox.log_lines()
        assert "restart" not in lines
        execs = sandbox.runner_execs()
        assert len(execs) == 1
        assert execs[0]["argv"] == [
            "python",
            f"{container_repo}/tests/e2e/conversations_runner.py",
            "--cleanup-only",
            f"{container_repo}/locals/e2e-reports/run-1/manifest.json",
        ]
        assert execs[0]["env"] == []
        assert "top-secret-value" not in "\n".join(lines)

    def test_restart_runs_before_inspect_when_not_rebuilt(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(repo, [], inspect_file=inspect_file, checks=checks,
                             rebuilt=None)

        assert result.returncode == 0, result.stderr
        lines = sandbox.log_lines()
        restart_idx = lines.index("restart")
        inspect_idx = lines.index("inspect", restart_idx)
        assert any(line.startswith("exec ") for line in lines[inspect_idx:])
        # T2 预检接线：guard/verify 只读命令全部发生在重建之前
        assert restart_idx > 0
        assert all(line.startswith("guard-") for line in lines[:restart_idx])

    def test_restart_skipped_when_rebuilt(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)

        result = sandbox.run(repo, [], inspect_file=inspect_file, checks=checks,
                             rebuilt="1")

        assert result.returncode == 0, result.stderr
        assert "restart" not in sandbox.log_lines()
        assert "inspect" in sandbox.log_lines()

    def test_secrets_file_exports_names_only(self, sandbox, tmp_path):
        repo, inspect_file, checks, _ = self._ok_repo(sandbox, tmp_path)
        (repo / "locals" / "e2e-secrets.env").write_text(
            "\n".join([
                "N_AGENT_E2E_BROWSER_PASSWORD=top-secret-value",
                "N_AGENT_E2E_JUDGE_BASE_URL=http://judge.internal",
                "N_AGENT_E2E_JUDGE_API_KEY=another-secret",
                "N_AGENT_E2E_JUDGE_MODEL=judge-model-1",
                "UNRELATED_VAR=must-not-leak",
            ]) + "\n",
            encoding="utf-8")

        result = sandbox.run(repo, [], inspect_file=inspect_file, checks=checks)

        assert result.returncode == 0, result.stderr
        execs = sandbox.runner_execs()
        assert len(execs) == 1
        assert execs[0]["env"] == SECRET_NAMES
        log_text = "\n".join(sandbox.log_lines())
        assert "top-secret-value" not in log_text
        assert "another-secret" not in log_text
        assert "UNRELATED_VAR" not in log_text


class TestCoreConversationsDecoupling:
    """核心对话 E2E 不注入评估 env、不改评估配置、不读评估账本。"""

    LANGFUSE_ENV = (
        "LANGFUSE_INIT_PROJECT_PUBLIC_KEY=lf-pk-local\n"
        "LANGFUSE_INIT_PROJECT_SECRET_KEY=lf-sk-local\n")

    def _plain_repo(self, sandbox, tmp_path, *, langfuse_env=LANGFUSE_ENV,
                    secrets=None):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "my repo")
        (repo / "locals" / "e2e-reports").mkdir(parents=True)
        if langfuse_env is not None:
            (repo / "docker" / "langfuse").mkdir(parents=True,
                                                 exist_ok=True)
            (repo / "docker" / "langfuse" / ".env").write_text(
                langfuse_env, encoding="utf-8")
        if secrets is not None:
            (repo / "locals" / "e2e-secrets.env").write_text(
                secrets, encoding="utf-8")
        inspect_file = sandbox.inspect_fixture(
            [_mount(code_root, "/workspace-code")])
        checks = _writable_checks(
            "/workspace-code/my repo",
            "/workspace-code/my repo/locals/e2e-reports")
        return repo, inspect_file, checks

    def _run(self, sandbox, repo, inspect_file, checks, tmp_path, *args,
             script="conversations.sh", extra_env=None):
        env = {"TMPDIR": str(tmp_path)}
        if extra_env:
            env.update(extra_env)
        return sandbox.run(repo, list(args), inspect_file=inspect_file,
                           checks=checks, rebuilt="1", extra_env=env,
                           script=script)

    def _compose_records(self, sandbox):
        return [json.loads(line[len("compose "):])
                for line in sandbox.log_lines()
                if line.startswith("compose ")]

    def _override_contents(self, sandbox):
        return [line[len("compose-override "):]
                for line in sandbox.log_lines()
                if line.startswith("compose-override ")]

    def test_core_run_does_not_inject_evaluation_even_with_langfuse(
            self, sandbox, tmp_path):
        secrets = "\n".join([
            "N_AGENT_E2E_BROWSER_PASSWORD=top-secret-value",
            "N_AGENT_E2E_JUDGE_BASE_URL=http://judge.internal",
            "N_AGENT_E2E_JUDGE_API_KEY=judge-key",
            "N_AGENT_E2E_JUDGE_MODEL=judge-model-1",
        ]) + "\n"
        repo, inspect_file, checks = self._plain_repo(
            sandbox, tmp_path, secrets=secrets)
        result = self._run(sandbox, repo, inspect_file, checks, tmp_path)
        assert result.returncode == 0, result.stderr
        assert self._compose_records(sandbox) == []
        assert self._override_contents(sandbox) == []
        execs = sandbox.runner_execs()
        assert execs
        env = execs[0]["env"]
        assert "N_AGENT_EVALUATION_LEDGER_PATH" not in env
        assert not any(name.startswith("N_AGENT_EVALUATION_")
                       for name in env)
        # Runner 自身功能 Judge 所需密钥仍按白名单传递，且不回显。
        assert "N_AGENT_E2E_JUDGE_BASE_URL" in env
        assert "N_AGENT_E2E_JUDGE_API_KEY" in env
        assert "top-secret-value" not in result.stdout
        assert "judge-key" not in result.stdout
        assert "judge-key" not in result.stderr

    def test_core_run_does_not_forward_ledger_env_by_default(
            self, sandbox, tmp_path):
        repo, inspect_file, checks = self._plain_repo(sandbox, tmp_path)
        result = self._run(
            sandbox, repo, inspect_file, checks, tmp_path,
            extra_env={"N_AGENT_EVALUATION_LEDGER_PATH":
                       "locals/evaluations.db"})
        assert result.returncode == 0, result.stderr
        execs = sandbox.runner_execs()
        assert execs
        assert "N_AGENT_EVALUATION_LEDGER_PATH" not in execs[0]["env"]

    def test_extra_exec_env_forwards_whitelisted_names_only(
            self, sandbox, tmp_path):
        repo, inspect_file, checks = self._plain_repo(sandbox, tmp_path)
        result = self._run(
            sandbox, repo, inspect_file, checks, tmp_path,
            extra_env={
                "N_AGENT_E2E_EXTRA_EXEC_ENV":
                    "N_AGENT_EVALUATION_LEDGER_PATH BAD-NAME",
                "N_AGENT_EVALUATION_LEDGER_PATH": "locals/evaluations.db",
            })
        assert result.returncode == 0, result.stderr
        execs = sandbox.runner_execs()
        assert execs
        assert "N_AGENT_EVALUATION_LEDGER_PATH" in execs[0]["env"]
        assert "BAD-NAME" not in execs[0]["env"]


class TestEvaluationReconciliationEntry:
    """独立评估对账入口：仅按需注入评估 env，结束后恢复部署。"""

    LANGFUSE_ENV = TestCoreConversationsDecoupling.LANGFUSE_ENV

    def _repo(self, sandbox, tmp_path, *, langfuse_env=LANGFUSE_ENV):
        code_root = tmp_path / "code root"
        repo = sandbox.make_repo(code_root / "my repo")
        (repo / "locals" / "e2e-reports").mkdir(parents=True)
        if langfuse_env is not None:
            (repo / "docker" / "langfuse").mkdir(parents=True,
                                                 exist_ok=True)
            (repo / "docker" / "langfuse" / ".env").write_text(
                langfuse_env, encoding="utf-8")
        inspect_file = sandbox.inspect_fixture(
            [_mount(code_root, "/workspace-code")])
        checks = _writable_checks(
            "/workspace-code/my repo",
            "/workspace-code/my repo/locals/e2e-reports")
        return repo, inspect_file, checks

    def _run(self, sandbox, repo, inspect_file, checks, tmp_path, *args,
             extra_env=None):
        env = {"TMPDIR": str(tmp_path)}
        if extra_env:
            env.update(extra_env)
        return sandbox.run(
            repo, list(args), inspect_file=inspect_file, checks=checks,
            rebuilt="1", extra_env=env,
            script="evaluation_reconciliation.sh")

    def _compose_records(self, sandbox):
        return [json.loads(line[len("compose "):])
                for line in sandbox.log_lines()
                if line.startswith("compose ")]

    def _override_contents(self, sandbox):
        return [line[len("compose-override "):]
                for line in sandbox.log_lines()
                if line.startswith("compose-override ")]

    def test_entry_injects_shared_ledger_and_restores(
            self, sandbox, tmp_path):
        repo, inspect_file, checks = self._repo(sandbox, tmp_path)
        result = self._run(sandbox, repo, inspect_file, checks, tmp_path)
        assert result.returncode == 0, result.stderr
        ups = [r for r in self._compose_records(sandbox)
               if r["argv"][:2] == ["up", "-d"]]
        assert ups, "注入后应强制重建 n-agent 使 override 生效"
        assert "override.json" in ups[0]["compose_file"]
        assert all("override.json" not in r["compose_file"]
                   for r in ups[1:])
        contents = self._override_contents(sandbox)
        assert contents
        env = json.loads(contents[0])["services"]["n-agent"]["environment"]
        assert env["N_AGENT_EVALUATION_ENABLED"] == "true"
        assert env["N_AGENT_EVALUATION_CAPTURE_ENABLED"] == "true"
        assert env["N_AGENT_EVALUATION_LEDGER_PATH"] == \
            "locals/evaluations.db"
        assert env["N_AGENT_EVALUATION_LANGFUSE_BASE_URL"] == \
            "http://n-langfuse-web:3000"
        assert env["N_AGENT_EVALUATION_LANGFUSE_PUBLIC_KEY"] == \
            "lf-pk-local"
        assert env["N_AGENT_EVALUATION_LANGFUSE_SECRET_KEY"] == \
            "lf-sk-local"
        assert env["N_AGENT_EVALUATION_LANGFUSE_PROJECT"] == \
            "n-agent-local-project"
        assert env["N_AGENT_EVALUATION_VISION_ENABLED"] == "true"
        assert env["N_AGENT_EVALUATION_TASK_TERMINAL_ENABLED"] == "true"
        # Judge 使用共享部署配置，不写入 override 覆盖。
        assert not any(k.startswith("N_AGENT_EVALUATION_JUDGE_PROVIDER_")
                       for k in env)
        assert "lf-sk-local" not in result.stdout
        assert "lf-sk-local" not in result.stderr
        execs = sandbox.runner_execs()
        assert execs
        assert "N_AGENT_EVALUATION_LEDGER_PATH" in execs[0]["env"]
        # override 目录随 EXIT 恢复清理，不残留。
        assert not list(tmp_path.glob("n-agent-eval-recon.*"))

    def test_entry_fails_without_langfuse_credentials(self, sandbox,
                                                      tmp_path):
        repo, inspect_file, checks = self._repo(
            sandbox, tmp_path, langfuse_env=None)
        result = self._run(sandbox, repo, inspect_file, checks, tmp_path)
        assert result.returncode != 0
        assert "LANGFUSE_INIT_PROJECT" in result.stderr
        assert self._compose_records(sandbox) == []
        assert sandbox.runner_execs() == []

    def test_entry_direct_run_restarts_with_override(self, sandbox,
                                                     tmp_path):
        repo, inspect_file, checks = self._repo(sandbox, tmp_path)
        result = sandbox.run(
            repo, [], inspect_file=inspect_file, checks=checks,
            rebuilt=None, extra_env={"TMPDIR": str(tmp_path)},
            script="evaluation_reconciliation.sh")
        assert result.returncode == 0, result.stderr
        assert "restart" in sandbox.log_lines()
        execs = sandbox.runner_execs()
        assert execs
        assert "N_AGENT_EVALUATION_LEDGER_PATH" in execs[0]["env"]
        # 退出恢复调用剥离 override，不残留评估 env。
        ups = [r for r in self._compose_records(sandbox)
               if r["argv"][:2] == ["up", "-d"]]
        assert ups and all("override.json" not in r["compose_file"]
                           for r in ups)

    def test_entry_cleanup_only_does_not_inject(self, sandbox, tmp_path):
        repo, inspect_file, checks = self._repo(sandbox, tmp_path)
        manifest = repo / "locals" / "e2e-reports" / "run-1" / "manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("{}", encoding="utf-8")
        checks.update(_writable_checks(
            "/workspace-code/my repo/locals/e2e-reports/run-1/manifest.json"))
        checks["/workspace-code/my repo/locals/e2e-reports/run-1/manifest.json"][
            "-r"] = True
        result = sandbox.run(
            repo, ["--cleanup-only", str(manifest)],
            inspect_file=inspect_file, checks=checks, rebuilt=None,
            extra_env={"TMPDIR": str(tmp_path)},
            script="evaluation_reconciliation.sh")
        assert result.returncode == 0, result.stderr
        assert self._compose_records(sandbox) == []
        execs = sandbox.runner_execs()
        assert execs
        assert "--cleanup-only" in execs[0]["argv"]
        assert "N_AGENT_EVALUATION_LEDGER_PATH" not in execs[0]["env"]


# ---------------------------------------------------------------------------
# T5 判定调用合同：evaluate 无 --scope；真实判定收口段以临时冻结清单+
# 结果记录驱动真实 CLI，单一结论与 0/3/2 退出码映射。
# ---------------------------------------------------------------------------

class TestVerdictClosingContract:
    _SUITE = "conversations"

    def test_evaluate_call_has_no_scope(self):
        source = SCRIPT_SOURCE.read_text(encoding="utf-8")
        assert "--scope" not in source, \
            "evaluate 调用不得携带 --scope（v3 单层判定）"

    def test_verdict_segment_pass_maps_exit_zero(self, tmp_path):
        items, records = wiring.segment_case(self._SUITE, status="PASS")
        proc, report_dir = wiring.run_verdict_segment(
            tmp_path, "conversations.sh", suite=self._SUITE, items=items,
            records=records, base_rc=0)
        wiring.assert_segment_verdict(
            proc, report_dir, suite=self._SUITE,
            expected_rc=0, expected_verdict="PASS")

    def test_verdict_segment_fail_maps_exit_two(self, tmp_path):
        items, records = wiring.segment_case(self._SUITE, status="FAIL")
        proc, report_dir = wiring.run_verdict_segment(
            tmp_path, "conversations.sh", suite=self._SUITE, items=items,
            records=records, base_rc=0)
        wiring.assert_segment_verdict(
            proc, report_dir, suite=self._SUITE,
            expected_rc=2, expected_verdict="FAIL")

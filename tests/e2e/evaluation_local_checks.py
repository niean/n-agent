"""本地必跑集成检查 runner（T16；容器内执行，宿主可 smoke）。

按 check_id 分组执行既有 pytest 模块的节点选择（模块级 runner，按节点
执行取 JSON 结论，不硬编码用例数——与并行演进的测试模块解耦），结论由
shell 侧逐项转 record_check。每项结论绑定本轮被测代码摘要：

- app_digest: 被测应用代码树摘要（容器内 /app/app，即本轮重建镜像的部署
  代码；宿主 smoke 经 --stage-root 指向仓库根时取 <stage-root>/app）；
- tests_digest: 暂存测试树摘要（本轮拷贝的测试模块/夹具整体内容）。

verdict 判定 fail-closed：pytest 退出码非 0、存在 failed/error/skip、或
收集用例数为 0（节点拼写错误/模块不可导入）一律 fail；失败/错误节点进
reasons（随检查原因持久化，shell 侧经红脱敏通道收口）。必跑项契约禁止
预期跳过（T25）：skipped 不参与通过判定，skipped 计数保持进 reasons/JSON
便于归因；未来若允许预期跳过，应由冻结清单 expected_skip 声明，而非在
本 runner 放行。

CLI::

  python evaluation_local_checks.py run --spec checks.json --out result.json \
      [--stage-root DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

# 容器内 pytest 执行参数：无 cacheprovider 落盘、warning 即失败（与宿主
# 全量基线同标准）、短 traceback 控制日志体积。
PYTEST_BASE_ARGS = ["-q", "--tb=short", "-p", "no:cacheprovider", "-W", "error"]

MAX_REASONS = 20


def _tree_digest(root: Path):
    """目录内容摘要（全部文件，路径相对排序后逐个纳入）；目录缺失返回 None。"""
    if not root.is_dir():
        return None
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(root)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


class _Collector:
    """pytest 插件：逐用例收集结果（call 阶段 + setup/teardown 异常与跳过）。"""

    def __init__(self):
        self.outcomes = []  # (nodeid, outcome)

    def pytest_runtest_logreport(self, report):
        if report.when == "call":
            self.outcomes.append((report.nodeid, report.outcome))
        elif report.when in ("setup", "teardown") and report.outcome != "passed":
            self.outcomes.append((report.nodeid, report.outcome))


def run_check(check, stage_root):
    """执行单个检查项（独立 pytest 进程内嵌调用），返回 JSON 结论。"""
    import pytest

    check_id = check.get("check_id")
    node_ids = [str(node_id) for node_id in (check.get("node_ids") or [])]
    if not check_id or not node_ids:
        return {"check_id": check_id or "", "verdict": "fail",
                "reasons": ["检查项缺少 check_id 或 node_ids"], "total": 0}
    collector = _Collector()
    args = [str(stage_root / node_id) for node_id in node_ids] + PYTEST_BASE_ARGS
    exit_code = int(pytest.main(args, plugins=[collector]))
    outcomes = collector.outcomes
    total = len(outcomes)
    passed = sum(1 for _, outcome in outcomes if outcome == "passed")
    failed = sum(1 for _, outcome in outcomes if outcome == "failed")
    errors = sum(1 for _, outcome in outcomes if outcome == "error")
    skipped = sum(1 for _, outcome in outcomes if outcome == "skipped")
    reasons = ["%s: %s" % (node_id, outcome)
               for node_id, outcome in outcomes if outcome != "passed"]
    if exit_code != 0 and not reasons:
        reasons.append("pytest 退出码 %d（收集/用法/中断错误）" % exit_code)
    if total == 0:
        reasons.insert(0, "收集用例数为 0（节点不存在或模块不可导入）")
    verdict = "pass" if (exit_code == 0 and failed == 0 and errors == 0
                         and total > 0 and skipped == 0) else "fail"
    return {
        "check_id": check_id,
        "verdict": verdict,
        "exit_code": exit_code,
        "total": total,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "reasons": reasons[:MAX_REASONS],
    }


def run_checks(spec_path, stage_root):
    """执行 spec 全部检查项；spec 缺检查项或非对象列表 fail-closed 抛错
    （无报告产出，shell 侧按编排失败逐项 FAIL）。"""
    with open(spec_path, encoding="utf-8") as handle:
        spec = json.load(handle)
    checks = spec.get("checks") if isinstance(spec, dict) else spec
    if not isinstance(checks, list) or not checks:
        raise ValueError("checks spec 缺少检查项")
    app_root = stage_root / "app"
    if not app_root.is_dir():
        app_root = Path("/app/app")
    results = [run_check(check, stage_root) for check in checks
               if isinstance(check, dict)]
    return {
        "verdict": "pass" if all(r["verdict"] == "pass" for r in results) else "fail",
        "reasons": [],
        "app_digest": _tree_digest(app_root),
        "tests_digest": _tree_digest(stage_root),
        "checks": results,
    }


def main(argv=None):
    """CLI 入口。

    退出码仅表示"报告是否成功产出"：0=报告已写入（逐检查结论看 JSON 的
    verdict，单项失败由 shell 侧转 FAIL 记录，不吞掉其余检查项的真实
    结论）；2=spec 不可读/结构非法（无报告，shell 侧按编排失败逐项 FAIL）。"""
    parser = argparse.ArgumentParser(
        prog="evaluation_local_checks",
        description="本地必跑集成检查 runner（T16，容器内执行）")
    sub = parser.add_subparsers(dest="command", required=True)
    runner = sub.add_parser("run", help="按 spec 执行检查项并输出 JSON 结论")
    runner.add_argument("--spec", required=True, help="检查项 spec JSON 路径")
    runner.add_argument("--out", required=True, help="结论 JSON 输出路径")
    runner.add_argument("--stage-root", default=None,
                        help="测试暂存树根（缺省为本模块所在目录；宿主 smoke "
                             "指向仓库根）")
    args = parser.parse_args(argv)
    stage_root = Path(args.stage_root).resolve() if args.stage_root \
        else Path(__file__).resolve().parent
    try:
        report = run_checks(args.spec, stage_root)
    except (OSError, ValueError) as exc:
        sys.stderr.write("evaluation_local_checks: %s\n" % exc)
        return 2
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=True)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

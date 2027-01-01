"""E2E 报告中的 Trace 链接必须直达对应现场。"""
import importlib.util
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

spec = importlib.util.spec_from_file_location("result_report", Path(__file__).with_name("result_report.py"))
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


def v3_blob(**overrides):
    """v3 单层判定样例（结构以 e2e_verdicts.evaluate 输出为准），供报告渲染
    与终端用例断言消费；overrides 直接覆盖顶层键。"""
    blob = {
        "schema_version": 3, "run_id": "blob-run", "suite": "blob-suite",
        "verdict": "BLOCKED",
        "required_total": 19, "passed": 18, "failed": 0, "blocked": 1,
        "failures": [],
        "blockers": [{"check_id": "dedicated-vision",
                      "reason": "必需依赖缺失: dedicated-instance",
                      "dependencies": ["dedicated-instance"]}],
        "dependencies": ["dedicated-instance"],
        "missing_required": 1, "optional_not_run": 2,
        "counts": {"categories": {"功能": {"total": 10, "passed": 10},
                                  "评估证据": {"total": 5, "passed": 5},
                                  "质量断言": {"total": 4, "passed": 3}},
                   "cases": 19, "runs": 3, "tasks": 4, "slots": 17, "retries": 0},
        "coverage": {"metric_coverage": {"value": 1.0, "filled": 17, "declared": 17},
                     "formal_eligibility_coverage": {"value": 1.0, "filled": 17, "declared": 17},
                     "macro_value": None, "diagnostic_macro_value": 0.99},
        "conflicts": [], "faults": [],
    }
    blob.update(overrides)
    return blob


def test_otel_case_links_comparison_instead_of_one_trace_and_aggregate_rebases(tmp_path):
    child = tmp_path / "otel"
    artifact = child / "comparison" / "comparison.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("# 指标数值对比\n\nAgent 调用 Trace 列表\n")
    state = report.new_report("comparison-run", comparison_only=True)
    case = next((c for c in state["cases"] if c["id"] == "langfuse-comparison"), None)
    assert case is not None, "手动报告必须注册数值一致性用例"
    case.update(result="PASS", comparison_path="comparison/comparison.md", trace_ids=["a" * 32, "b" * 32])
    report.finish(state, "http://grafana.localhost/explore", 0)
    report.write_report(child, state)
    text = (child / "result.md").read_text()
    assert "[查看对比结果](comparison/comparison.md)" in text
    assert "[Trace]" not in text
    assert "[Langfuse]" not in text
    assert "| 分类 | 用例 | 结果 | OTel Trace | Langfuse Session |" in text
    assert "| PASS | [查看对比结果](comparison/comparison.md) | 无 |" in text
    parent = tmp_path / "all"
    merged = report.aggregate_report("all", [child], 0)
    report.write_report(parent, merged)
    row = next(c for c in merged["cases"] if c["id"] == "langfuse-comparison")
    assert (parent / row["comparison_path"]).resolve() == artifact.resolve()
    assert "[查看对比结果](../otel/comparison/comparison.md)" in (parent / "result.md").read_text()


def test_aggregate_via_staging_with_link_base_then_mv_keeps_links_resolvable(tmp_path):
    # T4 原子发布路径：aggregate 写入 staging（.finalizing），--link-base 指向
    # 终位运行目录；mv 后相对链接必须按终位解析，不得退化为 ../staging 形式
    # （链接解析到运行目录之外即失效）。
    import subprocess
    run_dir = tmp_path / "20261223-000000-abc123"
    child = run_dir / "otel_e2e-report"
    artifact = child / "comparison" / "comparison.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("# 指标数值对比\n\nAgent 调用 Trace 列表\n")
    state = report.new_report("run-1", comparison_only=True)
    case = next((c for c in state["cases"] if c["id"] == "langfuse-comparison"), None)
    assert case is not None
    case.update(result="PASS", comparison_path="comparison/comparison.md")
    report.finish(state, "", 0)
    report.write_report(child, state)
    staging = run_dir / ".finalizing"
    completed = subprocess.run(
        ["python3", str(Path(__file__).with_name("result_report.py")),
         str(staging), "aggregate", "--link-base", str(run_dir), "run-1", "0", str(child)],
        check=True, text=True, capture_output=True)
    # 模拟 run.sh 原子发布：staging 产物 mv 到终位，staging 清空
    for name in ("report.json", "result.md", "report.md"):
        (staging / name).rename(run_dir / name)
    staging.rmdir()
    merged = json.loads((run_dir / "report.json").read_text())
    row = next(c for c in merged["cases"] if c["id"] == "langfuse-comparison")
    assert not row["comparison_path"].startswith(".."), (
        "链接不得指向运行目录之外")
    assert (run_dir / row["comparison_path"]).resolve() == artifact.resolve()
    markdown = (run_dir / "result.md").read_text()
    assert "[查看对比结果](otel_e2e-report/comparison/comparison.md)" in markdown


def test_aggregate_cli_consumes_verdict_blob_and_flattens_single_verdict(tmp_path):
    # T17/T3：run.sh 先把 v3 判定 blob 写 staging/verdict.json 再调 aggregate；
    # 聚合入口必须消费该 blob（apply_verdict 白名单平铺），report.json 顶层
    # 承载单一 verdict 与扁平计数且不覆盖 run_id/suite/cases 身份，result.md
    # 结果汇总渲染单一判定结论行，终端打印单行判定。
    import subprocess
    child = tmp_path / "otel"
    state = report.new_report("run-1")
    state["cases"][0].update(result="PASS")
    report.finish(state, "", 0)
    report.write_report(child, state)
    blob = v3_blob(
        verdict="FAIL", failed=1, blocked=0, blockers=[],
        failures=[{"check_id": "kb-core", "reason": "Recall@5 0.2 < 0.5"}])
    staging = tmp_path / ".finalizing"
    staging.mkdir()
    (staging / "verdict.json").write_text(json.dumps(blob, ensure_ascii=False))
    completed = subprocess.run(
        ["python3", str(Path(__file__).with_name("result_report.py")),
         str(staging), "aggregate", "--link-base", str(tmp_path), "run-1", "2", str(child)],
        check=True, text=True, capture_output=True)
    merged = json.loads((staging / "report.json").read_text())
    assert merged["verdict"] == "FAIL" and isinstance(merged["verdict"], str)
    assert merged["schema_version"] == 3
    for key in ("delivery_verdict", "e2e_verdict", "layers", "scope"):
        assert key not in merged, key
    assert merged["run_id"] == "run-1", "判定数据不得覆盖 run_id 身份"
    assert merged["suite"] == "all", "判定数据不得覆盖套件身份"
    assert len(merged["cases"]) == 3, "判定数据不得覆盖 cases 身份"
    assert merged["required_total"] == 19 and merged["failed"] == 1
    markdown = (staging / "result.md").read_text()
    assert "## 双层判定" not in markdown
    h2 = [line for line in markdown.splitlines() if line.startswith("## ")]
    assert h2 == ["## 结果汇总", "## 结果详情", "## 重试记录"]
    summary = markdown.split("## 结果详情")[0]
    # 判定块按约定不附任何计数（PROJECT.md E2E 结果展示约定）
    assert "判定：FAIL" in summary
    assert "必需 19" not in summary and "通过 18" not in summary
    assert "依赖清单" not in summary and "应评指标覆盖" not in summary, (
        "结果汇总只保留单一判定结论行，不渲染依赖清单/覆盖等扩展行")
    detail = markdown.split("## 结果详情\n\n")[1].split("## 重试记录\n\n")[0]
    assert "### 检查明细" not in detail, "检查明细不进 result.md"
    assert "判定：FAIL" in completed.stdout
    assert "双层判定" not in completed.stdout


def test_aggregate_suite_name_passthrough_for_single_suite_entry(tmp_path):
    # D156：直跑单套件（如 run.sh evaluation-e2e）时聚合报告 suite 必须是
    # 真实套件名而非硬编码 all；run.sh 调 aggregate 时显式透传 $SUITE。
    import subprocess
    child = tmp_path / "eval"
    state = report.new_evaluation_report("run-1")
    report.finish(state, "", 0)
    report.write_report(child, state)
    completed = subprocess.run(
        ["python3", str(Path(__file__).with_name("result_report.py")),
         str(tmp_path / "agg"), "aggregate", "--suite", "evaluation-e2e",
         "run-1", "0", str(child)],
        check=True, text=True, capture_output=True)
    merged = json.loads((tmp_path / "agg" / "report.json").read_text())
    assert merged["suite"] == "evaluation-e2e"
    assert (tmp_path / "agg" / "result.md").read_text().startswith("E2E：evaluation-e2e；")


def test_run_sh_passes_suite_name_to_aggregate():
    source = Path(__file__).with_name("run.sh").read_text()
    assert '--suite "$SUITE"' in source


def test_run_sh_stages_isolation_leftover_next_to_verdict_for_aggregate():
    # T29：运行目录的 isolation-leftover.json（恢复被跳过时的遗留登记）必须
    # 与 verdict.json 同级暂存进 staging，供聚合层消费；缺失时跳过复制。
    source = Path(__file__).with_name("run.sh").read_text()
    assert 'cp "$REPORT_DIR/isolation-leftover.json" "$staging_dir/isolation-leftover.json"' in source


def _aggregate_with_staging(tmp_path, staging_files):
    import subprocess
    child = tmp_path / "otel"
    state = report.new_report("run-1")
    state["cases"][0].update(result="PASS")
    report.finish(state, "", 0)
    report.write_report(child, state)
    run_dir = tmp_path / "run"
    staging = run_dir / ".finalizing"
    staging.mkdir(parents=True)
    for name, text in staging_files.items():
        (staging / name).write_text(text, encoding="utf-8")
    completed = subprocess.run(
        ["python3", str(Path(__file__).with_name("result_report.py")),
         str(staging), "aggregate", "--link-base", str(run_dir), "run-1", "0", str(child)],
        check=True, text=True, capture_output=True)
    return staging, completed


def test_aggregate_consumes_isolation_leftover_appended_inside_result_details(tmp_path):
    # T29：运行目录存在 isolation-leftover.json 时，聚合报告必须消费它，并把
    # 环境恢复信息追加在结果详情末尾（不另起二级标题），含结论、漂移摘要与
    # 明细文件链接。
    leftover = {
        "matched": False, "conclusion": "reverify_required",
        "drift": [{"field": "container_ids", "before": ["a" * 12], "after": ["b" * 12]},
                  {"field": "volumes", "before": ["vol-a"], "after": ["vol-b"]}],
        "rebuild_evidence": [], "errors": [],
        "reason": "资源身份快照不一致，放行写入前须重新验证",
    }
    staging, _ = _aggregate_with_staging(tmp_path, {
        "isolation-leftover.json": json.dumps(leftover, ensure_ascii=False)})
    merged = json.loads((staging / "report.json").read_text())
    assert merged["isolation_leftover"] == leftover, "聚合层必须消费遗留资源登记"
    markdown = (staging / "result.md").read_text()
    assert "## 环境恢复与遗留资源" not in markdown, "不得另起二级标题"
    assert "复核结论：reverify_required" in markdown
    assert "恢复被跳过，遗留资源在册" in markdown
    assert "资源身份快照不一致，放行写入前须重新验证" in markdown
    assert "- 资源漂移：container_ids：" in markdown
    assert "- 资源漂移：volumes：" in markdown
    assert "[isolation-leftover.json](isolation-leftover.json)" in markdown
    detail = markdown.split("## 结果详情\n\n")[1].split("## 重试记录\n\n")[0]
    assert "复核结论" in detail
    assert markdown.index("复核结论") < markdown.index("## 重试记录")
    assert markdown.count("复核结论") == 1


def test_aggregate_leftover_conclusion_isolated_notes_no_leftover(tmp_path):
    # 恢复分支总会写登记文件：身份复核一致（matched=true）时明细内注明无遗留。
    leftover = {"matched": True, "conclusion": "isolated", "drift": [],
                "rebuild_evidence": [], "errors": [], "reason": "资源身份一致"}
    staging, _ = _aggregate_with_staging(tmp_path, {
        "isolation-leftover.json": json.dumps(leftover, ensure_ascii=False)})
    markdown = (staging / "result.md").read_text()
    assert "isolated" in markdown
    assert "无遗留资源" in markdown


def test_aggregate_without_leftover_renders_no_leftover_content_or_link(tmp_path):
    # 无登记时不输出遗留内容（v3 渲染收缩），禁空链接（不得渲染指向不存在
    # 文件的链接）。
    staging, _ = _aggregate_with_staging(tmp_path, {})
    markdown = (staging / "result.md").read_text()
    assert "复核结论" not in markdown
    assert "本轮无遗留资源记录" not in markdown
    assert "](isolation-leftover.json)" not in markdown


def test_aggregate_unparseable_leftover_fails_closed(tmp_path):
    # 登记不可解析时不得静默当无遗留：按 fail-closed 记为遗留资源在册并
    # 保留解析异常提示。
    staging, _ = _aggregate_with_staging(tmp_path, {
        "isolation-leftover.json": "not-json{"})
    merged = json.loads((staging / "report.json").read_text())
    blob = merged["isolation_leftover"]
    assert blob["conclusion"] == "reverify_required"
    assert blob["errors"], "解析异常必须保留在报告中"
    markdown = (staging / "result.md").read_text()
    assert "遗留资源登记不可解析" in markdown
    assert "解析异常" in markdown


def test_child_suite_report_does_not_render_isolation_section(tmp_path):
    # 子套件报告无遗留登记键，不渲染本节（避免空节噪声）。
    state = report.new_report("run-1")
    report.finish(state, "", 0)
    report.write_report(tmp_path / "otel", state)
    markdown = (tmp_path / "otel" / "result.md").read_text()
    assert "环境恢复与遗留资源" not in markdown
    assert "复核结论" not in markdown and "isolation-leftover.json" not in markdown


def test_apply_verdict_flattens_v3_verdict_and_protects_identity_fields():
    # S1：SCHEMA_VERSION=3；apply_verdict 平铺单一 verdict，废除
    # delivery_verdict/e2e_verdict/scope/layers；身份字段不被判定数据覆盖。
    assert report.SCHEMA_VERSION == 3
    state = report.new_evaluation_report("eval-1")
    blob = v3_blob(verdict="FAIL", failed=1,
                   failures=[{"check_id": "kb-core", "reason": "断言失败"}])
    report.apply_verdict(state, blob)
    assert isinstance(state["verdict"], str) and state["verdict"] == "FAIL"
    for key in ("delivery_verdict", "e2e_verdict", "layers", "scope"):
        assert key not in state, key
    assert state["run_id"] == "eval-1"
    assert state["suite"] == "evaluation-e2e"
    assert len(state["cases"]) == 3
    assert state["schema_version"] == 3
    assert state["required_total"] == 19 and state["failed"] == 1
    assert state["failures"][0]["check_id"] == "kb-core"
    assert state["dependencies"] == ["dedicated-instance"]
    assert state["counts"]["cases"] == 19


def test_result_md_h2_sections_exact_order_and_leftover_inside_details(tmp_path):
    # v3 渲染收缩：二级标题按序恰为 结果汇总/结果详情/重试记录；环境恢复信息
    # 追加在结果详情末尾不另起二级标题；无重试时重试节保留空表+说明。
    state = report.new_evaluation_report("eval-1")
    report.finish(state, "", 0)
    report.apply_verdict(state, v3_blob())
    state["isolation_leftover"] = {
        "matched": False, "conclusion": "reverify_required", "drift": [],
        "errors": [], "reason": "资源身份快照不一致"}
    report.write_report(tmp_path, state)
    markdown = (tmp_path / "result.md").read_text()
    h2 = [line for line in markdown.splitlines() if line.startswith("## ")]
    assert h2 == ["## 结果汇总", "## 结果详情", "## 重试记录"]
    # 结果汇总：单一判定结论块不附任何计数；不渲染依赖清单/
    # 覆盖/宏平均等扩展行（异常原因只进终端与 report.json）
    summary = markdown.split("## 结果详情")[0]
    assert "判定：BLOCKED" in summary
    assert "必需 19" not in summary and "通过 18" not in summary
    assert "依赖清单" not in summary and "必需缺失" not in summary
    assert "应评指标覆盖" not in summary and "宏平均" not in summary
    assert "| - |" in summary, "用例统计表仍在结果汇总节"
    # 结果详情末尾：遗留登记恰好一次
    detail = markdown.split("## 结果详情\n\n")[1].split("## 重试记录\n\n")[0]
    assert "复核结论：reverify_required" in detail
    assert markdown.count("复核结论") == 1
    assert markdown.index("复核结论") < markdown.index("## 重试记录")
    # 无重试：空表 + 说明保留
    retry = markdown.split("## 重试记录\n\n")[1]
    assert "| 分类 |" in retry and "无重试记录。" in retry


def test_no_verdict_input_keeps_case_sections_and_omits_verdict_claims(tmp_path):
    # 无判定输入：保留用例三节，省略结论，不虚构判定。
    state = report.new_report("run-1")
    report.finish(state, "", 0)
    report.write_report(tmp_path, state)
    markdown = (tmp_path / "result.md").read_text()
    h2 = [line for line in markdown.splitlines() if line.startswith("## ")]
    assert h2 == ["## 结果汇总", "## 结果详情", "## 重试记录"]
    assert "判定：" not in markdown
    assert "复核结论" not in markdown


def test_legacy_v2_nested_verdict_blob_does_not_produce_claims(tmp_path):
    # 历史 v2 报告的 verdict 是嵌套 blob（dict），v3 渲染按无判定输入处理，
    # 不虚构任何结论或覆盖声明。
    old = {"run_id": "legacy", "suite": "all", "exit_code": 0,
           "schema_version": 2,
           "verdict": {"schema_version": 2, "delivery_verdict": "PASS",
                       "e2e_verdict": "PASS", "layers": {"e2e": {"verdict": "PASS"}}},
           "dependencies": ["kb-adapter"],
           "cases": [{"category": "对话", "id": "c1", "name": "对话用例",
                      "result": "PASS", "trace_id": None, "trace_url": None,
                      "reason": ""}]}
    report.write_report(tmp_path, old)
    markdown = (tmp_path / "result.md").read_text()
    assert "判定：" not in markdown and "双层判定" not in markdown
    assert "| 对话 | 对话用例 | PASS | 无 | 无 |" in markdown


def test_terminal_without_verdict_prints_no_verdict_line(tmp_path, monkeypatch, capsys):
    # T3 审阅补充：无判定输入时 verdict_terminal_line 返回 None，终端只打印
    # 用例汇总，不得出现"判定："行。
    import sys
    state = report.new_report("run-1")
    report.finish(state, "", 0)
    report.write_report(tmp_path, state)
    monkeypatch.setattr(sys, "argv", ["result_report.py", str(tmp_path), "finish", "", "0"])
    report.main()
    out = capsys.readouterr().out
    assert "判定：" not in out
    assert "最终结果：" in out


def test_terminal_prints_single_verdict_line_with_counts_and_reasons(tmp_path, monkeypatch, capsys):
    # 终端汇总行：单一结论 + 失败/阻断数 + 异常原因摘要。
    import sys
    state = report.new_evaluation_report("eval-1")
    report.finish(state, "", 0)
    report.apply_verdict(state, v3_blob(
        verdict="FAIL", failed=1, blocked=0, blockers=[],
        failures=[{"check_id": "kb-core", "reason": "断言失败"}]))
    report.write_report(tmp_path, state)
    monkeypatch.setattr(sys, "argv", ["result_report.py", str(tmp_path), "finish", "", "0"])
    report.main()
    out = capsys.readouterr().out
    assert "判定：FAIL；失败 1；阻断 0" in out
    assert "kb-core：断言失败" in out
    assert "双层判定" not in out and "本期交付" not in out


@pytest.mark.parametrize("with_leftover", [True, False])
@pytest.mark.parametrize("retried", [True, False])
def test_final_attempts_leftover_once_and_case_counts_with_failure_and_blocked(
        tmp_path, with_leftover, retried):
    # 参数化（有无登记 × 空重试/多次尝试）：最终尝试与历史尝试分离；登记仅在
    # 结果详情末尾出现一次；失败与阻断同现不改变用例总数。
    def row(attempt, result):
        return {"category": "对话", "id": "c1-%d" % attempt, "case_id": "c1",
                "attempt": attempt, "attempt_result": result,
                "name": "c1 / 尝试%d" % attempt, "result": result,
                "trace_id": None, "trace_url": None, "reason": ""}
    cases = [row(1, "FAIL"), row(2, "PASS")] if retried else [row(1, "PASS")]
    state = {"run_id": "retry", "suite": "all", "cases": cases}
    report.apply_verdict(state, v3_blob(
        verdict="FAIL", failed=1,
        failures=[{"check_id": "bad-check", "reason": "断言失败"}],
        blockers=[{"check_id": "dep-check", "reason": "必需依赖缺失: d",
                   "dependencies": ["d"]}]))
    if with_leftover:
        state["isolation_leftover"] = {"matched": True, "conclusion": "isolated",
                                       "drift": [], "errors": [], "reason": ""}
    report.write_report(tmp_path, state)
    markdown = (tmp_path / "result.md").read_text()
    final, retries = markdown.split("## 结果详情\n\n")[1].split("## 重试记录\n\n")
    header = "| 分类 | 用例 | 结果 | OTel Trace | Langfuse Session |\n|---|---|---|---|---|"
    assert header in final and header in retries
    if retried:
        assert "尝试2" in final and "尝试1" not in final
        assert "尝试1" in retries and "尝试2" not in retries
    else:
        assert "尝试1" in final and "无重试记录。" in retries
    assert markdown.count("复核结论") == (1 if with_leftover else 0)
    if with_leftover:
        assert markdown.index("复核结论") < markdown.index("## 重试记录")
    summary = markdown.split("## 结果详情")[0]
    assert "| 用例个数 | 1 | 1 |" in summary, "失败与阻断同现不改变用例总数"
    assert "### 检查明细" not in markdown, "失败/阻断明细只进终端与 report.json"


def test_trace_link_keeps_configured_origin_subpath_and_org():
    trace_id = "60dd333cd9bcbe72451017f4bd3d639d"
    url = report.trace_url("https://grafana.example/grafana/explore?orgId=2&panes=old", trace_id)
    parsed = urlsplit(url)
    assert parsed.netloc == "grafana.example"
    assert parsed.path == "/grafana/explore"
    params = parse_qs(parsed.query)
    assert params["orgId"] == ["2"]
    pane = json.loads(params["panes"][0])["trace"]
    assert pane["datasource"] == "nagent-tempo"
    assert pane["queries"][0]["query"] == trace_id
    assert pane["queries"][0]["queryType"] == "traceql"
    assert pane["queries"][0]["datasource"]["uid"] == "nagent-tempo"


@pytest.mark.parametrize("value", ["", "bad-id", "0" * 32])
def test_invalid_trace_id_has_no_link(value):
    assert report.trace_url("http://grafana.localhost/explore", value) is None
    assert report.langfuse_url(value) is None


@pytest.mark.parametrize("value", ["", None, "a/b", "有中文", "x" * 129])
def test_invalid_session_id_has_no_session_link(value):
    assert report.langfuse_session_url(value) is None


def test_langfuse_column_prefers_sessions_and_falls_back_to_trace():
    # 会话优先（用户裁定 2026-12-20：Langfuse 列直达 Sessions）
    assert report.langfuse_links({"session_id": "eval-e2e-unlinked-run-1"}) == [
        "http://langfuse.localhost/project/n-agent-local-project/sessions/eval-e2e-unlinked-run-1"]
    # 多会话用例逐个列出
    assert report.langfuse_links({"session_id": ["s-1", "s-2"]}) == [
        "http://langfuse.localhost/project/n-agent-local-project/sessions/s-1",
        "http://langfuse.localhost/project/n-agent-local-project/sessions/s-2"]
    # 无会话回退 Trace 链接，均无则空列表（渲染"无"）
    assert report.langfuse_links({"trace_id": "a" * 32}) == [
        "http://langfuse.localhost/project/n-agent-local-project/traces/" + "a" * 32]
    assert report.langfuse_links({}) == []


def test_render_table_emits_session_links_before_trace_fallback():
    markdown = report.render_table([
        {"category": "对话", "name": "multi", "result": "PASS",
         "session_id": ["s-1", "s-2"], "trace_id": "a" * 32, "trace_url": "http://t"},
        {"category": "对话", "name": "trace-only", "result": "PASS",
         "trace_id": "a" * 32, "trace_url": "http://t"},
        {"category": "对话", "name": "none", "result": "PASS"},
        {"category": "对话", "name": "bad", "result": "FAIL"},
    ])
    base = "http://langfuse.localhost/project/n-agent-local-project"
    assert f"[Langfuse]({base}/sessions/s-1) [Langfuse]({base}/sessions/s-2)" in markdown
    assert f"[Langfuse]({base}/traces/" + "a" * 32 + ")" in markdown
    assert "| 对话 | none | PASS | 无 | 无 |" in markdown
    # FAIL 结果用红色字体（用户要求 2026-12-20）
    assert "| 对话 | bad | <span style=\"color:red\">FAIL</span> | 无 | 无 |" in markdown


def test_failed_case_keeps_trace_and_unstarted_case_has_no_fake_link(tmp_path):
    state = report.new_report("run-1")
    state["cases"][0].update(result="RUNNING", trace_id="a" * 32)
    report.finish(state, "http://grafana.localhost/explore", 1)
    report.write_report(tmp_path, state)
    saved = json.loads((tmp_path / "report.json").read_text())
    assert saved["cases"][0]["result"] == "FAIL"
    assert saved["cases"][0]["trace_url"]
    assert saved["cases"][1]["result"] == "SKIP"
    assert saved["cases"][1]["trace_url"] is None
    markdown = (tmp_path / "report.md").read_text()
    assert markdown.count("[Trace](") == 1
    assert "| SKIP | 无 | 无 |" in markdown
    assert "exemplar" not in markdown


def test_management_checks_have_persistent_results_and_explicit_trace_reason(tmp_path):
    state = report.new_checks_report("run-2", ["artifacts"])
    state["cases"][0].update(result="PASS")
    report.finish(state, "", 0)
    report.write_report(tmp_path, state)
    markdown = (tmp_path / "report.md").read_text()
    assert "Artifact" in markdown and "PASS" in markdown
    assert "| 分类 | 用例 | 结果 | OTel Trace | Langfuse Session |" in markdown
    assert "| 制品 |" in markdown
    assert "管理接口" not in markdown
    assert "[Trace]" not in markdown
    assert "| PASS | 无 | 无 |" in markdown


def test_aggregate_flattens_all_categories_and_retains_trace(tmp_path):
    otel = report.new_report("otel-1")
    otel["cases"][0].update(result="FAIL", trace_id="a" * 32)
    report.finish(otel, "http://grafana.localhost/explore", 1)
    report.write_report(tmp_path / "otel-1", otel)
    artifacts = report.new_checks_report("art-1", ["artifacts"])
    report.write_report(tmp_path / "art-1", artifacts)
    conversations = {"run_id": "conv-1", "cases": [{"id": "c1", "verdict": "PASS",
        "messages": [{"id": "m1", "verdict": "PASS", "trace_reason": "OTel 未启用"}]}]}
    (tmp_path / "conv-1").mkdir()
    (tmp_path / "conv-1/report.json").write_text(json.dumps(conversations))
    merged = report.aggregate_report("all-1", [tmp_path / name for name in ("conv-1", "art-1", "otel-1")], 1)
    report.write_report(tmp_path / "all-1", merged)
    markdown = (tmp_path / "all-1/report.md").read_text()
    assert markdown.count("| 分类 | 用例 | 结果 | OTel Trace | Langfuse Session |") == 2
    assert all(f"| {category} |" in markdown for category in ("对话", "制品", "OTel"))
    assert "a" * 32 in markdown and "[Trace](" in markdown
    assert "[Langfuse](http://langfuse.localhost/project/n-agent-local-project/traces/" + "a" * 32 + ")" in markdown
    assert len(merged["cases"]) == 5


def test_e2e_runner_excludes_config_bundle_and_aggregates_reports():
    source = Path(__file__).with_name("run.sh").read_text()
    assert "config-bundle" not in source
    assert ' aggregate ' in source
    migration = Path(__file__).parents[1] / "migrate/config-bundle.sh"
    assert migration.is_file()


def test_new_run_id_is_utc8_timestamp_with_hex_suffix():
    import datetime
    import re
    import subprocess
    import time
    script = Path(__file__).with_name("new_run_id.sh")
    out = subprocess.run(["bash", str(script)], text=True, capture_output=True, check=True).stdout.strip()
    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", out), out
    # 时间戳必须是 UTC+8 墙钟（精确到秒），不随宿主时区漂移
    now = datetime.datetime.fromtimestamp(
        time.time(), datetime.timezone(datetime.timedelta(hours=8))).replace(tzinfo=None)
    stamp = datetime.datetime.strptime(out.rsplit("-", 1)[0], "%Y%m%d-%H%M%S")
    assert abs((now - stamp).total_seconds()) < 5, (out, now)


@pytest.mark.parametrize("failed_suite", ["", "conversations", "missing"])
def test_runner_aggregates_only_current_children_and_keeps_failure(tmp_path, failed_suite):
    import os
    import shutil
    import subprocess
    # T4 调度契约：父进程按冻结子清单统一判定，退出码 0=PASS、3=BLOCKED、
    # 2=其他未通过；子套件把 report/checklist/results 写进调度
    # 预登记目录（日志回显 REPORT_DIR 不再被信任）。固定 run_id 供桩套件
    # 通过父子 run_id 绑定校验。
    run_id = "run-fixed"
    repo = tmp_path / "repo with spaces"
    scripts = repo / "tests/e2e"
    scripts.mkdir(parents=True)
    for name in ("run.sh", "result_report.py", "trace_report.py", "tempo_query.py",
                 "e2e_verdicts.py", "new_run_id.sh"):
        shutil.copy2(Path(__file__).with_name(name), scripts)
    (scripts / "environment.sh").write_text(
        'e2e_environment() { :; }\n'
        '# T2 预检接线桩：本测试只覆盖 run.sh 聚合逻辑，不触发真实 guard\n'
        '# （接线行为由 test_e2e_isolation.py 沙箱用例覆盖）；仅建立运行\n'
        '# 身份与报告目录，并放行身份复核。\n'
        'e2e_isolation_preflight() {\n'
        '  local root run_id dir\n'
        '  root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"\n'
        '  run_id="${N_AGENT_E2E_RUN_ID:-$(bash "$(dirname "${BASH_SOURCE[0]}")/new_run_id.sh")}"\n'
        '  dir="$root/locals/e2e-reports/$run_id"\n'
        '  mkdir -p "$dir"\n'
        '  export N_AGENT_E2E_RUN_ID="$run_id" N_AGENT_E2E_REPORT_DIR="$dir"\n'
        '  export N_AGENT_E2E_ISOLATION_MANIFEST="$dir/isolation-manifest.json"\n'
        '}\n'
        'e2e_isolation_verify() { return 0; }\n')
    docker = repo / "docker"
    docker.mkdir()
    restart = docker / "restart.sh"
    restart.write_text('#!/bin/sh\nexit 0\n')
    restart.chmod(0o755)
    (scripts / "artifacts.sh").write_text('#!/bin/sh\nexit 0\n')
    (scripts / "artifacts.sh").chmod(0o755)

    def fake_suite(name, state, exit_code, status):
        # 子套件契约（T4/T12）：report/checklist/results 写进预登记目录，
        # 清单经 e2e_verdicts freeze CLI 冻结（评估套件带入口必需的原三项，
        # 与真实套件冻结清单同构），结果记录逐项落盘，report.json 的
        # exit_code 与子套件实际退出码一致（绑定校验）。
        state = dict(state)
        state["exit_code"] = exit_code
        items = [{"check_id": name + "-core", "required": True,
                  "category": "功能"}]
        if name == "evaluation_e2e":
            items += [{"check_id": cid, "required": True,
                       "category": "评估证据"}
                      for cid in ("recon-ledger-results", "experiment-replay",
                                  "unlinked-real-run-projection")]
        body = ('#!/bin/sh\nd="${N_AGENT_E2E_EXPECTED_REPORT_DIR:-}"\n'
                'mkdir -p "$d"\n'
                'cat > "$d/report.json" <<\'JSON_EOF\'\n'
                + json.dumps(state) + '\nJSON_EOF\n'
                + 'cat > "$d/items.json" <<\'ITEMS_EOF\'\n'
                + json.dumps(items) + '\nITEMS_EOF\n'
                + 'python3 "$(dirname "$0")/e2e_verdicts.py" freeze --suite ' + name
                + ' --run-id "$N_AGENT_E2E_RUN_ID" --items "$d/items.json" '
                  '> "$d/checklist.json"\n'
                + 'python3 - "$d" "$N_AGENT_E2E_RUN_ID" \''
                + repr(status) + '\' <<\'REC_EOF\'\n'
                'import json, sys\n'
                'd, run_id, status = sys.argv[1], sys.argv[2], sys.argv[3]\n'
                'with open(d + "/items.json", encoding="utf-8") as fh:\n'
                '    items = json.load(fh)\n'
                'records = [{"parent_run_id": run_id, "run_id": run_id,\n'
                '            "check_id": i["check_id"], "case_id": i["check_id"],\n'
                '            "attempt": 1, "status": status, "reason": "",\n'
                '            "exit_code": 0, "target": {}} for i in items]\n'
                'with open(d + "/results.json", "w", encoding="utf-8") as fh:\n'
                '    json.dump(records, fh, ensure_ascii=False)\n'
                'REC_EOF\n'
                'exit ' + str(exit_code) + '\n')
        script = scripts / f"{name}.sh"
        script.write_text(body)
        script.chmod(0o755)

    for name, state in (("conversations", {"run_id": run_id, "cases": [{"id": "c1", "verdict": "PASS", "messages": [{"id": "m1", "verdict": "PASS"}]}]}),
                        ("otel_e2e", report.new_report(run_id))):
        if failed_suite == "missing" and name == "conversations":
            script = scripts / f"{name}.sh"
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(0o755)
            continue
        fake_suite(name, state, 7 if failed_suite == name else 0,
                   "FAIL" if failed_suite == name else "PASS")
    # artifacts 子套件（T12）：与 conversations/otel_e2e 同一契约产出
    # report/checklist/results（管理检查不产生对话 Trace，单用例制品行）。
    fake_suite("artifacts", {"run_id": run_id, "suite": "artifacts", "cases": [
        {"category": "制品", "id": "artifacts", "name": "Artifact 管理检查",
         "result": "PASS", "trace_id": None, "trace_url": None, "reason": ""}]},
        0, "PASS")
    fake_suite("evaluation_e2e", report.new_evaluation_report(run_id), 0, "PASS")
    completed = subprocess.run(
        ["bash", str(scripts / "run.sh")], text=True, capture_output=True,
        env=dict(os.environ, N_AGENT_E2E_RUN_ID=run_id))
    # T4 退出码：真实失败（含子套件非契约码 7）统一按 FAIL 判定退出 2；
    # 失败不再中断调度（continue-on-failure），全部子报告都进入聚合。
    assert completed.returncode == (2 if failed_suite else 0), (
        completed.stdout + completed.stderr)
    summaries = [p for p in (repo / "locals/e2e-reports").glob("*/report.json")
                 if json.loads(p.read_text()).get("suite") == "all"]
    assert len(summaries) == 1
    merged = json.loads(summaries[0].read_text())
    categories = list(dict.fromkeys(c["category"] for c in merged["cases"]))
    assert categories == ["对话", "制品", "OTel", "评估"]
    assert merged["exit_code"] == completed.returncode
    if failed_suite == "missing":
        assert any(case["result"] == "FAIL" for case in merged["cases"])
    if failed_suite == "conversations":
        # 用户裁定（2026-12-20）：套件级"套件执行或清理"行不是用例，不再
        # 生成。套件退出非零但用例全部通过时，失败仅由汇总头部退出码承载
        # （结果内容是唯一事实源，不为退出码单独造行）；退出码按判定契约
        # 归一为 2（FAIL），不再透传子套件原始退出码 7。
        assert all(case["result"] != "FAIL" for case in merged["cases"])
        assert merged["exit_code"] == 2


def test_cli_writes_result_file_and_prints_only_summary_and_location(tmp_path):
    import subprocess
    tool = str(Path(__file__).with_name("result_report.py"))
    subprocess.run(["python3", tool, str(tmp_path), "init", "run-1"], check=True)
    completed = subprocess.run(["python3", tool, str(tmp_path), "finish", "", "0"],
                               check=True, text=True, capture_output=True)
    assert (tmp_path / "result.md").read_text() == (tmp_path / "report.md").read_text()
    assert "最终结果：通过0/3（失败0，跳过3）；其中0/3个用例进行了重试。" in completed.stdout
    assert f"RESULT_FILE {tmp_path / 'result.md'}" in completed.stdout
    assert "| 分类 |" not in completed.stdout


def test_report_separates_last_attempt_from_previous_attempts_with_identical_tables(tmp_path):
    def row(attempt, result):
        return {"category": "对话", "id": f"c1-{attempt}", "case_id": "c1",
                "attempt": attempt, "attempt_result": result, "name": f"c1 / 尝试{attempt}",
                "result": result, "trace_id": None, "trace_url": None, "reason": "未取得 Trace"}
    state = {"run_id": "retry", "suite": "all", "cases": [row(3, "PASS"), row(1, "FAIL"), row(2, "FAIL")]}
    report.write_report(tmp_path, state)
    markdown = (tmp_path / "result.md").read_text()
    final, retries = markdown.split("## 结果详情\n\n")[1].split("## 重试记录\n\n")
    header = "| 分类 | 用例 | 结果 | OTel Trace | Langfuse Session |\n|---|---|---|---|---|"
    assert header in final and header in retries
    assert "尝试3" in final and "尝试1" not in final and "尝试2" not in final
    assert "尝试1" in retries and "尝试2" in retries and "尝试3" not in retries
    assert report.render_summary(state["cases"]) == "最终结果：全部通过（1/1）；其中1/1个用例进行了重试。"
    assert json.loads((tmp_path / "report.json").read_text())["cases"] == state["cases"]


def test_summary_counts_cases_not_messages_traces_or_retry_attempts():
    cases = [
        {"category": "对话", "case_id": "c1", "attempt": attempt, "attempt_result": result,
         "result": result, "id": f"message-{i}"}
        for attempt, result in ((1, "FAIL"), (2, "PASS")) for i in range(3)
    ]
    cases += [{"category": "OTel", "id": "c1", "result": "FAIL"}]
    assert report.render_summary(cases) == "最终结果：通过1/2（失败1，跳过0）；其中1/2个用例进行了重试。"


def test_overview_table_sits_above_final_results_and_counts_cases_by_category():
    cases = [
        {"category": "对话", "case_id": "c1", "attempt": 1, "attempt_result": "FAIL",
         "result": "FAIL", "id": "m1"},
        {"category": "对话", "case_id": "c1", "attempt": 2, "attempt_result": "FAIL",
         "result": "FAIL", "id": "m1"},
        {"category": "对话", "case_id": "c1", "attempt": 3, "attempt_result": "PASS",
         "result": "PASS", "id": "m1"},
        {"category": "对话", "case_id": "c2", "attempt": 1, "attempt_result": "PASS",
         "result": "PASS", "id": "m2"},
        {"category": "制品", "id": "artifacts", "result": "PASS"},
        {"category": "评估", "id": "reconciliation", "result": "SKIP"},
    ]
    markdown = report.render_sections(cases)
    summary = markdown.split("## 结果详情")[0]
    assert "## 结果汇总" in summary
    assert "| - | 总计 | 对话 | 制品 | 评估 |" in summary
    assert "| 用例个数 | 4 | 2 | 1 | 1 |" in summary
    assert "| 通过个数 | 3 | 2 | 1 | 0 |" in summary
    assert "| 重试次数 | 2 | 2 | 0 | 0 |" in summary
    assert markdown.index("## 结果汇总") < markdown.index("## 结果详情")


def test_overview_places_online_evaluation_reconciliation_after_evaluation():
    cases = [
        {"category": "评估对账", "case_id": "r1", "attempt": 1, "result": "PASS"},
        {"category": "评估", "id": "reconciliation", "result": "PASS"},
        {"category": "对话", "case_id": "c1", "attempt": 1, "result": "PASS"},
    ]
    summary = report.render_overview(cases)
    assert "| - | 总计 | 对话 | 评估 | 评估对账 |" in summary
    assert "| 用例个数 | 3 | 1 | 1 | 1 |" in summary


def test_aggregate_preserves_retry_identity_from_conversation_report(tmp_path):
    source = {"run_id": "conv", "cases": [{"id": "c1", "verdict": "PASS", "attempts": [
        {"attempt": 1, "verdict": "FAIL", "messages": [{"id": "m1", "verdict": "FAIL"}]},
        {"attempt": 2, "verdict": "PASS", "messages": [{"id": "m1", "verdict": "PASS"}]},
    ]}]}
    (tmp_path / "report.json").write_text(json.dumps(source))
    merged = report.aggregate_report("all", [tmp_path], 0)
    assert all(c["case_id"] == "c1" and c["attempt"] in (1, 2) for c in merged["cases"])
    assert report.render_summary(merged["cases"]) == "最终结果：全部通过（1/1）；其中1/1个用例进行了重试。"


@pytest.mark.parametrize("last_result", ["PASS", "FAIL"])
def test_summary_presents_final_eighteen_cases_before_retry_count(last_result):
    cases = [{"category": "对话", "id": f"c{i}", "result": "PASS"} for i in range(17)]
    cases += [{"category": "对话", "id": "retry", "case_id": "retry", "attempt": attempt,
               "attempt_result": result, "result": result}
              for attempt, result in ((1, "FAIL"), (2, "FAIL"), (3, last_result))]
    expected = "全部通过（18/18）" if last_result == "PASS" else "通过17/18（失败1，跳过0）"
    assert report.render_summary(cases) == f"最终结果：{expected}；其中1/18个用例进行了重试。"


def test_default_otel_report_excludes_manual_comparison():
    assert [c["id"] for c in report.new_report("default")["cases"]] == ["good", "fail", "cancel"]
    assert [c["id"] for c in report.new_report("manual", comparison_only=True)["cases"]] == ["langfuse-comparison"]


def test_evaluation_suite_report_has_three_cases_and_persists(tmp_path):
    state = report.new_evaluation_report("eval-1")
    assert state["suite"] == "evaluation-e2e"
    assert [case["id"] for case in state["cases"]] == [
        "reconciliation", "experiment", "unlinked"]
    assert all(case["category"] == "评估" for case in state["cases"])
    state["cases"][0].update(result="PASS", reason="")
    report.finish(state, "http://grafana.localhost/explore", 0)
    report.write_report(tmp_path, state)
    markdown = (tmp_path / "result.md").read_text()
    assert "| 评估 |" in markdown
    assert "三元对账" in markdown


def test_disconnect_probe_identity_is_trace_bound_and_unambiguous():
    run = "1b4c2762-18b3-4688-acaa-b0f5f4bc266d"
    session = "e2e-otel-cancel-batch"
    span = {"name": "invoke_agent n-agent", "traceId": "a"*32,
            "attrs": {"gen_ai.conversation.id": session, "nagent.agent.run_id": run}}
    trace = {"traceId": "a"*32, "spans": [span]}
    assert report.disconnect_probe_target(trace, "batch") == {
        "target_service": "n-agent", "session_id": session, "run_id": run}
    assert report.disconnect_probe_target(trace, "other") is None
    assert report.disconnect_probe_target({**trace, "traceId": "b"*32}, "batch") is None
    trace["spans"].append({**span, "attrs": {**span["attrs"], "nagent.agent.run_id": "b"*36}})
    assert report.disconnect_probe_target(trace, "batch") is None


def test_probe_report_keeps_scores_and_omits_trace_payload(tmp_path, monkeypatch):
    import sys

    run = "1b4c2762-18b3-4688-acaa-b0f5f4bc266d"
    trace = tmp_path / "trace.json"
    trace.write_text(json.dumps({"traceId": "a"*32, "spans": [{
        "name": "invoke_agent n-agent", "traceId": "a"*32,
        "attrs": {"gen_ai.conversation.id": "e2e-otel-cancel-batch",
                  "nagent.agent.run_id": run, "other": "secret-marker"},
    }]}))
    for args in (["init", "batch"], ["trace", "cancel", str(trace)]):
        monkeypatch.setattr(sys, "argv", ["result_report.py", str(tmp_path), *args])
        report.main()
    markdown = (tmp_path / "result.md").read_text()
    assert "问答分保留" in markdown and run in markdown
    raw = (tmp_path / "report.json").read_text()
    assert "secret-marker" not in raw
    assert json.loads(raw)["cases"][-1]["disconnect_probe"]["run_id"] == run


def test_probe_malformed_identity_remains_unattributed():
    span = {"name": "invoke_agent n-agent", "traceId": "a"*32,
            "attrs": {"gen_ai.conversation.id": "e2e-otel-cancel-batch",
                      "nagent.agent.run_id": 123}}
    trace = {"traceId": "a"*32, "spans": [span]}
    assert report.disconnect_probe_target(trace, "batch") is None


def test_detail_and_retry_tables_follow_canonical_category_order(tmp_path):
    def row(category, case_id, name, attempt=1, result="PASS"):
        return {"category": category, "case_id": case_id, "id": f"{case_id}-{attempt}",
                "name": name, "attempt": attempt, "attempt_result": result,
                "result": result, "trace_id": None, "trace_url": None, "reason": ""}

    cases = [
        row("评估对账", "recon", "在线对账"),
        row("评估", "eval", "评估用例"),
        row("OTel", "otel", "OTel 用例"),
        row("制品", "artifacts", "Artifact 管理检查", attempt=2),
        row("制品", "artifacts", "Artifact 管理检查", attempt=1, result="FAIL"),
        row("未知分类", "misc", "其他检查"),
        row("对话", "c1", "对话用例", attempt=2),
        row("对话", "c1", "对话用例", attempt=1, result="FAIL"),
    ]
    final, retries = report.render_sections(cases).split("## 结果详情\n\n")[1].split("## 重试记录\n\n")

    def categories(table):
        return [line.split(" | ")[0].strip("| ") for line in table.splitlines()[2:] if line.startswith("| ")]

    assert categories(final) == ["对话", "制品", "OTel", "评估", "评估对账", "未知分类"]
    assert categories(retries) == ["对话", "制品"]
    assert "| 制品 | Artifact 管理检查 | <span style=\"color:red\">FAIL</span> |" in retries


def test_aggregate_orders_categories_independently_of_directory_order(tmp_path):
    otel = report.new_report("otel-1")
    report.finish(otel, "", 0)
    report.write_report(tmp_path / "otel-1", otel)
    artifacts = report.new_checks_report("art-1", ["artifacts"])
    report.finish(artifacts, "", 0)
    report.write_report(tmp_path / "art-1", artifacts)
    conversations = {"run_id": "conv-1", "cases": [
        {"id": "c1", "verdict": "PASS", "messages": [{"id": "m1", "verdict": "PASS"}]}]}
    (tmp_path / "conv-1").mkdir()
    (tmp_path / "conv-1/report.json").write_text(json.dumps(conversations))

    merged = report.aggregate_report(
        "all-1", [tmp_path / name for name in ("art-1", "otel-1", "conv-1")], 0)
    assert list(dict.fromkeys(c["category"] for c in merged["cases"])) == ["对话", "制品", "OTel"]
    report.write_report(tmp_path / "all-1", merged)
    final, _ = (tmp_path / "all-1/result.md").read_text().split("## 结果详情\n\n")[1].split("## 重试记录\n\n")
    assert final.index("| 对话 |") < final.index("| 制品 |") < final.index("| OTel |")

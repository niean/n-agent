"""E2E 报告中的 Trace 链接必须直达对应现场。"""
import importlib.util
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

spec = importlib.util.spec_from_file_location("result_report", Path(__file__).with_name("result_report.py"))
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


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
    repo = tmp_path / "repo with spaces"
    scripts = repo / "tests/e2e"
    scripts.mkdir(parents=True)
    for name in ("run.sh", "result_report.py", "trace_report.py", "tempo_query.py", "new_run_id.sh"):
        shutil.copy2(Path(__file__).with_name(name), scripts)
    (scripts / "environment.sh").write_text('e2e_environment() { :; }\n')
    docker = repo / "docker"
    docker.mkdir()
    restart = docker / "restart.sh"
    restart.write_text('#!/bin/sh\nexit 0\n')
    restart.chmod(0o755)
    (scripts / "artifacts.sh").write_text('#!/bin/sh\nexit 0\n')
    (scripts / "artifacts.sh").chmod(0o755)

    def fake_suite(name, state, exit_code):
        # 子套件契约：把子报告写进 N_AGENT_E2E_REPORT_DIR（运行目录）内，
        # 并回显容器侧 REPORT_DIR 路径（run.sh 只取 basename 映射）。
        body = ('#!/bin/sh\nd="$N_AGENT_E2E_REPORT_DIR/' + name + '"\n'
                'mkdir -p "$d"\ncat > "$d/report.json" <<\'JSON_EOF\'\n'
                + json.dumps(state) + '\nJSON_EOF\n'
                'echo "REPORT_DIR /app/locals/e2e-reports/run/' + name + '"\n'
                'exit ' + str(exit_code) + '\n')
        script = scripts / f"{name}.sh"
        script.write_text(body)
        script.chmod(0o755)

    for name, state in (("conversations", {"run_id": "conv", "cases": [{"id": "c1", "verdict": "PASS", "messages": [{"id": "m1", "verdict": "PASS"}]}]}),
                        ("otel_smoke", report.new_report("otel"))):
        if failed_suite == "missing" and name == "conversations":
            script = scripts / f"{name}.sh"
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(0o755)
            continue
        fake_suite(name, state, 7 if failed_suite == name else 0)
    fake_suite("evaluation_e2e", report.new_evaluation_report("eval"), 0)
    completed = subprocess.run(["bash", str(scripts / "run.sh")], text=True, capture_output=True, env=os.environ)
    assert completed.returncode == (1 if failed_suite == "missing" else 7 if failed_suite else 0), completed.stdout + completed.stderr
    summaries = [p for p in (repo / "locals/e2e-reports").glob("*/report.json")
                 if json.loads(p.read_text()).get("suite") == "all"]
    assert len(summaries) == 1
    merged = json.loads(summaries[0].read_text())
    categories = list(dict.fromkeys(c["category"] for c in merged["cases"]))
    assert categories == (["对话"] if failed_suite else ["对话", "制品", "OTel", "评估"])
    assert merged["exit_code"] == completed.returncode
    if failed_suite == "missing":
        assert any(case["result"] == "FAIL" for case in merged["cases"])
    if failed_suite == "conversations":
        # 用户裁定（2026-12-20）：套件级"套件执行或清理"行不是用例，不再
        # 生成。套件退出非零但用例全部通过时，失败仅由汇总头部退出码承载
        # （结果内容是唯一事实源，不为退出码单独造行）。
        assert all(case["result"] == "PASS" for case in merged["cases"])
        assert merged["exit_code"] == 7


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
    session = "otel-smoke-cancel-batch"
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
        "attrs": {"gen_ai.conversation.id": "otel-smoke-cancel-batch",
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
            "attrs": {"gen_ai.conversation.id": "otel-smoke-cancel-batch",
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

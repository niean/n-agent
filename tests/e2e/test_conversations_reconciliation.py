"""宿主单测：conversations E2E 评估对账（T10）。

不触 Docker：分类器消费行契约（events/ledger dict），账本读取门面用临时
SQLite 文件实测（app.infrastructure.sqlite_support.open_sqlite read_only）。
A1 固定脱敏基线按 spec 现场入口重建：12 例、10 回合、60 结果（21 有值、
39 跳过）、0 Langfuse 行、相关性均值 0.85（8x1、1x0.5、1x0），并注入重复
结果/投递/外部 ID/同期实验/探针核对归属与均值不变。
"""
from __future__ import annotations

import importlib.util
import sys
import json
import sqlite3
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass 装饰器依赖 sys.modules 解析
    spec.loader.exec_module(module)
    return module


rec = _load("e2e_evaluation_reconciliation",
            REPO_ROOT / "tests" / "e2e" / "evaluation_reconciliation.py")


def load_runner():
    return _load("e2e_conversations_runner_recon",
                 REPO_ROOT / "tests" / "e2e" / "conversations_runner.py")


# 既有 runner 测试模块提供编排 fake（_orch_deps/_FakeOrchDriver/_case），
# 复用其接线测试夹具；模块级加载一次，保证 monkeypatch 目标稳定。
runner_mod = load_runner()
_runner_test = _load("e2e_conversations_runner_test_helpers",
                     REPO_ROOT / "tests" / "e2e" /
                     "test_conversations_runner.py")


# =============================================================================
# 行契约构造器
# =============================================================================

TRACE = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


def event(case="c1", attempt=1, message="m1", session="sess-c1", task=None,
          kind="message", source="dashboard", replay_via="channel",
          receipt_exempt=False, start_ns=1_000_000_000,
          end_ns=2_000_000_000):
    return {"case_id": case, "attempt": attempt, "message_id": message,
            "session_id": session, "task_id": task, "kind": kind,
            "replay_via": replay_via, "source": source,
            "receipt_exempt": receipt_exempt,
            "start_ns": start_ns, "end_ns": end_ns}


def test_task_api_expects_only_the_terminal_sample():
    ledger = base_ledger(task_links=[{"task_id": "t1", "status": "pending"}])
    out = rec.classify_events([
        event(task="t1", kind="task", replay_via="task_api"),
    ], ledger)
    assert [(row["kind"], row["status"]) for row in out["rows"]] == [
        ("task", "pending"),
    ]


def sample(sid, session, captured_at="2026-12-17T00:00:00+00:00",
           kind="agent_run", policy="capture-sampling-v1", prob=1.0,
           run_id=None, source="dashboard", subject_id=None):
    # subject_id 来自样本 target_json（target_to_mapping 投影键名）；任务
    # 终态快照为 task:{task_id} 前缀（evaluation_task_terminal 契约）。
    return {"sample_id": sid, "session_id": session, "run_id": run_id,
            "source": source, "kind": kind, "captured_at": captured_at,
            "sampling_policy_version": policy, "sample_probability": prob,
            "cohort": "", "subject_id": subject_id}


def job(jid, sid, definition="agent.answer_relevance", version="v4",
        experiment=None, status="succeeded"):
    return {"job_id": jid, "sample_id": sid, "definition_id": definition,
            "definition_version": version, "experiment_id": experiment,
            "status": status}


def result(rid, jid, metric="agent.answer_relevance", version="v4",
           status="value", value=None, skip=None, detail=None,
           trace=TRACE, evaluated_at="2026-12-17T00:00:01+00:00"):
    return {"result_id": rid, "job_id": jid, "metric_name": metric,
            "metric_version": version, "status": status,
            "skip_reason": skip, "detail_code": detail,
            "typed_value_json": (json.dumps({"value": value})
                                 if status == "value" else None),
            "evaluation_trace_id": trace, "evaluated_at": evaluated_at}


def delivery(rid, sink="langfuse", proj="v1", status="disabled",
             external=None, error=None, did=None):
    return {"delivery_id": did or f"d-{rid}-{sink}", "result_id": rid,
            "sink": sink, "projection_version": proj, "external_id": external,
            "status": status, "last_error_type": error}


def base_ledger(**overrides):
    """默认账本：单定义在线、capture 计数存在、评估开启。"""
    ledger = {
        "capture": {"counter_epoch": "epoch-1",
                    "values": {"eligible": 1, "selected": 1, "captured": 1}},
        "evaluation_enabled": True,
        "samples": [sample("s1", "sess-c1")],
        "jobs": [job("j1", "s1")],
        "results": [result("r1", "j1", value=1.0)],
        "deliveries": [delivery("r1", sink="langfuse", status="verified",
                                external="lf-1")],
        "task_links": [],
        "definitions": [{"definition_id": "agent.answer_relevance",
                         "version": "v4", "metric_name": "answer_relevance",
                         "target_kind": "agent_run"}],
        "definition_usage": [{"definition_id": "agent.answer_relevance",
                              "version": "v4", "online_enabled": 1}],
    }
    ledger.update(overrides)
    return ledger


def single_row(events, ledger, **kwargs):
    out = rec.classify_events(events, ledger, **kwargs)
    assert len(out["orphans"]) == 0, out["orphans"]
    assert len(out["rows"]) == 1, out["rows"]
    return out["rows"][0]


# =============================================================================
# 状态分类
# =============================================================================


class TestStatusClassification:
    def test_status_vocabulary_is_closed(self):
        assert rec.RECON_STATUSES == frozenset(
            {"disabled", "missing", "unknown", "unlinked", "accepted",
             "verified", "mismatch", "duplicate", "pending",
             "missing_result", "config_anomaly"})
        assert "config_anomaly" in rec.ACCEPTANCE_FAIL_STATUSES
        assert rec.WAIT_TIMEOUT_SECONDS == 15 * 60

    def test_disabled_when_capture_missing(self):
        row = single_row([event()], base_ledger(capture=None))
        assert row["status"] == "disabled"

    def test_disabled_when_evaluation_off(self):
        row = single_row([event()], base_ledger(evaluation_enabled=False))
        assert row["status"] == "disabled"

    def test_missing_when_sample_absent(self):
        # 应评事件无准入样本（未准入/未抽样原因由 A2 计数归因列示）。
        ledger = base_ledger(samples=[], jobs=[], results=[], deliveries=[])
        row = single_row([event()], ledger)
        assert row["status"] == "missing"

    def test_unknown_when_sample_identity_absent(self):
        # 准入了但入口未上报归属（session_id 缺失）-> unknown。
        ledger = base_ledger(samples=[sample("s1", None)])
        row = single_row([event()], ledger)
        assert row["status"] == "unknown"

    def test_verified(self):
        row = single_row([event()], base_ledger())
        assert row["status"] == "verified"
        assert row["decision"] == "selected"
        assert row["policy_version"] == "capture-sampling-v1"

    def test_accepted_is_converged_pass(self):
        # 无回读 sink（OTel）：accepted 即投递成功终态。
        ledger = base_ledger(deliveries=[
            delivery("r1", sink="otel", status="accepted")])
        row = single_row([event()], ledger)
        assert row["status"] == "accepted"
        assert rec.is_converged([row])

    def test_mismatch_at_deadline(self):
        ledger = base_ledger(deliveries=[
            delivery("r1", status="retry_wait", error="mismatch")])
        row = single_row([event()], ledger, deadline_crossed=True)
        assert row["status"] == "mismatch"
        assert row["status"] in rec.ACCEPTANCE_FAIL_STATUSES

    def test_duplicate_at_deadline(self):
        ledger = base_ledger(deliveries=[
            delivery("r1", status="retry_wait", error="duplicate")])
        row = single_row([event()], ledger, deadline_crossed=True)
        assert row["status"] == "duplicate"

    def test_missing_delivery_at_deadline(self):
        ledger = base_ledger(deliveries=[
            delivery("r1", status="retry_wait", error="missing")])
        row = single_row([event()], ledger, deadline_crossed=True)
        assert row["status"] == "missing"

    def test_unverifiable_readback_strictly_fails(self):
        # readback_failed/unverifiable：绑定正确性无法证明 -> mismatch
        # （spec §5/A7 严格验收失败），逐字回读原因保留在指标与 reason。
        for reason in ("unverifiable", "readback_failed"):
            ledger = base_ledger(deliveries=[
                delivery("r1", status="retry_wait", error=reason)])
            row = single_row([event()], ledger, deadline_crossed=True)
            assert row["status"] == "mismatch"
            assert row["status"] in rec.ACCEPTANCE_FAIL_STATUSES
            assert row["metrics"][0]["export_verify_reason"] == reason
            report = rec.report_rows(
                [row], rec.compute_score_summary([row]))
            assert report[0]["result"] == "FAIL"
            assert f"-> mismatch({reason})" in report[0]["reason"]
            assert not rec.reconciliation_verdict([row])["passed"]

    def test_receipt_exempt_row_non_failing(self):
        # 回执免评：不预期样本与定义，单独列示、排除分母、非验收失败。
        ledger = base_ledger(samples=[], jobs=[], results=[], deliveries=[])
        row = single_row([event(receipt_exempt=True)], ledger)
        assert row["decision"] == "receipt_exempt"
        assert row["status"] is None
        assert row["metrics"] == []
        assert rec.reconciliation_verdict([row])["passed"]
        summary = rec.compute_score_summary([row])
        assert summary["selected_cases"] == 0
        assert summary["at_least_one_valid_ratio"] is None

    def test_receipt_exempt_does_not_consume_ordinal(self):
        # 免评回合不消费会话内序数：后续正常回合仍对齐首条样本。
        events = [event(message="m0", receipt_exempt=True),
                  event(message="m1")]
        out = rec.classify_events(events, base_ledger())
        rows = {r["message_id"]: r for r in out["rows"]}
        assert rows["m0"]["decision"] == "receipt_exempt"
        assert rows["m1"]["sample_id"] == "s1"
        assert rows["m1"]["status"] == "verified"

    def test_extract_propagates_receipt_exempt(self):
        report = {"cases": [{"id": "c", "attempts": [{
            "attempt": 1,
            "messages": [{"id": "m1", "trace_context": {
                "session_id": "s", "receipt_exempt": True}}]}]}]}
        assert rec.extract_evaluable_events(report)[0][
            "receipt_exempt"] is True

    def test_unlinked_delivery(self):
        ledger = base_ledger(deliveries=[
            delivery("r1", status="unlinked")])
        row = single_row([event()], ledger)
        assert row["status"] == "unlinked"

    def test_retry_wait_pending_before_deadline(self):
        ledger = base_ledger(deliveries=[
            delivery("r1", status="retry_wait", error="mismatch")])
        row = single_row([event()], ledger)
        assert row["status"] == "pending"
        assert row["wait_status"] == "waiting"

    def test_pending_job_then_missing_result_on_deadline(self):
        # 已选无结果：等待中 pending，到期 missing_result 并验收失败；
        # 区别于已有 skipped 记录（A2）。
        ledger = base_ledger(jobs=[job("j1", "s1", status="running")],
                             results=[], deliveries=[])
        row = single_row([event()], ledger)
        assert row["status"] == "pending"
        row = single_row([event()], ledger, deadline_crossed=True)
        assert row["status"] == "missing_result"

    def test_job_error_is_missing_result(self):
        ledger = base_ledger(jobs=[job("j1", "s1", status="error")],
                             results=[], deliveries=[])
        row = single_row([event()], ledger)
        assert row["status"] == "missing_result"

    def test_error_result_without_error_job_not_valid(self):
        # 结果行 status='error' 而作业非终态 error（历史/手工数据）：
        # 显式拦截，绝不按 valid 计入（missing_result，验收失败），
        # 错误类型经 reason_hint 渲染进报告行。
        ledger = base_ledger(
            jobs=[job("j1", "s1", status="succeeded")],
            results=[result("r1", "j1", status="error",
                            detail="judge_crash")],
            deliveries=[])
        row = single_row([event()], ledger)
        assert row["status"] == "missing_result"
        metric = row["metrics"][0]
        assert metric["state"] == "error"
        assert metric["reason_hint"] == "result error: judge_crash"
        assert metric["value"] is None
        assert not rec.reconciliation_verdict([row])["passed"]
        summary = rec.compute_score_summary([row])
        assert summary["by_definition"][0]["errors"] == 1
        assert summary["by_definition"][0]["valid"] == 0
        report = rec.report_rows([row], summary)
        assert "=error(result error: judge_crash)" in report[0]["reason"]

    def test_task_link_pending(self):
        # 三种 pending 之一：任务未终态（link pending）；终态单列一行。
        ledger = base_ledger(task_links=[{"task_id": "t1", "status": "pending",
                                          "selected": 1,
                                          "policy_version": "",
                                          "origin_session_id": "sess-c1"}])
        out = rec.classify_events([event(task="t1")], ledger)
        task_rows = [r for r in out["rows"] if r["kind"] == "task"]
        assert len(task_rows) == 1
        assert task_rows[0]["status"] == "pending"

    def test_task_link_missing_stays_pending(self):
        out = rec.classify_events([event(task="t1")], base_ledger())
        task_rows = [r for r in out["rows"] if r["kind"] == "task"]
        assert len(task_rows) == 1
        assert task_rows[0]["status"] == "pending"

    def test_same_result_multiple_sink_rows_counted_once(self):
        # 同 result 多 sink 行不重复计数：聚合取最差，结果仍按 result 计 1。
        ledger = base_ledger(deliveries=[
            delivery("r1", sink="langfuse", status="verified"),
            delivery("r1", sink="otel", status="accepted"),
        ])
        row = single_row([event()], ledger)
        assert row["status"] == "accepted"
        assert len(row["metrics"]) == 1
        assert row["metrics"][0]["sinks"] == {"langfuse", "otel"}
        summary = rec.compute_score_summary([row])
        assert summary["by_definition"][0]["denominator"] == 1

    def test_orphan_sample_unlinked(self):
        # 运行会话内的账本样本无法关联到应评事件 -> unlinked。
        ledger = base_ledger(samples=[
            sample("s1", "sess-c1"),
            sample("s2", "sess-c1",
                   captured_at="2026-12-17T00:00:05+00:00")])
        out = rec.classify_events([event()], ledger)
        assert [r["status"] for r in out["orphans"]] == ["unlinked"]

    def test_probe_sample_excluded(self):
        # 同期探针（非本运行 session）不产生对账行、不影响归属与均值。
        ledger = base_ledger(
            samples=[sample("s1", "sess-c1"),
                     sample("s-probe", "sess-probe")],
            jobs=[job("j1", "s1"), job("j-probe", "s-probe")],
            results=[result("r1", "j1", value=1.0),
                     result("r-probe", "j-probe", value=0.0)],
            deliveries=[delivery("r1", status="verified"),
                        delivery("r-probe", status="verified")])
        out = rec.classify_events([event()], ledger)
        assert out["orphans"] == []
        summary = rec.compute_score_summary(out["rows"])
        assert summary["by_definition"][0]["mean"] == pytest.approx(1.0)

    def test_multi_metric_event_worst_status(self):
        # 多定义在线：任一出口失败即事件取最差。
        base = base_ledger()
        ledger = base_ledger(
            definitions=base["definitions"] + [
                {"definition_id": "agent.answer_faithfulness", "version": "v3",
                 "metric_name": "answer_faithfulness",
                 "target_kind": "agent_run"}],
            definition_usage=[
                {"definition_id": "agent.answer_relevance", "version": "v4",
                 "online_enabled": 1},
                {"definition_id": "agent.answer_faithfulness", "version": "v3",
                 "online_enabled": 1}],
            jobs=[job("j1", "s1", definition="agent.answer_relevance"),
                  job("j2", "s1", definition="agent.answer_faithfulness",
                      version="v3")],
            results=[result("r1", "j1", value=1.0),
                     result("r2", "j2", metric="agent.answer_faithfulness",
                            version="v3", value=0.9)],
            deliveries=[delivery("r1", status="verified"),
                        delivery("r2", status="retry_wait",
                                 error="mismatch")])
        row = single_row([event()], ledger, deadline_crossed=True)
        assert row["status"] == "mismatch"


# =============================================================================
# 分母与均值
# =============================================================================


class TestDenominatorsMeans:
    def test_mean_same_definition_version_only(self):
        # 均值仅同定义版本有效值：v3 未在线启用，v4 均值不受 v3 作业影响。
        ledger = base_ledger(
            samples=[sample("s1", "sess-a"), sample("s2", "sess-b")],
            jobs=[job("j1", "s1", version="v4"),
                  job("j2", "s2", version="v3")],
            results=[result("r1", "j1", value=0.8),
                     result("r2", "j2", version="v3", value=1.2)],
            deliveries=[delivery("r1", status="disabled"),
                        delivery("r2", status="disabled")],
            definitions=[{"definition_id": "agent.answer_relevance",
                          "version": "v3",
                          "metric_name": "answer_relevance",
                          "target_kind": "agent_run"},
                         {"definition_id": "agent.answer_relevance",
                          "version": "v4",
                          "metric_name": "answer_relevance",
                          "target_kind": "agent_run"}],
            definition_usage=[
                {"definition_id": "agent.answer_relevance", "version": "v3",
                 "online_enabled": 0},
                {"definition_id": "agent.answer_relevance", "version": "v4",
                 "online_enabled": 1}])
        events = [event(case="ca", session="sess-a"),
                  event(case="cb", session="sess-b")]
        out = rec.classify_events(events, ledger)
        summary = rec.compute_score_summary(out["rows"])
        versions = {(d["definition_id"], d["version"]): d
                    for d in summary["by_definition"]}
        assert versions[("agent.answer_relevance", "v4")]["mean"] == \
            pytest.approx(0.8)
        assert ("agent.answer_relevance", "v3") not in versions

    def test_not_applicable_excluded_unknown_counted(self):
        # 分母规则：排除 not_applicable，适用性未知（缺证 skipped）计入。
        ledger = base_ledger(
            samples=[sample("s1", "sess-a"), sample("s2", "sess-b"),
                     sample("s3", "sess-c")],
            jobs=[job("j1", "s1"), job("j2", "s2"), job("j3", "s3")],
            results=[
                result("r1", "j1", value=1.0),
                result("r2", "j2", status="skipped", skip="not_applicable",
                       detail="intent_unknown"),
                result("r3", "j3", status="skipped",
                       skip="evidence_missing", detail="retrieval_failed")],
            deliveries=[delivery("r1", status="disabled"),
                        delivery("r2", status="disabled"),
                        delivery("r3", status="disabled")])
        events = [event(case="ca", session="sess-a", message="m1"),
                  event(case="cb", session="sess-b", message="m1"),
                  event(case="cc", session="sess-c", message="m1")]
        out = rec.classify_events(events, ledger)
        summary = rec.compute_score_summary(out["rows"])
        d = summary["by_definition"][0]
        assert d["denominator"] == 2  # not_applicable 被排除，缺证计入
        assert d["valid"] == 1
        assert d["ratio"] == pytest.approx(0.5)
        assert d["not_applicable"] == 1
        assert d["missing_evidence"] == 1

    def test_zero_denominator_na(self):
        ledger = base_ledger(
            jobs=[job("j1", "s1", status="skipped")],
            results=[result("r1", "j1", status="skipped",
                            skip="not_applicable")],
            deliveries=[])
        out = rec.classify_events([event()], ledger)
        summary = rec.compute_score_summary(out["rows"])
        assert summary["by_definition"][0]["ratio"] is None

    def test_terminal_placeholder_replaced(self):
        # 终态占位替换：任务 pending 占位计入分母（待完成），终态后由
        # 实际结果替换为有效值。
        link_pending = {"task_id": "t1", "status": "pending", "selected": 1,
                        "policy_version": "", "origin_session_id": "sess-c1"}
        definitions = [{"definition_id": "agent.task_success", "version": "v1",
                        "metric_name": "task_success",
                        "target_kind": "agent_run"}]
        usage = [{"definition_id": "agent.task_success", "version": "v1",
                  "online_enabled": 1}]
        ledger = base_ledger(
            definitions=definitions, definition_usage=usage,
            task_links=[link_pending],
            jobs=[], results=[], deliveries=[])
        events = [event(task="t1")]
        out = rec.classify_events(events, ledger)
        summary = rec.compute_score_summary(out["rows"])
        d = summary["by_definition"][0]
        assert d["denominator"] == 1
        assert d["pending"] == 1
        assert d["valid"] == 0

        # 终态：link closed + 终态快照结果落库，占位被实际结果替换。
        # 终态快照样本身份按生产契约：kind=agent_run + subject_id=task:{task_id}。
        ledger_closed = base_ledger(
            definitions=definitions, definition_usage=usage,
            task_links=[{**link_pending, "status": "closed"}],
            samples=base_ledger()["samples"] + [
                sample("s-task", "sess-c1", kind="agent_run",
                       subject_id="task:t1",
                       captured_at="2026-12-17T00:00:09+00:00")],
            jobs=[job("j-task", "s-task", definition="agent.task_success",
                      version="v1")],
            results=[result("r-task", "j-task", metric="agent.task_success",
                            version="v1", value=1.0)],
            deliveries=[delivery("r-task", status="disabled")])
        out = rec.classify_events([event(task="t1")], ledger_closed)
        summary = rec.compute_score_summary(out["rows"])
        d = summary["by_definition"][0]
        assert d["denominator"] == 1
        assert d["pending"] == 0
        assert d["valid"] == 1

    def test_at_least_one_valid_ratio_final_attempt_dedup(self):
        # 最终尝试按已选用例去重算至少一有效分占比：重试成功只计一次。
        ledger_running = base_ledger(jobs=[job("j1", "s1", status="running")],
                                     results=[], deliveries=[])
        ledger_ok = base_ledger()
        row_fail = single_row([event(case="c1", attempt=1)], ledger_running)
        row_ok = single_row([event(case="c1", attempt=2)], ledger_ok)
        rows = [row_fail, row_ok]
        summary = rec.compute_score_summary(rows)
        assert summary["selected_cases"] == 1
        assert summary["at_least_one_valid_ratio"] == pytest.approx(1.0)
        # 分母取最终尝试的适用目标，首次尝试不计入。
        assert summary["by_definition"][0]["denominator"] == 1

    def test_case_with_message_and_task_rows_counted_once(self):
        # 同用例消息行 + 任务行合并去重：selected_cases 与逐定义分母每例
        # 只计一次（spec Data Flow 4），不因行数翻倍。
        definitions = [{"definition_id": "agent.task_success",
                        "version": "v1", "metric_name": "task_success",
                        "target_kind": "agent_run"}]
        usage = [{"definition_id": "agent.task_success", "version": "v1",
                  "online_enabled": 1}]
        link = {"task_id": "t1", "status": "closed", "selected": 1,
                "policy_version": "", "origin_session_id": "sess-c1"}
        base = base_ledger()
        ledger = base_ledger(
            definitions=definitions, definition_usage=usage,
            task_links=[link],
            samples=base["samples"] + [
                sample("s-task", "sess-c1", kind="agent_run",
                       subject_id="task:t1",
                       captured_at="2026-12-17T00:00:09+00:00")],
            jobs=[job("j-task", "s-task", definition="agent.task_success",
                      version="v1")],
            results=[result("r-task", "j-task", metric="agent.task_success",
                            version="v1", value=1.0)],
            deliveries=[delivery("r-task", status="verified")])
        out = rec.classify_events([event(task="t1")], ledger)
        assert {r["kind"] for r in out["rows"]} == {"message", "task"}
        summary = rec.compute_score_summary(out["rows"])
        assert summary["selected_cases"] == 1
        assert summary["at_least_one_valid_ratio"] == pytest.approx(1.0)
        d = summary["by_definition"][0]
        assert d["denominator"] == 1
        assert d["valid"] == 1

    def test_model_groups_not_mixed(self):
        # 模型分组不混算：不同定义（不同模型绑定）分母/均值分开。
        base = base_ledger()
        ledger = base_ledger(
            definitions=base["definitions"] + [
                {"definition_id": "kb.recall_at_5", "version": "v1",
                 "metric_name": "recall_at_5", "target_kind": "agent_run"}],
            definition_usage=base["definition_usage"] + [
                {"definition_id": "kb.recall_at_5", "version": "v1",
                 "online_enabled": 1}],
            jobs=[job("j1", "s1"),
                  job("j2", "s1", definition="kb.recall_at_5", version="v1")],
            results=[result("r1", "j1", value=0.85),
                     result("r2", "j2", metric="kb.recall_at_5",
                            version="v1", value=1.0)],
            deliveries=[delivery("r1", status="verified"),
                        delivery("r2", status="verified")])
        out = rec.classify_events([event()], ledger)
        summary = rec.compute_score_summary(out["rows"])
        by_id = {d["definition_id"]: d for d in summary["by_definition"]}
        assert by_id["agent.answer_relevance"]["mean"] == pytest.approx(0.85)
        assert by_id["kb.recall_at_5"]["mean"] == pytest.approx(1.0)


# =============================================================================
# 收敛等待
# =============================================================================


class TestConvergence:
    def test_window_starts_at_last_evaluable_event(self):
        events = [event(start_ns=1_000 * 10**9, end_ns=2_000 * 10**9),
                  event(message="m2", start_ns=3_000 * 10**9,
                        end_ns=4_000 * 10**9)]
        window = rec.convergence_window(events, wall=lambda: 4_500.0)
        assert window["initial_marker"] == pytest.approx(4_000.0)
        assert window["already_elapsed"] == pytest.approx(500.0)

    def test_wait_timeout_classification_and_acceptance(self):
        # 超时未收敛：已到评分却无结果记 missing_result；出口未收敛仍
        # pending 且对账验收失败。
        ledger = base_ledger(
            samples=[sample("s1", "sess-a"), sample("s2", "sess-b")],
            jobs=[job("j1", "s1", status="running"), job("j2", "s2")],
            results=[result("r2", "j2", value=1.0)],
            deliveries=[delivery("r2", status="pending")])
        events = [event(case="ca", session="sess-a"),
                  event(case="cb", session="sess-b")]
        out = rec.classify_events(events, ledger, deadline_crossed=True)
        by_case = {r["case_id"]: r for r in out["rows"]}
        assert by_case["ca"]["status"] == "missing_result"
        assert by_case["cb"]["status"] == "pending"
        verdict = rec.reconciliation_verdict(out["rows"])
        assert not verdict["passed"]

    def test_wait_for_convergence_resets_on_later_evidence(self):
        now = {"t": 0.0}
        sleeps = []

        def clock():
            return now["t"]

        def sleep(seconds):
            sleeps.append(seconds)
            now["t"] += seconds

        calls = {"n": 0}

        def poll():
            calls["n"] += 1
            if calls["n"] == 1:
                return False, 100.0, {}  # 与 initial 相同，不重置
            if calls["n"] == 2:
                return False, 200.0, {}  # 更晚应评证据 -> 重置起点
            return True, 200.0, {"final": True}

        payload, timed_out = rec.wait_for_convergence(
            poll, timeout=900.0, interval=5.0, monotonic=clock, sleep=sleep,
            already_elapsed=100.0, initial_marker=100.0)
        assert timed_out is False
        assert payload == {"final": True}
        # already_elapsed 100s 被承认：无需先睡满 900s。
        assert sum(sleeps) < 900.0

    def test_wait_timeout_returns_timed_out(self):
        now = {"t": 0.0}

        def clock():
            return now["t"]

        def sleep(seconds):
            now["t"] += seconds

        def poll():
            return False, 100.0, {}

        _, timed_out = rec.wait_for_convergence(
            poll, timeout=900.0, interval=900.0, monotonic=clock,
            sleep=sleep, already_elapsed=0.0, initial_marker=100.0)
        assert timed_out is True

    def test_runner_skips_waiting_without_evaluable_events(self, tmp_path):
        # 无应评事件不等待、不读账本。
        runner = load_runner()
        sleeps = []
        out = runner.reconcile_evaluation(
            {"cases": []}, ledger_path=str(tmp_path / "absent.db"),
            wait=True, sleep=lambda s: sleeps.append(s))
        assert out["skipped"]
        assert sleeps == []


# =============================================================================
# A1 固定脱敏基线（spec 现场入口重建）与注入不变性
# =============================================================================

A1_DEFINITIONS = [
    {"definition_id": "agent.answer_relevance", "version": "v4",
     "metric_name": "answer_relevance", "target_kind": "agent_run"},
    {"definition_id": "agent.answer_faithfulness", "version": "v3",
     "metric_name": "answer_faithfulness", "target_kind": "agent_run"},
    {"definition_id": "agent.task_success", "version": "v1",
     "metric_name": "task_success", "target_kind": "agent_run"},
    {"definition_id": "agent.scenario_assertions", "version": "v1",
     "metric_name": "scenario_assertions", "target_kind": "agent_run"},
    {"definition_id": "agent.scenario_quality", "version": "v1",
     "metric_name": "scenario_quality", "target_kind": "agent_run"},
    {"definition_id": "tools.tool_contract", "version": "v1",
     "metric_name": "tool_contract", "target_kind": "agent_run"},
]


def build_a1_baseline():
    """A1 基线：12 例、10 回合（应评）、60 结果（21 有值、39 evidence_missing
    跳过）、0 Langfuse 行、相关性均值 0.85（8x1、1x0.5、1x0）。

    每个应评回合预期 6 定义；task-artifact-chat 的回合携带任务：消息部分
    不再预期 task_success（普通聊天样本不适用，终态快照单独产出，T3），
    任务部分经 link + 终态快照产出 task_success。OTel 出口：有值 accepted、
    跳过 unlinked（spec 基线事实）；Langfuse 出口关闭（0 投递行）。
    """
    usage = [{"definition_id": d["definition_id"], "version": d["version"],
              "online_enabled": 1} for d in A1_DEFINITIONS]
    # task-artifact-chat（下标 2）受理回执 0.5；其余 8x1、1x0（均值 0.85）。
    relevance_values = [0.5 if i == 2 else v
                        for i, v in enumerate([1.0] * 9 + [0.0])]
    cases = [f"case-{i:02d}" for i in range(12)]
    cases[2] = "task-artifact-chat"
    samples, jobs, results, deliveries, events, links = [], [], [], [], [], []

    def add_round(case, session, rel_value, *, task_id=None):
        events.append(event(case=case, message="m1", session=session,
                            task=task_id, start_ns=1_000_000_000 + len(events),
                            end_ns=2_000_000_000 + len(events)))
        sid = f"s-{case}"
        samples.append(sample(sid, session))
        for di, definition in enumerate(A1_DEFINITIONS):
            did = definition["definition_id"]
            is_task_success = did == "agent.task_success"
            if is_task_success and task_id is not None:
                continue  # 携带任务的回合：task_success 归终态快照
            jid = f"j-{case}-{di}"
            jobs.append(job(jid, sid, definition=did,
                            version=definition["version"]))
            rid = f"r-{case}-{di}"
            if did == "agent.answer_relevance":
                results.append(result(rid, jid, value=rel_value))
                deliveries.append(delivery(rid, sink="otel",
                                           status="accepted",
                                           external=f"lf-{rid}"))
            elif did == "tools.tool_contract":
                results.append(result(rid, jid, metric="tools.tool_contract",
                                      value=True))
                deliveries.append(delivery(rid, sink="otel",
                                           status="accepted",
                                           external=f"lf-{rid}"))
            elif did == "agent.answer_faithfulness":
                if rel_value == 1.0 and case == "case-00":
                    results.append(result(
                        rid, jid, metric="agent.answer_faithfulness",
                        version="v3", value=0.9))
                    deliveries.append(delivery(rid, sink="otel",
                                               status="accepted",
                                               external=f"lf-{rid}"))
                else:
                    results.append(result(
                        rid, jid, metric="agent.answer_faithfulness",
                        version="v3", status="skipped",
                        skip="evidence_missing", detail="retrieval_failed"))
                    deliveries.append(delivery(rid, sink="otel",
                                               status="unlinked"))
            else:
                results.append(result(rid, jid, metric=did,
                                      version=definition["version"],
                                      status="skipped",
                                      skip="evidence_missing",
                                      detail="scenario_evidence_missing"))
                deliveries.append(delivery(rid, sink="otel",
                                           status="unlinked"))

    for ci, case in enumerate(cases):
        session = f"e2e-run-{case}"
        if ci < 10:
            add_round(case, session, relevance_values[ci],
                      task_id="t-tac" if case == "task-artifact-chat" else None)
        else:
            # 后 2 例（浏览器接管）回合为回执免评：不预期样本与定义，
            # 单独列示不混为 missing/未抽样（A2），排除分母。
            events.append(event(case=case, message="m1", session=session,
                                receipt_exempt=True,
                                start_ns=1_000_000_000 + ci,
                                end_ns=2_000_000_000 + ci))
    # task-artifact-chat 终态：任务成功 -> 同 trace 终态分列（task_success
    # 结果 evidence_missing，与 spec 基线一致）。终态快照样本身份按生产
    # 契约：kind=agent_run + subject_id=task:{task_id}。
    tac_session = "e2e-run-task-artifact-chat"
    samples.append(sample("s-tac-task", tac_session, kind="agent_run",
                          subject_id="task:t-tac",
                          captured_at="2026-12-17T00:00:09+00:00"))
    jobs.append(job("j-tac-task", "s-tac-task",
                    definition="agent.task_success", version="v1"))
    results.append(result("r-tac-task", "j-tac-task",
                          metric="agent.task_success", version="v1",
                          status="skipped", skip="evidence_missing",
                          detail="manifest_unknown"))
    deliveries.append(delivery("r-tac-task", sink="otel", status="unlinked"))
    links.append({"task_id": "t-tac", "status": "closed", "selected": 1,
                  "policy_version": "", "origin_session_id": tac_session})
    ledger = {
        "capture": {"counter_epoch": "epoch-1",
                    "values": {"eligible": 10, "selected": 10,
                               "captured": 10}},
        "evaluation_enabled": True,
        "samples": samples, "jobs": jobs, "results": results,
        "deliveries": deliveries, "task_links": links,
        "definitions": A1_DEFINITIONS, "definition_usage": usage,
    }
    return {"events": events, "ledger": ledger, "cases": cases}


class TestA1Baseline:
    def test_baseline_passes_reconciliation_verdict(self):
        # 回执免评建模后基线自身对账通过：零失败行；免评两例单独列示
        # （不混为 missing），排除已选分母（selected=10）。
        base = build_a1_baseline()
        out = rec.classify_events(base["events"], base["ledger"])
        rows = out["rows"] + out["orphans"]
        verdict = rec.reconciliation_verdict(rows)
        assert verdict["passed"], [r["case_id"] for r in verdict["failed"]]
        assert verdict["failed"] == []
        exempt = {r["case_id"] for r in out["rows"]
                  if r["decision"] == "receipt_exempt"}
        assert exempt == {"case-10", "case-11"}
        summary = rec.compute_score_summary(rows)
        assert summary["selected_cases"] == 10
        assert summary["at_least_one_valid_ratio"] == pytest.approx(1.0)

    def test_baseline_counts_and_relevance_mean(self):
        base = build_a1_baseline()
        assert len(base["cases"]) == 12
        assert len(base["events"]) == 12  # 12 例；10 回合有准入样本
        out = rec.classify_events(base["events"], base["ledger"])
        summary = rec.compute_score_summary(out["rows"])
        counted = summary["results_counted"]
        assert counted["total"] == 60
        assert counted["valued"] == 21
        assert counted["skipped"] == 39
        rel = next(d for d in summary["by_definition"]
                   if d["definition_id"] == "agent.answer_relevance")
        assert rel["mean"] == pytest.approx(0.85)
        assert counted["langfuse_deliveries"] == 0

    def test_injections_do_not_change_attribution_or_means(self):
        base = build_a1_baseline()
        ledger = base["ledger"]
        clean = rec.compute_score_summary(
            rec.classify_events(base["events"], ledger)["rows"])

        dirty_ledger = json.loads(json.dumps(ledger))
        # 复制 result 行（同 result_id 重复行）。
        dirty_ledger["results"] = (dirty_ledger["results"]
                                   + [dict(dirty_ledger["results"][0])])
        # 复制投递行（同 delivery 复制）。
        dirty_ledger["deliveries"] = (dirty_ledger["deliveries"]
                                      + [dict(dirty_ledger["deliveries"][0])])
        # 复制外部 ID（不同 result 共用同一 external_id）。
        dirty_ledger["deliveries"] = dirty_ledger["deliveries"] + [
            {**dirty_ledger["deliveries"][1], "delivery_id": "d-dup-ext",
             "external_id": dirty_ledger["deliveries"][1]["external_id"]}]
        # 混入同期实验（experiment_id 非空）与探针（外部 session）。
        dirty_ledger["jobs"] = dirty_ledger["jobs"] + [
            job("j-exp", "s-exp", experiment="exp-1")]
        dirty_ledger["samples"] = dirty_ledger["samples"] + [
            sample("s-probe", "sess-probe"),
            sample("s-exp", "sess-exp")]
        dirty_ledger["results"] = dirty_ledger["results"] + [
            result("r-exp", "j-exp", value=0.0)]
        dirty_ledger["deliveries"] = dirty_ledger["deliveries"] + [
            delivery("r-exp", sink="otel", status="verified")]

        dirty = rec.compute_score_summary(
            rec.classify_events(base["events"], dirty_ledger)["rows"])
        assert dirty["by_definition"] == clean["by_definition"]
        assert dirty["results_counted"] == clean["results_counted"]
        assert dirty["at_least_one_valid_ratio"] == \
            clean["at_least_one_valid_ratio"]

    def test_same_trace_admission_and_terminal_separate(self):
        base = build_a1_baseline()
        out = rec.classify_events(base["events"], base["ledger"])
        tac = [r for r in out["rows"]
               if r["case_id"] == "task-artifact-chat"]
        # 同 trace 受理（消息回执 0.5）与终态（任务快照）分列两行。
        assert len(tac) == 2
        assert {r["kind"] for r in tac} == {"message", "task"}
        receipt = next(r for r in tac if r["kind"] == "message")
        assert any(m["value"] == 0.5 for m in receipt["metrics"])

    def test_missing_material_marked_unverified(self):
        base = build_a1_baseline()
        broken = json.loads(json.dumps(base["ledger"]))
        broken["jobs"] = []
        broken["results"] = []
        broken["deliveries"] = []
        broken["capture"] = None  # 采集计数也缺失
        out = rec.classify_events(base["events"], broken)
        assert all(r["status"] == "disabled" for r in out["rows"])
        report = rec.report_rows(
            out["rows"], rec.compute_score_summary(out["rows"]),
            verdict=rec.reconciliation_verdict(out["rows"]))
        event_rows = [r for r in report if r["name"] != "评估对账汇总"]
        assert event_rows and all(r["result"] == "SKIP" for r in event_rows)


# =============================================================================
# AC14 轮次身份注入：多轮、跨来源、同名旧样本、乱序落账按本轮身份核对
# =============================================================================

# 现代时钟锚点：2026-12-17T00:00:00Z（与夹具 captured_at 同日）。AC14 注入
# 场景用真实墙钟刻度验证"样本捕获晚于回合开始"的因果地板（start_ns 为
# 纳秒纪元，captured_at 为 ISO 墙钟，两者经同机时钟可比）。
AC14_START_NS = 1797465600_000_000_000 - 60_000_000_000  # 会话开始前 60s


def _with_modern_clock(base):
    """把 case-01 事件的 start_ns 换成现代纪元（其余夹具保持基线刻度）。

    captured_at（2026-12-17）晚于该会话地板（锚点前 60s），基线样本不被
    排除；注入的旧轮样本捕获时间早于地板，被本轮身份核对排除。
    """
    out = json.loads(json.dumps(base))
    for e in out["events"]:
        if e.get("session_id") == "e2e-run-case-01":
            e["start_ns"] = AC14_START_NS
            e["end_ns"] = AC14_START_NS + 1_000_000_000
    return out


class TestAC14RoundIdentityInjections:
    """AC14 注入用例：多轮、跨来源、同名旧样本、乱序落账均按本轮身份核对，
    注入不改变基线归属或均值（对齐 test_injections_do_not_change_attribution_
    or_means 的 clean vs dirty 对比模式）。"""

    def test_multi_turn_injection_keeps_per_turn_attribution(self):
        # 多轮注入：同会话第二回合携带自身样本/作业/结果（序数归属）。基线
        # 回合行逐字段不变（归属不串位），第二回合落自身样本身份；基线
        # 回合的汇总均值不变。
        base = build_a1_baseline()
        clean = json.loads(json.dumps(base))
        dirty = json.loads(json.dumps(base))
        session = "e2e-run-case-01"
        dirty["events"].append(event(case="case-01", message="m2",
                                     session=session,
                                     start_ns=AC14_START_NS + 60_000_000_000,
                                     end_ns=AC14_START_NS + 61_000_000_000))
        dirty["ledger"]["samples"].append(sample(
            "s-case-01-t2", session, captured_at="2026-12-17T00:05:00+00:00"))
        for di, definition in enumerate(A1_DEFINITIONS):
            did = definition["definition_id"]
            jid = f"j-case-01-t2-{di}"
            dirty["ledger"]["jobs"].append(job(
                jid, "s-case-01-t2", definition=did,
                version=definition["version"]))
            dirty["ledger"]["results"].append(result(
                f"r-case-01-t2-{di}", jid, metric=did,
                version=definition["version"], value=0.9))
            dirty["ledger"]["deliveries"].append(delivery(
                f"r-case-01-t2-{di}", sink="otel", status="accepted",
                external=f"lf-r-case-01-t2-{di}"))

        clean_out = rec.classify_events(clean["events"], clean["ledger"])
        dirty_out = rec.classify_events(dirty["events"], dirty["ledger"])
        # 基线回合行逐字段不变：序数归属不被第二回合挤位
        assert [r for r in dirty_out["rows"]
                if r["message_id"] == "m1"] == clean_out["rows"]
        turn2 = next(r for r in dirty_out["rows"]
                     if r["message_id"] == "m2")
        assert turn2["sample_id"] == "s-case-01-t2"
        # 基线回合汇总均值不变（注入回合的指标只落其自身行）
        clean_summary = rec.compute_score_summary(clean_out["rows"])
        baseline_rows = [r for r in dirty_out["rows"]
                         if r["message_id"] == "m1"]
        assert rec.compute_score_summary(baseline_rows) == clean_summary
        # 注入回合自身对账通过（verdict 不因注入新增失败行）
        assert rec.reconciliation_verdict(
            dirty_out["rows"] + dirty_out["orphans"])["passed"]

    def test_cross_source_ledger_rows_not_attributed_to_this_round(self):
        # 跨来源注入：cli/acp 会话共用同一评估账本，但会话不在本轮事件集
        # 内——按本轮身份核对不产生归属行、不进漂移扫描，均值不变。
        # 注入值含 0.0（零分不借道本轮分母）。
        base = build_a1_baseline()
        clean = rec.compute_score_summary(
            rec.classify_events(base["events"], base["ledger"])["rows"])
        dirty_ledger = json.loads(json.dumps(base["ledger"]))
        for source, sid, sess, value in (("cli", "s-cli-1", "cli-conv-1", 0.0),
                                         ("acp", "s-acp-1", "acp-conv-1", 1.0)):
            dirty_ledger["samples"].append(sample(
                sid, sess, source=source,
                captured_at="2026-12-17T00:07:00+00:00"))
            for di, definition in enumerate(A1_DEFINITIONS):
                did = definition["definition_id"]
                jid = f"j-{sid}-{di}"
                dirty_ledger["jobs"].append(job(
                    jid, sid, definition=did, version=definition["version"]))
                rid = f"r-{sid}-{di}"
                dirty_ledger["results"].append(result(
                    rid, jid, metric=did, version=definition["version"],
                    value=value))
                dirty_ledger["deliveries"].append(delivery(
                    rid, sink="otel", status="accepted",
                    external=f"lf-{rid}"))

        out = rec.classify_events(base["events"], dirty_ledger)
        # 跨来源样本不产生归属行，也不产生 unlinked 孤行（会话不在本轮事件集）
        assert out["orphans"] == []
        assert rec.compute_score_summary(out["rows"]) == clean
        assert rec.reconciliation_verdict(out["rows"])["passed"]

    def test_same_name_old_sample_of_other_round_excluded(self):
        # 同名旧样本（旧轮写入本轮会话身份、捕获早于会话首轮事件开始）：
        # 因果地板（样本捕获必然晚于回合开始）证明其属于其他轮次，按本轮
        # 身份核对排除——基线回合仍归属本轮样本，旧样本的 0 分不进基线行。
        base = _with_modern_clock(build_a1_baseline())
        clean_out = rec.classify_events(base["events"], base["ledger"])
        clean_row = next(r for r in clean_out["rows"]
                         if r["case_id"] == "case-01")
        dirty_ledger = json.loads(json.dumps(base["ledger"]))
        # 旧轮同名样本：同 session、更早 captured_at，携带自身的 0 分证据链
        dirty_ledger["samples"].append(sample(
            "s-case-01-old", "e2e-run-case-01",
            captured_at="2026-12-16T00:00:00+00:00"))
        dirty_ledger["jobs"].append(job("j-case-01-old", "s-case-01-old"))
        dirty_ledger["results"].append(
            result("r-case-01-old", "j-case-01-old", value=0.0))
        dirty_ledger["deliveries"].append(delivery(
            "r-case-01-old", sink="otel", status="accepted",
            external="lf-r-case-01-old"))

        out = rec.classify_events(base["events"], dirty_ledger)
        row = next(r for r in out["rows"] if r["case_id"] == "case-01")
        # 归属不变：本轮回合仍匹配本轮样本（未取最早记录/按时间猜配到旧样本）
        assert row["sample_id"] == clean_row["sample_id"] == "s-case-01"
        assert row["metrics"] == clean_row["metrics"]
        # 旧样本被整行排除：无 0 分漏入，无 unlinked 孤行
        assert all(m["value"] != 0.0 for m in row["metrics"])
        assert out["orphans"] == []
        assert rec.compute_score_summary(out["rows"]) == \
            rec.compute_score_summary(clean_out["rows"])
        assert rec.reconciliation_verdict(out["rows"])["passed"]

    def test_same_id_stale_sample_copy_does_not_double_count(self):
        # 同名旧样本（同 sample_id 的过期副本行）：按样本身份去重归属，
        # 副本不产生第二行、不产生孤行，归属与均值不变。
        base = build_a1_baseline()
        clean_out = rec.classify_events(base["events"], base["ledger"])
        dirty_ledger = json.loads(json.dumps(base["ledger"]))
        stale_copy = dict(dirty_ledger["samples"][0])
        stale_copy["captured_at"] = "2026-12-16T00:00:00+00:00"  # 过期副本
        dirty_ledger["samples"].append(stale_copy)

        out = rec.classify_events(base["events"], dirty_ledger)
        assert [(r["case_id"], r["sample_id"]) for r in out["rows"]] == \
            [(r["case_id"], r["sample_id"]) for r in clean_out["rows"]]
        assert out["orphans"] == []
        assert rec.compute_score_summary(out["rows"]) == \
            rec.compute_score_summary(clean_out["rows"])
        assert rec.reconciliation_verdict(out["rows"])["passed"]

    def test_out_of_order_ledger_rows_keep_attribution_and_means(self):
        # 乱序落账：样本/作业/结果/投递/任务链按非到达顺序写入账本，对账
        # 按身份键索引（非插入顺序），归属、均值与判定不变。
        base = build_a1_baseline()
        clean_out = rec.classify_events(base["events"], base["ledger"])
        dirty_ledger = json.loads(json.dumps(base["ledger"]))
        # 固定置换：事件行（样本/作业/结果/投递/任务链）整体逆序 + 交错
        # 两轮（不引入随机性，保持可复现）。定义/启用量表属配置枚举，指标
        # 列示顺序由其决定（canonical 顺序），不属于落账乱序范畴。
        def scramble(rows):
            return (rows[::-1] + rows)[::2] if rows else rows
        for key in ("samples", "jobs", "results", "deliveries", "task_links"):
            dirty_ledger[key] = scramble(dirty_ledger[key])

        out = rec.classify_events(base["events"], dirty_ledger)
        assert out["rows"] == clean_out["rows"]
        assert out["orphans"] == clean_out["orphans"]
        assert rec.compute_score_summary(out["rows"]) == \
            rec.compute_score_summary(clean_out["rows"])
        assert rec.reconciliation_verdict(out["rows"])["passed"]


# =============================================================================
# A2 准入计数归因
# =============================================================================


class TestA2Attribution:
    def test_full_attribution(self):
        out = rec.attribute_capture(
            {"eligible": 10, "selected": 10, "captured": 10,
             "capture_error": 0, "queue_full": 0},
            {"eligible": 20, "selected": 20, "captured": 20,
             "capture_error": 0, "queue_full": 0},
            {"c1": 6, "c2": 4},
            policy_version="capture-sampling-v1")
        assert out["totals"]["captured_diff"] == 10
        assert out["totals"]["attributed"] == 10
        assert out["totals"]["unknown"] == 0
        assert out["cases"]["c1"]["attributed"] == 6
        assert out["policy_version"] == "capture-sampling-v1"

    def test_unattributable_marked_unknown(self):
        # 无法唯一归因（入口未上报归属）记 unknown。
        out = rec.attribute_capture(
            {"eligible": 0, "selected": 0, "captured": 0,
             "capture_error": 0, "queue_full": 0},
            {"eligible": 5, "selected": 5, "captured": 5,
             "capture_error": 0, "queue_full": 0},
            {"c1": 3},
            policy_version="capture-sampling-v1")
        assert out["totals"]["unknown"] == 2

    def test_unsampled_disabled_not_admitted_listed_separately(self):
        # 采样率 0（eligible 有、selected 无）、关闭、未准入分别列示。
        out = rec.attribute_capture(
            {"eligible": 0, "selected": 0, "captured": 0,
             "capture_error": 0, "queue_full": 0},
            {"eligible": 4, "selected": 0, "captured": 0,
             "capture_error": 1, "queue_full": 1},
            {},
            policy_version="capture-sampling-v1", evaluation_enabled=False)
        assert out["totals"]["unsampled"] == 4
        assert out["totals"]["not_admitted"] == 2
        assert out["totals"]["disabled"] is True
        assert out["totals"]["unknown"] == 0

    def test_restart_relaxed_policy_no_backfill(self):
        # 重启放开策略不补采：counter epoch 变化，放开前事件不追溯出数。
        out = rec.attribute_capture(
            {"eligible": 10, "selected": 0, "captured": 0,
             "capture_error": 0, "queue_full": 0},
            {"eligible": 14, "selected": 2, "captured": 2,
             "capture_error": 0, "queue_full": 0},
            {"c1": 2},
            policy_version="capture-sampling-v2",
            counter_epoch_changed=True)
        assert out["backfill"] is False
        assert out["totals"]["attributed"] == 2
        assert out["totals"]["unknown"] == 0
        # 放开前的 10 条 eligible 不计入本轮未抽样列示。
        assert out["totals"]["unsampled"] == 2


# =============================================================================
# 报告行与退出码
# =============================================================================


class TestReportAndExitCode:
    def _baseline_classification(self):
        base = build_a1_baseline()
        return rec.classify_events(base["events"], base["ledger"])

    def test_report_rows_category_and_columns(self):
        out = self._baseline_classification()
        report = rec.report_rows(
            out["rows"], rec.compute_score_summary(out["rows"]),
            verdict=rec.reconciliation_verdict(out["rows"]))
        assert report
        for row in report:
            assert row["category"] == "评估对账"
            for key in ("name", "result", "trace_id", "reason",
                        "case_id", "attempt"):
                assert key in row
        assert any(r["name"] == "评估对账汇总" for r in report)

    def test_result_mapping(self):
        # PASS：verified/accepted；SKIP：disabled/unknown/未验证；
        # FAIL：missing/mismatch/duplicate/unlinked/pending/missing_result。
        def row_with(status):
            return {"case_id": "c", "attempt": 1, "message_id": "m",
                    "kind": "message", "session_id": "s", "task_id": None,
                    "status": status, "wait_status": "converged",
                    "sample_id": "s1", "policy_version": "", "decision": "",
                    "trace_id": TRACE, "reason": "", "metrics": []}

        statuses = ["verified", "accepted", "disabled", "missing",
                    "mismatch", "pending", "missing_result", "unknown"]
        report = rec.report_rows(
            [row_with(s) for s in statuses], rec.compute_score_summary([]),
            verdict=rec.reconciliation_verdict([row_with("missing")]))
        by_status = {}
        for row in report:
            if row["name"] != "评估对账汇总":
                by_status[row["reason"].split(";")[0]] = row["result"]
        assert by_status["status=verified"] == "PASS"
        assert by_status["status=accepted"] == "PASS"
        assert by_status["status=disabled"] == "SKIP"
        assert by_status["status=unknown"] == "SKIP"
        assert by_status["status=missing"] == "FAIL"
        assert by_status["status=mismatch"] == "FAIL"
        assert by_status["status=pending"] == "FAIL"
        assert by_status["status=missing_result"] == "FAIL"

    def _load_trace_report(self):
        return _load("e2e_trace_report_recon",
                     REPO_ROOT / "tests" / "e2e" / "trace_report.py")

    def test_runner_report_renders_two_sections(self):
        # runner 集成：result.md 含"评估对账"行，进入两节表
        # （最终结果 + 重试记录），列复用 PROJECT.md 报告约定。
        tr = self._load_trace_report()
        base = build_a1_baseline()
        out = rec.classify_events(base["events"], base["ledger"])
        report = {
            "run_id": "r1",
            "cases": [{"id": "case-00", "title": "t", "channel": "dashboard",
                       "verdict": "PASS", "reason": "", "preflight": [],
                       "messages": [], "side_effects": [],
                       "attempts": [{"attempt": 1, "verdict": "PASS",
                                     "reason": "", "messages": []}]}],
            "cleanup": {"failed": []},
            "reconciliation": {"passed": True, "rows": rec.report_rows(
                out["rows"], rec.compute_score_summary(out["rows"]),
                verdict=rec.reconciliation_verdict(out["rows"]))},
        }
        markdown = tr.render_report(report)
        assert "评估对账" in markdown
        assert "## 结果详情" in markdown and "## 重试记录" in markdown
        assert "| 分类 | 用例 | 结果 | OTel Trace | Langfuse Session |" in markdown

    def test_reconciliation_rows_keep_per_attempt(self):
        # attempts 保留逐次：同一用例两次尝试的对账行分别存在，
        # 汇总只把最终尝试放进最终结果节。
        tr = self._load_trace_report()
        row1 = {"name": "c1 / 尝试1 / m1 / 对账", "result": "FAIL",
                "trace_id": None, "trace_url": None,
                "reason": "status=pending", "case_id": "c1", "attempt": 1}
        row2 = {"name": "c1 / 尝试2 / m1 / 对账", "result": "PASS",
                "trace_id": TRACE, "trace_url": None,
                "reason": "status=verified", "case_id": "c1", "attempt": 2}
        report = {"run_id": "r1", "cases": [], "cleanup": {"failed": []},
                  "reconciliation": {"passed": True, "rows": [row1, row2]}}
        rows = tr.report_cases(report)
        final, retry = tr._report.split_attempts(rows)
        assert any(r["attempt"] == 2 for r in final)
        assert any(r["attempt"] == 1 for r in retry)

    def test_combine_exit_codes(self):
        assert rec.combine_exit_codes(0, False) == 0
        assert rec.combine_exit_codes(0, True) == 4
        assert rec.combine_exit_codes(1, True) == 1
        assert rec.combine_exit_codes(3, True) == 3

    def test_report_rows_carry_dataflow4_fields(self):
        # Data Flow 4 逐行字段：来源、决策、策略版、等待状态随行落报告。
        out = self._baseline_classification()
        report = rec.report_rows(
            out["rows"], rec.compute_score_summary(out["rows"]),
            verdict=rec.reconciliation_verdict(out["rows"]))
        event_rows = [r for r in report if r["name"] != "评估对账汇总"]
        assert event_rows
        for row in event_rows:
            for key in ("kind", "source", "decision", "policy_version",
                        "wait_status"):
                assert key in row, (key, row["name"])
        assert any(r["decision"] == "receipt_exempt" for r in event_rows)
        selected = next(r for r in event_rows
                        if r["decision"] == "selected")
        assert selected["policy_version"] == "capture-sampling-v1"
        assert selected["source"] == "dashboard"

    def test_reconciliation_persists_classification(self, tmp_path):
        # reconcile_evaluation 返回原始分类（JSON 可序列化，含指标版本/
        # 值或原因/出口），供 result.json 持久化逐行证据。
        db = tmp_path / "ledger.db"
        build_ledger_db(db)
        report = {"cases": [{"id": "c1", "attempts": [{
            "attempt": 1,
            "messages": [{"id": "m1", "trace_context": {
                "session_id": "sess-c1", "source": "dashboard",
                "start_ns": 1, "end_ns": 2}}]}]}]}
        out = runner_mod.reconcile_evaluation(report, ledger_path=str(db),
                                              wait=False)
        payload = json.dumps(out["classification"])  # set 已转有序 list
        cls_rows = json.loads(payload)["rows"]
        assert cls_rows
        first = cls_rows[0]
        for key in ("source", "decision", "policy_version", "wait_status",
                    "kind"):
            assert key in first
        metric = first["metrics"][0]
        assert metric["metric_version"] == "v4"
        assert metric["export_status"] == "verified"
        assert metric["external_id"] == "lf-1"


# =============================================================================
# runner C 类配置注入/恢复与编排接线（fake driver，不触网）
# =============================================================================


class _EvalConfigDriver(_runner_test._FakeOrchDriver):
    """编排 fake：脚本化 evaluations config GET/PATCH（CAS）与 providers。

    readback_unpatched：PATCH 后首次回读返回未含注入键的旧配置（模拟
    回读不一致）；patch_conflict：所有 PATCH 返回 409。
    """

    def __init__(self, *, readback_unpatched=False, patch_conflict=False,
                 **kwargs):
        super().__init__(**kwargs)
        self.version = 1
        self.config = {"evaluation_sampling_rate": 0.0,
                       "evaluation_session_source_allowlist": ["dashboard"],
                       "evaluation_vision_provider_id": "user-p"}
        self.patch_bodies = []
        self._readback_unpatched = readback_unpatched
        self._patch_conflict = patch_conflict

    def get(self, path, params=None, timeout=None, headers=None):
        self.calls.append(("get", path))
        if path == runner_mod.EVALUATION_CONFIG_PATH:
            config = dict(self.config)
            if self._readback_unpatched and self.patch_bodies:
                stale_keys = self.patch_bodies[-1]["patch"].keys()
                config = {k: v for k, v in config.items()
                          if k not in stale_keys}
                self._readback_unpatched = False  # 只脚本化首次回读
            return {"config": config, "version": self.version,
                    "overridden_fields": []}
        if path == "/chat/providers":
            return []
        return {"sessions": []}

    def patch(self, path, json_body=None, timeout=None):
        body = dict(json_body or {})
        self.calls.append(("patch", path, body))
        if self._patch_conflict \
                or body.get("expected_version") != self.version:
            return 409, None
        self.config.update(body.get("patch") or {})
        self.version += 1
        self.patch_bodies.append(body)
        return 200, {"config": dict(self.config), "version": self.version}


class TestRunnerEvalConfig:
    def test_apply_patches_with_cas_and_readback(self):
        driver = _EvalConfigDriver()
        snap = runner_mod.apply_evaluation_config(driver)
        patch_call = next(c for c in driver.calls if c[0] == "patch")
        assert patch_call[1] == runner_mod.EVALUATION_CONFIG_PATH
        assert patch_call[2]["expected_version"] == 1  # CAS：取自首次 GET
        assert patch_call[2]["patch"]["evaluation_sampling_rate"] == 1.0
        assert patch_call[2]["patch"]["evaluation_session_source_allowlist"] \
            == ["dashboard", "cli", "acp"]
        assert snap["effective_confirmed"] is True
        assert snap["effective"]["evaluation_sampling_rate"] == 1.0
        # restore 只含被注入键的原值；未覆盖的 allowlist 以 null 清除。
        assert snap["restore"] == {
            "evaluation_sampling_rate": 0.0,
            "evaluation_session_source_allowlist": None}

    def test_restore_writes_original_values_only_patched_keys(self):
        driver = _EvalConfigDriver()
        snap = runner_mod.apply_evaluation_config(driver)
        assert runner_mod.restore_evaluation_config(driver, snap) is True
        assert driver.config["evaluation_sampling_rate"] == 0.0
        assert driver.config["evaluation_session_source_allowlist"] is None
        # 未注入的用户键（vision provider）不被恢复动作覆盖。
        assert driver.config["evaluation_vision_provider_id"] == "user-p"
        restore_call = [c for c in driver.calls if c[0] == "patch"][-1]
        assert set(restore_call[2]["patch"]) == set(snap["patch"])

    def test_readback_failure_keeps_snapshot_for_restore(self):
        # PATCH 成功但回读未生效：不抛异常，保留快照使恢复仍执行，
        # 注入值不残留（spec "异常也恢复部署，不覆盖用户配置"）。
        driver = _EvalConfigDriver(readback_unpatched=True)
        snap = runner_mod.apply_evaluation_config(driver)
        assert snap["effective_confirmed"] is False
        assert snap["restore"]
        assert runner_mod.restore_evaluation_config(driver, snap) is True
        assert driver.config["evaluation_sampling_rate"] == 0.0

    def test_restore_returns_false_on_patch_conflict(self):
        driver = _EvalConfigDriver(patch_conflict=True)
        snap = {"restore": {"evaluation_sampling_rate": 0.0}}
        assert runner_mod.restore_evaluation_config(driver, snap) is False


class TestRunnerWiring:
    """_run_replay_locked 接线：对账先于清理、异常仍恢复、rc-4 路径。"""

    def _run(self, tmp_path, driver, environ):
        ds = tmp_path / "ds"
        ds.mkdir()
        _runner_test._write_case(ds)
        cleaner = _runner_test._FakeCleaner()

        class _OrderCleaner(_runner_test._FakeCleaner):
            def clean(self, resources, ctx):
                driver.calls.append(("cleanup",))
                return super().clean(resources, ctx)

        deps = _runner_test._orch_deps(tmp_path, driver=driver,
                                       cleaner=_OrderCleaner(),
                                       environ=environ)
        reports = tmp_path / "reports"
        code = runner_mod.main(
            ["--dataset-dir", str(ds), "--report-dir", str(reports)],
            deps=deps)
        report = json.loads(
            (reports / "testrun1" / "report.json").read_text(
                encoding="utf-8"))
        return code, report

    def _ledger(self, tmp_path, *, align_session=True):
        db = tmp_path / "ledger.db"
        build_ledger_db(db)
        if align_session:
            conn = sqlite3.connect(db)
            conn.execute("UPDATE evaluation_sample_identities"
                         " SET session_id = 'e2e-testrun1-c1'")
            # 样本捕获时间对齐到当前时刻：AC14 轮次身份地板要求本轮样本
            # 晚于回合开始（runner fake 的事件 start_ns 为真实墙钟），固定
            # 的 2026-12-17 夹具刻度落后于运行时钟会被判为旧轮样本。
            conn.execute("UPDATE evaluation_samples SET captured_at ="
                         " strftime('%Y-%m-%dT%H:%M:%S+00:00','now')")
            conn.commit()
            conn.close()
        return db

    def test_reconciliation_before_cleanup_and_passes(self, tmp_path, monkeypatch):
        monkeypatch.setenv("N_AGENT_E2E_KEEP", "0")
        db = self._ledger(tmp_path)
        driver = _EvalConfigDriver()
        code, report = self._run(
            tmp_path, driver, {runner_mod.EVALUATION_LEDGER_ENV: str(db)})
        assert code == 0, report.get("reconciliation")
        calls = driver.calls
        # 对账（otel 探测为入口）先于清理。
        assert calls.index(("get", "/chat/observations/otel")) \
            < calls.index(("cleanup",))
        reconciliation = report["reconciliation"]
        assert reconciliation["passed"] is True
        # 注入与恢复各一次 PATCH；恢复写回原值。
        patches = [c for c in calls if c[0] == "patch"]
        assert len(patches) == 2
        assert patches[0][2]["patch"]["evaluation_sampling_rate"] == 1.0
        assert patches[1][2]["patch"] == {
            "evaluation_sampling_rate": 0.0,
            "evaluation_session_source_allowlist": None}

    def test_restore_runs_on_reconciliation_exception(self, tmp_path,
                                                      monkeypatch):
        db = self._ledger(tmp_path)
        driver = _EvalConfigDriver()

        def boom(*args, **kwargs):
            raise RuntimeError("recon boom")

        monkeypatch.setattr(runner_mod, "reconcile_evaluation", boom)
        code, report = self._run(
            tmp_path, driver, {runner_mod.EVALUATION_LEDGER_ENV: str(db)})
        assert code == 4  # 对账异常 -> 对账验收失败 -> 非零（功能独立为 0）
        reconciliation = report["reconciliation"]
        assert "RuntimeError" in reconciliation["error"]
        assert reconciliation["passed"] is False
        assert reconciliation["classification"] == {"rows": [], "orphans": []}
        # 异常路径仍执行恢复 PATCH。
        patches = [c for c in driver.calls if c[0] == "patch"]
        assert len(patches) == 2
        assert patches[1][2]["patch"]["evaluation_sampling_rate"] == 0.0

    def test_reconciliation_failure_exit_code_4(self, tmp_path):
        # 账本会话与本轮不一致 -> 样本缺失 -> missing -> 对账验收失败，
        # 功能 verdict 通过（judge PASS）下退出码 4。
        db = self._ledger(tmp_path, align_session=False)
        driver = _EvalConfigDriver()
        code, report = self._run(
            tmp_path, driver, {runner_mod.EVALUATION_LEDGER_ENV: str(db)})
        assert code == 4
        reconciliation = report["reconciliation"]
        assert reconciliation["passed"] is False
        assert any(r["result"] == "FAIL" and "status=missing" in r["reason"]
                   for r in reconciliation["rows"])

    def test_core_mode_without_ledger_env_skips_config_and_reconciliation(
            self, tmp_path):
        driver = _EvalConfigDriver()
        code, report = self._run(tmp_path, driver, {})
        assert code == 0
        assert "reconciliation" not in report
        assert ("get", runner_mod.EVALUATION_CONFIG_PATH) not in driver.calls
        assert not any(call[0] == "patch" for call in driver.calls)


# =============================================================================
# 账本缺失门禁（配置开启时 disabled 不合法）
# =============================================================================


class TestLedgerGate:
    @staticmethod
    def _report():
        return {"cases": [{"id": "c1", "attempts": [{
            "attempt": 1,
            "messages": [{"id": "m1", "trace_context": {
                "session_id": "s1", "start_ns": 1, "end_ns": 2}}]}]}]}

    def test_config_on_ledger_missing_fails(self, tmp_path):
        out = runner_mod.reconcile_evaluation(
            self._report(), ledger_path=str(tmp_path / "absent.db"),
            effective_config={"evaluation_enabled": True}, wait=False)
        assert out["passed"] is False
        assert any("账本缺失或无采集计数" in r["reason"]
                   for r in out["rows"])
        assert any(r["result"] == "FAIL" for r in out["rows"])

    def test_cleaned_retry_does_not_block_final_attempt(self, tmp_path):
        db = tmp_path / "ledger.db"
        build_ledger_db(db)
        report = self._report()
        attempts = report["cases"][0]["attempts"]
        attempts[0]["messages"][0]["trace_context"]["session_id"] = "removed"
        attempts.append({"attempt": 2, "messages": [{
            "id": "m1", "trace_context": {"session_id": "sess-c1"},
        }]})
        outcome = runner_mod.reconcile_evaluation(
            report, ledger_path=db, wait=False, expected_sinks={"langfuse"},
        )
        assert outcome["passed"]
        assert [(row["attempt"], row["status"])
                for row in outcome["classification"]["rows"]] == [
            (1, "missing"), (2, "verified"),
        ]

    def test_config_off_ledger_missing_passes(self, tmp_path):
        # 评估真实关闭：disabled 是合法出口，对账通过。
        out = runner_mod.reconcile_evaluation(
            self._report(), ledger_path=str(tmp_path / "absent.db"),
            effective_config={"evaluation_enabled": False}, wait=False)
        assert out["passed"] is True
        event_rows = [r for r in out["rows"]
                      if r["name"] != "评估对账汇总"]
        assert event_rows and all(r["result"] == "SKIP"
                                  for r in event_rows)

    def test_config_on_ledger_without_counters_fails(self, tmp_path):
        db = tmp_path / "ledger.db"
        build_ledger_db(db)
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM evaluation_capture_counters")
        conn.commit()
        conn.close()
        out = runner_mod.reconcile_evaluation(
            self._report(), ledger_path=str(db),
            effective_config={"evaluation_enabled": True}, wait=False)
        assert out["passed"] is False
        assert any("账本缺失或无采集计数" in r["reason"]
                   for r in out["rows"])


# =============================================================================
# C 类隔离配置补丁
# =============================================================================


class TestConfigPatch:
    def test_patch_fields(self):
        patch = rec.build_evaluation_config_patch(
            {"evaluation_sampling_rate": 0.0,
             "evaluation_session_source_allowlist": ["dashboard"]},
            [{"id": "p1", "is_active": True, "supports_vision": True},
             {"id": "p2", "is_active": True, "supports_vision": False}])
        assert patch["evaluation_sampling_rate"] == 1.0
        assert patch["evaluation_session_source_allowlist"] == \
            ["dashboard", "cli", "acp"]
        assert patch["evaluation_vision_provider_id"] == "p1"
        assert patch["evaluation_vision_data_release_enabled"] is True

    def test_patch_without_vision_provider(self):
        patch = rec.build_evaluation_config_patch({}, [])
        assert "evaluation_vision_provider_id" not in patch
        assert "evaluation_vision_data_release_enabled" not in patch
        assert patch["evaluation_sampling_rate"] == 1.0

    def test_config_effective(self):
        assert rec.config_effective(
            {"evaluation_sampling_rate": 1.0,
             "evaluation_session_source_allowlist": ["dashboard", "cli",
                                                     "acp"]},
            {"evaluation_sampling_rate": 1.0,
             "evaluation_session_source_allowlist": ["dashboard", "cli",
                                                     "acp"]})
        assert not rec.config_effective(
            {"evaluation_sampling_rate": 0.5},
            {"evaluation_sampling_rate": 1.0})


# =============================================================================
# 账本只读读取门面
# =============================================================================


LEDGER_SCHEMA = """
CREATE TABLE evaluation_samples (
    sample_id TEXT PRIMARY KEY, producer_event_id TEXT NOT NULL,
    service TEXT NOT NULL, target_json TEXT NOT NULL DEFAULT '{}',
    captured_at TEXT NOT NULL, sample_probability REAL NOT NULL DEFAULT 1.0,
    sampling_policy_version TEXT NOT NULL DEFAULT '',
    cohort TEXT NOT NULL DEFAULT '');
CREATE TABLE evaluation_sample_identities (
    sample_id TEXT PRIMARY KEY, session_id TEXT, run_id TEXT,
    source TEXT NOT NULL DEFAULT '', evidence_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE evaluation_jobs (
    job_id TEXT PRIMARY KEY, sample_id TEXT NOT NULL,
    definition_id TEXT NOT NULL, definition_version TEXT NOT NULL DEFAULT '',
    experiment_id TEXT, status TEXT NOT NULL DEFAULT 'queued');
CREATE TABLE evaluation_results (
    result_id TEXT PRIMARY KEY, job_id TEXT, provenance TEXT NOT NULL,
    metric_name TEXT NOT NULL, metric_version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL, skip_reason TEXT, detail_code TEXT,
    typed_value_json TEXT, evaluation_trace_id TEXT, evaluated_at TEXT NOT NULL,
    supersedes_result_id TEXT);
CREATE TABLE evaluation_deliveries (
    delivery_id TEXT PRIMARY KEY, result_id TEXT NOT NULL, sink TEXT NOT NULL,
    projection_version TEXT NOT NULL DEFAULT '', external_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending', last_error_type TEXT);
CREATE TABLE evaluation_task_links (
    task_id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending',
    selected INTEGER NOT NULL DEFAULT 1, policy_version TEXT,
    origin_session_id TEXT);
CREATE TABLE evaluation_definitions (
    definition_id TEXT NOT NULL, version TEXT NOT NULL,
    definition_json TEXT NOT NULL DEFAULT '{}',
    metric_name TEXT NOT NULL DEFAULT '', target_kind TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (definition_id, version));
CREATE TABLE evaluation_definition_usage (
    definition_id TEXT NOT NULL, definition_version TEXT NOT NULL,
    online_enabled INTEGER NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY (definition_id, definition_version));
CREATE TABLE evaluation_capture_counters (
    id INTEGER PRIMARY KEY CHECK (id = 1), counter_epoch TEXT NOT NULL,
    values_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL);
CREATE TABLE evaluation_deletion_tombstones (
    subject_kind TEXT NOT NULL, subject_id TEXT NOT NULL,
    subject_revision TEXT NOT NULL DEFAULT '');
"""


def build_ledger_db(path: Path):
    conn = sqlite3.connect(path)
    conn.executescript(LEDGER_SCHEMA)
    conn.execute(
        "INSERT INTO evaluation_samples VALUES"
        " ('s1','pe-1','n-agent',"
        " '{\"kind\":\"agent_run\",\"subject_id\":\"run-1\","
        "\"subject_revision\":\"stop\"}',"
        " '2026-12-17T00:00:00+00:00',1.0,'capture-sampling-v1','')")
    conn.execute(
        "INSERT INTO evaluation_sample_identities VALUES"
        " ('s1','sess-c1','run-1','dashboard','{}')")
    conn.execute(
        "INSERT INTO evaluation_jobs VALUES"
        " ('j1','s1','agent.answer_relevance','v4',NULL,'succeeded')")
    conn.execute(
        "INSERT INTO evaluation_jobs VALUES"
        " ('j-exp','s1','agent.answer_relevance','v4','exp-1','succeeded')")
    conn.execute(
        "INSERT INTO evaluation_results VALUES"
        " ('r1','j1','automatic','agent.answer_relevance','v4','value',"
        f"NULL,NULL,'{{\"value\": 1.0}}','{TRACE}',"
        "'2026-12-17T00:00:01+00:00',NULL)")
    conn.execute(
        "INSERT INTO evaluation_results VALUES"
        " ('r-old','j1','automatic','agent.answer_relevance','v4','value',"
        f"NULL,NULL,'{{\"value\": 0.1}}','{TRACE}',"
        "'2026-12-17T00:00:00+00:00','r1')")
    conn.execute(
        "INSERT INTO evaluation_deliveries VALUES"
        " ('d1','r1','langfuse','v1','lf-1','verified',NULL)")
    conn.execute(
        "INSERT INTO evaluation_task_links VALUES"
        " ('t1','closed',1,'','sess-c1')")
    conn.execute(
        "INSERT INTO evaluation_definitions VALUES"
        " ('agent.answer_relevance','v4','{}','answer_relevance','agent_run')")
    conn.execute(
        "INSERT INTO evaluation_definition_usage VALUES"
        " ('agent.answer_relevance','v4',1,1)")
    conn.execute(
        "INSERT INTO evaluation_capture_counters VALUES"
        " (1,'epoch-1','{\"eligible\": 1, \"selected\": 1, \"captured\": 1}',"
        " '2026-12-17T00:00:00+00:00')")
    conn.commit()
    conn.close()


class TestLedgerReader:
    def test_reads_native_identity_and_excludes_evidence_index_rows(self, tmp_path):
        db = tmp_path / "evaluations.db"
        build_ledger_db(db)
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM evaluation_sample_identities")
            conn.execute(
                "UPDATE evaluation_samples SET target_json = "
                "json_set(target_json, '$.session_id', 'sess-c1', '$.run_id', 'run-1') "
                "WHERE sample_id = 's1'"
            )
            conn.execute(
                "INSERT INTO evaluation_samples SELECT 'index', 'evidence:agent_run:index', "
                "service, target_json, captured_at, sample_probability, "
                "sampling_policy_version, cohort FROM evaluation_samples WHERE sample_id='s1'"
            )
        ledger = rec.read_ledger(db, session_ids={"sess-c1"})
        assert [(s["sample_id"], s["session_id"], s["run_id"]) for s in ledger["samples"]] == [
            ("s1", "sess-c1", "run-1"),
        ]

    def test_read_ledger_rows(self, tmp_path):
        db = tmp_path / "evaluations.db"
        build_ledger_db(db)
        ledger = rec.read_ledger(db, session_ids={"sess-c1"})
        assert ledger["capture"]["counter_epoch"] == "epoch-1"
        assert ledger["capture"]["values"]["eligible"] == 1
        # 读取门面不虚构 evaluation_enabled（调用方按 effective config 供给）。
        assert "evaluation_enabled" not in ledger
        assert len(ledger["samples"]) == 1
        assert ledger["samples"][0]["session_id"] == "sess-c1"
        assert ledger["samples"][0]["kind"] == "agent_run"
        # 样本身份读真实投影键：target_json 的 kind/subject_id（defect 1）。
        assert ledger["samples"][0]["subject_id"] == "run-1"
        # 同期实验被排除（experiment_id IS NULL 限定 online）。
        assert all(j["experiment_id"] is None for j in ledger["jobs"])
        # supersedes 旧结果行被排除：只保留 current r1。
        assert [r["result_id"] for r in ledger["results"]] == ["r1"]
        assert ledger["results"][0]["typed_value_json"] == '{"value": 1.0}'
        assert ledger["deliveries"][0]["external_id"] == "lf-1"
        assert ledger["task_links"][0]["task_id"] == "t1"
        assert ledger["definition_usage"][0]["online_enabled"] == 1
        # 端到端：读取的账本可直接分类出 verified。
        out = rec.classify_events([event()], ledger)
        assert out["rows"][0]["status"] == "verified"

    def test_read_only_enforced(self, tmp_path):
        db = tmp_path / "evaluations.db"
        build_ledger_db(db)
        from app.infrastructure.sqlite_support import open_sqlite
        conn = open_sqlite(db, read_only=True)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO evaluation_jobs VALUES"
                         " ('x','s1','d','v',NULL,'queued')")
        conn.close()

    def test_reader_open_is_read_only_without_app_import(self, tmp_path):
        # 读取门面自包含只读打开（sqlite3 URI mode=ro），且对账模块与
        # runner 都不 import 任何 app.*（runner 黑盒客户端语义）。
        import ast
        for name in ("evaluation_reconciliation.py",
                     "conversations_runner.py"):
            source = (REPO_ROOT / "tests" / "e2e" / name).read_text(
                encoding="utf-8")
            modules = set()
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    modules.update(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    modules.add(node.module or "")
            offenders = [m for m in modules
                         if m == "app" or m.startswith("app.")]
            assert not offenders, (name, offenders)
        db = tmp_path / "evaluations.db"
        build_ledger_db(db)
        conn = rec._open_read_only(db)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO evaluation_jobs VALUES"
                         " ('x','s1','d','v',NULL,'queued')")
        conn.close()

    def test_missing_file_returns_none(self, tmp_path):
        assert rec.read_ledger(tmp_path / "absent.db") is None

    def test_unreadable_ledger_treated_as_disabled(self, tmp_path):
        db = tmp_path / "broken.db"
        db.write_bytes(b"not a sqlite file")
        ledger = rec.read_ledger(db)
        assert ledger is None or ledger["capture"] is None

    def test_session_filter_excludes_probe(self, tmp_path):
        db = tmp_path / "evaluations.db"
        build_ledger_db(db)
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO evaluation_samples VALUES"
            " ('s-probe','pe-p','n-agent',"
            " '{\"kind\":\"agent_run\",\"subject_id\":\"run-probe\","
            "\"subject_revision\":\"stop\"}',"
            " '2026-12-17T00:00:02+00:00',1.0,'capture-sampling-v1','')")
        conn.execute(
            "INSERT INTO evaluation_sample_identities VALUES"
            " ('s-probe','sess-probe',NULL,'dashboard','{}')")
        conn.commit()
        conn.close()
        ledger = rec.read_ledger(db, session_ids={"sess-c1"})
        assert [s["sample_id"] for s in ledger["samples"]] == ["s1"]

"""跨模块集成单测（用户指定）：真实账本往返 -> 对账分类。

驱动真实栈：SQLiteEvaluationStore（tmp_path）+ 真实 EvaluationService
（target_to_mapping 投影 / submit_sample / register_definition / 定义
usage 启用 / claim_next_job / commit_result_with_deliveries / task_links
store API）写入账本，再经 importlib 加载黑盒模块
tests/e2e/evaluation_reconciliation.py（不 import app.*）做 read_ledger +
classify_events，锁定对账读取的是真实持久化契约。

覆盖三类 P0 缺陷回归：
1. 样本 target_json 键为 kind/subject_id/subject_revision
   （app.application.evaluation_service.target_to_mapping 单一权威投影），
   对账读取 kind（而非 subject_kind）才能分类普通样本；
2. 定义 target_kind 持久化为 JSON 数组（store._definition_row_payload
   v9），对账按成员关系归类（字符串相等永不匹配 -> 空预期集静默通过）；
3. 预期投递 sink 完整性：OTel accepted + Langfuse 预期但无投递行 =
   FAIL（原缺陷：聚合最差状态只看已有投递行，Langfuse 沉默丢失）；
4. 任务终态快照样本身份 kind=agent_run + subject_id=task:{task_id}
   （app.application.evaluation_task_terminal 写入契约），多任务同会话
   逐 task 精确匹配（而非 session+序数取首个）；
5. 空预期指标集（定义全为其他 target_kind）= config_anomaly 验收失败，
   绝不静默 verified。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from app.application.evaluation_service import (
    DefinitionKey,
    EvaluationService,
    SubmitSampleRequest,
    target_to_mapping,
)
from app.domain.evaluation.models import EvaluationTarget, EvaluatorDefinition
from app.infrastructure.evaluation.store import SQLiteEvaluationStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rec = _load("e2e_evaluation_reconciliation_integration",
            REPO_ROOT / "tests" / "e2e" / "evaluation_reconciliation.py")

TRACE = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


def make_definition(definition_id, version="v1",
                    target_kind=("agent_run",), output_type="number"):
    return EvaluatorDefinition(
        definition_id=definition_id,
        version=version,
        metric_name=definition_id,
        target_kind=tuple(target_kind),
        method="deterministic",
        required_fields=(),
        evidence_policy="snapshot",
        output_type=output_type,
        range_or_categories=((0.0, 1.0) if output_type == "number" else None),
        direction="higher_is_better",
        material_hash={},
        judge_model=None,
        judge_params={},
        timeout_seconds=30,
        budget=Decimal("0"),
        ci_admissible=False,
    )


def event(message="m1", session="sess-1", task=None):
    # kind 固定 message（消息部分行身份；任务终态预期由 task_id 驱动单列
    # 任务行，与既有对账测试构造一致）。
    return {"case_id": "c1", "attempt": 1, "message_id": message,
            "session_id": session, "task_id": task,
            "kind": "message",
            "replay_via": "channel", "source": "dashboard",
            "receipt_exempt": False, "start_ns": 1_000_000_000,
            "end_ns": 2_000_000_000}


class RealLedger:
    """真实账本包装：EvaluationService + SQLiteEvaluationStore 生产路径。"""

    def __init__(self, tmp_path):
        self.store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        self.service = EvaluationService(self.store, enabled=True)

    async def register_enabled(self, definition):
        """经真实 register_definition 注册并启用 usage（生产路径）。"""
        await self.service.register_definition(definition, updated_by="test")
        usage = await self.store.get_definition_usage(
            definition.definition_id, definition.version)
        await self.store.upsert_definition_usage(
            definition.definition_id,
            definition.version,
            online_enabled=True,
            expected_revision=usage["revision"],
            updated_by="test",
        )
        return DefinitionKey(definition.definition_id, definition.version)

    async def submit_sample(self, *, producer_event_id, target, definitions=(),
                            captured_at="2026-12-17T00:00:00+00:00"):
        result = await self.service.submit_sample(SubmitSampleRequest(
            producer_event_id=producer_event_id,
            service="n-agent",
            target=target,
            definitions=tuple(definitions),
            captured_at=captured_at,
            sampling_policy_version="capture-sampling-v1",
        ))
        return result

    async def save_identity(self, sample_id, session_id, run_id):
        await self.store.save_sample_identity(
            sample_id, session_id, run_id, "dashboard", {})

    async def finish_all_jobs(self, results_by_definition):
        """领取全部 queued 作业并按定义提交结果 + sink 投递（生产 CAS）。"""
        while True:
            job = await self.store.claim_next_job("test-worker")
            if job is None:
                return
            spec = results_by_definition.get(job["definition_id"])
            assert spec is not None, job
            await self.store.commit_result_with_deliveries(
                {
                    "job_id": job["job_id"],
                    "provenance": "automatic",
                    "metric_name": job["definition_id"],
                    "metric_version": job["definition_version"],
                    "status": spec.get("result_status", "value"),
                    "skip_reason": spec.get("skip_reason"),
                    "detail_code": spec.get("detail_code"),
                    "typed_value": spec.get("value"),
                    "passed": None,
                    "explanation": "",
                    "evidence_hash": "",
                    "evaluation_trace_id": TRACE,
                },
                [{
                    "sink": spec.get("sink", "otel"),
                    "projection_version": "v1",
                    "external_id": spec.get("external_id"),
                    "status": spec.get("sink_status", "accepted"),
                }],
                lease_token=job["lease_token"],
                job_terminal_status="succeeded",
            )

    async def save_counters(self):
        await self.store.save_capture_counters(
            {"eligible": 1, "selected": 1, "captured": 1}, "epoch-1")

    async def read(self):
        return rec.read_ledger(self.store.path)


def chat_target(subject_id, session_id, run_id):
    return EvaluationTarget(
        service="n-agent", kind="agent_run", subject_id=subject_id,
        subject_revision="stop", run_id=run_id, session_id=session_id,
    )


def task_terminal_target(task_id, session_id):
    """任务终态快照目标（与 evaluation_task_terminal 写入契约一致：
    kind=agent_run、subject_id=task:{task_id}、session=origin_session）。"""
    return EvaluationTarget(
        service="n-agent", kind="agent_run", subject_id=f"task:{task_id}",
        subject_revision="1", run_id=f"run-{task_id}",
        session_id=session_id,
    )


def test_target_to_mapping_uses_kind_key():
    """生产单一权威投影键名锁定：kind/subject_id/subject_revision。"""
    mapping = target_to_mapping(chat_target("subj-1", "sess-1", "run-1"))
    assert mapping["kind"] == "agent_run"
    assert mapping["subject_id"] == "subj-1"
    assert mapping["subject_revision"] == "stop"
    assert "subject_kind" not in mapping


class TestDefect1SampleKindKey:
    async def test_chat_sample_classified_from_real_store(self, tmp_path):
        """真实账本往返：样本 target_json 写 kind -> 对账按 kind 分类。

        旧代码读 subject_kind（不存在）-> kind=None -> 普通样本无法
        分类（decision=missing），本测试复现该缺陷。"""
        ledger = RealLedger(tmp_path)
        key = await ledger.register_enabled(
            make_definition("agent.answer_relevance"))
        submitted = await ledger.submit_sample(
            producer_event_id="agent-run:sess-1:r1",
            target=chat_target("sess-1:r1", "sess-1", "run-1"),
            definitions=(key,),
        )
        await ledger.save_identity(submitted.sample_id, "sess-1", "run-1")
        await ledger.finish_all_jobs({
            "agent.answer_relevance": {"value": 1.0, "sink": "otel",
                                       "sink_status": "accepted"},
        })
        await ledger.save_counters()
        raw = rec.read_ledger(ledger.store.path)
        assert raw["samples"][0]["kind"] == "agent_run"
        assert raw["samples"][0]["subject_id"] == "sess-1:r1"

        out = rec.classify_events([event()], raw)
        assert len(out["rows"]) == 1
        row = out["rows"][0]
        assert row["decision"] == "selected"
        assert row["sample_id"] == submitted.sample_id
        assert row["status"] == "accepted"
        assert len(row["metrics"]) == 1
        assert row["metrics"][0]["value"] == 1.0


class TestDefect3aTargetKindArray:
    async def test_target_kind_json_array_membership(self, tmp_path):
        """定义 target_kind 持久化为 JSON 数组 -> 对账按成员关系归类。

        旧代码字符串相等比较（'["agent_run",...]' != 'agent_run'）->
        空预期集 -> 静默 verified，本测试复现该缺陷。"""
        ledger = RealLedger(tmp_path)
        key = await ledger.register_enabled(make_definition(
            "agent.answer_relevance",
            target_kind=("agent_run", "experiment_item")))
        submitted = await ledger.submit_sample(
            producer_event_id="agent-run:sess-1:r1",
            target=chat_target("sess-1:r1", "sess-1", "run-1"),
            definitions=(key,),
        )
        await ledger.save_identity(submitted.sample_id, "sess-1", "run-1")
        await ledger.finish_all_jobs({
            "agent.answer_relevance": {"value": 1.0, "sink": "langfuse",
                                       "sink_status": "verified",
                                       "external_id": "lf-1"},
        })
        await ledger.save_counters()
        raw = rec.read_ledger(ledger.store.path)
        # 存储列确为 JSON 数组文本（v9 多值列），读取门面解析为成员集合。
        with sqlite3.connect(ledger.store.path) as conn:
            column = conn.execute(
                "SELECT target_kind FROM evaluation_definitions"
            ).fetchone()[0]
        assert json.loads(column) == ["agent_run", "experiment_item"]
        kinds = raw["definitions"][0]["target_kind"]
        assert isinstance(kinds, (list, tuple))
        assert set(kinds) == {"agent_run", "experiment_item"}

        out = rec.classify_events([event()], raw)
        row = out["rows"][0]
        assert row["decision"] == "selected"
        # 定义被计为 chat 定义：预期指标存在且有值（空预期集已绝迹）。
        assert len(row["metrics"]) == 1
        assert row["metrics"][0]["value"] == 1.0
        assert row["status"] == "verified"
        assert rec.reconciliation_verdict(out["rows"])["passed"]


class TestDefect3cExpectedSinkCompleteness:
    async def test_langfuse_expected_but_absent_fails(self, tmp_path):
        """OTel accepted + Langfuse 预期但无投递行 -> FAIL。

        原缺陷：_export_status 只聚合已有投递行，Langfuse 沉默丢失
        （投递 worker 崩溃/未配置投递）时无失败行，验收误通过——正是
        本功能要抓的原始缺陷。"""
        ledger = RealLedger(tmp_path)
        key = await ledger.register_enabled(
            make_definition("agent.answer_relevance"))
        submitted = await ledger.submit_sample(
            producer_event_id="agent-run:sess-1:r1",
            target=chat_target("sess-1:r1", "sess-1", "run-1"),
            definitions=(key,),
        )
        await ledger.save_identity(submitted.sample_id, "sess-1", "run-1")
        await ledger.finish_all_jobs({
            "agent.answer_relevance": {"value": 1.0, "sink": "otel",
                                       "sink_status": "accepted"},
        })
        await ledger.save_counters()
        raw = rec.read_ledger(ledger.store.path)

        out = rec.classify_events(
            [event()], raw, expected_sinks=frozenset({"otel", "langfuse"}))
        row = out["rows"][0]
        metric = row["metrics"][0]
        # 逐 sink 状态列：otel 已受理，langfuse 无任何投递行 = missing。
        assert metric["sink_statuses"] == {"otel": "accepted",
                                           "langfuse": "missing"}
        assert metric["export_status"] == "missing"
        assert row["status"] == "missing"
        assert row["status"] in rec.ACCEPTANCE_FAIL_STATUSES
        assert not rec.reconciliation_verdict(out["rows"])["passed"]

        # 报告行展示逐 sink 明细（聚合不掩码缺失 sink）。
        report = rec.report_rows(
            out["rows"], rec.compute_score_summary(out["rows"]),
            verdict=rec.reconciliation_verdict(out["rows"]))
        assert report[0]["result"] == "FAIL"
        assert "langfuse=missing" in report[0]["reason"]
        assert "otel=accepted" in report[0]["reason"]

    async def test_both_sinks_accepted_langfuse_waits_readback(
            self, tmp_path):
        """OTel accepted + Langfuse accepted = 等待回读（pending，非终态）。

        langfuse 有回读核验（生产契约 supports_readback），accepted 是
        已受理等待回读，对账层不按通过收敛；otel 无回读，accepted 即
        投递成功终态。"""
        ledger = RealLedger(tmp_path)
        key = await ledger.register_enabled(
            make_definition("agent.answer_relevance"))
        submitted = await ledger.submit_sample(
            producer_event_id="agent-run:sess-1:r1",
            target=chat_target("sess-1:r1", "sess-1", "run-1"),
            definitions=(key,),
        )
        await ledger.save_identity(submitted.sample_id, "sess-1", "run-1")
        await ledger.finish_all_jobs({
            "agent.answer_relevance": {"value": 1.0, "sink": "otel",
                                       "sink_status": "accepted"},
        })
        # langfuse 投递行已受理（尚未回读 verified）经账本补写（UNIQUE
        # result_id+sink+projection_version；created_at/updated_at 非空）。
        with sqlite3.connect(ledger.store.path) as conn:
            result_id = conn.execute(
                "SELECT result_id FROM evaluation_results").fetchone()[0]
            conn.execute(
                "INSERT INTO evaluation_deliveries (delivery_id, result_id,"
                " sink, projection_version, external_id, status, created_at,"
                " updated_at) VALUES ('d-lf', ?, 'langfuse', 'v1', 'lf-1',"
                " 'accepted', '2026-12-17T00:00:02+00:00',"
                " '2026-12-17T00:00:02+00:00')",
                (result_id,))
        raw = rec.read_ledger(ledger.store.path)
        await ledger.save_counters()
        raw = rec.read_ledger(ledger.store.path)
        out = rec.classify_events(
            [event()], raw, expected_sinks=frozenset({"otel", "langfuse"}))
        row = out["rows"][0]
        assert row["metrics"][0]["sink_statuses"] == {
            "otel": "accepted", "langfuse": "pending"}
        assert row["status"] == "pending"
        assert not rec.is_converged(out["rows"])


class TestDefect2TaskTerminalMatching:
    async def test_multi_task_same_session_matched_by_task_link(
            self, tmp_path):
        """多任务同会话：终态快照按 task_id<->subject_id 精确匹配。

        终态快照写入契约：kind=agent_run + subject_id=task:{task_id}。
        旧代码按 (session, kind='session', 序数 0) 匹配 -> 永不命中
        （生产无 kind=session 样本）-> 全部"终态快照样本缺失"挂 pending
        等待超时；即便存在旧式样本也会把首个样本配给所有任务。"""
        ledger = RealLedger(tmp_path)
        task_key = await ledger.register_enabled(
            make_definition("agent.task_success", output_type="boolean"))
        chat_key = await ledger.register_enabled(
            make_definition("agent.answer_relevance"))
        for ordinal, task_id in enumerate(("t1", "t2")):
            await ledger.store.upsert_task_link({
                "task_id": task_id, "status": "closed", "selected": True,
                "policy_version": "capture-sampling-v1",
                "origin_session_id": "sess-1", "service": "n-agent",
                "source": "capture",
            })
            submitted = await ledger.submit_sample(
                producer_event_id=f"task-terminal:{task_id}:1",
                target=task_terminal_target(task_id, "sess-1"),
                definitions=(task_key,),
                captured_at=f"2026-12-17T00:00:0{ordinal + 1}+00:00",
            )
            await ledger.save_identity(submitted.sample_id, "sess-1",
                                       f"run-{task_id}")
        # 每回合的普通聊天样本（消息部分预期），与终态快照同会话。
        for ordinal, message in enumerate(("m1", "m2")):
            chat = await ledger.submit_sample(
                producer_event_id=f"agent-run:sess-1:{message}",
                target=chat_target(f"sess-1:{message}", "sess-1",
                                   f"run-chat-{message}"),
                definitions=(chat_key,),
            )
            await ledger.save_identity(chat.sample_id, "sess-1",
                                       f"run-chat-{message}")
        await ledger.finish_all_jobs({
            "agent.task_success": {"value": 1.0, "sink": "otel",
                                   "sink_status": "accepted"},
            "agent.answer_relevance": {"value": 1.0, "sink": "otel",
                                       "sink_status": "accepted"},
        })
        await ledger.save_counters()
        raw = rec.read_ledger(ledger.store.path)

        events = [event(message="m1", task="t1"),
                  event(message="m2", task="t2")]
        out = rec.classify_events(events, raw)
        task_rows = {r["task_id"]: r for r in out["rows"]
                     if r["kind"] == "task"}
        assert set(task_rows) == {"t1", "t2"}
        by_subject = {s["subject_id"]: s["sample_id"]
                      for s in raw["samples"]}
        for task_id in ("t1", "t2"):
            row = task_rows[task_id]
            # 逐 task 精确匹配：每个任务终态快照对号入座，不取首个。
            assert row["sample_id"] == by_subject[f"task:{task_id}"]
            assert row["status"] == "accepted"
            assert len(row["metrics"]) == 1
            assert row["metrics"][0]["value"] == 1.0
        assert rec.reconciliation_verdict(out["rows"] + out["orphans"])[
            "passed"]

    async def test_terminal_sample_not_consumed_as_chat_sample(
            self, tmp_path):
        """终态快照样本（subject_id=task: 前缀）不参与 chat 序数匹配。"""
        ledger = RealLedger(tmp_path)
        task_key = await ledger.register_enabled(
            make_definition("agent.task_success", output_type="boolean"))
        await ledger.store.upsert_task_link({
            "task_id": "t1", "status": "closed", "selected": True,
            "policy_version": "", "origin_session_id": "sess-1",
            "service": "n-agent", "source": "capture",
        })
        chat = await ledger.submit_sample(
            producer_event_id="agent-run:sess-1:m1",
            target=chat_target("sess-1:m1", "sess-1", "run-chat"),
        )
        await ledger.save_identity(chat.sample_id, "sess-1", "run-chat")
        terminal = await ledger.submit_sample(
            producer_event_id="task-terminal:t1:1",
            target=task_terminal_target("t1", "sess-1"),
            definitions=(task_key,),
        )
        await ledger.save_identity(terminal.sample_id, "sess-1", "run-t1")
        await ledger.finish_all_jobs({
            "agent.task_success": {"value": 1.0, "sink": "otel",
                                   "sink_status": "accepted"},
        })
        await ledger.save_counters()
        raw = rec.read_ledger(ledger.store.path)
        out = rec.classify_events([event(message="m1", task="t1")], raw)
        rows = {r["kind"]: r for r in out["rows"]}
        # 消息行匹配聊天样本；任务行匹配终态快照，互不串位。
        assert rows["message"]["sample_id"] == chat.sample_id
        assert rows["task"]["sample_id"] == terminal.sample_id


class TestDefect3bEmptyExpectedMetrics:
    async def test_no_agent_run_definitions_is_config_anomaly(self, tmp_path):
        """空预期指标集（定义全为其他 target_kind）-> config_anomaly。

        旧代码 contributions 空 -> `or "verified"` 静默通过，本测试
        复现该缺陷：配置异常必须显式验收失败。"""
        ledger = RealLedger(tmp_path)
        await ledger.register_enabled(make_definition(
            "kb.recall_at_5", target_kind=("retrieval",)))
        submitted = await ledger.submit_sample(
            producer_event_id="agent-run:sess-1:r1",
            target=chat_target("sess-1:r1", "sess-1", "run-1"),
        )
        await ledger.save_identity(submitted.sample_id, "sess-1", "run-1")
        await ledger.save_counters()
        raw = rec.read_ledger(ledger.store.path)
        assert raw["definitions"]
        out = rec.classify_events([event()], raw)
        row = out["rows"][0]
        assert row["decision"] == "selected"
        assert row["status"] == "config_anomaly"
        assert row["status"] in rec.ACCEPTANCE_FAIL_STATUSES
        assert "config_anomaly" in rec.RECON_STATUSES
        verdict = rec.reconciliation_verdict(out["rows"])
        assert not verdict["passed"]
        report = rec.report_rows(
            out["rows"], rec.compute_score_summary(out["rows"]),
            verdict=verdict)
        assert report[0]["result"] == "FAIL"


class TestExpectedSinksFromEnv:
    """预期 sink 集部署检测（镜像组合根装配语义，宿主单测无 env -> 空集）。"""

    def test_empty_env_expects_nothing(self):
        assert rec.expected_sinks_from_env({}) == set()

    def test_otel_enabled_flag(self):
        env = {"N_AGENT_OTEL_ENABLED": "true"}
        assert rec.expected_sinks_from_env(env) == {"otel"}
        assert rec.expected_sinks_from_env(
            {"N_AGENT_OTEL_ENABLED": "false"}) == set()

    def test_otel_enabled_bool_variants_match_pydantic(self):
        """镜像 pydantic v2 bool 解析接受的全部真值（大小写不敏感）。

        漏检方向回归：旧 _env_flag 只认 1/true/yes/on，生产启用而镜像
        不预期 -> 缺失 sink 漏检（fail 向 silence）。"""
        for variant in ("1", "true", "t", "yes", "y", "on",
                        "TRUE", "Y", "T", "Yes", "ON"):
            assert rec.expected_sinks_from_env(
                {"N_AGENT_OTEL_ENABLED": variant}) == {"otel"}, variant
        # pydantic v2 拒绝的字符串（部署启动即 ValidationError，E2E 不会
        # 运行）镜像一律不预期：不 strip、不猜测。
        for invalid in ("", "  ", " enabled", "enabled "):
            assert rec.expected_sinks_from_env(
                {"N_AGENT_OTEL_ENABLED": invalid}) == set(), repr(invalid)

    def test_langfuse_requires_all_four_fields(self):
        base = {
            "N_AGENT_EVALUATION_LANGFUSE_BASE_URL": "http://lf:3000",
            "N_AGENT_EVALUATION_LANGFUSE_PUBLIC_KEY": "pk",
            "N_AGENT_EVALUATION_LANGFUSE_SECRET_KEY": "sk",
            "N_AGENT_EVALUATION_LANGFUSE_PROJECT": "proj",
        }
        assert rec.expected_sinks_from_env(base) == {"langfuse"}
        assert rec.expected_sinks_from_env(
            {**base, "N_AGENT_OTEL_ENABLED": "1"}) == {"otel", "langfuse"}
        # 任一字段缺失 -> sink 禁用，不预期（部署关闭不误报）。
        partial = dict(base)
        del partial["N_AGENT_EVALUATION_LANGFUSE_PROJECT"]
        assert rec.expected_sinks_from_env(partial) == set()
        blank = dict(base)
        blank["N_AGENT_EVALUATION_LANGFUSE_SECRET_KEY"] = ""
        assert rec.expected_sinks_from_env(blank) == set()

    def test_langfuse_whitespace_field_matches_production_truthiness(self):
        """就绪判定对齐生产 _langfuse_sink_settings_ready 原始字符串判空。

        漏检方向回归：旧镜像 strip 后判空，仅空白值时生产视为就绪
        （非空字符串 truthy）而镜像不预期 -> 缺失 sink 漏检。"""
        base = {
            "N_AGENT_EVALUATION_LANGFUSE_BASE_URL": "http://lf:3000",
            "N_AGENT_EVALUATION_LANGFUSE_PUBLIC_KEY": "pk",
            "N_AGENT_EVALUATION_LANGFUSE_SECRET_KEY": "sk",
            "N_AGENT_EVALUATION_LANGFUSE_PROJECT": "proj",
        }
        for field in ("N_AGENT_EVALUATION_LANGFUSE_BASE_URL",
                      "N_AGENT_EVALUATION_LANGFUSE_PUBLIC_KEY",
                      "N_AGENT_EVALUATION_LANGFUSE_SECRET_KEY",
                      "N_AGENT_EVALUATION_LANGFUSE_PROJECT"):
            spaced = dict(base)
            spaced[field] = "   "
            assert rec.expected_sinks_from_env(spaced) == {"langfuse"}, field

    def test_runner_reconcile_uses_env_expected_sinks(self):
        # reconcile_evaluation 默认从部署环境推导预期 sink 集（容器内
        # docker exec 继承服务 env）；显式传参可覆盖。
        runner = _load("e2e_conversations_runner_recon_env",
                       REPO_ROOT / "tests" / "e2e" / "conversations_runner.py")
        assert runner.reconcile_evaluation.__kwdefaults__.get(
            "expected_sinks") is None
        assert "expected_sinks" in runner.reconcile_evaluation.__code__.co_varnames

# app.application.evaluation_worker 适用性消费用例测试（plan-261216 T3 S2）。
#
# 覆盖 plan T3 S2 全部要点（spec-261216 准入与适用性 1）：
# - 快照 applicability={"agent.answer_relevance":"not_applicable"} + 启用
#   定义 -> 结果 skipped(SkipReason.not_applicable)、job skipped、不调用
#   Judge、无预算 reserve、不投数值；
# - unknown（字符串与 Mapping + detail 子码）-> skipped(evidence_missing)，
#   detail_code 一路写入结果行；
# - 块缺失 + 旧定义 -> 行为与今日完全一致（回归保护：evaluator 正常执行）；
# - 块缺失/缺条目 + 新定义 -> unknown -> skipped(evidence_missing)（绝不
#   推断 not_applicable，spec 1 旧快照重放规则）；
# - 冻结实验绕过适用性判定（实验原规则不变）；
# - applicable 判定正常执行；跳过路径 delivery 投影不携带数值。
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from uuid import uuid4

import pytest

from app.application.evaluation_service import (
    DefinitionKey,
    EvaluationService,
    SubmitSampleRequest,
)
from app.domain.evaluation.errors import EvaluationNotFoundError
from app.domain.evaluation.models import (
    EvaluatorDefinition,
    EvaluationTarget,
    EvidenceSnapshot,
)
from app.domain.evaluation.state import SkipReason
from app.application.evaluation_worker import EvaluationWorker
from app.infrastructure.evaluation.store import SQLiteEvaluationStore

_UTC = timezone.utc


@pytest.fixture
def store(tmp_path):
    return SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))


@pytest.fixture
def service(store):
    return EvaluationService(store, enabled=True)


class FakeEvidenceStore:
    """内存 EvidenceStore fake：按 ref 存取 EvidenceSnapshot。"""

    def __init__(self):
        self._snapshots: dict[str, EvidenceSnapshot] = {}

    def put(self, ref: str, snapshot: EvidenceSnapshot) -> str:
        self._snapshots[ref] = snapshot
        return ref

    async def load_snapshot(self, snapshot_ref: str) -> EvidenceSnapshot:
        try:
            return self._snapshots[snapshot_ref]
        except KeyError:
            raise EvaluationNotFoundError(
                f"snapshot not found: {snapshot_ref}"
            ) from None


class FakeEvaluator:
    """Evaluator fake：成功返回固定分值；记录每次调用（skip 路径必须零调用）。"""

    def __init__(self):
        self.calls: list[dict[str, Any]] = []

    async def evaluate(self, definition, snapshot, **kwargs) -> Mapping[str, Any]:
        self.calls.append({"definition": definition, "snapshot": snapshot})
        return {
            "value": 0.9,
            "model": "judge-x",
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            "cost_usd": "0.0200",
            "explanation": "fine",
        }


class BudgetSpyStore:
    """store 代理：统计 reserve_daily_budget 调用次数，其余委托内部 store。"""

    def __init__(self, inner):
        self._inner = inner
        self.reserve_calls = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def reserve_daily_budget(self, *args, **kwargs):
        self.reserve_calls += 1
        return await self._inner.reserve_daily_budget(*args, **kwargs)


def make_relevance_definition(version: str) -> EvaluatorDefinition:
    """agent.answer_relevance llm_judge 定义（v4 为 T3 消费适用性的版本）。"""
    return EvaluatorDefinition(
        definition_id="agent.answer_relevance",
        version=version,
        metric_name="agent.answer_relevance",
        target_kind=("agent_run",),
        method="llm_judge",
        required_fields=("request", "answer"),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=None,
        direction="higher_is_better",
        material_hash={},
        judge_model="judge-model-x",
        judge_params={"temperature": 0},
        timeout_seconds=60,
        budget=None,
        ci_admissible=False,
    )


def make_task_success_definition(version: str) -> EvaluatorDefinition:
    """agent.task_success deterministic 定义（v2 为 T3 消费适用性的版本）。"""
    return EvaluatorDefinition(
        definition_id="agent.task_success",
        version=version,
        metric_name="agent.task_success",
        target_kind=("agent_run",),
        method="deterministic",
        required_fields=(),
        evidence_policy="snapshot",
        output_type="boolean",
        range_or_categories=None,
        direction="higher_is_better",
        material_hash={},
        judge_model=None,
        judge_params={},
        timeout_seconds=30,
        budget=None,
        ci_admissible=False,
    )


def make_worker(store, evaluator, *, evidence_store, **overrides):
    defaults: dict[str, Any] = dict(
        claimant="test-worker",
        lease_seconds=30,
        heartbeat_interval_seconds=None,
        poll_interval_seconds=0.01,
        job_total_deadline_seconds=180.0,
        retry_backoff_seconds=0.0,
    )
    defaults.update(overrides)
    return EvaluationWorker(
        store,
        evaluator=evaluator,
        evidence_store=evidence_store,
        **defaults,
    )


async def create_job(
    store,
    service,
    definition: EvaluatorDefinition,
    *,
    content: Mapping[str, Any],
    evidence: FakeEvidenceStore,
    experiment_id: str | None = None,
) -> str:
    """注册定义并提交一个展开 job 的样本（附真实哈希的快照），返回 job_id。"""
    await service.register_definition(definition)
    snapshot = EvidenceSnapshot(
        content=dict(content),
        redaction_version="redaction.v1",
    )
    snapshot_ref = evidence.put(f"snapshots/{uuid4().hex}", snapshot)
    subject_id = f"subject-{uuid4().hex[:6]}"
    target = EvaluationTarget(
        service="n-agent",
        kind="agent_run",
        subject_id=subject_id,
        subject_revision="rev-1",
    )
    outcome = await service.submit_sample(
        SubmitSampleRequest(
            producer_event_id=f"evt-{uuid4().hex[:12]}",
            service="n-agent",
            target=target,
            snapshot_ref=snapshot_ref,
            snapshot_hash=snapshot.content_sha256,
            definitions=(
                DefinitionKey(definition.definition_id, definition.version),
            ),
            experiment_id=experiment_id,
            mode="execute",
        )
    )
    assert len(outcome.job_ids) == 1
    return outcome.job_ids[0]


async def result_for_job(store, job_id: str) -> Mapping[str, Any] | None:
    rows = await store.list_current_results(limit=1000)
    matches = [r for r in rows if r["job_id"] == job_id]
    return matches[0] if matches else None


async def wait_for_terminal(store, job_id: str, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    terminal = {"succeeded", "skipped", "error", "cancelled"}
    while loop.time() < deadline:
        row = await store.get_job(job_id)
        if row["status"] in terminal:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("job did not reach terminal state in time")


# ---------------------------------------------------------------------------
# worker 消费
# ---------------------------------------------------------------------------


class TestWorkerApplicabilityConsumption:
    async def test_not_applicable_skips_without_judge_or_budget(
        self, store, service,
    ):
        evidence = FakeEvidenceStore()
        definition = make_relevance_definition("v4")
        job_id = await create_job(
            store, service, definition,
            content={
                "request": "q",
                "answer": "a",
                "applicability": {"agent.answer_relevance": "not_applicable"},
            },
            evidence=evidence,
        )
        spy = BudgetSpyStore(store)
        evaluator = FakeEvaluator()
        worker = make_worker(
            spy, evaluator, evidence_store=evidence,
            daily_call_ceiling=100,
        )
        assert await worker.run_once() == job_id
        await wait_for_terminal(store, job_id)
        job = await store.get_job(job_id)
        assert job["status"] == "skipped"
        result = await result_for_job(store, job_id)
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "not_applicable"
        assert result["typed_value"] is None
        # 不调用 Judge、无预算 reserve
        assert evaluator.calls == []
        assert spy.reserve_calls == 0

    async def test_unknown_string_skips_evidence_missing(self, store, service):
        evidence = FakeEvidenceStore()
        definition = make_relevance_definition("v4")
        job_id = await create_job(
            store, service, definition,
            content={
                "request": "q",
                "answer": "a",
                "applicability": {"agent.answer_relevance": "unknown"},
            },
            evidence=evidence,
        )
        evaluator = FakeEvaluator()
        worker = make_worker(store, evaluator, evidence_store=evidence)
        await worker.run_once()
        await wait_for_terminal(store, job_id)
        job = await store.get_job(job_id)
        assert job["status"] == "skipped"
        result = await result_for_job(store, job_id)
        assert result["skip_reason"] == "evidence_missing"
        assert result["detail_code"] is None
        assert evaluator.calls == []

    async def test_unknown_with_detail_code_written_to_result_row(
        self, store, service,
    ):
        evidence = FakeEvidenceStore()
        definition = make_task_success_definition("v2")
        job_id = await create_job(
            store, service, definition,
            content={
                "applicability": {
                    "agent.task_success": {
                        "applicability": "unknown",
                        "detail": "retrieval_lost",
                    },
                },
            },
            evidence=evidence,
        )
        evaluator = FakeEvaluator()
        worker = make_worker(store, evaluator, evidence_store=evidence)
        await worker.run_once()
        await wait_for_terminal(store, job_id)
        job = await store.get_job(job_id)
        assert job["status"] == "skipped"
        result = await result_for_job(store, job_id)
        assert result["skip_reason"] == "evidence_missing"
        assert result["detail_code"] == "retrieval_lost"
        assert evaluator.calls == []

    def test_out_of_vocab_detail_dropped_not_error(self):
        """词表外 detail 不落结果行、不报错（_clean_detail 兜底契约：
        快照构造期已校验 detail 码，此处针对绕过构造校验的来源防御——
        未知码按 None 丢弃，绝不抛错，skip_reason 语义不变）。"""
        worker = make_worker(
            store=None, evaluator=FakeEvaluator(),
            evidence_store=FakeEvidenceStore(),
        )
        definition = make_task_success_definition("v2")

        class _StubSnapshot:
            content = {
                "applicability": {
                    "agent.task_success": {
                        "applicability": "unknown",
                        "detail": "made_up_code",
                    },
                },
            }

        # EvaluationWorker 构造要求 store 协议；_applicability_skip 不触
        # 达 store，直接以 None 占位验证纯判定逻辑
        skip = worker._applicability_skip(
            {"job_id": "j", "lease_token": "t"}, definition, _StubSnapshot(),
        )
        assert skip == (SkipReason.evidence_missing, None)
        assert EvaluationWorker._clean_detail("made_up_code") is None
        assert EvaluationWorker._clean_detail("retrieval_lost") == "retrieval_lost"
        assert EvaluationWorker._clean_detail(None) is None
        assert EvaluationWorker._clean_detail(42) is None

    async def test_missing_block_old_definition_unchanged(self, store, service):
        """块缺失 + 旧定义：行为与今日完全一致（回归保护）。"""
        evidence = FakeEvidenceStore()
        definition = make_relevance_definition("v1")
        job_id = await create_job(
            store, service, definition,
            content={"request": "q", "answer": "a"},
            evidence=evidence,
        )
        evaluator = FakeEvaluator()
        worker = make_worker(store, evaluator, evidence_store=evidence)
        await worker.run_once()
        await wait_for_terminal(store, job_id)
        job = await store.get_job(job_id)
        assert job["status"] == "succeeded"
        result = await result_for_job(store, job_id)
        assert result["status"] == "value"
        assert result["typed_value"] == 0.9
        assert len(evaluator.calls) == 1

    async def test_missing_block_new_definition_unknown_not_applicable(
        self, store, service,
    ):
        """新定义重放旧快照（缺 applicability 判定）：unknown ->
        skipped(evidence_missing)，绝不推断 not_applicable。"""
        evidence = FakeEvidenceStore()
        definition = make_relevance_definition("v4")
        job_id = await create_job(
            store, service, definition,
            content={"request": "q", "answer": "a"},
            evidence=evidence,
        )
        spy = BudgetSpyStore(store)
        evaluator = FakeEvaluator()
        worker = make_worker(
            spy, evaluator, evidence_store=evidence,
            daily_call_ceiling=100,
        )
        await worker.run_once()
        await wait_for_terminal(store, job_id)
        job = await store.get_job(job_id)
        assert job["status"] == "skipped"
        result = await result_for_job(store, job_id)
        assert result["skip_reason"] == "evidence_missing"
        assert evaluator.calls == []
        assert spy.reserve_calls == 0

    async def test_missing_entry_with_block_new_definition_unknown(
        self, store, service,
    ):
        """块存在但缺本定义条目 + 新定义：同样按 unknown 处理。"""
        evidence = FakeEvidenceStore()
        definition = make_relevance_definition("v4")
        job_id = await create_job(
            store, service, definition,
            content={
                "request": "q",
                "answer": "a",
                "applicability": {"agent.task_success": "not_applicable"},
            },
            evidence=evidence,
        )
        evaluator = FakeEvaluator()
        worker = make_worker(store, evaluator, evidence_store=evidence)
        await worker.run_once()
        await wait_for_terminal(store, job_id)
        result = await result_for_job(store, job_id)
        assert result["skip_reason"] == "evidence_missing"
        assert evaluator.calls == []

    async def test_frozen_experiment_bypasses_applicability(self, store, service):
        """冻结实验：旧规则不变，即使快照携带 not_applicable 也照常评审。"""
        evidence = FakeEvidenceStore()
        definition = make_relevance_definition("v4")
        job_id = await create_job(
            store, service, definition,
            content={
                "request": "q",
                "answer": "a",
                "applicability": {"agent.answer_relevance": "not_applicable"},
            },
            evidence=evidence,
            experiment_id="exp-1",
        )
        evaluator = FakeEvaluator()
        worker = make_worker(store, evaluator, evidence_store=evidence)
        await worker.run_once()
        await wait_for_terminal(store, job_id)
        job = await store.get_job(job_id)
        assert job["status"] == "succeeded"
        assert len(evaluator.calls) == 1

    async def test_applicable_verdict_proceeds_normally(self, store, service):
        evidence = FakeEvidenceStore()
        definition = make_relevance_definition("v4")
        job_id = await create_job(
            store, service, definition,
            content={
                "request": "q",
                "answer": "a",
                "applicability": {"agent.answer_relevance": "applicable"},
            },
            evidence=evidence,
        )
        evaluator = FakeEvaluator()
        worker = make_worker(store, evaluator, evidence_store=evidence)
        await worker.run_once()
        await wait_for_terminal(store, job_id)
        job = await store.get_job(job_id)
        assert job["status"] == "succeeded"
        assert len(evaluator.calls) == 1

    async def test_skip_delivery_posts_no_numeric_value(self, store, service):
        """跳过路径：delivery 投影不投数值（typed_value None）。"""
        evidence = FakeEvidenceStore()
        definition = make_relevance_definition("v4")
        job_id = await create_job(
            store, service, definition,
            content={
                "request": "q",
                "answer": "a",
                "applicability": {"agent.answer_relevance": "not_applicable"},
            },
            evidence=evidence,
        )
        evaluator = FakeEvaluator()
        worker = make_worker(
            store, evaluator, evidence_store=evidence,
            sinks=[{"sink": "langfuse", "projection_version": "p.v1"}],
        )
        await worker.run_once()
        await wait_for_terminal(store, job_id)
        result = await result_for_job(store, job_id)
        deliveries = await store.list_deliveries(result["result_id"])
        assert deliveries, "skip path must still create delivery rows"
        for delivery in deliveries:
            # 投递登记为 pending；payload 只存哈希（数值经结果行承载）——
            # 跳过路径不投数值由结果行 typed_value/passed 均为 None 验证
            assert delivery["status"] == "pending"
            assert delivery["payload_hash"]
        assert result["typed_value"] is None
        assert result["passed"] is None

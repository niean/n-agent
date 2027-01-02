# app.application.evaluation_service 用例测试（plan T5）。
#
# S1 失败测试：注入真实 T3 SQLiteEvaluationStore（tmp DB）+ 容量探针 fake。
# 覆盖 plan T5 S1 全部要点与第三评审补充：
# - submit_sample：producer_event_id 幂等 / 冲突 409 / 容量满 / evidence_targets
# - KB metric 固定去重键；捕获与 producer 重复到达只生成一个 job；
#   同 Trace 多个 retrieval 分别保留
# - submit_feedback：actor 来自注入可信上下文；expected_revision CAS（含并发）；
#   新 revision 新 feedback_id/result_id + supersedes_id；human result；
#   反馈请求幂等键（同 key 同 payload 复用 / 异 payload 冲突）
# - feedback.helpful 人评定义注册；未反馈不计 false（无提交即无结果行）
# - retry_delivery：仅重试指定 (sink, result_id)；不改 payload、不新建 job
# - 查询：results cursor 分页 + target/definition/experiment/status 过滤；
#   result 详情含 attempts/evidence 摘要
# - start_experiment：只冻结并持久化请求（jobs 展开属 T13，sample 存在前禁止建 job）
# - cancel 用例；disable 短路（submit_* 抛 EvaluationDisabledError）
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.application.evaluation_service import (
    DefinitionKey,
    EvaluationCapacityError,
    EvaluationCapacityUsage,
    EvaluationDisabledError,
    EvaluationRevisionConflictError,
    EvaluationService,
    PRODUCER_HEARTBEAT_STALE_SECONDS,
    ProducerStateResult,
    StartExperimentRequest,
    SubmitFeedbackRequest,
    SubmitSampleRequest,
    definition_from_mapping,
    definition_to_mapping,
    job_idempotency_key,
)
from app.domain.evaluation.errors import (
    EvaluationConflictError,
    EvaluationNotFoundError,
    EvaluationStaleSequenceError,
)
from app.domain.evaluation.models import (
    EvaluatorDefinition,
    EvaluationTarget,
    EvaluationValidationError,
    canonical_json_bytes,
    material_digest,
)
from app.application.evaluation_source_projection import SOURCE_PROJECTION_VERSION
from app.infrastructure.evaluation.store import SQLiteEvaluationStore


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    return SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))


class FakeCapacityProbe:
    """容量探针 fake：返回注入的用量快照。"""

    def __init__(self, pending_jobs: int = 0, evidence_bytes: int = 0):
        self.usage = EvaluationCapacityUsage(
            pending_jobs=pending_jobs, evidence_bytes=evidence_bytes
        )
        self.calls = 0

    async def __call__(self) -> EvaluationCapacityUsage:
        self.calls += 1
        return self.usage


def make_target(
    *,
    service: str = "n-kb",
    kind: str = "retrieval",
    subject_id: str = "ret-1",
    subject_revision: str = "rev-1",
    retrieval_id: str | None = "ret-1",
    trace_id: str | None = None,
) -> EvaluationTarget:
    return EvaluationTarget(
        service=service,
        kind=kind,
        subject_id=subject_id,
        subject_revision=subject_revision,
        retrieval_id=retrieval_id,
        trace_id=trace_id,
    )


def make_sample_request(**overrides) -> SubmitSampleRequest:
    defaults = dict(
        producer_event_id="evt-1",
        service="n-kb",
        target=make_target(),
        evidence_targets=(
            {
                "source_service": "n-kb",
                "subject_kind": "document",
                "subject_id": "doc-1",
                "subject_revision": "dr-7",
            },
        ),
        snapshot_ref="snapshots/abc.json",
        snapshot_hash="a" * 64,
        schema_version="evaluation.sample.v1",
        captured_at="2026-11-10T00:00:00+00:00",
        # 默认仅登记样本；需要展开 job 的用例显式传入并先注册定义
        definitions=(),
    )
    defaults.update(overrides)
    return SubmitSampleRequest(**defaults)


def make_feedback_request(**overrides) -> SubmitFeedbackRequest:
    defaults = dict(
        target=make_target(
            service="n-agent",
            kind="agent_run",
            subject_id="run-1",
            retrieval_id=None,
        ),
        definition_id="feedback.helpful",
        definition_version="v1",
        value=True,
        comment_ref=None,
        request_key=None,
        expected_revision=None,
    )
    defaults.update(overrides)
    return SubmitFeedbackRequest(**defaults)


def make_definition(definition_id: str, version: str = "v1"):
    return EvaluatorDefinition(
        definition_id=definition_id,
        version=version,
        metric_name=definition_id,
        target_kind=("retrieval",),
        method="deterministic",
        required_fields=(),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=(0.0, 1.0),
        direction="higher_is_better",
        material_hash={},
        judge_model=None,
        judge_params={},
        timeout_seconds=30,
        budget=None,
        ci_admissible=False,
    )


def _expected_job_key(*parts: str) -> str:
    """去重键长度前缀格式的测试锚点（与 job_idempotency_key 同构）。"""
    return "evaljob:v1:" + "".join(f"{len(p)}:{p}" for p in parts)


def make_service(store, *, enabled: bool = True, probe=None, **kwargs):
    return EvaluationService(
        store,
        enabled=enabled,
        capacity_usage_provider=probe,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# submit_sample
# ---------------------------------------------------------------------------


class TestSubmitSample:
    async def test_persists_sample_with_evidence_targets(self, store):
        service = make_service(store)
        outcome = await service.submit_sample(make_sample_request())

        assert outcome.sample_id
        sample = await store.load_sample(outcome.sample_id)
        assert sample["producer_event_id"] == "evt-1"
        assert sample["service"] == "n-kb"
        assert sample["target"]["kind"] == "retrieval"
        assert sample["snapshot_ref"] == "snapshots/abc.json"
        # 样本落库同时写 evidence_targets 反向索引
        ids = await store.list_sample_ids_by_subject("n-kb", "document", "doc-1", "dr-7")
        assert ids == [outcome.sample_id]

    async def test_idempotent_same_hash_reuses_sample_id_and_jobs(self, store):
        service = make_service(store)
        first = await service.submit_sample(make_sample_request())
        replay = await service.submit_sample(make_sample_request())

        assert replay.sample_id == first.sample_id
        assert replay.job_ids == first.job_ids

    async def test_same_event_different_hash_conflicts_409(self, store):
        service = make_service(store)
        await service.submit_sample(make_sample_request())
        with pytest.raises(EvaluationConflictError):
            await service.submit_sample(
                make_sample_request(captured_at="2026-11-11T00:00:00+00:00")
            )

    async def test_capacity_jobs_full_rejected(self, store):
        probe = FakeCapacityProbe(pending_jobs=10000)
        service = make_service(store, probe=probe, max_pending_jobs=10000)
        with pytest.raises(EvaluationCapacityError):
            await service.submit_sample(make_sample_request())
        assert probe.calls == 1

    async def test_capacity_evidence_full_rejected(self, store):
        probe = FakeCapacityProbe(evidence_bytes=256 * 1024 * 1024)
        service = make_service(store, probe=probe, max_evidence_bytes=256 * 1024 * 1024)
        with pytest.raises(EvaluationCapacityError):
            await service.submit_sample(make_sample_request())

    async def test_creates_jobs_with_fixed_dedup_key(self, store):
        await store.save_definition({
            "definition_id": "kb.context_relevance",
            "version": "v1",
            "metric_name": "kb.context_relevance",
            "target_kind": "retrieval",
        })
        service = make_service(store)
        outcome = await service.submit_sample(
            make_sample_request(
                definitions=(DefinitionKey("kb.context_relevance", "v1"),)
            )
        )

        assert len(outcome.job_ids) == 1
        job = await store.get_job(outcome.job_ids[0])
        # 固定去重键：service+retrieval_id+definition_id+definition_version
        # +mode+experiment_id(线上空)+replicate，长度前缀复合防碰撞
        assert job["idempotency_key"] == _expected_job_key(
            "n-kb", "ret-1", "kb.context_relevance", "v1", "online", "", "0"
        )
        assert job["status"] == "queued"
        assert job["sample_id"] == outcome.sample_id
        assert job["requested_by"] == "n-kb"
        assert job["experiment_id"] is None

    def test_dedup_key_collision_proof(self):
        # 分量内出现分隔符不得产生跨分量歧义（旧的 ':' 直拼会碰撞）
        first = job_idempotency_key(
            service="s", event_coordinate="a:b", definition_id="c",
            definition_version="v", mode="m", experiment_id=None, replicate=0,
        )
        second = job_idempotency_key(
            service="s", event_coordinate="a", definition_id="b:c",
            definition_version="v", mode="m", experiment_id=None, replicate=0,
        )
        assert first.startswith("evaljob:v1:")
        assert first != second

    async def test_experiment_sample_job_uses_mode_and_experiment_in_key(self, store):
        await store.save_definition({
            "definition_id": "kb.context_relevance",
            "version": "v1",
            "metric_name": "kb.context_relevance",
            "target_kind": "retrieval",
        })
        service = make_service(store)
        outcome = await service.submit_sample(
            make_sample_request(
                definitions=(DefinitionKey("kb.context_relevance", "v1"),),
                experiment_id="exp-9",
                mode="replay",
                replicate=2,
            )
        )
        job = await store.get_job(outcome.job_ids[0])
        assert job["idempotency_key"] == _expected_job_key(
            "n-kb", "ret-1", "kb.context_relevance", "v1", "replay", "exp-9", "2"
        )
        assert job["experiment_id"] == "exp-9"
        assert job["replicate"] == 2

    async def test_definitions_axis_changes_conflict(self, store):
        """同 event 不同作业展开意图（definitions）→ 409（同 ID 不同内容）。"""
        service = make_service(store)
        for definition_id in ("kb.context_relevance", "kb.recall_at_5"):
            await store.save_definition({
                "definition_id": definition_id,
                "version": "v1",
                "metric_name": definition_id,
                "target_kind": "retrieval",
            })
        await service.submit_sample(
            make_sample_request(
                definitions=(DefinitionKey("kb.context_relevance", "v1"),)
            )
        )
        with pytest.raises(EvaluationConflictError):
            await service.submit_sample(
                make_sample_request(
                    definitions=(DefinitionKey("kb.recall_at_5", "v1"),)
                )
            )

    async def test_duplicate_definition_keys_rejected(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationValidationError):
            await service.submit_sample(
                make_sample_request(
                    definitions=(
                        DefinitionKey("kb.context_relevance", "v1"),
                        DefinitionKey("kb.context_relevance", "v1"),
                    )
                )
            )

    async def test_duplicate_arrival_yields_single_job(self, store):
        """上下文捕获与 producer 重复到达：不同 producer_event_id、同一检索
        坐标 → 两个 sample 行、但只有一个对应 job（去重键幂等）。"""
        await store.save_definition({
            "definition_id": "kb.context_relevance",
            "version": "v1",
            "metric_name": "kb.context_relevance",
            "target_kind": "retrieval",
        })
        service = make_service(store)
        capture = await service.submit_sample(
            make_sample_request(
                producer_event_id="evt-capture",
                definitions=(DefinitionKey("kb.context_relevance", "v1"),),
            )
        )
        producer = await service.submit_sample(
            make_sample_request(
                producer_event_id="evt-producer",
                definitions=(DefinitionKey("kb.context_relevance", "v1"),),
            )
        )

        assert capture.sample_id != producer.sample_id
        assert producer.job_ids == capture.job_ids
        jobs = await store.claim_next_job("probe-worker")
        second = await store.claim_next_job("probe-worker")
        assert jobs["job_id"] == capture.job_ids[0]
        assert second is None  # 只有一个 job

    async def test_multiple_retrievals_same_trace_separate_jobs(self, store):
        await store.save_definition({
            "definition_id": "kb.context_relevance",
            "version": "v1",
            "metric_name": "kb.context_relevance",
            "target_kind": "retrieval",
        })
        service = make_service(store)
        trace_id = "a" * 32
        first = await service.submit_sample(
            make_sample_request(
                producer_event_id="evt-1",
                target=make_target(subject_id="ret-1", retrieval_id="ret-1", trace_id=trace_id),
                definitions=(DefinitionKey("kb.context_relevance", "v1"),),
            )
        )
        second = await service.submit_sample(
            make_sample_request(
                producer_event_id="evt-2",
                target=make_target(subject_id="ret-2", retrieval_id="ret-2", trace_id=trace_id),
                definitions=(DefinitionKey("kb.context_relevance", "v1"),),
            )
        )
        assert first.job_ids != second.job_ids

    async def test_retrieval_sample_requires_retrieval_id(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationValidationError):
            await service.submit_sample(
                make_sample_request(target=make_target(retrieval_id=None))
            )

    async def test_unknown_definition_rejected_before_persist(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationNotFoundError):
            await service.submit_sample(
                make_sample_request(
                    definitions=(DefinitionKey("kb.unknown", "v1"),)
                )
            )

    async def test_disabled_short_circuits(self, store):
        service = make_service(store, enabled=False)
        with pytest.raises(EvaluationDisabledError):
            await service.submit_sample(make_sample_request())


# ---------------------------------------------------------------------------
# submit_feedback
# ---------------------------------------------------------------------------


class TestSubmitFeedback:
    async def test_creates_feedback_and_human_result(self, store):
        service = make_service(store)
        await service.register_feedback_helpful_definition()

        outcome = await service.submit_feedback(
            "user-1", make_feedback_request(value=True)
        )

        assert outcome.revision == 1
        assert outcome.reused is False
        feedback = await store.get_feedback(outcome.feedback_id)
        assert feedback["actor_ref"] == "user-1"
        assert feedback["definition_id"] == "feedback.helpful"
        assert feedback["target"]["kind"] == "agent_run"
        assert feedback["value"] is True
        # human result：UNIQUE(feedback_id) 路径
        result = await store.load_result(outcome.result_id)
        assert result["provenance"] == "human"
        assert result["feedback_id"] == outcome.feedback_id
        assert result["metric_name"] == "feedback.helpful"
        assert result["typed_value"] is True
        assert result["passed"] is True
        assert result["job_id"] is None

    async def test_creates_pending_deliveries_for_sink_specs(self, store):
        """人评 result 同事务登记 sink 投递（spec 145"结果与各 sink
        delivery 同事务提交"/ 262"每个 result 固定 external_id"；无真实
        身份的 unlinked 判定由投递 worker 投影时落）。"""
        service = make_service(
            store,
            delivery_sink_specs=({"sink": "langfuse", "projection_version": "v1"},),
        )
        await service.register_feedback_helpful_definition()
        outcome = await service.submit_feedback(
            "user-1", make_feedback_request(value=True)
        )
        rows = await store.list_deliveries(result_id=outcome.result_id)
        assert [(r["sink"], r["projection_version"], r["status"]) for r in rows] == [
            ("langfuse", "v1", "pending")
        ]

    async def test_delivery_sink_specs_property_returns_readonly_copy(self, store):
        """delivery_sink_specs 属性只读契约：返回内层 dict 拷贝的新 tuple，
        调用方（Task 6 AnnotationService 经该属性复用 sink 清单）修改
        返回值不得穿透到服务内部状态。"""
        specs = ({"sink": "langfuse", "projection_version": "v1"},)
        service = make_service(store, delivery_sink_specs=specs)
        exported = service.delivery_sink_specs
        assert exported == ({"sink": "langfuse", "projection_version": "v1"},)
        # 外层 tuple / 内层 dict 的修改均不得影响服务内部清单
        exported[0]["sink"] = "mutated"
        specs[0]["projection_version"] = "v2"
        assert service.delivery_sink_specs == (
            {"sink": "langfuse", "projection_version": "v1"},
        )

    async def test_without_sink_specs_no_deliveries(self, store):
        """未注入 sink spec（组合根未接线投递）不建投递行，人评结果
        语义与既有行为兼容。"""
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        outcome = await service.submit_feedback(
            "user-1", make_feedback_request(value=True)
        )
        assert await store.list_deliveries(result_id=outcome.result_id) == []

    async def test_value_validated_against_definition(self, store):
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        with pytest.raises(EvaluationValidationError):
            await service.submit_feedback(
                "user-1", make_feedback_request(value="yes")
            )

    async def test_unknown_definition_not_found(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationNotFoundError):
            await service.submit_feedback("user-1", make_feedback_request())

    async def test_new_revision_new_ids_and_supersedes(self, store):
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        first = await service.submit_feedback(
            "user-1", make_feedback_request(value=True)
        )
        second = await service.submit_feedback(
            "user-1", make_feedback_request(value=False)
        )

        assert second.revision == 2
        assert second.feedback_id != first.feedback_id
        assert second.result_id != first.result_id
        assert second.superseded_feedback_id == first.feedback_id
        feedback = await store.get_feedback(second.feedback_id)
        assert feedback["supersedes_id"] == first.feedback_id
        result = await store.load_result(second.result_id)
        assert result["supersedes_result_id"] == first.result_id
        assert result["typed_value"] is False
        assert result["passed"] is False
        # current 视图只保留最新 revision 的 human result
        page = await service.list_results(definition_id="feedback.helpful")
        assert [item["result_id"] for item in page.items] == [second.result_id]

    async def test_cas_expected_revision_mismatch(self, store):
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        await service.submit_feedback("user-1", make_feedback_request(value=True))
        with pytest.raises(EvaluationRevisionConflictError):
            await service.submit_feedback(
                "user-1", make_feedback_request(value=False, expected_revision=5)
            )

    async def test_cas_concurrent_single_winner(self, store):
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        await service.submit_feedback("user-1", make_feedback_request(value=True))

        outcomes = await asyncio.gather(
            service.submit_feedback(
                "user-1",
                make_feedback_request(value=False, expected_revision=1, request_key="k1"),
            ),
            service.submit_feedback(
                "user-1",
                make_feedback_request(value=True, expected_revision=1, request_key="k2"),
            ),
            return_exceptions=True,
        )
        errors = [o for o in outcomes if isinstance(o, Exception)]
        succeeded = [o for o in outcomes if not isinstance(o, Exception)]
        assert len(succeeded) == 1
        assert len(errors) == 1
        assert isinstance(errors[0], EvaluationRevisionConflictError)

    async def test_idempotency_key_same_payload_reuses(self, store):
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        first = await service.submit_feedback(
            "user-1", make_feedback_request(value=True, request_key="req-1")
        )
        replay = await service.submit_feedback(
            "user-1", make_feedback_request(value=True, request_key="req-1")
        )

        assert replay.reused is True
        assert replay.feedback_id == first.feedback_id
        assert replay.result_id == first.result_id
        assert replay.revision == 1
        rows = await store.list_current_feedback(definition_id="feedback.helpful")
        assert len(rows) == 1

    async def test_idempotency_key_different_payload_conflicts(self, store):
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        await service.submit_feedback(
            "user-1", make_feedback_request(value=True, request_key="req-1")
        )
        with pytest.raises(EvaluationConflictError):
            await service.submit_feedback(
                "user-1", make_feedback_request(value=False, request_key="req-1")
            )

    async def test_disabled_short_circuits(self, store):
        service = make_service(store, enabled=False)
        with pytest.raises(EvaluationDisabledError):
            await service.submit_feedback("user-1", make_feedback_request())

    async def test_crash_window_replay_completes_missing_result(self, store):
        """崩溃窗口：feedback 行已落库（request-key 派生 id）但 result 行
        缺失（save_feedback_with_result 之前的历史残留），同 key 重放补齐
        human result（恢复路径），且不新建 revision。"""
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        request_key = "req-crash"
        feedback_id = hashlib.sha256(
            f"feedback-request:{request_key}".encode("utf-8")
        ).hexdigest()[:32]
        await store.save_feedback({
            "feedback_id": feedback_id,
            "actor_ref": "user-1",
            "definition_id": "feedback.helpful",
            "definition_version": "v1",
            "target": {
                "service": "n-agent",
                "kind": "agent_run",
                "subject_id": "run-1",
                "subject_revision": "rev-1",
            },
            "value": True,
            "revision": 1,
        })
        assert await store.get_result_id_by_feedback_id(feedback_id) is None

        outcome = await service.submit_feedback(
            "user-1", make_feedback_request(value=True, request_key=request_key)
        )

        assert outcome.reused is True
        assert outcome.feedback_id == feedback_id
        assert outcome.revision == 1
        result = await store.load_result(outcome.result_id)
        assert result["feedback_id"] == feedback_id
        assert result["provenance"] == "human"
        assert result["typed_value"] is True

    async def test_concurrent_double_replay_creates_single_result(self, store):
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        first = await service.submit_feedback(
            "user-1", make_feedback_request(value=True, request_key="req-c")
        )
        outcomes = await asyncio.gather(
            service.submit_feedback(
                "user-1", make_feedback_request(value=True, request_key="req-c")
            ),
            service.submit_feedback(
                "user-1", make_feedback_request(value=True, request_key="req-c")
            ),
            return_exceptions=True,
        )
        assert all(not isinstance(o, Exception) for o in outcomes)
        assert all(o.feedback_id == first.feedback_id for o in outcomes)
        # 恰好一个 result：两条重放收敛到同一 result_id
        assert {o.result_id for o in outcomes} == {first.result_id}
        assert await store.get_result_id_by_feedback_id(first.feedback_id) == (
            first.result_id
        )


# ---------------------------------------------------------------------------
# feedback.helpful 人评定义注册
# ---------------------------------------------------------------------------


class TestFeedbackHelpfulDefinition:
    async def test_register_idempotent(self, store):
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        await service.register_feedback_helpful_definition()

        row = await store.get_definition("feedback.helpful", "v1")
        assert row["metric_name"] == "feedback.helpful"
        definition = definition_from_mapping(row["definition"])
        assert definition.method == "human"
        assert definition.output_type == "boolean"

    async def test_unanswered_feedback_never_counts_as_false(self, store):
        """未反馈不计 false：无提交即无 human result 行。"""
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        page = await service.list_results(definition_id="feedback.helpful")
        assert page.items == ()

    async def test_session_feedback_definition_registered(self, store):
        """会话人评定义（feedback.session_helpful）与运行人评定义分立：
        目标种类 session_feedback，boolean human 方法，幂等注册。"""
        service = make_service(store)
        await service.register_session_feedback_helpful_definition()
        await service.register_session_feedback_helpful_definition()

        row = await store.get_definition("feedback.session_helpful", "v1")
        assert row["metric_name"] == "feedback.session_helpful"
        definition = definition_from_mapping(row["definition"])
        assert definition.target_kind == ("session_feedback",)
        assert definition.method == "human"
        assert definition.output_type == "boolean"

    async def test_session_feedback_submit_produces_session_target_result(
        self, store
    ):
        """会话人评提交（session_feedback 目标）经 submit_feedback 落
        human result，可在会话评分视图的 target_kind 过滤下检索。"""
        service = make_service(store)
        await service.register_session_feedback_helpful_definition()

        outcome = await service.submit_feedback(
            "user-1",
            SubmitFeedbackRequest(
                target=EvaluationTarget(
                    service="n-agent",
                    kind="session_feedback",
                    subject_id="sess-1",
                    subject_revision="v1",
                    session_id="sess-1",
                ),
                definition_id="feedback.session_helpful",
                definition_version="v1",
                value=True,
            ),
        )

        assert outcome.reused is False
        feedback = await store.get_feedback(outcome.feedback_id)
        assert feedback["target"]["kind"] == "session_feedback"
        assert feedback["target"]["session_id"] == "sess-1"
        result = await store.load_result(outcome.result_id)
        assert result["provenance"] == "human"
        assert result["metric_name"] == "feedback.session_helpful"
        page = await service.list_results(
            definition_id="feedback.session_helpful",
            target_kind="session_feedback",
        )
        assert [item["result_id"] for item in page.items] == [
            outcome.result_id
        ]


class TestDefinitionsForTarget:
    """T22 线上样本作业展开的定义解析（按目标种类；T5 新语义：usage 显式
    启用 + method ∈ {deterministic, llm_judge}）。"""

    async def _set_usage(self, store, definition_id, version, online_enabled):
        """显式启停 usage（注册已写 disabled usage 行，CAS 用当前 revision）。"""
        usage = await store.get_definition_usage(definition_id, version)
        return await store.upsert_definition_usage(
            definition_id,
            version,
            online_enabled=online_enabled,
            expected_revision=usage["revision"] if usage else 0,
            updated_by="test",
        )

    async def test_filters_human_and_matches_kind(self, store):
        """usage 启用的自动定义按目标种类展开；human 永不展开。"""
        service = make_service(store)
        await service.register_feedback_helpful_definition()  # human/agent_run
        from app.application.evaluation_service import DefinitionKey

        for def_id, kind, method in (
            ("agent.answer_relevance", "agent_run", "llm_judge"),
            ("kb.recall_at_5", "retrieval", "deterministic"),
        ):
            await store.save_definition(
                {
                    "definition_id": def_id,
                    "version": "v1",
                    "metric_name": def_id,
                    "target_kind": kind,
                    "method": method,
                }
            )
            # T5 新语义：usage 启用后才被选中（save_definition 不写 usage 行）
            await self._set_usage(store, def_id, "v1", True)
        agent_keys = await service.definitions_for_target("agent_run")
        # human 的 feedback.helpful（target agent_run）被过滤，不展开作业
        assert agent_keys == (DefinitionKey("agent.answer_relevance", "v1"),)
        retrieval_keys = await service.definitions_for_target("retrieval")
        assert retrieval_keys == (DefinitionKey("kb.recall_at_5", "v1"),)

    async def test_unregistered_kind_returns_empty(self, store):
        service = make_service(store)
        assert await service.definitions_for_target("agent_run") == ()

    async def test_definition_without_usage_row_not_selected(self, store):
        """T5：无 usage 行的自动定义（模拟迁移前）不被选中——保守 fail-closed，
        迁移由一次性回填兜底。"""
        service = make_service(store)
        await store.save_definition(
            {
                "definition_id": "kb.recall_at_5",
                "version": "v1",
                "metric_name": "kb.recall_at_5",
                "target_kind": "retrieval",
                "method": "deterministic",
            }
        )
        assert await service.definitions_for_target("retrieval") == ()

    async def test_latest_definition_auto_enabled_and_disabled_not(self, store):
        """最新版本注册后自动在线启用；显式停用后不再选中。"""
        service = make_service(store)
        definition = make_definition("kb.recall_at_5", "v1")
        await service.register_definition(definition)
        assert await service.definitions_for_target("retrieval") == (
            DefinitionKey("kb.recall_at_5", "v1"),
        )
        # 停用后不再选中
        await self._set_usage(store, "kb.recall_at_5", "v1", False)
        assert await service.definitions_for_target("retrieval") == ()

    async def test_human_never_selected_even_when_usage_enabled(self, store):
        """T5：human 定义即使 usage 被置 enabled 也不展开自动作业。"""
        service = make_service(store)
        definition = EvaluationService.helpful_definition_factory(
            "feedback.helpful", "v1"
        )
        await service.register_definition(definition)
        await self._set_usage(store, "feedback.helpful", "v1", True)
        assert await service.definitions_for_target("agent_run") == ()

    async def test_enabling_new_version_replaces_previous_online_version(self, store):
        """启用新版后，线上只派发新版，并更新旧版的并发修订号。"""
        service = make_service(store)
        for version in ("v1", "v2"):
            await service.register_definition(
                make_definition("kb.recall_at_5", version)
            )
            await self._set_usage(store, "kb.recall_at_5", version, True)
        keys = await service.definitions_for_target("retrieval")
        assert keys == (DefinitionKey("kb.recall_at_5", "v2"),)
        old_usage = await store.get_definition_usage("kb.recall_at_5", "v1")
        assert old_usage["online_enabled"] is False
        assert old_usage["revision"] == 3


# ---------------------------------------------------------------------------
# retry_delivery
# ---------------------------------------------------------------------------


class TestRetryDelivery:
    async def _committed_result_with_two_sinks(self, store):
        sample_id = await store.save_sample({
            "service": "n-agent",
            "producer_event_id": "evt-r1",
            "target": {
                "service": "n-agent",
                "kind": "agent_run",
                "subject_id": "run-1",
                "subject_revision": "rev-1",
            },
            "snapshot_ref": "snapshots/r1.json",
            "snapshot_hash": "b" * 64,
        })
        job_id = await store.save_job({
            "sample_id": sample_id,
            "definition_id": "kb.context_relevance",
            "definition_version": "v1",
        })
        claimed = await store.claim_next_job("worker-1")
        result_id = await store.commit_result_with_deliveries(
            {
                "job_id": job_id,
                "provenance": "automatic",
                "metric_name": "kb.context_relevance",
                "status": "value",
                "typed_value": 1,
                "passed": True,
            },
            deliveries=[
                {"sink": "langfuse", "projection_version": "v1", "payload": {"score": 1}},
                {
                    "sink": "otel",
                    "projection_version": "v1",
                    "status": "retry_wait",
                    "last_error_type": "timeout",
                    "payload": {"score": 1},
                },
            ],
            lease_token=claimed["lease_token"],
            job_terminal_status="succeeded",
        )
        return job_id, result_id

    async def test_requeues_only_specified_sink_without_payload_or_job_changes(self, store):
        service = make_service(store)
        job_id, result_id = await self._committed_result_with_two_sinks(store)

        updated = await service.retry_delivery("otel", result_id)

        assert updated["status"] == "pending"
        deliveries = await store.list_deliveries(result_id)
        by_sink = {d["sink"]: d for d in deliveries}
        # 只重试指定 sink：otel 回 pending；langfuse 不受影响
        assert by_sink["otel"]["status"] == "pending"
        assert by_sink["langfuse"]["status"] == "pending"
        # 不改已冻结 payload
        assert by_sink["otel"]["payload_hash"] == by_sink["langfuse"]["payload_hash"]
        # 不新建 job：job 仍为终态 succeeded
        job = await store.get_job(job_id)
        assert job["status"] == "succeeded"

    async def test_pending_delivery_retry_is_noop(self, store):
        service = make_service(store)
        _, result_id = await self._committed_result_with_two_sinks(store)
        first = await service.retry_delivery("otel", result_id)
        again = await service.retry_delivery("otel", result_id)
        assert again["status"] == "pending"
        assert again["attempt_count"] == first["attempt_count"]

    async def test_dead_letter_can_be_retried(self, store):
        service = make_service(store)
        _, result_id = await self._committed_result_with_two_sinks(store)
        delivery = next(
            d for d in await store.list_deliveries(result_id) if d["sink"] == "otel"
        )
        await store.record_delivery_transition(
            delivery["delivery_id"], "dead_letter", error_type="exhausted"
        )
        updated = await service.retry_delivery("otel", result_id)
        assert updated["status"] == "pending"

    async def test_verified_terminal_cannot_retry(self, store):
        service = make_service(store)
        _, result_id = await self._committed_result_with_two_sinks(store)
        # retry_wait -> pending -> accepted -> verified（经领域状态机合法路径）
        await service.retry_delivery("otel", result_id)
        delivery = next(
            d for d in await store.list_deliveries(result_id) if d["sink"] == "otel"
        )
        await store.record_delivery_transition(delivery["delivery_id"], "accepted")
        await store.record_delivery_transition(delivery["delivery_id"], "verified")
        with pytest.raises(EvaluationConflictError):
            await service.retry_delivery("otel", result_id)

    async def test_unknown_sink_result_not_found(self, store):
        service = make_service(store)
        _, result_id = await self._committed_result_with_two_sinks(store)
        with pytest.raises(EvaluationNotFoundError):
            await service.retry_delivery("unknown-sink", result_id)

    async def test_disabled_delivery_can_be_retried(self, store):
        service = make_service(store)
        _, result_id = await self._committed_result_with_two_sinks(store)
        delivery = next(
            d for d in await store.list_deliveries(result_id) if d["sink"] == "otel"
        )
        # pending -> disabled（出口关闭保留状态）；恢复重试回 pending
        await store.record_delivery_transition(delivery["delivery_id"], "disabled")
        updated = await service.retry_delivery("otel", result_id)
        assert updated["status"] == "pending"

    async def test_retry_picks_latest_created_delivery_not_lexicographic_projection(
        self, store
    ):
        """v9/v10：字典序 max（v9 > v10）不得决定挑选——必须按
        (created_at, delivery_id) 取最新创建的投递。"""
        import sqlite3 as _sqlite3
        from datetime import datetime, timedelta, timezone

        service = make_service(store)
        _, result_id = await self._committed_result_with_two_sinks(store)
        now = datetime.now(timezone.utc)
        older_id = "delivery-older-v9"
        newer_id = "delivery-newer-v10"
        with _sqlite3.connect(store.path) as conn:
            # 更早创建的 v9（字典序最大）；更晚创建的 v10（字典序更小）
            for delivery_id, projection, status, created_at in (
                (older_id, "v9", "pending", now + timedelta(seconds=10)),
                (newer_id, "v10", "dead_letter", now + timedelta(seconds=20)),
            ):
                conn.execute(
                    "INSERT INTO evaluation_deliveries (delivery_id, result_id, "
                    "sink, projection_version, status, payload_hash, "
                    "created_at, updated_at) VALUES (?, ?, 'langfuse', ?, ?, "
                    "'seeded', ?, ?)",
                    (
                        delivery_id,
                        result_id,
                        projection,
                        status,
                        created_at.isoformat(),
                        created_at.isoformat(),
                    ),
                )
            conn.commit()

        updated = await service.retry_delivery("langfuse", result_id)

        # 挑中最新创建的 v10（dead_letter -> pending），而非字典序最大的 v9
        assert updated["delivery_id"] == newer_id
        assert updated["status"] == "pending"
        deliveries = await store.list_deliveries(result_id)
        by_id = {d["delivery_id"]: d for d in deliveries}
        assert by_id[older_id]["status"] == "pending"  # 旧投影未被触碰


# ---------------------------------------------------------------------------
# 查询：cursor 分页 + 过滤 + 详情
# ---------------------------------------------------------------------------


def _sha(content) -> str:
    return hashlib.sha256(canonical_json_bytes(content)).hexdigest()


class TestQueries:
    async def test_experiment_distribution_preserves_numeric_scores(self, store):
        await store.save_experiment({
            "experiment_id": "exp-scores", "dataset_id": "ds", "dataset_version": "1",
            "dataset_hash": "a" * 64, "target_config_hash": "b" * 64,
            "evaluator_set_hash": "c" * 64, "status": "created",
        })
        cases = [
            ("score", 1.0, None, "value"), ("score", 0.0, None, "value"),
            ("score", 0.5, None, "value"), ("score", None, None, "error"),
            ("bool", True, True, "value"), ("bool", False, False, "value"),
            ("category", "good", None, "value"),
        ]
        for index, (metric, value, passed, status) in enumerate(cases):
            sample = await store.save_sample({"service": "n-agent", "producer_event_id": f"score-{index}"})
            job = await store.save_job({"sample_id": sample, "definition_id": metric,
                                        "definition_version": "1", "experiment_id": "exp-scores"})
            await store.save_result({"job_id": job, "provenance": "automatic",
                                     "metric_name": metric, "status": status,
                                     "typed_value": value, "passed": passed})
        overview = await make_service(store).experiment_overview("exp-scores")
        score = overview["distribution"]["score"]
        assert score["numeric_count"] == 3
        assert score["numeric_mean"] == 0.5
        assert score["numeric_min"] == 0.0
        assert score["numeric_max"] == 1.0
        assert (score["passed"], score["failed"], score["error_or_skipped"]) == (0, 0, 1)
        boolean = overview["distribution"]["bool"]
        assert (boolean["passed"], boolean["failed"]) == (1, 1)
        for metric in ("bool", "category"):
            assert overview["distribution"][metric]["numeric_count"] == 0
            assert overview["distribution"][metric]["numeric_mean"] is None

    async def _seed_results(self, store, service, count: int = 5):
        result_ids = []
        for index in range(count):
            sample_id = await store.save_sample({
                "service": "n-agent",
                "producer_event_id": f"evt-q{index}",
                "target": {
                    "service": "n-agent",
                    "kind": "agent_run",
                    "subject_id": f"run-{index}",
                    "subject_revision": "rev-1",
                },
            })
            job_id = await store.save_job({
                "sample_id": sample_id,
                "definition_id": "kb.context_relevance",
                "definition_version": "v1",
                "experiment_id": "exp-1" if index % 2 == 0 else None,
            })
            result_id = await store.save_result({
                "job_id": job_id,
                "provenance": "automatic",
                "metric_name": "kb.context_relevance",
                "status": "value" if index % 2 == 0 else "error",
                "typed_value": 1.0 if index % 2 == 0 else None,
            })
            result_ids.append(result_id)
        return result_ids

    async def test_cursor_pagination_walks_all_without_dup_or_loss(self, store):
        service = make_service(store)
        seeded = await self._seed_results(store, service)

        collected = []
        cursor = None
        while True:
            page = await service.list_results(cursor=cursor, limit=2)
            collected.extend(item["result_id"] for item in page.items)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor

        # 时间倒序：收集顺序与写入顺序相反，且不重不漏
        assert collected == seeded[::-1]

    async def test_filter_by_status_and_experiment(self, store):
        service = make_service(store)
        await self._seed_results(store, service)

        page = await service.list_results(status="value")
        assert len(page.items) == 3
        assert all(item["status"] == "value" for item in page.items)

        page = await service.list_results(experiment_id="exp-1")
        assert len(page.items) == 3

        page = await service.list_results(experiment_id="exp-1", status="value")
        assert len(page.items) == 3

        page = await service.list_results(experiment_id="exp-2")
        assert page.items == ()

    async def test_filter_by_target(self, store):
        service = make_service(store)
        await self._seed_results(store, service)

        page = await service.list_results(target_service="n-agent")
        assert len(page.items) == 5
        page = await service.list_results(target_subject_id="run-3")
        assert len(page.items) == 1
        # json_extract 过滤 sample 侧 target_json：kind 与 subject_revision
        page = await service.list_results(target_kind="agent_run")
        assert len(page.items) == 5
        page = await service.list_results(target_subject_revision="rev-1")
        assert len(page.items) == 5
        page = await service.list_results(target_kind="session_feedback")
        assert page.items == ()
        page = await service.list_results(target_service="n-kb")
        assert page.items == ()

    async def test_limit_validated_and_capped(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationValidationError):
            await service.list_results(limit=0)
        with pytest.raises(EvaluationValidationError):
            await service.list_results(limit=-1)
        # 超上限按 200 封顶：不报错、正常返回当前页
        seeded = await self._seed_results(store, service)
        page = await service.list_results(limit=500)
        assert [item["result_id"] for item in page.items] == seeded[::-1]

    async def test_invalid_cursor_rejected(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationValidationError):
            await service.list_results(cursor="not-a-cursor")

    async def test_results_snapshot_returns_triple_and_reuses_snapshot_at(
        self, store,
    ):
        service = make_service(store)
        await self._seed_results(store, service)
        rows, next_token, snapshot_at = await service.list_results_snapshot(
            status="value", limit=2
        )
        assert len(rows) == 2
        assert next_token
        assert snapshot_at
        rows2, next_token2, snapshot_at2 = await service.list_results_snapshot(
            status="value", cursor=next_token
        )
        assert len(rows2) == 1
        assert next_token2 is None
        # 快照上界经 v2 游标固定复用（翻页间不重取 now）
        assert snapshot_at2 == snapshot_at

    async def test_result_detail_includes_attempts_and_evidence_summary(self, store):
        service = make_service(store)
        sample_id = await store.save_sample({
            "service": "n-agent",
            "producer_event_id": "evt-detail",
            "target": {
                "service": "n-agent",
                "kind": "agent_run",
                "subject_id": "run-9",
                "subject_revision": "rev-1",
            },
            "snapshot_ref": "snapshots/detail.json",
            "snapshot_hash": "c" * 64,
            "schema_version": "evaluation.sample.v1",
        })
        job_id = await store.save_job({
            "sample_id": sample_id,
            "definition_id": "kb.context_relevance",
            "definition_version": "v1",
        })
        claimed = await store.claim_next_job("worker-1")
        result_id = await store.commit_result_with_deliveries(
            {
                "job_id": job_id,
                "provenance": "automatic",
                "metric_name": "kb.context_relevance",
                "status": "value",
                "typed_value": 1,
                "passed": True,
            },
            deliveries=[
                {"sink": "langfuse", "projection_version": "v1", "payload": {"score": 1}},
            ],
            lease_token=claimed["lease_token"],
            job_terminal_status="succeeded",
        )

        detail = await service.get_result_detail(result_id)

        assert detail.result["result_id"] == result_id
        assert detail.job["job_id"] == job_id
        assert len(detail.attempts) == 1  # claim 即追加 attempt
        assert len(detail.deliveries) == 1
        assert detail.sample["sample_id"] == sample_id
        assert detail.evidence_summary["snapshot_ref"] == "snapshots/detail.json"
        assert detail.evidence_summary["snapshot_hash"] == "c" * 64

    async def test_result_detail_not_found(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationNotFoundError):
            await service.get_result_detail("missing")


# ---------------------------------------------------------------------------
# start_experiment：只冻结并持久化请求（jobs 展开属 T13）
# ---------------------------------------------------------------------------


class TestStartExperiment:
    async def test_freezes_hashes_and_persists_without_jobs(self, store):
        service = make_service(store)
        await service.register_definition(make_definition("kb.context_relevance"))
        await service.register_definition(make_definition("kb.recall_at_5"))
        target_config = {"model": "gpt-x", "temperature": 0}
        request = StartExperimentRequest(
            dataset_id="ds-1",
            dataset_version="2026.11",
            dataset_hash="b" * 64,
            target_config=target_config,
            evaluator_set=(
                DefinitionKey("kb.context_relevance", "v1"),
                DefinitionKey("kb.recall_at_5", "v1"),
            ),
            mode="execute",
        )

        outcome = await service.start_experiment(request)

        experiment = await store.get_experiment(outcome.experiment_id)
        assert experiment["dataset_id"] == "ds-1"
        assert experiment["dataset_version"] == "2026.11"
        assert experiment["dataset_hash"] == "b" * 64
        assert experiment["target_config_hash"] == _sha(target_config)
        # evaluator set hash 来自 store 解析出的 definition hash（非调用方自报）
        row1 = await store.get_definition("kb.context_relevance", "v1")
        row2 = await store.get_definition("kb.recall_at_5", "v1")
        expected_set_hash = _sha([
            {
                "definition_id": "kb.context_relevance",
                "version": "v1",
                "definition_hash": row1["definition_hash"],
                "metric_name": row1["metric_name"],
            },
            {
                "definition_id": "kb.recall_at_5",
                "version": "v1",
                "definition_hash": row2["definition_hash"],
                "metric_name": row2["metric_name"],
            },
        ])
        assert experiment["evaluator_set_hash"] == expected_set_hash
        assert experiment["status"] == "created"
        assert experiment["mode"] == "execute"
        # 本阶段只持久化冻结请求：不创建任何 job（sample 存在前禁止展开）
        assert await store.claim_next_job("probe-worker") is None

    async def test_list_experiments_display_status_derivation(self, store):
        """实验列表 display_status 封闭词表派生（账本聚合，不读原始
        status）：无作业=未执行；有非终态作业=执行中；全部终态且有
        current 结果=已完成；全部终态且无结果=无结果。"""
        service = make_service(store)
        base = {
            "dataset_id": "ds-1",
            "dataset_version": "v1",
            "dataset_hash": "a" * 64,
            "target_config_hash": "b" * 64,
            "evaluator_set_hash": "c" * 64,
            "mode": "execute",
            "status": "created",
        }
        for eid in ("exp-idle", "exp-running", "exp-done", "exp-none"):
            await store.save_experiment({**base, "experiment_id": eid})
        # 执行中：存在非终态作业
        await store.save_job({"sample_id": "smp-1", "definition_id": "def-x",
                              "definition_version": "v1", "job_id": "job-run",
                              "experiment_id": "exp-running", "status": "running"})
        # 已完成：全部终态 + 有结果
        await store.save_job({"sample_id": "smp-2", "definition_id": "def-x",
                              "definition_version": "v1", "job_id": "job-done",
                              "experiment_id": "exp-done", "status": "succeeded"})
        await store.save_result({"job_id": "job-done", "provenance": "automatic",
                                 "metric_name": "def-x", "metric_version": "v1",
                                 "status": "value", "typed_value": 0.9,
                                 "evidence_hash": "c" * 64})
        # 无结果：全部终态 + 无结果
        await store.save_job({"sample_id": "smp-3", "definition_id": "def-x",
                              "definition_version": "v1", "job_id": "job-none",
                              "experiment_id": "exp-none", "status": "error"})

        rows = {
            row["experiment_id"]: row
            for row in await service.list_experiments()
        }
        assert rows["exp-idle"]["display_status"] == "未执行"
        assert rows["exp-running"]["display_status"] == "执行中"
        assert rows["exp-done"]["display_status"] == "已完成"
        assert rows["exp-none"]["display_status"] == "无结果"
        # 原始 status 不回写、保持 created（T20 诚实语义不被派生覆盖）
        assert all(row["status"] == "created" for row in rows.values())

    async def test_unknown_evaluator_definition_rejected(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationNotFoundError):
            await service.start_experiment(StartExperimentRequest(
                dataset_id="ds-1",
                dataset_version="2026.11",
                dataset_hash="b" * 64,
                target_config={},
                evaluator_set=(DefinitionKey("kb.unknown", "v1"),),
            ))

    async def test_invalid_dataset_hash_rejected(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationValidationError):
            await service.start_experiment(StartExperimentRequest(
                dataset_id="ds-1",
                dataset_version="2026.11",
                dataset_hash="not-a-hash",
                target_config={},
                evaluator_set=(),
            ))

    async def test_disabled_short_circuits(self, store):
        service = make_service(store, enabled=False)
        with pytest.raises(EvaluationDisabledError):
            await service.start_experiment(StartExperimentRequest(
                dataset_id="ds-1",
                dataset_version="2026.11",
                dataset_hash="b" * 64,
                target_config={},
                evaluator_set=(),
            ))


# ---------------------------------------------------------------------------
# cancel 用例
# ---------------------------------------------------------------------------


class TestCancel:
    async def test_cancel_queued_jobs_for_samples_keeps_running(self, store):
        service = make_service(store)
        await store.save_definition({
            "definition_id": "kb.context_relevance",
            "version": "v1",
            "metric_name": "kb.context_relevance",
            "target_kind": "retrieval",
        })
        # running job（直接经 store 构造）
        running_sample = await store.save_sample({
            "service": "n-agent",
            "producer_event_id": "evt-running",
            "target": {
                "service": "n-agent",
                "kind": "agent_run",
                "subject_id": "run-r",
                "subject_revision": "rev-1",
            },
        })
        await store.save_job({
            "sample_id": running_sample,
            "definition_id": "kb.context_relevance",
            "definition_version": "v1",
            "idempotency_key": "running-job",
        })
        claimed = await store.claim_next_job("worker-1")
        # queued job（经 service 提交）
        queued = await service.submit_sample(
            make_sample_request(
                producer_event_id="evt-queued",
                definitions=(DefinitionKey("kb.context_relevance", "v1"),),
            )
        )

        cancelled = await service.cancel_sample_jobs(
            [running_sample, queued.sample_id]
        )

        assert cancelled == tuple(queued.job_ids)
        queued_job = await store.get_job(queued.job_ids[0])
        assert queued_job["status"] == "cancelled"
        running_job = await store.get_job(claimed["job_id"])
        assert running_job["status"] == "running"

    async def test_cancel_available_even_when_disabled(self, store):
        service = make_service(store, enabled=False)
        sample_id = await store.save_sample({
            "service": "n-agent",
            "producer_event_id": "evt-cancel-disabled",
            "target": {
                "service": "n-agent",
                "kind": "agent_run",
                "subject_id": "run-c",
                "subject_revision": "rev-1",
            },
        })
        await store.save_job({
            "sample_id": sample_id,
            "definition_id": "kb.context_relevance",
            "definition_version": "v1",
        })
        cancelled = await service.cancel_sample_jobs([sample_id])
        assert len(cancelled) == 1


# ---------------------------------------------------------------------------
# record_producer_state（T17 producer 接收端；应用层专属，不经路由）
# ---------------------------------------------------------------------------


def _producer_state_record(**overrides):
    record = {
        "producer_id": "n-kb-outbox-1",
        "counter_epoch": "epoch-1",
        "sequence": 5,
        "eligible_count": 100,
        "selected_count": 5,
        "captured_count": 5,
        "capture_error_count": 0,
        "queue_full_count": 0,
        "observed_at": "2026-11-11T00:00:00+00:00",
    }
    record.update(overrides)
    return record


class TestRecordProducerState:
    async def test_first_record_applied_and_persisted(self, store):
        service = make_service(store)
        result = await service.record_producer_state(_producer_state_record())
        assert isinstance(result, ProducerStateResult)
        assert result.applied is True
        row = await store.get_producer_state("n-kb-outbox-1", "epoch-1")
        assert row["sequence"] == 5
        assert row["eligible_count"] == 100

    async def test_same_sequence_resend_idempotent_no_accumulation(self, store):
        service = make_service(store)
        await service.record_producer_state(_producer_state_record())
        result = await service.record_producer_state(_producer_state_record())
        # 同 sequence 重发：幂等无副作用受理，计数不累加
        assert result.applied is False
        row = await store.get_producer_state("n-kb-outbox-1", "epoch-1")
        assert row["eligible_count"] == 100
        assert row["selected_count"] == 5

    async def test_lower_sequence_rejected(self, store):
        service = make_service(store)
        await service.record_producer_state(_producer_state_record())
        with pytest.raises(EvaluationStaleSequenceError):
            await service.record_producer_state(_producer_state_record(sequence=3))

    async def test_epoch_change_accepted(self, store):
        service = make_service(store)
        await service.record_producer_state(_producer_state_record())
        # 重建计数存储换 epoch：新 epoch 序列从 0 重新开始也接受
        result = await service.record_producer_state(
            _producer_state_record(counter_epoch="epoch-2", sequence=0)
        )
        assert result.applied is True
        row = await store.get_producer_state("n-kb-outbox-1", "epoch-2")
        assert row["sequence"] == 0

    async def test_heartbeat_stale_beyond_threshold(self, store):
        service = make_service(store)
        stale_at = (
            datetime.now(timezone.utc)
            - timedelta(seconds=PRODUCER_HEARTBEAT_STALE_SECONDS + 20)
        ).isoformat()
        result = await service.record_producer_state(
            _producer_state_record(observed_at=stale_at)
        )
        assert result.heartbeat_stale is True

    async def test_fresh_heartbeat_not_stale(self, store):
        service = make_service(store)
        fresh_at = (
            datetime.now(timezone.utc) - timedelta(seconds=10)
        ).isoformat()
        result = await service.record_producer_state(
            _producer_state_record(observed_at=fresh_at)
        )
        assert result.heartbeat_stale is False

    async def test_unparseable_observed_at_treated_stale(self, store):
        # 防御纵深：路由层已 422 拦截不可解析时间戳，应用层对漏网输入
        # fail-safe 按过期处理（覆盖率 unknown，缺失区间不补造统计）
        service = make_service(store)
        result = await service.record_producer_state(
            _producer_state_record(observed_at="not-a-timestamp")
        )
        assert result.heartbeat_stale is True

    async def test_missing_required_fields_rejected(self, store):
        service = make_service(store)
        with pytest.raises(EvaluationValidationError):
            await service.record_producer_state({"sequence": 1})
        with pytest.raises(EvaluationValidationError):
            await service.record_producer_state(
                _producer_state_record(sequence=True)
            )
        with pytest.raises(EvaluationValidationError):
            await service.record_producer_state(
                _producer_state_record(observed_at="")
            )


class _StaleRaceStore:
    """模拟 stale 回查竞态窗口（Mi2 契约对齐测试）。

    save 首次抛 EvaluationStaleSequenceError，但此刻 get 查无行——
    服务必须按"重发但无行"重放一次 save，而不是把 NotFound 当 None
    走完判定后误判为低水位拒绝。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.save_calls = 0

    async def save_producer_state(self, record: dict) -> None:
        self.save_calls += 1
        if self.save_calls == 1:
            raise EvaluationStaleSequenceError(
                "race: stale judged, row missing on recheck"
            )
        return await self._inner.save_producer_state(record)

    async def get_producer_state(self, producer_id: str, counter_epoch: str):
        return await self._inner.get_producer_state(producer_id, counter_epoch)


class TestRecordProducerStateContract:
    async def test_stale_with_missing_row_replays_save(self, store):
        race_store = _StaleRaceStore(store)
        service = make_service(race_store)
        result = await service.record_producer_state(_producer_state_record())
        assert result.applied is True
        assert race_store.save_calls == 2
        row = await store.get_producer_state("n-kb-outbox-1", "epoch-1")
        assert row["sequence"] == 5

    async def test_garbage_count_values_rejected(self, store):
        # Mi3：应用层防御纵深——五个计数必须是非负整数（bool/字符串/
        # 负数/None 全部拒绝，与路由共用 domain require_non_negative_int）
        service = make_service(store)
        for bad in (True, "5", -1, None):
            with pytest.raises(EvaluationValidationError):
                await service.record_producer_state(
                    _producer_state_record(eligible_count=bad)
                )
        # 计数缺键同样拒绝：高水位绝对值语义下缺省 0 会掩盖协议错误
        record = _producer_state_record()
        del record["eligible_count"]
        with pytest.raises(EvaluationValidationError):
            await service.record_producer_state(record)


# ---------------------------------------------------------------------------
# 30 项人工评审修复轮（#1/#29）
# ---------------------------------------------------------------------------


def _version_rank(version: str) -> int:
    """v{n} 版本名转整数排序键（非整数版本名按 0 处理）。"""
    try:
        return int(str(version).lstrip("v"))
    except ValueError:
        return 0


async def test_preset_definitions_shapes(store):
    """预设定义的方法、Judge 配置与输出类型与目录一致（目标成员关系
    与无镜像正本由 multi_target 用例锁定）。"""
    defs = EvaluationService.preset_definitions("judge-model-a")
    # T8：answer_relevance 追加 v3 预设；T4：answer_relevance 追加 v4
    # 视觉预设；v5 恢复文本相关性语义（视觉规则限定为带图请求）；
    # v6 补任务型请求判分语义；
    # 来源溯源：faithfulness 追加 v2 预设；T7：faithfulness
    # 追加 v3 范围校准预设后全集 20 条正本
    assert len(defs) == 20
    # T3 适用性语义升版：task_success v2 / scenario_assertions v2 /
    # scenario_quality v3；其余定义最新版本仍为 v1
    latest = {}
    for d in defs:
        if d.definition_id not in latest or _version_rank(d.version) > _version_rank(latest[d.definition_id].version):
            latest[d.definition_id] = d
    deterministic = {
        "agent.task_success": ("boolean", "v2"),
        "agent.tool_contract": ("boolean", "v1"),
        "agent.scenario_assertions": ("boolean", "v2"),
        "kb.recall_at_5": ("number", "v1"),
        "kb.ndcg_at_5": ("number", "v1"),
        "kb.mrr_at_5": ("number", "v1"),
    }
    for definition_id, (output_type, version) in deterministic.items():
        d = latest[definition_id]
        assert d.version == version, definition_id
        assert d.method == "deterministic"
        assert d.output_type == output_type
        assert d.judge_model is None
    judges = {
        "agent.answer_correctness",
        "agent.answer_relevance",
        "agent.answer_completeness",
        "agent.answer_faithfulness",
        "agent.scenario_quality",
        "kb.context_relevance",
    }
    for definition_id in judges:
        d = latest[definition_id]
        assert d.method == "llm_judge"
        assert d.judge_model is None
    assert latest["agent.scenario_quality"].version == "v3"
    # T4：judge_model=None（Judge 未配置）也注册 llm_judge 预设——
    # 定义跟随组合根默认供给，Provider 就绪后即可执行（不再注册即死条目）
    no_judge = EvaluationService.preset_definitions(None)
    no_judge_judges = [d for d in no_judge if d.method == "llm_judge"]
    # None 与显式 judge_model 同为 20 条正本（数量全集锁定，answer_relevance
    # 含 v1/v2/v3/v4/v5/v6，faithfulness 含 v1/v2/v3）
    assert len(no_judge) == 20
    assert no_judge_judges
    assert all(d.judge_model is None for d in no_judge_judges)


def test_answer_relevance_v2_freezes_rubric_without_changing_v1():
    versions = {
        d.version: d for d in EvaluationService.preset_definitions("judge-model")
        if d.definition_id == "agent.answer_relevance"
    }
    v1, v2 = versions["v1"], versions["v2"]
    assert v1.judge_params == {"temperature": 0}
    assert v1.material_hash == {}
    assert v2.required_fields == v1.required_fields == ("request", "answer")
    assert v2.target_kind == v1.target_kind
    rubric = v2.judge_params["rubric"]
    assert "长期记忆" in rubric and "事实正确性" in rubric
    assert v2.material_hash == {"rubric": hashlib.sha256(rubric.encode()).hexdigest()}


def test_faithfulness_v2_freezes_provenance_rubric_without_changing_v1():
    """线上评估-来源溯源：faithfulness v2 预设冻结投影 rubric 与投影版本；
    v1 保持适配器默认规则（无冻结 rubric），方法/字段/目标与 v1 一致。"""
    from app.application.evaluation_service import FAITHFULNESS_PROVENANCE_RUBRIC

    versions = {
        d.version: d
        for d in EvaluationService.preset_definitions("judge-model-a")
        if d.definition_id == "agent.answer_faithfulness"
    }
    # T7：v3 范围校准预设追加（冻结详情见
    # test_evaluation_service_faithfulness_v3.py）
    assert set(versions) == {"v1", "v2", "v3"}
    v1, v2 = versions["v1"], versions["v2"]
    # v1 语义不漂移：无冻结 rubric、无材料摘要（适配器默认规则）
    assert v1.judge_params == {"temperature": 0}
    assert v1.material_hash == {}
    assert v2.method == v1.method == "llm_judge"
    assert v2.required_fields == v1.required_fields == ("answer", "contexts")
    assert v2.target_kind == v1.target_kind
    assert v2.judge_params["temperature"] == 0
    # 非适配器默认 rubric：携带来源元数据核对条款（文件声明/库名/别名）
    rubric = v2.judge_params["rubric"]
    assert rubric == FAITHFULNESS_PROVENANCE_RUBRIC
    assert "文件声明" in rubric and "kb_alias" in rubric
    assert v2.judge_params["contexts_projection"] == SOURCE_PROJECTION_VERSION
    assert v2.material_hash == {
        "rubric": material_digest(rubric),
        "code": material_digest(SOURCE_PROJECTION_VERSION),
    }


async def test_faithfulness_v1_conflict_exempt_and_v2_registered(store):
    """faithfulness v1 冲突豁免（照 answer_relevance v1/v2 豁免）：自定义
    v1 保留且不派生新版；v2 预设按正本注册，同内容重放不新增版本。"""
    service = make_service(store)
    metric = "agent.answer_faithfulness"
    presets = {
        d.version: d
        for d in EvaluationService.preset_definitions("judge")
        if d.definition_id == metric
    }
    custom = replace(
        presets["v1"],
        judge_params={"temperature": 0, "rubric": "custom"},
        material_hash={"rubric": hashlib.sha256(b"custom").hexdigest()},
    )
    await service.register_definition(custom)
    await _enable_usage(store, metric, "v1")
    await service.register_preset_definitions("judge")
    await service.register_preset_definitions("judge")
    stored = await store.get_definition(metric, "v1")
    assert stored["definition"]["judge_params"] == {
        "temperature": 0,
        "rubric": "custom",
    }
    # v2 预设正本注册：材料即 v2 预设材料（rubric + 投影版本摘要）
    v2 = await store.get_definition(metric, "v2")
    assert v2["definition"]["material_hash"] == presets["v2"].material_hash
    rows = await store.list_definitions()
    assert [
        row["version"]
        for row in rows
        if row["definition_id"] == metric
    ] == ["v1", "v2", "v3"]


def test_faithfulness_projection_changes_calibration_cache_key():
    """校准缓存键随投影变化：固定两个数据集 hash，v1/v2 键不同；单独变更
    投影版本与摘要（code）亦产生新键——旧校准结果随投影升级失效。"""
    from app.application.evaluation_calibration import calibration_cache_key

    versions = {
        d.version: d
        for d in EvaluationService.preset_definitions("judge")
        if d.definition_id == "agent.answer_faithfulness"
    }
    key_v1 = calibration_cache_key(
        definition=versions["v1"],
        calibration_set_hash="cal-hash-1",
        regression_set_hash="reg-hash-1",
    )
    key_v2 = calibration_cache_key(
        definition=versions["v2"],
        calibration_set_hash="cal-hash-1",
        regression_set_hash="reg-hash-1",
    )
    assert key_v1 != key_v2
    projected_v3 = replace(
        versions["v2"],
        judge_params={
            **dict(versions["v2"].judge_params),
            "contexts_projection": "faithfulness-contexts.v3",
        },
        material_hash={
            "rubric": versions["v2"].material_hash["rubric"],
            "code": material_digest("faithfulness-contexts.v3"),
        },
    )
    key_v2_v3 = calibration_cache_key(
        definition=projected_v3,
        calibration_set_hash="cal-hash-1",
        regression_set_hash="reg-hash-1",
    )
    assert key_v2_v3 != key_v2
    assert key_v2_v3 != key_v1


async def test_answer_relevance_existing_custom_v2_is_preserved(store):
    """T8：v2 冲突豁免——自定义 v2 保留且不派生新版；v3 预设按既有版本号
    正常注册（携带 v3 材料与 context_policy）。"""
    service = make_service(store)
    metric = "agent.answer_relevance"
    presets = {
        d.version: d
        for d in EvaluationService.preset_definitions("judge")
        if d.definition_id == metric
    }
    custom = replace(
        presets["v2"],
        judge_params={"rubric": "custom"},
        material_hash={"rubric": hashlib.sha256(b"custom").hexdigest()},
    )
    await service.register_definition(custom)
    await _enable_usage(store, metric, "v2")
    await service.register_preset_definitions("judge")
    await service.register_preset_definitions("judge")
    stored = await store.get_definition(metric, "v2")
    assert stored["definition"]["judge_params"] == {"rubric": "custom"}
    # 预设注册后自动使用自然序最新版 v6（自定义 v2 保留但不参与线上）
    selected = await service.definitions_for_target("agent_run")
    assert DefinitionKey(metric, "v6") in selected
    assert all(
        k.definition_version == "v6"
        for k in selected
        if k.definition_id == metric
    )
    # v6 为预设正本注册：材料即 v6 预设材料（任务型请求判分，保留 vision_policy）
    v6 = await store.get_definition(metric, "v6")
    assert v6["definition"]["material_hash"] == presets["v6"].material_hash
    assert v6["definition"]["judge_params"]["vision_policy"] == "same_turn_images.v1"
    with pytest.raises(EvaluationNotFoundError):
        await store.get_definition(metric, "v7")


async def test_preset_model_change_keeps_legacy_version(store):
    service = make_service(store)
    legacy = next(d for d in service.preset_definitions(None)
                  if d.definition_id == "agent.answer_relevance" and d.version == "v6")
    await store.save_definition(definition_to_mapping(replace(legacy, judge_model="old-model")))
    await service.register_preset_definitions("new-model")
    original = await store.get_definition("agent.answer_relevance", "v6")
    assert original["definition"]["judge_model"] == "old-model"
    with pytest.raises(EvaluationNotFoundError):
        await store.get_definition("agent.answer_relevance", "v7")


async def test_internal_registration_does_not_bind_model(store):
    service = make_service(store)
    definition = next(
        d for d in service.preset_definitions(None) if d.method == "llm_judge"
    )
    registered = await service.register_definition(
        replace(definition, judge_model="ignored")
    )
    assert registered["definition"]["judge_model"] is None


def test_next_preset_version_integer_sequential():
    """顺序整数版本规则：空/仅 v1 -> v2；多版本取最大整数后缀 + 1；
    非整数版本（历史 hash 后缀残留）不参与分配。"""
    assert EvaluationService._next_preset_version([]) == "v2"
    assert EvaluationService._next_preset_version(["v1"]) == "v2"
    assert EvaluationService._next_preset_version(["v1", "v3", "v2"]) == "v4"
    assert EvaluationService._next_preset_version(
        ["v1", "v1-abc123def4567890"]
    ) == "v2"
    assert EvaluationService._next_preset_version(["v10", "v2"]) == "v11"


async def test_register_preset_definitions_follow_default_then_provider(store):
    service = make_service(store)
    await service.register_preset_definitions(None)
    before = await store.list_definitions()
    await service.register_preset_definitions("provider-model-1")
    assert await store.list_definitions() == before


async def test_register_preset_definitions_idempotent(store):
    """启动期幂等注册（同版本同内容重放不 409），每个评估器自动启用最新版；
    human 不进入自动展开。"""
    service = make_service(store)
    await service.register_preset_definitions("judge-model-a")
    latest = await store.get_definition_usage("agent.answer_relevance", "v6")
    assert latest is not None
    assert latest["online_enabled"] is True
    for old_version in ("v1", "v2", "v3", "v4", "v5"):
        old_usage = await store.get_definition_usage("agent.answer_relevance", old_version)
        assert old_usage is not None
        assert old_usage["online_enabled"] is False
    assert await store.get_definition_usage("feedback.helpful", "v1") is None

    agent_keys = {
        k.definition_id: k.definition_version
        for k in await service.definitions_for_target("agent_run")
    }
    assert agent_keys["agent.answer_relevance"] == "v6"
    assert agent_keys["agent.answer_faithfulness"] == "v3"
    assert agent_keys["agent.task_success"] == "v2"
    assert "feedback.helpful" not in agent_keys  # human 不展开作业
    experiment_ids = {
        (k.definition_id, k.definition_version)
        for k in await service.definitions_for_target("experiment_item")
    }
    assert ("agent.task_success", "v2") in experiment_ids

    # 幂等重放：同版本同内容不 409，usage 保持最新启用且不重复递增
    revision_before = latest["revision"]
    await service.register_preset_definitions("judge-model-a")
    usage = await store.get_definition_usage("agent.answer_relevance", "v6")
    assert usage["online_enabled"] is True
    assert usage["revision"] == revision_before


async def test_feedback_reuse_only_when_latest_revision(store):
    """#29：幂等键命中但已不是最新 revision 时按新增处理——同分钟
    "有用→无用→有用"的第三击产生新 revision（不复活旧值）。"""
    service = make_service(store)
    await service.register_feedback_helpful_definition()
    request = make_feedback_request(
        target=make_target(
            service="n-agent", kind="agent_run", subject_id="run-29",
            retrieval_id=None,
        ),
        request_key="k-29",
    )
    first = await service.submit_feedback("dashboard", request)
    assert first.revision == 1 and first.reused is False
    # 反向反馈：新 revision 2（无幂等键，直接新增）
    second = await service.submit_feedback(
        "dashboard", make_feedback_request(
            target=make_target(
                service="n-agent", kind="agent_run", subject_id="run-29",
                retrieval_id=None,
            ),
            value=False,
        )
    )
    assert second.revision == 2
    # 第三击：同幂等键（value=True 同 payload）但已不是最新 -> 新 revision
    third = await service.submit_feedback("dashboard", request)
    assert third.reused is False
    assert third.revision == 3
    assert third.feedback_id != first.feedback_id
    # 真正的幂等重放（仍是最新）复用
    replay = await service.submit_feedback("dashboard", request)
    assert replay.reused is True
    assert replay.revision == 3


# ---------------------------------------------------------------------------
# 多值 target_kind 定义映射（T1：definition_to/from_mapping 数组契约）
# ---------------------------------------------------------------------------


class TestDefinitionMappingMultiTarget:
    def _multi_definition(self):
        from dataclasses import replace

        return replace(
            make_definition("kb.mixed", "v1"),
            target_kind=("session_feedback", "agent_run"),
        )

    def test_multi_target_to_mapping_outputs_sorted_array(self):
        mapping = definition_to_mapping(self._multi_definition())
        assert mapping["target_kind"] == ["agent_run", "session_feedback"]

    def test_multi_target_mapping_round_trip(self):
        from dataclasses import replace

        multi = self._multi_definition()
        restored = definition_from_mapping(definition_to_mapping(multi))
        assert restored == multi

    def test_multi_target_reorder_hash_stable(self):
        """target_kind 数组重排在还原后哈希一致（域 VO 字典序规范化）。"""
        from dataclasses import replace

        from app.application.evaluation_calibration import (
            calibration_definition_hash,
        )

        definition = make_definition("kb.mixed", "v1")
        first = replace(
            definition, target_kind=("session_feedback", "agent_run")
        )
        second = replace(
            definition, target_kind=("agent_run", "session_feedback")
        )
        assert first == second
        assert (
            calibration_definition_hash(first)
            == calibration_definition_hash(second)
        )

    def test_multi_target_mapping_rejects_plain_string(self):
        mapping = definition_to_mapping(make_definition("kb.mixed", "v1"))
        mapping["target_kind"] = "agent_run"
        with pytest.raises(EvaluationValidationError):
            definition_from_mapping(mapping)

    def test_multi_target_mapping_rejects_empty_array(self):
        mapping = definition_to_mapping(make_definition("kb.mixed", "v1"))
        mapping["target_kind"] = []
        with pytest.raises(EvaluationValidationError):
            definition_from_mapping(mapping)

    def test_multi_target_mapping_rejects_unknown_member(self):
        mapping = definition_to_mapping(make_definition("kb.mixed", "v1"))
        mapping["target_kind"] = ["agent_run", "experiment"]
        with pytest.raises(EvaluationValidationError):
            definition_from_mapping(mapping)


# ---------------------------------------------------------------------------
# T3 预设多目标正本与显式绑定（multi_target：消除 experiment-v* 镜像副本）
# ---------------------------------------------------------------------------


async def _enable_usage(store, definition_id: str, version: str) -> None:
    usage = await store.get_definition_usage(definition_id, version)
    await store.upsert_definition_usage(
        definition_id,
        version,
        online_enabled=True,
        expected_revision=usage["revision"] if usage else 0,
        updated_by="test",
    )


def _ledger_row_counts(store) -> dict[str, int]:
    """直读账本计数（拒绝写入门禁：错目标不得落任何样本/作业/反馈）。"""
    import sqlite3

    with sqlite3.connect(store.path) as conn:
        tables = (
            "evaluation_samples",
            "evaluation_jobs",
            "evaluation_feedback",
            "evaluation_results",
        )
        return {
            name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
            for name in tables
        }


class TestPresetMultiTarget:
    async def test_preset_definitions_multi_target_no_mirror(self):
        """agent.* 预设以双目标正本注册，不再派生 experiment-v* 镜像版本；
        kb.* 仅 retrieval；scenario_quality v1/v2 各自证据槽不动。"""
        defs = EvaluationService.preset_definitions("judge-model-a")
        by_id: dict[str, list] = {}
        for definition in defs:
            by_id.setdefault(definition.definition_id, []).append(definition)
        dual = ("agent_run", "experiment_item")
        # T3 升版：task_success v2 / scenario_assertions v2；其余正本
        # v1 版本仍在（tool_contract/answer_relevance/faithfulness）
        for definition_id, version in (
            ("agent.task_success", "v2"),
            ("agent.tool_contract", "v1"),
            ("agent.scenario_assertions", "v2"),
            ("agent.answer_relevance", "v1"),
            ("agent.answer_faithfulness", "v1"),
        ):
            d = next(
                v for v in by_id[definition_id] if v.version == version
            )
            assert d.target_kind == dual
        # correctness/completeness 依赖参考答案（线上快照无 reference
        # 槽）：仅 experiment_item，不声明线上目标
        for definition_id in (
            "agent.answer_correctness",
            "agent.answer_completeness",
        ):
            v1 = next(
                d for d in by_id[definition_id] if d.version == "v1"
            )
            assert v1.target_kind == ("experiment_item",)
        # scenario_quality：v1/v3 双目标正本，证据槽各自保留（T3 升版
        # v3 消费适用性判定，v1 仅供重放）
        v1 = next(
            d for d in by_id["agent.scenario_quality"] if d.version == "v1"
        )
        v3 = next(
            d for d in by_id["agent.scenario_quality"] if d.version == "v3"
        )
        assert v1.target_kind == dual
        assert v3.target_kind == dual
        assert v1.required_fields == ("turns",)
        assert v3.required_fields == ("turns", "scenario_evidence")
        for definition_id in (
            "kb.recall_at_5",
            "kb.ndcg_at_5",
            "kb.mrr_at_5",
            "kb.context_relevance",
        ):
            v1 = next(
                d for d in by_id[definition_id] if d.version == "v1"
            )
            assert v1.target_kind == ("retrieval",)
        # 无镜像：20 个正本版本（answer_relevance 含 v3/v4/v5/v6，faithfulness
        # 含 v2/v3，scenario_quality 含 v1/v3），无 experiment-* 版本域
        assert len(defs) == 20
        assert len({(d.definition_id, d.version) for d in defs}) == 20
        assert not any(
            d.version.startswith("experiment-") for d in defs
        )

    async def test_register_preset_multi_target_no_mirror_rows(self, store):
        """启动注册后：experiment_item 成员查询命中正本版本，账本无
        experiment-v* 行，agent_run 与 experiment_item 命中同一批版本。"""
        service = make_service(store)
        await service.register_preset_definitions("judge-model-a")
        exp_rows = await store.list_definitions(
            target_kind="experiment_item"
        )
        by_id = {row["definition_id"]: row for row in exp_rows}
        assert by_id["agent.task_success"]["version"] == "v2"
        assert by_id["agent.answer_correctness"]["version"] == "v1"
        assert by_id["agent.scenario_quality"]["version"] == "v3"
        agent_pairs = {
            (row["definition_id"], row["version"])
            for row in await store.list_definitions(target_kind="agent_run")
        }
        exp_pairs = {
            (row["definition_id"], row["version"]) for row in exp_rows
        }
        # correctness/completeness 仅 experiment_item：agent_run 命中集
        # 是实验命中集去掉这两个依赖参考答案的定义
        reference_only = {"agent.answer_correctness", "agent.answer_completeness"}
        assert agent_pairs == {
            (definition_id, version)
            for definition_id, version in exp_pairs
            if definition_id not in reference_only
        }
        assert not any(
            row["version"].startswith("experiment-")
            for row in await store.list_definitions()
        )

    async def test_definitions_for_target_multi_target_mixed_expansion(
        self, store
    ):
        """双目标都派发当前在线版本，跳过人评和缺 usage 的定义。"""
        service = make_service(store)
        await service.register_preset_definitions("judge-model-a")
        await service.register_preset_definitions("judge-model-b")
        # 模型切换不产生新版本，两个目标都继续使用最新规则 v6。
        candidates = [
            row
            for row in await store.list_definitions(target_kind="agent_run")
            if row["definition_id"] == "agent.answer_relevance"
        ]
        assert len(candidates) == 6
        for row in candidates:
            await _enable_usage(store, row["definition_id"], row["version"])
        # human 定义即使启用也不展开；双目标定义缺 usage 行不展开
        await service.register_feedback_helpful_definition()
        await _enable_usage(store, "feedback.helpful", "v1")
        await store.save_definition({
            "definition_id": "agent.multi_probe",
            "version": "v1",
            "metric_name": "agent.multi_probe",
            "target_kind": ["agent_run", "experiment_item"],
            "method": "deterministic",
        })
        agent_keys = await service.definitions_for_target("agent_run")
        exp_keys = await service.definitions_for_target("experiment_item")
        assert DefinitionKey("agent.answer_relevance", "v6") in agent_keys
        assert DefinitionKey("agent.answer_relevance", "v6") in exp_keys
        assert all(k.definition_id != "feedback.helpful" for k in agent_keys)
        assert DefinitionKey("agent.multi_probe", "v1") not in agent_keys

    async def test_submit_sample_multi_target_rejects_wrong_target(
        self, store
    ):
        """显式绑定校验：定义不含样本实际目标时整体拒绝，任何对应记录
        写入前生效（无样本、无作业落账）。"""
        service = make_service(store)
        await store.save_definition({
            "definition_id": "agent.multi_probe",
            "version": "v1",
            "metric_name": "agent.multi_probe",
            "target_kind": ["agent_run", "experiment_item"],
            "method": "deterministic",
        })
        with pytest.raises(
            EvaluationValidationError,
            match="定义 agent.multi_probe@v1 不适用于目标 session_feedback",
        ):
            await service.submit_sample(make_sample_request(
                target=make_target(
                    service="n-agent",
                    kind="session_feedback",
                    subject_id="sess-1",
                    retrieval_id=None,
                ),
                definitions=(DefinitionKey("agent.multi_probe", "v1"),),
            ))
        assert _ledger_row_counts(store) == {
            "evaluation_samples": 0,
            "evaluation_jobs": 0,
            "evaluation_feedback": 0,
            "evaluation_results": 0,
        }
        # 正目标绑定不受影响：成员命中的定义正常展开作业
        outcome = await service.submit_sample(make_sample_request(
            target=make_target(
                service="n-agent",
                kind="agent_run",
                subject_id="run-1",
                retrieval_id=None,
            ),
            definitions=(DefinitionKey("agent.multi_probe", "v1"),),
        ))
        assert len(outcome.job_ids) == 1

    async def test_submit_sample_multi_target_batch_all_or_nothing(
        self, store
    ):
        """批量绑定：匹配项在前、不匹配项在后，任一不匹配则整体拒绝，
        先校验完整定义引用批次再首次写账（无样本、无作业落账）。"""
        service = make_service(store)
        await store.save_definition({
            "definition_id": "kb.multi_hit",
            "version": "v1",
            "metric_name": "kb.multi_hit",
            "target_kind": ["retrieval"],
            "method": "deterministic",
        })
        await store.save_definition({
            "definition_id": "agent.multi_miss",
            "version": "v1",
            "metric_name": "agent.multi_miss",
            "target_kind": ["agent_run"],
            "method": "deterministic",
        })
        with pytest.raises(
            EvaluationValidationError,
            match="定义 agent.multi_miss@v1 不适用于目标 retrieval",
        ):
            await service.submit_sample(make_sample_request(
                definitions=(
                    DefinitionKey("kb.multi_hit", "v1"),
                    DefinitionKey("agent.multi_miss", "v1"),
                ),
            ))
        assert _ledger_row_counts(store)["evaluation_samples"] == 0
        assert _ledger_row_counts(store)["evaluation_jobs"] == 0
        # 去掉不匹配项后同一请求正常落账
        outcome = await service.submit_sample(make_sample_request(
            definitions=(DefinitionKey("kb.multi_hit", "v1"),),
        ))
        assert len(outcome.job_ids) == 1

    async def test_submit_feedback_multi_target_rejects_wrong_target(
        self, store
    ):
        """人评显式绑定：定义不含反馈目标时拒绝（两条内建人评各自原
        目标），无 feedback/result 落账。"""
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        await service.register_session_feedback_helpful_definition()
        with pytest.raises(
            EvaluationValidationError,
            match="定义 feedback.helpful@v1 不适用于目标 session_feedback",
        ):
            await service.submit_feedback("dashboard", make_feedback_request(
                target=make_target(
                    service="n-agent",
                    kind="session_feedback",
                    subject_id="sess-1",
                    retrieval_id=None,
                ),
            ))
        with pytest.raises(
            EvaluationValidationError,
            match="定义 feedback.session_helpful@v1 不适用于目标 agent_run",
        ):
            await service.submit_feedback("dashboard", make_feedback_request(
                definition_id="feedback.session_helpful",
            ))
        counts = _ledger_row_counts(store)
        assert counts["evaluation_feedback"] == 0
        assert counts["evaluation_results"] == 0

    async def test_submit_feedback_multi_target_rejects_wrong_target_replay(
        self, store
    ):
        """幂等复用前同样校验成员契约：携带已有 request_key 的错目标
        重放按校验错误拒绝，不走复用也不落新账。"""
        service = make_service(store)
        await service.register_feedback_helpful_definition()
        first = await service.submit_feedback(
            "dashboard", make_feedback_request(request_key="k-mt")
        )
        assert first.reused is False
        with pytest.raises(
            EvaluationValidationError,
            match="定义 feedback.helpful@v1 不适用于目标 session_feedback",
        ):
            await service.submit_feedback(
                "dashboard", make_feedback_request(
                    request_key="k-mt",
                    target=make_target(
                        service="n-agent",
                        kind="session_feedback",
                        subject_id="sess-1",
                        retrieval_id=None,
                    ),
                )
            )

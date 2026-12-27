"""评分修订 online-evidence-v1.1 的应用层投影用例（plan T5 S1）。

- 运行评分投影读取绑定修订与派发事实，传入 score_run（T6 才接真实
  派发凭据读取，本任务注入事实验证投影）；
- API composite 附 revision/reason；HTTP/UI 不重新计分；
- 会话按修订分组：混合时顶层不合并，分组等权均值，无值 null；
- 会话覆盖分母 = coverage_run_ids 全部合格运行（含合格受理轮），分子为
  有值的不同运行数；同修订下一个受理轮和一个有效零分轮均值 0、覆盖 1/2
  （AC15）；
- 修订归属冲突/归属不全 → error。
"""
from types import SimpleNamespace

import pytest

from app.application.evaluation_scores import EvaluationScoreService
from app.domain.evaluation.weighted_score import SCORE_REVISION_ONLINE_EVIDENCE

V11 = SCORE_REVISION_ONLINE_EVIDENCE

SAMPLE = {
    "answer": "answer", "tool_calls": [], "contexts": [],
    "capture_completeness": {
        "tool_trace_count": 0, "retrieval_count": 0, "evidence_drops": 0,
    },
}


def _run(run_id, **overrides):
    return {
        "id": run_id, "execution_kind": "dialogue", "status": "completed",
        "started_at": 1, **overrides,
    }


def _input(run_id, value, *, revision=None, metrics=None):
    row = {
        "target_service": "n-agent", "session_id": "conversation",
        "run_id": run_id, "snapshot_ref": "sample",
        "score_revision": revision,
        "metrics": metrics if metrics is not None else [
            {"metric_name": "agent.answer_relevance", "status": "value",
             "typed_value": value, "score_revision": revision},
        ],
    }
    return row


def _receipt_metrics(*, revision):
    return [
        {"metric_name": "agent.answer_relevance", "status": "skipped",
         "typed_value": None, "skip_reason": "not_applicable",
         "definition_id": "agent.answer_relevance", "definition_version": "v6",
         "snapshot_ref": "a", "score_revision": revision},
        {"metric_name": "agent.task_success", "status": "skipped",
         "typed_value": None, "skip_reason": "not_applicable",
         "definition_id": "agent.task_success", "definition_version": "v2",
         "snapshot_ref": "a", "score_revision": revision},
        {"metric_name": "agent.tool_contract", "status": "value",
         "typed_value": True, "score_revision": revision},
    ]


def _service(ledger, *, receipt_facts=None, dispatch_facts=None, registry=None):
    async def snapshot(_):
        return SimpleNamespace(content=SAMPLE)

    async def list_session_runs(session_id):
        if registry is None:
            return None
        return await registry(session_id)

    return EvaluationScoreService(
        ledger, None, load_snapshot=snapshot, list_session_runs=list_session_runs,
        load_receipt_fact=receipt_facts, load_dispatch_facts=dispatch_facts,
    )


class _StaticLedger:
    def __init__(self, rows):
        self._rows = rows

    async def query_composite_run_inputs(self, keys, *, by_session=False,
                                         snapshot_at=None, session_id=None):
        wanted = {key[1] for key in keys}
        column = "session_id" if by_session else "run_id"
        return [row for row in self._rows if row[column] in wanted]


# ---------------------------------------------------------------------------
# 运行评分：revision/reason 投影
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_scores_expose_revision_and_receipt_only_reason():
    """受理轮（正向受理事实）投影为 unscored/receipt_only，API composite
    附 revision/reason；HTTP/UI 不重新计分（服务投影层完成）。"""

    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    row = _input("run-a", None, revision=V11, metrics=_receipt_metrics(revision=V11))

    async def receipt_fact(service, run_id):
        return {"task_created": True, "execution_delivered": False}

    # 受理形态要求任务指标显式适用性同源快照：快照带 applicability 双跳过
    async def snapshot(ref):
        return SimpleNamespace(content={
            **SAMPLE,
            "applicability": {
                "agent.answer_relevance": "not_applicable",
                "agent.task_success": "not_applicable",
            },
        })

    async def lookup(run_id):
        return _run(run_id, session_id="conversation")

    service = EvaluationScoreService(
        _StaticLedger([row]), Evaluations(),
        load_snapshot=snapshot,
        lookup_run=lookup,
        load_receipt_fact=receipt_fact,
    )
    composite = (await service.list_run_scores_page())["items"][0]["composite"]
    assert composite["status"] == "unscored"
    assert composite["value"] is None
    assert composite["reason"] == "receipt_only"
    assert composite["revision"] == V11


@pytest.mark.asyncio
async def test_run_scores_revision_conflict_is_error():
    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    metrics = [
        {"metric_name": "agent.answer_relevance", "status": "value",
         "typed_value": .9, "score_revision": V11},
        {"metric_name": "agent.tool_contract", "status": "value",
         "typed_value": True, "score_revision": "v1"},
    ]
    row = _input("run-a", None, revision=V11, metrics=metrics)
    service = EvaluationScoreService(
        _StaticLedger([row]), Evaluations(),
        load_snapshot=lambda ref: _async(SimpleNamespace(content=SAMPLE)),
    )
    composite = (await service.list_run_scores_page())["items"][0]["composite"]
    assert composite["status"] == "error"
    assert composite["reason"] == "revision_conflict"


@pytest.mark.asyncio
async def test_run_scores_binding_missing_with_result_revision_is_error():
    """归属不全：结果行带修订而运行无绑定 → error（新采集缺失不得回退）。"""
    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    row = _input("run-a", .9, revision=None, metrics=[
        {"metric_name": "agent.answer_relevance", "status": "value",
         "typed_value": .9, "score_revision": V11},
    ])
    service = EvaluationScoreService(
        _StaticLedger([row]), Evaluations(),
        load_snapshot=lambda ref: _async(SimpleNamespace(content=SAMPLE)),
    )
    composite = (await service.list_run_scores_page())["items"][0]["composite"]
    assert composite["status"] == "error"


@pytest.mark.asyncio
async def test_run_scores_legacy_rows_display_v1():
    """旧记录：无绑定、结果行也无修订 → 按 v1 展示。"""
    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    row = _input("run-a", .9, revision=None, metrics=[
        {"metric_name": "agent.answer_relevance", "status": "value",
         "typed_value": .9, "score_revision": None},
    ])

    async def snapshot(ref):
        return SimpleNamespace(content=SAMPLE)

    async def lookup(run_id):
        return _run(run_id, session_id="conversation")

    service = EvaluationScoreService(
        _StaticLedger([row]), Evaluations(),
        load_snapshot=snapshot, lookup_run=lookup,
    )
    composite = (await service.list_run_scores_page())["items"][0]["composite"]
    assert composite["status"] == "value"
    assert composite["revision"] == "v1"


@pytest.mark.asyncio
async def test_dispatch_facts_flow_into_vision_check():
    """派发事实注入投影：图像必需但零出站 → 综合分 insufficient（T6 接
    真实凭据前先以注入事实验证投影链路）。"""

    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    metrics = [
        {"metric_name": "agent.answer_relevance", "status": "skipped",
         "typed_value": None, "skip_reason": "evidence_missing",
         "detail_code": "capability_disabled",
         "definition_id": "agent.answer_relevance",
         "definition_version": "v4", "score_revision": V11},
        {"metric_name": "agent.tool_contract", "status": "value",
         "typed_value": True, "score_revision": V11},
    ]

    async def snapshot(_):
        return SimpleNamespace(content={
            **SAMPLE, "images": [{"ref": "eimage:a"}],
        })

    async def dispatch_facts(service, run_id):
        return {
            "images_required": True,
            "required_image_ids": ["eimage:a"],
            "dispatches": [],
        }

    service = EvaluationScoreService(
        _StaticLedger([_input("run-a", None, revision=V11, metrics=metrics)]),
        Evaluations(), load_snapshot=snapshot, load_dispatch_facts=dispatch_facts,
    )
    composite = (await service.list_run_scores_page())["items"][0]["composite"]
    assert composite["status"] == "insufficient"
    relevance = next(c for c in composite["components"]
                     if c["metric_name"] == "agent.answer_relevance")
    assert relevance["status"] == "insufficient"


# ---------------------------------------------------------------------------
# 会话评分：按修订分组
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_scores_group_by_revision_when_mixed():
    """混合修订（双方均有值）：顶层不合并（value=null），分组等权均值各自回算。"""

    class Ledger(_StaticLedger):
        async def query_composite_session_page(self, **filters):
            return {
                "items": [{"target_service": "n-agent", "session_id": "conversation",
                           "human_feedback": []}],
                "snapshot_at": "evaluation-snapshot",
            }

    rows = [
        _input("run-a", .9, revision="v1"),
        _input("run-b", .6, revision=V11),
    ]

    async def registry(session_id):
        return [_run("run-a", session_id=session_id),
                _run("run-b", session_id=session_id)]

    service = _service(Ledger(rows), registry=registry)
    composite = (await service.list_session_scores_page())["items"][0]["composite"]
    assert composite["status"] == "unscored"
    assert composite["value"] is None
    assert composite["revision"] is None
    groups = {group["revision"]: group for group in composite["revision_groups"]}
    assert groups["v1"] == {
        "revision": "v1", "status": "value", "value": .9,
        "scored_runs": 1, "total_runs": 1,
    }
    assert groups[V11] == {
        "revision": V11, "status": "value", "value": .6,
        "scored_runs": 1, "total_runs": 1,
    }


@pytest.mark.asyncio
async def test_session_scores_single_revision_receipt_plus_zero_mean_zero():
    """同修订下一个受理轮（无值）和一个有效零分轮：均值 0、覆盖 1/2（AC15）。"""

    class Ledger(_StaticLedger):
        async def query_composite_session_page(self, **filters):
            return {
                "items": [{"target_service": "n-agent", "session_id": "conversation",
                           "human_feedback": []}],
                "snapshot_at": "evaluation-snapshot",
            }

    rows = [
        _input("receipt", None, revision=V11,
               metrics=_receipt_metrics(revision=V11)),
        _input("zero", 0, revision=V11),
    ]

    async def receipt_fact(service, run_id):
        return {"task_created": True, "execution_delivered": False}

    async def registry(session_id):
        return [_run("receipt", session_id=session_id),
                _run("zero", session_id=session_id)]

    service = _service(Ledger(rows), receipt_facts=receipt_fact, registry=registry)
    composite = (await service.list_session_scores_page())["items"][0]["composite"]
    # 受理轮不作为一次交付参与均值：分子只含零分轮
    assert composite["status"] == "value"
    assert composite["value"] == 0
    assert composite["scored_runs"] == 1
    assert composite["total_runs"] == 2
    assert composite["revision"] == V11


@pytest.mark.asyncio
async def test_session_scores_ignore_valueless_runs_for_revision_grouping():
    """无值运行不构成修订归属（20261227 修复）：v1 有值运行 + v1.1 仅
    evidence_missing 跳过的运行 → 会话按单一修订 v1 出值，覆盖分母如实
    含无值运行；不产生修订分组，顶层不得降级为 unscored（覆盖率未知）。"""

    class Ledger(_StaticLedger):
        async def query_composite_session_page(self, **filters):
            return {
                "items": [{"target_service": "n-agent", "session_id": "conversation",
                           "human_feedback": []}],
                "snapshot_at": "evaluation-snapshot",
            }

    rows = [
        _input("run-a", 1.0, revision="v1"),
        _input("task-run", None, revision=V11, metrics=[
            {"metric_name": "agent.task_success", "status": "skipped",
             "typed_value": None, "skip_reason": "evidence_missing",
             "score_revision": V11},
        ]),
    ]

    async def registry(session_id):
        return [_run("run-a", session_id=session_id),
                _run("task-run", session_id=session_id)]

    service = _service(Ledger(rows), registry=registry)
    composite = (await service.list_session_scores_page())["items"][0]["composite"]
    assert composite["status"] == "value"
    assert composite["value"] == 1.0
    assert composite["revision"] == "v1"
    assert composite["scored_runs"] == 1
    assert composite["total_runs"] == 2
    assert "revision_groups" not in composite


@pytest.mark.asyncio
async def test_session_scores_group_without_values_is_null():
    """全部运行无值（仅受理/缺证据跳过）：不构成修订分组，顶层按单一修订
    回退 unscored，覆盖率如实计数（20261227 语义精化：无值运行不归属修订）。"""

    class Ledger(_StaticLedger):
        async def query_composite_session_page(self, **filters):
            return {
                "items": [{"target_service": "n-agent", "session_id": "conversation",
                           "human_feedback": []}],
                "snapshot_at": "evaluation-snapshot",
            }

    rows = [
        _input("receipt", None, revision=V11,
               metrics=_receipt_metrics(revision=V11)),
        _input("legacy", None, revision="v1", metrics=[
            {"metric_name": "agent.answer_relevance", "status": "skipped",
             "typed_value": None, "skip_reason": "evidence_missing",
             "score_revision": None},
        ]),
    ]

    async def receipt_fact(service, run_id):
        return {"task_created": True, "execution_delivered": False}

    async def registry(session_id):
        return [_run("receipt", session_id=session_id),
                _run("legacy", session_id=session_id)]

    service = _service(Ledger(rows), receipt_facts=receipt_fact, registry=registry)
    composite = (await service.list_session_scores_page())["items"][0]["composite"]
    assert composite["status"] == "unscored"
    assert composite["value"] is None
    assert composite["revision"] == "v1"
    assert composite["scored_runs"] == 0
    assert composite["total_runs"] == 2
    assert "revision_groups" not in composite


async def _async(value):
    return value


# ---------------------------------------------------------------------------
# I-1 回归：幂等 hash 跨升级兼容（pre-T5 样本行重放不得冲突）
# ---------------------------------------------------------------------------


def _submit_request(**overrides):
    from app.application.evaluation_service import (
        SubmitSampleRequest,
        target_to_mapping,
    )
    from app.domain.evaluation.models import EvaluationTarget

    target = EvaluationTarget(
        service="n-agent", kind="agent_run", subject_id="run-up",
        subject_revision="rev-1", run_id="run-up", session_id="sess-up",
    )
    request = SubmitSampleRequest(
        producer_event_id="evt-cross", service="n-agent", target=target,
    )
    for key, value in overrides.items():
        object.__setattr__(request, key, value)
    return request, target_to_mapping(target)


@pytest.mark.asyncio
async def test_pre_t5_sample_row_replay_is_idempotent_after_upgrade(tmp_path):
    """升级前落库样本（payload 无 score_revision 键）在升级后同请求重放
    仍幂等受理，不得因新键序列化为 null 而变成 hash 冲突。"""
    from app.application.evaluation_service import EvaluationService
    from app.infrastructure.evaluation.store import SQLiteEvaluationStore

    request, target_mapping = _submit_request()
    # pre-T5 payload 基线：与 _sample_payload 同形但不含 score_revision 键
    pre_t5_payload = {
        "producer_event_id": request.producer_event_id,
        "service": request.service,
        "target": target_mapping,
        "evidence_targets": [],
        "snapshot_ref": "",
        "snapshot_hash": "",
        "schema_version": "",
        "captured_at": None,
        "sample_probability": 1.0,
        "sampling_policy_version": "",
        "cohort": "",
        "job_intent": {
            "definitions": [], "mode": "online",
            "experiment_id": None, "replicate": 0,
        },
    }
    store = SQLiteEvaluationStore(str(tmp_path / "eval.db"))
    await store.save_sample(pre_t5_payload)

    service = EvaluationService(store, enabled=True)
    result = await service.submit_sample(request)
    # 修复后 _sample_payload 与 pre-T5 逐字节一致 → 幂等受理同一行
    assert result.sample_id is not None


def test_sample_payload_omits_score_revision_when_unset():
    """显式修订才写入 payload；未指定（None）时省略该键，保持 pre-T5
    payload hash 逐字节不变。"""
    from app.application.evaluation_service import (
        EvaluationService,
        _sha256_hex,
    )

    request, _ = _submit_request()
    service_stub = EvaluationService(None)
    payload = service_stub._sample_payload(request, "coord", "online")
    assert "score_revision" not in payload

    explicit, _ = _submit_request(score_revision="v1")
    payload_explicit = service_stub._sample_payload(explicit, "coord", "online")
    assert payload_explicit["score_revision"] == "v1"

    # pre-T5 兼容基线：None 请求的 payload hash 与手工去掉该键的
    # pre-T5 payload hash 一致
    pre_t5 = {k: v for k, v in payload.items() if k != "score_revision"}
    assert _sha256_hex(payload) == _sha256_hex(pre_t5)

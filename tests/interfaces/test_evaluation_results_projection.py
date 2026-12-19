# tests/interfaces/test_evaluation_results_projection.py
"""T8: 结果投递投影测试（/results 行 deliveries+detail_code、run-scores
成员行 skip_reason/detail_code、路由白名单透传）。

- /chat/evaluations/results 页行新增 ``deliveries: [{sink, status,
  projection_version}]``（先分页结果后同事务聚合各 sink 与投影版本，
  不跨行串挂）与 ``detail_code``（v10 列，值行 None、跳过行落细分码）；
- 旧两段式游标兼容分支与游标 v2 分支均带投影（分页契约不变）；
- run-scores 成员行（metrics）新增 ``skip_reason`` / ``detail_code``，
  run 行形状不变；路由白名单透传新字段（不裁剪）。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from tests.infrastructure.evaluation.test_evaluation_store import (
    _auto_result_payload,
    _definition_payload,
    _fixed_store_now,
    _job_payload,
    _sample_payload,
)
from tests.interfaces.test_evaluation_routes import _ManagementHarness


@pytest.fixture()
def mgmt(tmp_path) -> _ManagementHarness:
    return _ManagementHarness(tmp_path)


def _run(awaitable):
    return asyncio.run(awaitable)


async def _seed_skipped_with_detail_code(
    mgmt: _ManagementHarness,
    *,
    suffix: str,
    detail_code: str | None,
    skip_reason: str = "evidence_missing",
    with_delivery: bool = True,
) -> str:
    """skipped 结果（skip_reason + detail_code，无数值）+ 可选投递行。"""
    store = mgmt.store
    sample_id = await store.save_sample({
        "service": "n-agent",
        "producer_event_id": f"evt-{suffix}",
        "target": {
            "service": "n-agent",
            "kind": "retrieval",
            "subject_id": f"search-{suffix}",
            "subject_revision": "rev-1",
        },
        "snapshot_ref": "",
        "snapshot_hash": "a" * 64,
        "schema_version": "evaluation.sample.v1",
        "captured_at": "2026-11-10T00:00:00+00:00",
        "sample_probability": 1.0,
        "sampling_policy_version": "sp-1",
        "evidence_targets": [],
    })
    job_id = await store.save_job({
        "sample_id": sample_id,
        "definition_id": "def-answer-relevance",
        "definition_version": "v1",
        "requested_by": "eval-worker",
        "idempotency_key": f"idem-{suffix}",
    })
    claimed = await store.claim_next_job("w", 300)
    assert claimed is not None and claimed["job_id"] == job_id
    deliveries = (
        [{
            "sink": "langfuse",
            "projection_version": "score-v1",
            "payload": {"typed_value": None},
        }]
        if with_delivery
        else []
    )
    return await store.commit_result_with_deliveries(
        {
            "job_id": job_id,
            "provenance": "automatic",
            "metric_name": "answer_relevance",
            "metric_version": "v1",
            "status": "skipped",
            "skip_reason": skip_reason,
            "detail_code": detail_code,
            "typed_value": None,
            "passed": None,
            "evidence_hash": "c" * 64,
        },
        deliveries,
        lease_token=claimed["lease_token"],
        job_terminal_status="skipped",
    )


async def _seed_value_with_deliveries(
    mgmt: _ManagementHarness,
    *,
    suffix: str,
    deliveries: list[dict],
) -> str:
    """value 结果 + 自定义投递行（多 sink/多投影版本聚合用）。"""
    store = mgmt.store
    sample_id = await store.save_sample({
        "service": "n-agent",
        "producer_event_id": f"evt-{suffix}",
        "target": {
            "service": "n-agent",
            "kind": "retrieval",
            "subject_id": f"search-{suffix}",
            "subject_revision": "rev-1",
        },
        "snapshot_ref": "",
        "snapshot_hash": "a" * 64,
        "schema_version": "evaluation.sample.v1",
        "captured_at": "2026-11-10T00:00:00+00:00",
        "sample_probability": 1.0,
        "sampling_policy_version": "sp-1",
        "evidence_targets": [],
    })
    job_id = await store.save_job({
        "sample_id": sample_id,
        "definition_id": "def-answer-relevance",
        "definition_version": "v1",
        "requested_by": "eval-worker",
        "idempotency_key": f"idem-{suffix}",
    })
    claimed = await store.claim_next_job("w", 300)
    assert claimed is not None and claimed["job_id"] == job_id
    return await store.commit_result_with_deliveries(
        {
            "job_id": job_id,
            "provenance": "automatic",
            "metric_name": "answer_relevance",
            "metric_version": "v1",
            "status": "value",
            "typed_value": 0.7,
            "passed": True,
            "evidence_hash": "c" * 64,
        },
        deliveries,
        lease_token=claimed["lease_token"],
        job_terminal_status="succeeded",
    )


# ---------------------------------------------------------------------------
# /results 页行投影
# ---------------------------------------------------------------------------


def test_results_page_rows_carry_deliveries_and_detail_code(
    mgmt: _ManagementHarness,
) -> None:
    seeded = _run(mgmt._seed_sample_job())
    resp = mgmt.get("/chat/evaluations/results")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["result_id"] == seeded["result_id"]
    # detail_code 键恒在（值行为 None）
    assert "detail_code" in item
    assert item["detail_code"] is None
    # deliveries 聚合各 sink 与投影版本（同事务，页内一致）
    assert item["deliveries"] == [{
        "sink": "langfuse",
        "status": "pending",
        "projection_version": "score-v1",
    }]
    # 既有契约不变：解释正文只在详情返回
    assert "explanation" not in item
    assert "snapshot_content" not in item


def test_results_page_detail_code_for_skipped_row(
    mgmt: _ManagementHarness,
) -> None:
    _run(_seed_skipped_with_detail_code(
        mgmt, suffix="skip-1", detail_code="image_missing"
    ))
    resp = mgmt.get("/chat/evaluations/results?status=skipped")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["status"] == "skipped"
    assert item["skip_reason"] == "evidence_missing"
    assert item["detail_code"] == "image_missing"
    assert item["typed_value"] is None
    assert item["deliveries"][0]["sink"] == "langfuse"
    assert item["deliveries"][0]["status"] == "pending"


def test_results_page_deliveries_aggregate_sinks_and_versions(
    mgmt: _ManagementHarness,
) -> None:
    result_id = _run(_seed_value_with_deliveries(
        mgmt,
        suffix="multi-1",
        deliveries=[
            {
                "sink": "langfuse",
                "projection_version": "score-v1",
                "payload": {"value": 0.7},
            },
            {"sink": "otel", "projection_version": "trace-v1"},
        ],
    ))
    # langfuse 投递推进 accepted：投影反映当前状态
    rows = _run(mgmt.store.list_deliveries(result_id))
    langfuse_id = next(
        r["delivery_id"] for r in rows if r["sink"] == "langfuse"
    )
    _run(mgmt.store.record_delivery_transition(
        langfuse_id, "accepted", now=datetime.now(timezone.utc),
    ))
    resp = mgmt.get("/chat/evaluations/results")
    item = resp.json()["items"][0]
    by_sink = {d["sink"]: d for d in item["deliveries"]}
    assert set(by_sink) == {"langfuse", "otel"}
    assert by_sink["langfuse"]["status"] == "accepted"
    assert by_sink["langfuse"]["projection_version"] == "score-v1"
    assert by_sink["otel"]["status"] == "pending"
    assert by_sink["otel"]["projection_version"] == "trace-v1"


def test_results_page_deliveries_not_cross_attached(
    mgmt: _ManagementHarness,
) -> None:
    """无投递结果的行 deliveries 为空列表，不串挂其他行的投递。"""
    _run(mgmt._seed_sample_job(sample_id_suffix="-with"))
    _run(_seed_skipped_with_detail_code(
        mgmt, suffix="skip-2", detail_code="policy_denied",
        with_delivery=False,
    ))
    resp = mgmt.get("/chat/evaluations/results?status=skipped")
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["detail_code"] == "policy_denied"
    assert items[0]["deliveries"] == []


def test_results_legacy_cursor_page_also_projects_deliveries(
    mgmt: _ManagementHarness,
) -> None:
    """旧两段式游标兼容分支与 v2 分支均带投影（分页契约不变）。

    routes 首页（无游标）走 v2 分支；legacy 分支用 history b64
    {"c","r"} 游标显式进入（_classify_result_cursor 判 legacy ->
    service legacy_cursor=True -> store 兼容分支）。"""
    _run(mgmt._seed_sample_job(sample_id_suffix="-1"))
    _run(mgmt._seed_sample_job(sample_id_suffix="-2"))
    first = mgmt.get("/chat/evaluations/results?limit=1")
    assert first.status_code == 200
    body = first.json()
    assert len(body["items"]) == 1
    assert "deliveries" in body["items"][0]
    assert body["next_cursor"]
    # 构造旧两段式游标（首页最旧行的 created_at|result_id，history b64
    # 编码）；第二页返回更旧行
    import base64
    import json as _json

    boundary = body["items"][0]
    legacy_cursor = base64.urlsafe_b64encode(_json.dumps(
        {"c": boundary["created_at"], "r": boundary["result_id"]},
        sort_keys=True,
    ).encode("utf-8")).decode("ascii")
    second = mgmt.get(
        "/chat/evaluations/results?limit=1&cursor=" + legacy_cursor
    )
    assert second.status_code == 200
    page2 = second.json()
    assert len(page2["items"]) == 1
    item = page2["items"][0]
    assert "deliveries" in item
    assert item["deliveries"][0]["sink"] == "langfuse"


# ---------------------------------------------------------------------------
# run-scores 成员行投影
# ---------------------------------------------------------------------------

_RUN_SCORES_SNAP = "2026-11-21T00:00:00+00:00"


def _ts(step: int) -> str:
    return f"2026-11-20T{10 + step // 60:02d}:{step % 60:02d}:00+00:00"


async def _seed_run_metric(
    store,
    *,
    ts: str,
    run_id: str,
    session_id: str | None = None,
    status: str = "value",
    typed_value=0.87,
    skip_reason: str | None = None,
    detail_code: str | None = None,
    metric_name: str = "answer_relevance",
    definition_id: str = "def-A",
) -> str:
    target = {
        "service": "n-agent",
        "kind": "agent_run",
        "subject_id": f"subject-{run_id}",
        "subject_revision": "rev-1",
        "run_id": run_id,
    }
    if session_id is not None:
        target["session_id"] = session_id
    with _fixed_store_now(ts):
        await store.save_definition(_definition_payload(
            definition_id=definition_id, metric_name=metric_name,
        ))
        sample_id = await store.save_sample(_sample_payload(
            producer_event_id=uuid4().hex, target=target, service="n-agent",
        ))
        job_id = await store.save_job(_job_payload(
            sample_id,
            definition_id=definition_id,
            definition_version="v1",
            idempotency_key=uuid4().hex,
        ))
        payload = _auto_result_payload(
            job_id,
            metric_name=metric_name,
            metric_version="v1",
            status=status,
            typed_value=typed_value,
            skip_reason=skip_reason,
            detail_code=detail_code,
        )
        return await store.save_result(payload)


def test_run_scores_member_rows_carry_skip_reason_and_detail_code(
    mgmt: _ManagementHarness,
) -> None:
    store = mgmt.store
    _run(_seed_run_metric(
        store, ts=_ts(1), run_id="run-1", session_id="sess-1",
        status="skipped", typed_value=None,
        skip_reason="not_applicable", detail_code="policy_denied",
        metric_name="faithfulness", definition_id="def-faith",
    ))
    _run(_seed_run_metric(
        store, ts=_ts(2), run_id="run-1", session_id="sess-1",
        status="value", detail_code=None, definition_id="def-rel",
        metric_name="answer_relevance",
    ))
    resp = mgmt.get("/chat/evaluations/run-scores")
    assert resp.status_code == 200
    body = resp.json()
    by_run = {row["run_id"]: row for row in body["items"]}
    assert set(by_run) == {"run-1"}
    metrics = {
        m["metric_name"]: m for m in by_run["run-1"]["metrics"]
    }
    # 成员行新增 skip_reason / detail_code（值行为 None）
    value_metric = metrics["answer_relevance"]
    assert value_metric["skip_reason"] is None
    assert value_metric["detail_code"] is None
    skipped_metric = metrics["faithfulness"]
    assert skipped_metric["status"] == "skipped"
    assert skipped_metric["skip_reason"] == "not_applicable"
    assert skipped_metric["detail_code"] == "policy_denied"
    assert skipped_metric["typed_value"] is None
    # run 行形状不变（成员行扩展不改变组行键）
    row = by_run["run-1"]
    assert set(row) == {
        "target_service", "run_id", "session_id",
        "last_created_at", "result_count", "metrics",
    }


def test_run_scores_store_entry_matches_route_projection(
    mgmt: _ManagementHarness,
) -> None:
    """store 入口与路由投影同形状（路由白名单透传，不裁剪新字段）。"""
    store = mgmt.store
    _run(_seed_run_metric(
        store, ts=_ts(3), run_id="run-store", session_id="sess-2",
        status="skipped", typed_value=None,
        skip_reason="evidence_missing", detail_code="image_missing",
    ))
    page = _run(store.query_run_scores_page_counted())
    assert page["total_count"] == 1
    metric = page["items"][0]["metrics"][0]
    assert metric["skip_reason"] == "evidence_missing"
    assert metric["detail_code"] == "image_missing"
    assert metric["result_id"]

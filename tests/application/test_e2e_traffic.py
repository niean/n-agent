import sqlite3

import pytest

from tests.infrastructure.evaluation.test_run_scores_page import (
    EvaluationValidationError, SQLiteEvaluationStore, _run_target,
    _seed_auto_raw, _seed_human_result, _ts,
)


@pytest.mark.asyncio
async def test_session_traffic_and_production_metrics(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    for i, sid in enumerate(("E2E-live", "e2e-one", "eval-e2e-two", "registered"), 1):
        await _seed_auto_raw(store, ts=_ts(i), run_id=str(i), session_id=sid)
        if i == 1:
            baseline = await store.aggregate_metric_results()
    await _seed_human_result(
        store, definition_id="def-H", definition_version="v1",
        metric_name="human_metric", target=_run_target("4", "registered"),
    )
    with store._connect() as conn:
        conn.execute("INSERT INTO evaluation_e2e_sessions "
                     "(service, session_id, run_id, case_id, source) "
                     "VALUES ('n-agent', 'registered', '4', 'case', 'cli')")
    assert await store.aggregate_metric_results() == baseline
    page = await store.query_composite_session_page(traffic="production", limit=1)
    assert page["total_count"] == 1
    assert page["items"][0]["is_e2e"] is False
    assert page["items"][0]["session_id"] == "E2E-live"
    page = await store.query_composite_session_page(traffic="e2e", limit=1)
    assert page["total_count"] == 3
    assert page["items"][0]["is_e2e"] is True
    for filters in ({}, {"traffic": "e2e", "score_filter": "full"}):
        with pytest.raises(EvaluationValidationError):
            await store.query_composite_session_page(cursor=page["next_cursor"], **filters)

    with store._connect() as conn:
        conn.execute("DROP TABLE evaluation_e2e_sessions")
    with pytest.raises(sqlite3.OperationalError):
        await store.aggregate_metric_results()


@pytest.mark.asyncio
async def test_only_test_metrics_and_legacy_session_feedback(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    await _seed_auto_raw(store, ts=_ts(1), run_id="run", session_id="eval-e2e-old")
    await _seed_human_result(store, target={
        "service": "other", "kind": "session_feedback",
        "subject_id": "legacy", "subject_revision": "rev-1",
    })
    with store._connect() as conn:
        conn.execute("INSERT INTO evaluation_e2e_sessions "
                     "(service, session_id, run_id, case_id, source) "
                     "VALUES ('other', 'legacy', 'run', 'case', 'cli')")
    assert await store.aggregate_metric_results() == []
    rows = await store.query_composite_session_page(session_id="legacy", traffic="e2e")
    assert rows["items"][0]["human_feedback"]
    await _seed_auto_raw(store, ts=_ts(2), run_id="live", session_id="legacy")
    production = await store.query_composite_session_page(
        traffic="production", session_id="legacy", created_from=_ts(1), created_to=_ts(3),
    )
    assert production["total_count"] == 1
    assert production["items"][0]["target_service"] == "n-agent"


@pytest.mark.asyncio
async def test_metrics_resolve_only_unambiguous_online_runs(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    await _seed_auto_raw(store, ts=_ts(1), run_id="run", session_id="e2e-test")
    await _seed_auto_raw(store, ts=_ts(2), run_id="run")
    await _seed_human_result(store, target=_run_target("run"))
    assert await store.aggregate_metric_results() == []
    await _seed_auto_raw(store, ts=_ts(3), run_id="run", session_id="live")
    metrics = await store.aggregate_metric_results()
    assert sum(group["status_counts"]["value"] for group in metrics) == 3


@pytest.mark.asyncio
async def test_session_tombstone_keeps_direct_and_inferred_scores_out_of_production(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    await _seed_auto_raw(store, ts=_ts(1), run_id="live", session_id="production")
    baseline = await store.aggregate_metric_results()
    await _seed_auto_raw(store, ts=_ts(2), run_id="test", session_id="registered")
    await _seed_auto_raw(store, ts=_ts(3), run_id="test")
    await _seed_human_result(store, target=_run_target("test"))
    await _seed_human_result(store, target={
        "service": "n-agent", "kind": "session_feedback",
        "subject_id": "registered", "subject_revision": "rev-1",
    })
    with store._connect() as conn:
        conn.execute("INSERT INTO evaluation_e2e_sessions "
                     "(service, session_id, run_id, case_id, source) "
                     "VALUES ('n-agent', 'registered', 'suite', 'case', 'cli')")
    assert await store.aggregate_metric_results() == baseline
    await store.record_deletion_tombstone({"subject_kind": "session", "subject_id": "registered"})
    with store._connect() as conn:
        assert not conn.execute("SELECT 1 FROM evaluation_e2e_sessions").fetchone()
    assert await store.aggregate_metric_results() == baseline

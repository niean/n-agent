from types import SimpleNamespace

import pytest

from app.application.evaluation_scores import EvaluationScoreService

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


def _input(run_id, value):
    return {
        "target_service": "n-agent", "session_id": "conversation", "run_id": run_id,
        "snapshot_ref": "sample",
        "metrics": [{"metric_name": "agent.answer_relevance", "status": "value", "typed_value": value}],
    }


@pytest.mark.asyncio
async def test_run_score_keeps_all_inputs_when_result_filter_changes():
    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {
                "items": [{**_input("a", .9), "metrics": [] if filters else ["visible metrics"]}],
                "snapshot_at": "evaluation-snapshot",
            }

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at):
            assert keys == [("n-agent", "a")]
            assert snapshot_at == "evaluation-snapshot"
            return [_input("a", .9)]

    async def snapshot(ref):
        assert ref == "sample"
        return SimpleNamespace(content=SAMPLE)

    async def lookup(run_id):
        return _run(run_id)

    service = EvaluationScoreService(Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup)
    filtered = (await service.list_run_scores_page(status="skipped"))["items"][0]
    original = (await service.list_run_scores_page())["items"][0]
    assert filtered["metrics"] != original["metrics"]
    assert filtered["composite"] == original["composite"]
    assert filtered["composite"]["value"] == pytest.approx(.9)


@pytest.mark.asyncio
async def test_session_score_reads_an_entire_session_and_counts_finished_unsampled_runs():
    class Ledger:
        async def query_composite_session_page(self, **filters):
            return {
                "items": [
                    {"target_service": "n-agent", "session_id": "conversation", "human_feedback": []},
                    {"target_service": "n-agent", "session_id": "human-only", "human_feedback": [{"result_id": "fb"}]},
                ],
                "snapshot_at": "evaluation-snapshot",
            }

        async def query_composite_run_inputs(self, keys, *, by_session, snapshot_at):
            assert by_session and snapshot_at == "evaluation-snapshot"
            assert keys == [("n-agent", "conversation"), ("n-agent", "human-only")]
            return [_input("a", .9), _input("b", .6)]

    async def snapshot(_):
        return SimpleNamespace(content=SAMPLE)

    async def registry(session_id):
        if session_id == "human-only":
            return []
        return [
            _run("a"), _run("b"), _run("unsampled", status="failed"),
            _run("still-running", status="running"),
            _run("never-started", status="not_started", started_at=None),
            _run("deleted", business_owner_deleted_at=2),
        ]

    service = EvaluationScoreService(Ledger(), None, load_snapshot=snapshot, list_session_runs=registry)
    session, human = (await service.list_session_scores_page())["items"]
    assert session["composite"] == {"status": "value", "value": .75, "scored_runs": 2, "total_runs": 3}
    assert human["human_feedback"] == [{"result_id": "fb"}]
    assert human["composite"]["status"] == "unscored"

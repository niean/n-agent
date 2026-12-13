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
    calls = []

    class Evaluations:
        async def list_run_scores_page(self, **filters):
            calls.append(("page", dict(filters)))
            return {
                "items": [
                    {**_input("a", .9), "metrics": [] if filters.get("status") else ["visible metrics"]}
                ],
                "snapshot_at": "evaluation-snapshot",
            }

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at, session_id=None):
            calls.append(("ledger", list(keys), snapshot_at, session_id))
            return [_input("a", .9)]

    async def snapshot(ref):
        assert ref == "sample"
        return SimpleNamespace(content=SAMPLE)

    async def lookup(run_id):
        return _run(run_id, session_id="A")

    service = EvaluationScoreService(Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup)
    filtered = (await service.list_run_scores_page(
        session_id="A", status="skipped", created_from="2026-01-01T00:00:00Z",
        definition_id="d1", provenance="online",
    ))["items"][0]
    original = (await service.list_run_scores_page(session_id="A"))["items"][0]
    assert filtered["metrics"] != original["metrics"]
    assert filtered["composite"] == original["composite"]
    assert filtered["composite"]["value"] == pytest.approx(.9)
    # 分页与账本实参：会话筛选同一 A，账本仅见本页键与原快照，与
    # 日期/定义/来源/状态变化无关
    assert [entry[1]["session_id"] for entry in calls if entry[0] == "page"] == ["A", "A"]
    ledger_calls = [entry[1:] for entry in calls if entry[0] == "ledger"]
    assert ledger_calls == [
        ([("n-agent", "a")], "evaluation-snapshot", "A"),
        ([("n-agent", "a")], "evaluation-snapshot", "A"),
    ]


@pytest.mark.asyncio
async def test_run_scores_page_local_evidence_gated_by_session_filter():
    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{**_input("a", .9)}], "snapshot_at": "evaluation-snapshot"}

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at, session_id=None):
            return [_input("a", .9)]

    async def snapshot(_):
        return SimpleNamespace(content=SAMPLE)

    async def lookup(run_id):
        # 本地 run 证据可改变综合分：有证据时 task_success 转不适用，
        # 综合分由 insufficient 变为可计值
        return _run(run_id, session_id="B")

    async def no_run(_):
        return None

    service = EvaluationScoreService(Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup)
    baseline = EvaluationScoreService(Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=no_run)
    matched = (await service.list_run_scores_page(session_id="B"))["items"][0]["composite"]
    mismatched = (await service.list_run_scores_page(session_id="A"))["items"][0]["composite"]
    unfiltered = (await service.list_run_scores_page())["items"][0]["composite"]
    no_evidence = (await baseline.list_run_scores_page(session_id="A"))["items"][0]["composite"]
    # 匹配：本地证据生效并改变综合分
    assert matched["value"] == pytest.approx(.9)
    # 错配与无本地 run 证据一致（insufficient）
    assert mismatched == no_evidence
    assert mismatched["status"] == "insufficient"
    # 无筛选：保持既有路径，证据不因会话缺失被剔除
    assert unfiltered["value"] == pytest.approx(.9)


@pytest.mark.asyncio
async def test_run_scores_page_local_evidence_gated_when_run_session_missing():
    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{**_input("a", .9)}], "snapshot_at": "evaluation-snapshot"}

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at, session_id=None):
            return [_input("a", .9)]

    async def snapshot(_):
        return SimpleNamespace(content=SAMPLE)

    async def lookup(run_id):
        return _run(run_id)

    service = EvaluationScoreService(Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup)
    filtered = (await service.list_run_scores_page(session_id="A"))["items"][0]["composite"]
    unfiltered = (await service.list_run_scores_page())["items"][0]["composite"]
    # run 行缺失 session_id 时按无本地 run 证据计分
    assert filtered["status"] == "insufficient"
    assert unfiltered["value"] == pytest.approx(.9)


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

        async def query_composite_run_inputs(self, keys, *, by_session, snapshot_at, session_id=None):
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


@pytest.mark.asyncio
async def test_session_scores_page_forwards_session_filter_and_scopes_inputs():
    calls = []

    class Ledger:
        async def query_composite_session_page(self, **filters):
            calls.append(("session_page", dict(filters)))
            return {
                "items": [
                    {"target_service": "n-agent", "session_id": "A", "human_feedback": []},
                    {"target_service": "other", "session_id": "A", "human_feedback": [{"result_id": "fb"}]},
                ],
                "snapshot_at": "evaluation-snapshot",
            }

        async def query_composite_run_inputs(self, keys, *, by_session, snapshot_at, session_id=None):
            calls.append(("inputs", list(keys), by_session, snapshot_at, session_id))
            return [
                row for key in keys
                for row in (
                    [{**_input("a", .9), "session_id": "A"}] if key == ("n-agent", "A")
                    else [{**_input("a", .5), "target_service": "other", "session_id": "A"}]
                )
            ]

    async def snapshot(_):
        return SimpleNamespace(content=SAMPLE)

    async def registry(session_id):
        return [_run("a")]

    service = EvaluationScoreService(Ledger(), None, load_snapshot=snapshot, list_session_runs=registry)
    page = await service.list_session_scores_page(session_id="A")
    # 会话筛选透传分页查询；by_session 输入仅带本页服务会话键与原快照
    assert calls == [
        (
            "session_page",
            {"cursor": None, "limit": 50, "created_from": None, "created_to": None, "session_id": "A"},
        ),
        (
            "inputs",
            [("n-agent", "A"), ("other", "A")],
            True,
            "evaluation-snapshot",
            None,
        ),
    ]
    nagent, other = page["items"]
    # 同名会话跨服务综合分与人评不串行：n-agent 有本地 registry 证据可计值，
    # other 无 registry 证据不计分；人评随各自 item 透传
    assert nagent["composite"] == {"status": "value", "value": .9, "scored_runs": 1, "total_runs": 1}
    assert nagent["human_feedback"] == []
    assert other["composite"] == {"status": "unscored", "value": None, "scored_runs": 0, "total_runs": None}
    assert other["human_feedback"] == [{"result_id": "fb"}]

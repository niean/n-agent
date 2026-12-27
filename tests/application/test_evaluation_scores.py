from types import SimpleNamespace

import pytest

from app.application.evaluation_scores import EvaluationScoreService
from app.domain.evaluation.models import EvaluationValidationError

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
    assert session["composite"] == {"status": "value", "value": .75, "scored_runs": 2,
                                    "total_runs": 3, "revision": "v1"}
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
            {"cursor": None, "limit": 50, "created_from": None, "created_to": None,
             "session_id": "A", "traffic": "all", "score_filter": None},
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
    assert nagent["composite"] == {"status": "value", "value": .9, "scored_runs": 1,
                                   "total_runs": 1, "revision": "v1"}
    assert nagent["human_feedback"] == []
    assert other["composite"] == {"status": "unscored", "value": None, "scored_runs": 0,
                                  "total_runs": None, "revision": "v1"}
    assert other["human_feedback"] == [{"result_id": "fb"}]


def _dialogue_sample(**overrides):
    sample = {
        "answer": "answer", "contexts": [],
        "tool_calls": [{"tool": "write_file"}],
        "capture_completeness": {
            "tool_trace_count": 1, "retrieval_count": 0, "evidence_drops": 0,
        },
        **overrides,
    }
    return sample


def _task_row(run_id="run-a", *, run_ref="run-ref", task_ref="task-ref",
              run_metrics=None, version="v1", skip_reason="evidence_missing",
              definition_id="agent.task_success"):
    metrics = [
        {"metric_name": "agent.answer_relevance", "status": "value", "typed_value": .9},
        {"metric_name": "agent.tool_contract", "status": "value", "typed_value": True},
        *(run_metrics or []),
        {
            "metric_name": "agent.task_success", "status": "skipped",
            "typed_value": None, "skip_reason": skip_reason,
            "definition_id": definition_id, "definition_version": version,
            "snapshot_ref": task_ref,
        },
    ]
    return {
        "target_service": "n-agent", "session_id": "conversation",
        "run_id": run_id, "snapshot_ref": run_ref, "metrics": metrics,
    }


@pytest.mark.asyncio
async def test_score_uses_task_job_snapshot_without_exposing_internal_refs():
    explicit = {"agent.task_success": "not_applicable"}
    snapshots = {
        "run-ref": _dialogue_sample(),
        "task-ref": {"applicability": explicit},
    }
    loads = []

    async def snapshot(ref):
        loads.append(ref)
        return SimpleNamespace(content=snapshots[ref])

    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at, session_id=None):
            return [_task_row()]

    async def lookup(run_id):
        return _run(run_id, session_id="conversation")

    service = EvaluationScoreService(
        Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup,
    )
    item = (await service.list_run_scores_page())["items"][0]
    assert item["composite"]["status"] == "value"
    assert item["composite"]["value"] == pytest.approx(.925)
    task = next(c for c in item["composite"]["components"]
                if c["metric_name"] == "agent.task_success")
    assert task["status"] == "not_applicable"
    assert task["reason"] == "本轮为对话或任务受理，不评价任务执行结果"
    assert loads == ["run-ref", "task-ref"]
    assert "run-ref" not in str(item) and "task-ref" not in str(item)
    assert all("snapshot_ref" not in c and "definition_id" not in c
               for c in item["composite"]["components"])


@pytest.mark.asyncio
async def test_score_reuses_same_snapshot_ref_for_task_metric():
    explicit = {"agent.task_success": "not_applicable"}
    shared = _dialogue_sample(applicability=explicit)
    loads = []

    async def snapshot(ref):
        loads.append(ref)
        return SimpleNamespace(content=shared)

    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at, session_id=None):
            return [_task_row(run_ref="shared", task_ref="shared")]

    async def lookup(run_id):
        return _run(run_id, session_id="conversation")

    service = EvaluationScoreService(
        Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup,
    )
    item = (await service.list_run_scores_page())["items"][0]
    assert item["composite"]["value"] == pytest.approx(.925)
    assert loads == ["shared"]


@pytest.mark.asyncio
async def test_task_snapshot_failure_degrades_to_legacy_inference():
    loads = []

    async def snapshot(ref):
        loads.append(ref)
        if ref == "task-ref":
            raise ValueError("secret body must not be logged")
        return SimpleNamespace(content=_dialogue_sample())  # write_file 旧逻辑缺证

    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at, session_id=None):
            return [_task_row()]

    async def lookup(run_id):
        return _run(run_id, session_id="conversation")

    service = EvaluationScoreService(
        Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup,
    )
    item = (await service.list_run_scores_page())["items"][0]
    assert loads == ["run-ref", "task-ref"]
    assert item["composite"]["status"] == "insufficient"


@pytest.mark.asyncio
async def test_non_builtin_task_metric_does_not_load_extra_snapshot():
    loads = []

    async def snapshot(ref):
        loads.append(ref)
        return SimpleNamespace(content=_dialogue_sample(
            applicability={"agent.task_success": "not_applicable"},
        ))

    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at, session_id=None):
            return [_task_row(definition_id="custom.task_success")]

    async def lookup(run_id):
        return _run(run_id, session_id="conversation")

    service = EvaluationScoreService(
        Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup,
    )
    item = (await service.list_run_scores_page())["items"][0]
    assert loads == ["run-ref"]
    assert item["composite"]["status"] == "insufficient"


@pytest.mark.asyncio
async def test_session_scores_use_task_snapshot_same_as_run_scores():
    explicit = {"agent.task_success": "not_applicable"}
    snapshots = {
        "run-ref": _dialogue_sample(),
        "task-ref": {"applicability": explicit},
    }
    loads = []

    async def snapshot(ref):
        loads.append(ref)
        return SimpleNamespace(content=snapshots[ref])

    class Ledger:
        async def query_composite_session_page(self, **filters):
            return {
                "items": [{"target_service": "n-agent", "session_id": "conversation",
                           "human_feedback": []}],
                "snapshot_at": "evaluation-snapshot",
            }

        async def query_composite_run_inputs(self, keys, *, by_session, snapshot_at, session_id=None):
            return [{**_task_row(), "session_id": "conversation"}]

    async def registry(session_id):
        return [_run("run-a", session_id=session_id)]

    service = EvaluationScoreService(
        Ledger(), None, load_snapshot=snapshot, list_session_runs=registry,
    )
    item = (await service.list_session_scores_page())["items"][0]
    assert item["composite"] == {
        "status": "value", "value": .925, "scored_runs": 1, "total_runs": 1,
        "revision": "v1",
    }
    assert loads == ["run-ref", "task-ref"]


@pytest.mark.asyncio
async def test_task_exemption_blocked_when_ledger_session_conflicts_with_registry():
    explicit = {"agent.task_success": "not_applicable"}
    snapshots = {
        "run-ref": _dialogue_sample(),
        "task-ref": {"applicability": explicit},
    }

    async def snapshot(ref):
        return SimpleNamespace(content=snapshots[ref])

    class Evaluations:
        async def list_run_scores_page(self, **filters):
            return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                    "snapshot_at": "evaluation-snapshot"}

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at, session_id=None):
            return [_task_row()]

    async def lookup(run_id):
        return _run(run_id, session_id="other-session")

    service = EvaluationScoreService(
        Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup,
    )
    unfiltered = (await service.list_run_scores_page())["items"][0]["composite"]
    filtered = (await service.list_run_scores_page(
        session_id="conversation",
    ))["items"][0]["composite"]
    # 账本会话 conversation 与登记会话 other-session 冲突：两路径都不得应用任务豁免
    assert unfiltered["status"] == "insufficient"
    assert unfiltered["value"] is None
    assert filtered == unfiltered


@pytest.mark.asyncio
async def test_session_task_exemption_blocked_when_registry_session_conflicts():
    explicit = {"agent.task_success": "not_applicable"}
    snapshots = {
        "run-ref": _dialogue_sample(),
        "task-ref": {"applicability": explicit},
    }

    async def snapshot(ref):
        return SimpleNamespace(content=snapshots[ref])

    class Ledger:
        async def query_composite_session_page(self, **filters):
            return {
                "items": [{"target_service": "n-agent", "session_id": "conversation",
                           "human_feedback": []}],
                "snapshot_at": "evaluation-snapshot",
            }

        async def query_composite_run_inputs(self, keys, *, by_session, snapshot_at, session_id=None):
            return [{**_task_row(), "session_id": "conversation"}]

    async def registry(session_id):
        return [_run("run-a", session_id="other-session")]

    service = EvaluationScoreService(
        Ledger(), None, load_snapshot=snapshot, list_session_runs=registry,
    )
    item = (await service.list_session_scores_page())["items"][0]
    assert item["composite"]["status"] == "unscored"
    assert item["composite"]["value"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("version,ref,expected", [
    ("v3", "sample", ["text_only_image"]), ("v4", "sample", []), ("v5", "sample", []),
    ("v3", "other", []),
])
async def test_image_score_scope_is_bound_to_metric_snapshot(version, ref, expected):
    row = _input("a", 0)
    row["metrics"][0].update(definition_id="agent.answer_relevance",
                             definition_version=version, snapshot_ref=ref)

    class Ledger:
        async def query_composite_session_page(self, **kw):
            return {"items": [{"target_service": "n-agent", "session_id": "conversation"}],
                    "snapshot_at": "cutoff"}

        async def query_composite_run_inputs(self, *args, **kw):
            return [row]

    async def snapshot(_):
        return SimpleNamespace(content={**SAMPLE, "images": [{"ref": "never-expose"}]})

    async def registry(_):
        return [_run("a", session_id="conversation")]

    service = EvaluationScoreService(Ledger(), None, load_snapshot=snapshot, list_session_runs=registry)
    item = (await service.list_session_scores_page())["items"][0]
    assert item["composite"]["value"] == 0
    assert item["composite"].get("notices", []) == expected
    assert "never-expose" not in str(item)


@pytest.mark.parametrize("value,ref,tools,notes", [
    (.8, "sample", ["search_knowledge"], ["unsupported_claims"]),
    (1, "sample", ["search_knowledge"], []),
    (.8, "other", ["search_knowledge"], []),
    (.8, "sample", ["create_task"], ["unsupported_claims", "task_request"]),
    (None, "sample", ["create_task"], ["task_request"]),
])
def test_score_notices_use_same_evidence_without_content(value, ref, tools, notes):
    from app.application.evaluation_scores import _score_notices

    row = _input("a", value)
    row["metrics"][0].update(metric_name="agent.answer_faithfulness",
                             definition_id="agent.answer_faithfulness", snapshot_ref=ref)
    evidence = {"tool_calls": [{"tool": name, "args": "private"} for name in tools]}
    assert _score_notices(row, evidence) == notes


@pytest.mark.asyncio
async def test_run_scores_page_score_filter_accumulates_pages():
    calls = []
    pages = [
        {"items": [_input("a", 1.0), _input("b", 0.9), _input("c", 1.0)],
         "next_cursor": "tok-1", "snapshot_at": "s1",
         "total_count": 3, "total_pages": 1},
        {"items": [_input("d", 1.0)], "next_cursor": None, "snapshot_at": "s1"},
    ]

    state = {}

    class Evaluations:
        async def list_run_scores_page(self, **filters):
            if filters.get("cursor") is None:
                state["queue"] = list(pages)
            calls.append(dict(filters))
            return state["queue"].pop(0)

    class Ledger:
        async def query_composite_run_inputs(self, keys, *, snapshot_at, session_id=None):
            return [_input(key[1], 1.0 if key[1] != "b" else 0.9) for key in keys]

    async def snapshot(_):
        return SimpleNamespace(content=SAMPLE)

    async def lookup(run_id):
        # 本地 run 证据使 task_success 转不适用，综合分可计值
        return _run(run_id)

    service = EvaluationScoreService(
        Ledger(), Evaluations(), load_snapshot=snapshot, lookup_run=lookup)
    page = await service.list_run_scores_page(score_filter="full", limit=10)
    assert [item["run_id"] for item in page["items"]] == ["a", "c", "d"]
    # 游标耗尽即翻页终止；筛选激活时不返回计数（前端回落“第 N 页”口径）
    assert page["next_cursor"] is None
    assert "total_count" not in page and "total_pages" not in page
    # store 调用不透传 score_filter（白名单外键），limit/游标逐页透传
    assert all("score_filter" not in call for call in calls)
    assert [call["cursor"] for call in calls] == [None, "tok-1"]
    assert all(call["limit"] == 10 for call in calls)
    not_full = await service.list_run_scores_page(score_filter="not_full", limit=10)
    assert [item["run_id"] for item in not_full["items"]] == ["b"]
    assert not_full["next_cursor"] is None
    # 取满 limit 即停止：返回最后获取页的游标供下一页续读
    calls.clear()
    filled = await service.list_run_scores_page(score_filter="full", limit=2)
    assert [item["run_id"] for item in filled["items"]] == ["a", "c"]
    assert filled["next_cursor"] == "tok-1"
    assert len(calls) == 1
    with pytest.raises(EvaluationValidationError):
        await service.list_run_scores_page(score_filter="bogus")


@pytest.mark.asyncio
async def test_session_scores_page_score_filter():
    class Ledger:
        async def query_composite_session_page(self, **filters):
            return {
                "items": [
                    {"target_service": "n-agent", "session_id": "s1", "human_feedback": []},
                    {"target_service": "n-agent", "session_id": "s2", "human_feedback": []},
                    {"target_service": "n-agent", "session_id": "s3", "human_feedback": []},
                ],
                "next_cursor": None, "snapshot_at": "s1",
            }

        async def query_composite_run_inputs(self, keys, *, by_session, snapshot_at, session_id=None):
            assert by_session
            rows = []
            for _, session in keys:
                if session == "s1":
                    rows.append({**_input("r1", 1.0), "session_id": "s1"})
                elif session == "s2":
                    rows.append({**_input("r2", 0.5), "session_id": "s2"})
            return rows

    async def snapshot(_):
        return SimpleNamespace(content=SAMPLE)

    async def registry(session_id):
        return [_run("r1" if session_id == "s1" else "r2", session_id=session_id)]

    service = EvaluationScoreService(
        Ledger(), None, load_snapshot=snapshot, list_session_runs=registry)
    full = await service.list_session_scores_page(score_filter="full")
    assert [item["session_id"] for item in full["items"]] == ["s1"]
    assert "total_count" not in full and "total_pages" not in full
    not_full = await service.list_session_scores_page(score_filter="not_full")
    assert [item["session_id"] for item in not_full["items"]] == ["s2"]
    # 无综合分值（未评分 s3）不参与满分/非满分匹配
    assert all(item["session_id"] != "s3" for item in full["items"] + not_full["items"])
    with pytest.raises(EvaluationValidationError):
        await service.list_session_scores_page(score_filter="bogus")


# ---------------------------------------------------------------------------
# 纯受理生产接线（plan-261222 T15）：默认账本端口读取执行交付事实
# ---------------------------------------------------------------------------

_RECEIPT_METRICS_SEED = (
    ("agent.answer_relevance", "v6", "skipped", None),
    ("agent.task_success", "v2", "skipped", None),
    ("agent.tool_contract", "v1", "value", True),
)


def _receipt_evidence_snapshot():
    # 受理形态要求任务指标显式适用性同源快照：双跳过 applicability 块
    return {
        "answer": "answer", "contexts": [],
        "tool_calls": [{"tool": "create_task"}],
        "capture_completeness": {
            "tool_trace_count": 1, "retrieval_count": 0, "evidence_drops": 0,
        },
        "applicability": {
            "agent.answer_relevance": "not_applicable",
            "agent.task_success": "not_applicable",
        },
    }


async def _seed_receipt_run(store, run_id="run-a", session_id="conversation"):
    """种子真实账本的纯受理运行：agent_run 样本（默认绑定 v1.1 修订）+
    相关性/任务双内置跳过 + 工具契约计值，全部共用同一样本快照引用。"""
    from tests.infrastructure.evaluation.test_evaluation_store import (
        _auto_result_payload,
        _definition_payload,
        _job_payload,
        _sample_payload,
    )

    sample_id = await store.save_sample(_sample_payload(
        producer_event_id=f"evt-{run_id}",
        target={
            "service": "n-agent", "kind": "agent_run",
            "subject_id": run_id, "subject_revision": "rev-1",
            "run_id": run_id, "session_id": session_id,
        },
        snapshot_ref="snap-ref",
    ))
    for metric, version, status, value in _RECEIPT_METRICS_SEED:
        await store.save_definition(_definition_payload(
            definition_id=metric, version=version, metric_name=metric,
        ))
        job_id = await store.save_job(_job_payload(
            sample_id, definition_id=metric, definition_version=version,
            idempotency_key=f"idem-{metric}-{run_id}",
        ))
        await store.save_result(_auto_result_payload(
            job_id, metric_name=metric, metric_version=version,
            status=status, typed_value=value,
            passed=None if status == "skipped" else True,
            skip_reason="not_applicable" if status == "skipped" else None,
        ))
    return sample_id


class _ReceiptEvaluations:
    async def list_run_scores_page(self, **filters):
        return {"items": [{"target_service": "n-agent", "run_id": "run-a"}],
                "snapshot_at": "evaluation-snapshot"}


async def _receipt_snapshot(_):
    return SimpleNamespace(content=_receipt_evidence_snapshot())


def _receipt_score_service(store):
    async def lookup(run_id):
        return _run(run_id, session_id="conversation")

    # 生产构造：不显式注入 load_receipt_fact——默认经账本端口读取
    return EvaluationScoreService(
        store, _ReceiptEvaluations(),
        load_snapshot=_receipt_snapshot, lookup_run=lookup,
    )


@pytest.mark.asyncio
async def test_receipt_only_via_default_ledger_port(tmp_path):
    """生产构造（默认接线）下，受理关联任务入账落库执行交付事实后，
    纯受理 + 本轮无执行交付 + 任务已创建 → receipt_only（plan-261222
    T15，2026-12-23 用户裁决解除 T12 显式冻结）。"""
    from app.infrastructure.evaluation.store import SQLiteEvaluationStore

    db_path = tmp_path / "evaluations.db"
    store = SQLiteEvaluationStore(str(db_path))
    await _seed_receipt_run(store)
    await store.upsert_task_link({
        "task_id": "t-receipt", "service": "n-agent", "selected": True,
        "source": "dashboard", "origin_session_id": "conversation",
        "parent_run_id": "run-a", "status": "pending",
    })

    composite = (await _receipt_score_service(store).list_run_scores_page())[
        "items"
    ][0]["composite"]
    assert composite["status"] == "unscored"
    assert composite["reason"] == "receipt_only"
    assert composite["value"] is None


@pytest.mark.asyncio
async def test_receipt_fact_missing_stays_insufficient(tmp_path):
    """账本无执行交付事实记录（如 v15 期入账的历史关联）：维持保守
    insufficient，不推测（spec 第 4 节：事实记录缺失时维持 insufficient）。"""
    import sqlite3

    from app.infrastructure.evaluation.store import SQLiteEvaluationStore

    db_path = tmp_path / "evaluations.db"
    store = SQLiteEvaluationStore(str(db_path))
    await _seed_receipt_run(store)
    await store.upsert_task_link({
        "task_id": "t-receipt", "service": "n-agent", "selected": True,
        "source": "dashboard", "origin_session_id": "conversation",
        "parent_run_id": "run-a", "status": "pending",
    })
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("DELETE FROM evaluation_execution_facts")
        conn.commit()

    composite = (await _receipt_score_service(store).list_run_scores_page())[
        "items"
    ][0]["composite"]
    assert composite["status"] == "insufficient"
    assert composite.get("reason") != "receipt_only"

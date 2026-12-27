"""线上综合分：工具对话误标未评分修复的脱敏固定夹具回归。"""
from types import SimpleNamespace

import pytest

from app.application.evaluation_scores import EvaluationScoreService
from app.infrastructure.evaluation.store import SQLiteEvaluationStore
from tests.infrastructure.evaluation.test_evaluation_store import (
    _auto_result_payload,
    _definition_payload,
    _fixed_store_now,
    _job_payload,
    _sample_payload,
)


def _ts(step: int) -> str:
    return f"2026-11-22T{10 + step // 60:02d}:{step % 60:02d}:00+00:00"


def _target(run_id: str, session_id: str) -> dict:
    return {
        "service": "n-agent", "kind": "agent_run",
        "subject_id": f"subject-{run_id}", "subject_revision": "rev-1",
        "run_id": run_id, "session_id": session_id,
    }


def _registry_run(run_id: str, session_id: str, **overrides) -> dict:
    return {
        "id": run_id, "session_id": session_id, "execution_kind": "dialogue",
        "status": "completed", "started_at": 1, "business_owner_deleted_at": None,
        **overrides,
    }


DIALOGUE_SNAPSHOT = {
    "answer": "answer", "contexts": [],
    "tool_calls": [{"tool": "write_file"}],
    "capture_completeness": {
        "tool_trace_count": 1, "retrieval_count": 0, "evidence_drops": 0,
    },
    "applicability": {"agent.task_success": "not_applicable"},
}

PURE_CHAT_SNAPSHOT = {
    "answer": "answer", "contexts": [],
    "tool_calls": [],
    "capture_completeness": {
        "tool_trace_count": 0, "retrieval_count": 0, "evidence_drops": 0,
    },
    "applicability": {"agent.task_success": "not_applicable"},
}


class _StoreEvaluations:
    def __init__(self, store):
        self._store = store

    async def list_run_scores_page(self, **filters):
        return await self._store.query_run_scores_page_counted(**filters)


async def _seed_metric_results(store, sample_id, *, metrics, version="v1",
                               task_version=None):
    """metrics: (definition_id, metric_name, status, typed_value, skip_reason) 列表。"""
    for definition_id, metric_name, status, typed_value, skip_reason in metrics:
        effective_version = (
            task_version
            if metric_name == "agent.task_success" and task_version
            else version
        )
        job_id = await store.save_job(_job_payload(
            sample_id, definition_id=definition_id,
            definition_version=effective_version,
            idempotency_key=f"{sample_id}-{metric_name}",
        ))
        await store.save_result(_auto_result_payload(
            job_id, metric_name=metric_name, metric_version=effective_version,
            status=status, typed_value=typed_value,
            skip_reason=skip_reason,
        ))


@pytest.mark.asyncio
async def test_online_unscored_sessions_fixture_scores_match_expected(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    snapshots: dict[str, dict] = {}
    registry: dict[str, list[dict]] = {}
    step = 1

    def tick():
        nonlocal step
        value = _ts(step)
        step += 1
        return value

    with _fixed_store_now(_ts(1)):
        for definition_id, metric_name, output_type in (
            ("agent.answer_relevance", "agent.answer_relevance", "number"),
            ("agent.answer_faithfulness", "agent.answer_faithfulness", "number"),
            ("agent.task_success", "agent.task_success", "boolean"),
            ("agent.tool_contract", "agent.tool_contract", "boolean"),
        ):
            await store.save_definition(_definition_payload(
                definition_id=definition_id, metric_name=metric_name,
                output_type=output_type,
            ))

    async def seed_dialogue(session_id, run_id, *, relevance, register=True):
        ref = f"snap-{run_id}"
        snapshots[ref] = DIALOGUE_SNAPSHOT
        if register:
            registry.setdefault(session_id, []).append(_registry_run(run_id, session_id))
        with _fixed_store_now(tick()):
            sample_id = await store.save_sample(_sample_payload(
                producer_event_id=run_id, target=_target(run_id, session_id),
                snapshot_ref=ref, captured_at=_ts(1),
            ))
            await _seed_metric_results(
                store, sample_id,
                metrics=[
                    ("agent.answer_relevance", "agent.answer_relevance",
                     "value", relevance, None),
                    ("agent.tool_contract", "agent.tool_contract",
                     "value", True, None),
                    ("agent.task_success", "agent.task_success",
                     "skipped", None, "evidence_missing"),
                ],
            )

    # 11 个原本未评分的会话（4 + 1 + 1 + 3 + 1 + 1）
    for session_id, run_id in (
        ("eval-e2e-unlinked", "fa7d9ea0"),
        ("eval-e2e-recon-1", "0a2b6312"),
        ("eval-e2e-recon-2", "0ab91fb0"),
        ("eval-e2e-recon-3", "44f7852c"),
        ("otel-smoke-good", "8c51ea6c"),
        ("plugin-hello", "fa7e2e49"),
        ("sandbox", "0ff0a53b"),
        ("skill-weather", "f7342b6c"),
    ):
        await seed_dialogue(session_id, run_id, relevance=1)
    await seed_dialogue("otel-smoke-cancel", "fdbf5cf7", relevance=0)
    await seed_dialogue("browser-login", "d377a4f1", relevance=1)
    await seed_dialogue("browser-login", "f008732f", relevance=1)
    await seed_dialogue("task-artifact-chat", "13bf9910", relevance=.5)
    # 覆盖分母中的 task_worker：登记 completed 但无样本/运行评分
    registry.setdefault("task-artifact-chat", []).append(
        _registry_run(
            "task-worker-run", "task-artifact-chat",
            execution_kind="task_worker",
        )
    )

    # 既有 5 个已评分会话：纯对话（旧规则本就可排除任务项），分值与覆盖不得变化
    existing_scores = {}
    existing_values = (
        ("existing-1", "run-existing-1", .8),
        ("existing-2", "run-existing-2", .6),
        ("existing-3", "run-existing-3", 1.0),
        ("existing-4", "run-existing-4", .4),
        ("existing-5", "run-existing-5", .9),
    )
    for session_id, run_id, relevance in existing_values:
        ref = f"snap-{run_id}"
        snapshots[ref] = PURE_CHAT_SNAPSHOT
        registry.setdefault(session_id, []).append(
            _registry_run(run_id, session_id)
        )
        with _fixed_store_now(tick()):
            sample_id = await store.save_sample(_sample_payload(
                producer_event_id=run_id, target=_target(run_id, session_id),
                snapshot_ref=ref, captured_at=_ts(1),
            ))
            await _seed_metric_results(
                store, sample_id,
                metrics=[
                    ("agent.answer_relevance", "agent.answer_relevance",
                     "value", relevance, None),
                    ("agent.tool_contract", "agent.tool_contract",
                     "value", False, None),
                    ("agent.task_success", "agent.task_success",
                     "skipped", None, "evidence_missing"),
                ],
            )
        existing_scores[session_id] = relevance

    async def load_snapshot(ref):
        return SimpleNamespace(content=snapshots[ref])

    async def list_session_runs(session_id):
        return registry.get(session_id, [])

    async def lookup_run(run_id):
        return next(
            (run for runs in registry.values() for run in runs if run["id"] == run_id),
            None,
        )

    service = EvaluationScoreService(
        store, _StoreEvaluations(store),
        load_snapshot=load_snapshot, lookup_run=lookup_run,
        list_session_runs=list_session_runs,
    )

    async def counts():
        with store._connect() as conn:  # noqa: SLF001 - 验证只读路径不改作业/结果数
            return (
                conn.execute("SELECT COUNT(*) FROM evaluation_jobs").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM evaluation_results").fetchone()[0],
            )

    before = await counts()
    session_page = await service.list_session_scores_page(limit=100)
    run_page = await service.list_run_scores_page(limit=100)
    assert await counts() == before

    assert session_page["total_count"] == 16
    assert run_page["total_count"] == 17
    sessions = {row["session_id"]: row["composite"] for row in session_page["items"]}
    expected_sessions = {
        "eval-e2e-unlinked": (1, 1, 1),
        "eval-e2e-recon-1": (1, 1, 1),
        "eval-e2e-recon-2": (1, 1, 1),
        "eval-e2e-recon-3": (1, 1, 1),
        "otel-smoke-good": (1, 1, 1),
        "otel-smoke-cancel": (.25, 1, 1),
        "plugin-hello": (1, 1, 1),
        "sandbox": (1, 1, 1),
        "skill-weather": (1, 1, 1),
        "browser-login": (1, 2, 2),
        "task-artifact-chat": (.625, 1, 2),
    }
    for session_id, (value, scored, total) in expected_sessions.items():
        composite = sessions[session_id]
        assert composite["status"] == "value"
        assert composite["value"] == pytest.approx(value)
        assert composite["scored_runs"] == scored
        assert composite["total_runs"] == total
    for session_id, expected in existing_scores.items():
        composite = sessions[session_id]
        assert composite["value"] == pytest.approx(expected)
        assert (composite["scored_runs"], composite["total_runs"]) == (1, 1)

    runs = {row["run_id"]: row for row in run_page["items"]}
    assert runs["fdbf5cf7"]["composite"]["value"] == pytest.approx(.25)
    assert runs["13bf9910"]["composite"]["value"] == pytest.approx(.625)
    assert "task-worker-run" not in runs
    for row in run_page["items"]:
        assert "snapshot_ref" not in row
        assert set(row["composite"]) == {"status", "value", "components", "revision"}
        for component in row["composite"]["components"]:
            assert set(component) == {"metric_name", "weight", "status", "value", "reason"}

    # 会话筛选：浏览器会话同分两运行；任务受理会话保持 1/2
    filtered = await service.list_session_scores_page(session_id="task-artifact-chat")
    assert filtered["total_count"] == 1
    assert filtered["items"][0]["composite"] == {
        "status": "value", "value": .625, "scored_runs": 1, "total_runs": 2,
        "revision": "online-evidence-v1.1",
    }
    filtered_runs = await service.list_run_scores_page(session_id="browser-login")
    assert {row["run_id"] for row in filtered_runs["items"]} == {"d377a4f1", "f008732f"}
    assert all(row["composite"]["value"] == pytest.approx(1)
               for row in filtered_runs["items"])

    # 分页与日期筛选下逐运行/会话仍按同一证据计分
    first_page = await service.list_session_scores_page(limit=5)
    assert first_page["total_count"] == 16
    assert len(first_page["items"]) == 5
    assert first_page["next_cursor"]
    second_page = await service.list_session_scores_page(
        limit=5, cursor=first_page["next_cursor"],
    )
    assert len(second_page["items"]) == 5
    assert {row["session_id"] for row in first_page["items"]}.isdisjoint(
        row["session_id"] for row in second_page["items"]
    )
    dates = sorted(row["last_created_at"] for row in session_page["items"])
    continuous = await service.list_session_scores_page(
        limit=100, created_from=dates[8], created_to=dates[14],
    )
    assert continuous["total_count"] < 16
    for row in continuous["items"]:
        assert row["composite"] == sessions[row["session_id"]]


@pytest.mark.asyncio
async def test_verified_receipt_from_capture_to_online_scores(tmp_path):
    from app.application.evaluation_capture import _compute_applicability

    store = SQLiteEvaluationStore(str(tmp_path / "receipt.db"))
    answer = "已创建后台任务（ID：`t_0123456789abcdef`）。"
    block, _ = _compute_applicability(
        evidence={"retrievals": [], "tools": ["create_task"]},
        enabled_definitions={"agent.answer_relevance", "agent.task_success"},
        created_task_ids=("t_0123456789abcdef",), answer_text=answer,
    )
    assert block == {"agent.answer_relevance": "not_applicable",
                     "agent.task_success": "not_applicable"}
    with _fixed_store_now(_ts(1)):
        sample = await store.save_sample(_sample_payload(
            producer_event_id="receipt", target=_target("receipt", "s"),
            snapshot_ref="receipt-snapshot", captured_at=_ts(1),
        ))
        for metric, version in (("agent.answer_relevance", "v6"),
                                ("agent.task_success", "v2"), ("agent.tool_contract", "v1")):
            await store.save_definition(_definition_payload(
                definition_id=metric, metric_name=metric, version=version,
                output_type="number" if metric == "agent.answer_relevance" else "boolean",
            ))
            skipped = metric in block
            await _seed_metric_results(store, sample, version=version, metrics=[
                (metric, metric, "skipped" if skipped else "value", None if skipped else True,
                 "not_applicable" if skipped else None),
            ])

    async def snapshot(ref):
        assert ref == "receipt-snapshot"
        return SimpleNamespace(content={
            **DIALOGUE_SNAPSHOT, "answer": answer, "applicability": block,
            "tool_calls": [{"tool": "create_task"}],
        })

    async def registry(session_id):
        return [_registry_run("receipt", session_id), _registry_run("worker", session_id,
                execution_kind="task_worker")]

    service = EvaluationScoreService(store, _StoreEvaluations(store), load_snapshot=snapshot,
                                     list_session_runs=registry)
    # v1.1（新采集默认修订）：受理轮缺少受理正向事实（T6 才接实际读取）
    # → 疑似受理缺归属为 insufficient，不能仅靠工具得分；回执不作为一次
    # 交付参与均值，会话无其他可计分运行时无数值
    result = (await service.list_session_scores_page())["items"][0]["composite"]
    assert result == {"status": "unscored", "value": None, "scored_runs": 0,
                      "total_runs": 2, "revision": "online-evidence-v1.1",
                      "notices": ["task_request"]}

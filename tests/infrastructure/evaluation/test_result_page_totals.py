"""真实总数覆盖筛选、游标边界和快照上界。"""
import base64
import hashlib
import json
from uuid import uuid4

import pytest

from app.infrastructure.evaluation.store import SQLiteEvaluationStore
from app.domain.evaluation.models import EvaluationValidationError
from tests.infrastructure.evaluation.test_evaluation_store import (
    _auto_result_payload,
    _definition_payload,
    _job_payload,
    _sample_payload,
    _seed_auto_result,
    _seed_human_result,
)
from tests.infrastructure.evaluation.test_run_scores_page import (
    _fixed_store_now,
    _seed_auto_raw,
    _ts,
)


@pytest.mark.asyncio
async def test_result_totals_count_whole_filtered_snapshot(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    for _ in range(5):
        await _seed_auto_result(store)
    await _seed_auto_result(store, status="error")
    first = await store.query_results_page_counted(status="value", limit=2)
    assert (first["total_count"], first["total_pages"]) == (5, 3)
    await _seed_auto_result(store)
    second = await store.query_results_page_counted(
        status="value", limit=2, cursor=first["next_cursor"]
    )
    assert (second["total_count"], second["total_pages"]) == (5, 3)
    assert second["snapshot_at"] == first["snapshot_at"]
    assert not ({r["result_id"] for r in first["items"]}
                & {r["result_id"] for r in second["items"]})
    last = await store.query_results_page_counted(
        status="value", limit=2, cursor=second["next_cursor"]
    )
    assert len(last["items"]) == 1
    assert last["total_pages"] == 3
    assert last["next_cursor"] is None
    empty = await store.query_results_page_counted(status="skipped", limit=2)
    assert (empty["total_count"], empty["total_pages"]) == (0, 1)


@pytest.mark.asyncio
async def test_result_totals_exclude_superseded_and_deleted(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    old = await _seed_auto_result(store)
    current = await _seed_auto_result(store, supersedes_result_id=old)
    page = await store.query_results_page_counted(limit=500)
    assert page["total_count"] == 1
    assert page["total_pages"] == 1
    assert [r["result_id"] for r in page["items"]] == [current]
    await store.record_deletion_tombstone({
        "subject_kind": "result", "subject_id": current,
    })
    deleted = await store.query_results_page_counted(limit=20)
    assert deleted["items"] == []
    assert (deleted["total_count"], deleted["total_pages"]) == (0, 1)


@pytest.mark.asyncio
async def test_evaluation_scene_filters_rows_totals_and_cursor(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    online = await _seed_auto_result(store)
    human = await _seed_human_result(store)
    experiments = {
        await _seed_auto_result(store, experiment_id="experiment-one")
        for _ in range(3)
    }
    page = await store.query_results_page_counted(evaluation_scene="experiment", limit=2)
    assert (page["total_count"], page["total_pages"]) == (3, 2)
    last = await store.query_results_page_counted(
        evaluation_scene="experiment", limit=2, cursor=page["next_cursor"],
    )
    assert {r["result_id"] for r in page["items"] + last["items"]} == experiments
    assert (last["total_count"], last["total_pages"]) == (3, 2)
    online_page = await store.query_results_page_counted(evaluation_scene="online")
    assert {r["result_id"] for r in online_page["items"]} == {online, human}
    assert online_page["total_count"] == 2
    assert (await store.query_results_page_counted())["total_count"] == 5
    assert (await store.query_results_page_counted(
        evaluation_scene="online", experiment_id="experiment-one",
    ))["total_count"] == 0
    with pytest.raises(EvaluationValidationError):
        await store.query_results_page_counted(evaluation_scene="online", cursor=page["next_cursor"])
    with pytest.raises(EvaluationValidationError):
        await store.query_results_page_counted(evaluation_scene="invalid")


@pytest.mark.asyncio
async def test_scene_unset_preserves_existing_cursor_fingerprint(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    for _ in range(2):
        await _seed_auto_result(store)
    page = await store.query_results_page_counted(limit=1)
    token = json.loads(base64.urlsafe_b64decode(page["next_cursor"]))
    old_filters = dict.fromkeys((
        "target_service", "target_kind", "target_subject_id", "target_subject_revision",
        "definition_id", "definition_version", "experiment_id", "status", "provenance",
        "created_from", "created_to",
    ))
    old_fingerprint = hashlib.sha256(json.dumps(
        old_filters, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()).hexdigest()[:16]
    assert token["fp"] == old_fingerprint
    next_page = await store.query_results_page_counted(limit=1, cursor=page["next_cursor"])
    assert len(next_page["items"]) == 1


@pytest.mark.asyncio
async def test_result_page_projects_session_and_run_from_actual_target(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    target = {"service": "n-agent", "kind": "agent_run", "subject_id": "subject-not-session",
              "subject_revision": "v1", "session_id": "session-one", "run_id": "run-one"}
    automatic = await _seed_auto_result(store, target=target)
    human = await _seed_human_result(store, target=target)
    missing = await _seed_auto_result(store)
    rows = {row["result_id"]: row for row in (await store.query_results_page_counted())["items"]}
    for result_id in (automatic, human):
        assert rows[result_id]["session_id"] == "session-one"
        assert rows[result_id]["run_id"] == "run-one"
        assert rows[result_id]["target_service"] == "n-agent"
    assert rows[missing]["session_id"] is None
    assert rows[missing]["run_id"] is None


# ---------------------------------------------------------------------------
# session_id 过滤（结果分页）：身份优先级、精确匹配、组合过滤与游标兼容
# ---------------------------------------------------------------------------


async def _seed_auto_session(
    store, *, ts, session_id=None, identity_session=None,
    run_id="run-x", subject_id="subject-x", definition_id="def-A",
    metric_name="answer_relevance", experiment_id=None,
    supersedes_result_id=None, force_identity=False,
) -> str:
    """种子自动结果：target session 可控，可选身份旁表（si），返回 result_id。

    force_identity 为真时旁表直接落库（构造与 target 冲突的旁表场景，
    该组合被 save_sample_identity 的冲突校验拒绝）。
    """
    target = {
        "service": "n-agent",
        "kind": "agent_run",
        "subject_id": subject_id,
        "subject_revision": "rev-1",
    }
    if session_id is not None:
        target["session_id"] = session_id
    with _fixed_store_now(ts):
        await store.save_definition(_definition_payload(
            definition_id=definition_id,
            version="v1",
            metric_name=metric_name,
        ))
        sample_id = await store.save_sample(_sample_payload(
            producer_event_id=uuid4().hex, target=target,
        ))
        if identity_session is not None:
            if force_identity:
                with store._connect() as conn:
                    conn.execute(
                        "INSERT INTO evaluation_sample_identities "
                        "(sample_id, session_id, run_id, source, "
                        "evidence_json, created_at) "
                        "VALUES (?, ?, NULL, 'audit', '{}', ?)",
                        (sample_id, identity_session, ts),
                    )
            else:
                await store.save_sample_identity(
                    sample_id, identity_session, None, "audit", {},
                )
        job_id = await store.save_job(_job_payload(
            sample_id,
            definition_id=definition_id,
            definition_version="v1",
            idempotency_key=uuid4().hex,
            experiment_id=experiment_id,
        ))
        return await store.save_result(_auto_result_payload(
            job_id,
            metric_name=metric_name,
            metric_version="v1",
            supersedes_result_id=supersedes_result_id,
        ))


def _human_session_target(session_id=None, subject_id="turn-x") -> dict:
    """人评 target：session 可控（None 表示 target_json 无 session_id）。"""
    target = {
        "service": "n-agent",
        "kind": "session_feedback",
        "subject_id": subject_id,
        "subject_revision": "rev-1",
    }
    if session_id is not None:
        target["session_id"] = session_id
    return target


@pytest.mark.asyncio
async def test_session_filter_identity_precedence_auto_and_human(tmp_path):
    """target session 优先于旁表，空串回退旁表；缺身份不回退 subject_id。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    # 样本 target=sess-A 与旁表 sess-B 冲突：仅按 target 命中
    conflict = await _seed_auto_session(
        store, ts=_ts(1), session_id="sess-A",
        identity_session="sess-B", run_id="run-conflict", force_identity=True,
    )
    # 样本 target session 为空串：回退旁表 sess-A
    fallback = await _seed_auto_session(
        store, ts=_ts(2), session_id="",
        identity_session="sess-A", run_id="run-fallback",
    )
    # target 无 session_id 且无旁表：subject_id 即使同串也不命中
    missing = await _seed_auto_session(
        store, ts=_ts(3), run_id="run-missing", subject_id="sess-A",
    )
    with _fixed_store_now(_ts(11)):
        human_a = await _seed_human_result(
            store, target=_human_session_target("sess-A"),
            definition_id="def-HA", metric_name="m-human-a",
        )
    with _fixed_store_now(_ts(12)):
        human_b = await _seed_human_result(
            store, target=_human_session_target("sess-B"),
            definition_id="def-HB", metric_name="m-human-b",
        )
    with _fixed_store_now(_ts(13)):
        human_none = await _seed_human_result(
            store, target=_human_session_target(subject_id="sess-A"),
            definition_id="def-HN", metric_name="m-human-n",
        )

    hits_a = await store.query_results_page_counted(
        session_id="sess-A", limit=200,
    )
    assert {r["result_id"] for r in hits_a["items"]} == {
        conflict, fallback, human_a,
    }
    hits_b = await store.query_results_page_counted(
        session_id="sess-B", limit=200,
    )
    # 冲突行旁表 sess-B 不命中；仅人评 target=sess-B 命中
    assert {r["result_id"] for r in hits_b["items"]} == {human_b}
    plain = await store.query_results_page_counted(limit=500)
    assert {r["result_id"] for r in plain["items"]} == {
        conflict, fallback, missing, human_a, human_b, human_none,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,expected_session",
    [
        ("A", "A"),
        ("a", "a"),
        ("A1", "A1"),
        (" A ", " A "),
        ("   ", None),
    ],
)
async def test_session_filter_exact_match_values(
    tmp_path, query, expected_session,
):
    """session 过滤按确切值匹配：大小写、前缀与空白均不做归一。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    seeded = {}
    for step, sid in enumerate(("A", "a", "A1", " A ", "  "), start=21):
        seeded[sid] = await _seed_auto_raw(
            store, ts=_ts(step), run_id=f"run-exact-{step}", session_id=sid,
        )
    page = await store.query_results_page_counted(session_id=query, limit=200)
    expected = (
        {seeded[expected_session]} if expected_session is not None else set()
    )
    assert {r["result_id"] for r in page["items"]} == expected
    if expected_session is None:
        assert page["items"] == []
        assert (page["total_count"], page["total_pages"]) == (0, 1)


@pytest.mark.asyncio
async def test_session_filter_combined_provenance_date_definition_scene(tmp_path):
    """session 过滤与 provenance/日期/definition/scene 正交组合，
    排除实验、被替代与已删除记录。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    with _fixed_store_now(_ts(41)):
        human_a = await _seed_human_result(
            store, target=_human_session_target("A"), definition_id="def-H",
        )
    auto_a = await _seed_auto_raw(
        store, ts=_ts(42), run_id="run-comb-a", session_id="A",
    )
    auto_exp = await _seed_auto_session(
        store, ts=_ts(43), session_id="A", run_id="run-comb-exp",
        experiment_id="exp-combined",
    )
    auto_def = await _seed_auto_session(
        store, ts=_ts(44), session_id="A", run_id="run-comb-def",
        definition_id="def-other", metric_name="m-other",
    )
    auto_old = await _seed_auto_raw(
        store, ts=_ts(45), run_id="run-comb-old", session_id="A",
    )
    auto_new = await _seed_auto_raw(
        store, ts=_ts(46), run_id="run-comb-new", session_id="A",
        supersedes_result_id=auto_old,
    )
    auto_del = await _seed_auto_raw(
        store, ts=_ts(47), run_id="run-comb-del", session_id="A",
    )
    await store.record_deletion_tombstone({
        "subject_kind": "result", "subject_id": auto_del,
    })

    async def hit_ids(**filters):
        page = await store.query_results_page_counted(
            session_id="A", limit=200, **filters,
        )
        return {r["result_id"] for r in page["items"]}

    # 当前视图：被替代（auto_old）与已删除（auto_del）排除
    assert await hit_ids() == {
        human_a, auto_a, auto_exp, auto_def, auto_new,
    }
    assert await hit_ids(provenance="human") == {human_a}
    assert await hit_ids(provenance="automatic") == {
        auto_a, auto_exp, auto_def, auto_new,
    }
    # 半开区间 [from, to)：仅命中 _ts(42) 的行
    assert await hit_ids(created_from=_ts(42), created_to=_ts(43)) == {auto_a}
    assert await hit_ids(definition_id="def-A") == {auto_a, auto_exp, auto_new}
    # 场景 online 排除实验行
    assert await hit_ids(evaluation_scene="online") == {
        human_a, auto_a, auto_def, auto_new,
    }
    empty = await store.query_results_page_counted(
        session_id="A", provenance="human", created_to=_ts(41), limit=200,
    )
    assert empty["items"] == []
    assert (empty["total_count"], empty["total_pages"]) == (0, 1)


@pytest.mark.asyncio
async def test_session_filter_cursor_legacy_compat_and_v2_binding(tmp_path):
    """无 session 过滤保持旧游标兼容（legacy 两段与冻结 fp 的 v2 均可续页），
    携带 session 过滤时 legacy 拒绝、v2 指纹绑定生效。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    id_new = await _seed_auto_raw(
        store, ts=_ts(31), run_id="run-cur-new", session_id="sess-A",
    )
    id_old = await _seed_auto_raw(
        store, ts=_ts(30), run_id="run-cur-old", session_id="sess-A",
    )
    id_b = await _seed_auto_raw(
        store, ts=_ts(29), run_id="run-cur-b", session_id="sess-B",
    )

    # 无过滤：普通入口走兼容分支，返回非空原始两段游标
    rows, cursor = await store.query_results_page(limit=1)
    assert cursor == f"{_ts(31)}|{id_new}"
    assert [r["result_id"] for r in rows] == [id_new]

    # 省略或空串 session_id：legacy 游标可续页（空串归一为未设置）
    rows2, _ = await store.query_results_page(cursor=cursor, limit=10)
    assert {r["result_id"] for r in rows2} == {id_old, id_b}
    rows2e, _ = await store.query_results_page(
        session_id="", cursor=cursor, limit=10,
    )
    assert {r["result_id"] for r in rows2e} == {id_old, id_b}

    # 携带 session 过滤：legacy 游标拒绝（普通入口与 counted 兼容分支）
    with pytest.raises(EvaluationValidationError):
        await store.query_results_page(session_id="sess-A", cursor=cursor)
    with pytest.raises(EvaluationValidationError):
        await store.query_results_page_counted(
            session_id="sess-A", cursor=cursor, legacy_compat=True,
        )

    # 冻结旧载荷构造 v2 游标（不含 session_id 键的旧指纹）：仍可续页
    old_filters = dict.fromkeys((
        "target_service", "target_kind", "target_subject_id",
        "target_subject_revision", "definition_id", "definition_version",
        "experiment_id", "status", "provenance", "created_from", "created_to",
    ))
    old_fingerprint = hashlib.sha256(json.dumps(
        old_filters, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()).hexdigest()[:16]
    snap = "2026-11-21T00:00:00+00:00"
    token = base64.urlsafe_b64encode(json.dumps(
        {
            "v": 2,
            "fp": old_fingerprint,
            "snap": snap,
            "cur": [_ts(31), id_new],
        },
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()).decode("ascii")
    rows3, _, snap_out = await store.query_results_page_snapshot(
        cursor=token, limit=10,
    )
    assert {r["result_id"] for r in rows3} == {id_old, id_b}
    assert snap_out == snap
    # 携带 session 过滤后旧 v2 游标指纹不匹配：拒绝
    with pytest.raises(EvaluationValidationError):
        await store.query_results_page_snapshot(
            session_id="sess-A", cursor=token,
        )

    # 无游标携带 session 过滤：普通入口返回 v2 游标且过滤生效
    # （limit=1 保证两行命中时发出 next_cursor）
    rows_a, next_cursor = await store.query_results_page(
        session_id="sess-A", limit=1,
    )
    assert [r["result_id"] for r in rows_a] == [id_new]
    assert json.loads(base64.urlsafe_b64decode(next_cursor))["v"] == 2
    # snapshot 入口：三元组返回，快照上界非空且过滤生效
    # （limit=1 保证两行命中时发出 next_cursor）
    rows_s, cursor_s, snap_s = await store.query_results_page_snapshot(
        session_id="sess-A", limit=1,
    )
    assert [r["result_id"] for r in rows_s] == [id_new]
    assert cursor_s is not None
    assert snap_s is not None
    assert json.loads(base64.urlsafe_b64decode(cursor_s))["v"] == 2

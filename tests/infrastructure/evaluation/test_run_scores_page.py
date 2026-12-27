"""run-scores 游标编解码与过滤指纹（ns 绑定）单元测试 + 聚合分页集成用例。"""
import base64
import hashlib
import json
from contextlib import contextmanager
from uuid import uuid4

import pytest

from app.domain.evaluation.models import (
    EvaluationValidationError,
    canonical_json_bytes,
)
from app.infrastructure.evaluation.store import (
    SQLiteEvaluationStore,
    _encode_run_scores_cursor,
    _parse_run_scores_cursor,
    _results_filter_fingerprint,
    _run_scores_filter_fingerprint,
)
from tests.infrastructure.evaluation.test_evaluation_store import (
    _auto_result_payload,
    _definition_payload,
    _fixed_store_now,
    _job_payload,
    _sample_payload,
    _seed_auto_result,
    _seed_human_result,
)


def _raw_token(payload) -> str:
    raw = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


_MISSING = object()


def _run_token(**overrides) -> str:
    payload = {
        "v": 2,
        "ns": "run",
        "fp": "fp1",
        "snap": "2026-11-24T00:00:00+00:00",
        "cur": ["2026-11-23T10:00:00+00:00", "n-agent", "run-1"],
    }
    for key, value in overrides.items():
        if value is _MISSING:
            payload.pop(key, None)
        else:
            payload[key] = value
    return _raw_token(payload)


def _normalized_filters(**overrides) -> dict:
    base = {
        "target_service": None,
        "target_kind": "agent_run",
        "target_subject_id": None,
        "target_subject_revision": None,
        "definition_id": None,
        "definition_version": None,
        "experiment_id": None,
        "evaluation_scene": "online",
        "status": None,
        "provenance": None,
        "created_from": None,
        "created_to": None,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 编解码
# ---------------------------------------------------------------------------


def test_run_cursor_roundtrip():
    token = _encode_run_scores_cursor(
        "fp1", "2026-11-24T00:00:00+00:00",
        "2026-11-23T10:00:00+00:00", "n-agent", "run-1",
    )
    parsed = _parse_run_scores_cursor(token)
    assert parsed["fp"] == "fp1"
    assert parsed["snap"] == "2026-11-24T00:00:00+00:00"
    assert parsed["cur"] == ["2026-11-23T10:00:00+00:00", "n-agent", "run-1"]


def test_run_cursor_roundtrip_z_suffix():
    token = _encode_run_scores_cursor(
        "abc123", "2026-11-24T00:00:00Z", "2026-11-23T10:00:00Z", "svc", "r9"
    )
    parsed = _parse_run_scores_cursor(token)
    assert parsed["snap"] == "2026-11-24T00:00:00Z"
    assert parsed["cur"] == ["2026-11-23T10:00:00Z", "svc", "r9"]


@pytest.mark.parametrize(
    "bad",
    [
        # results v2 游标（无 ns）不得被 run-scores 接受
        _raw_token({"v": 2, "fp": "fp", "snap": None, "cur": ["t", "r"]}),
        "",  # 空串
        "a|b",  # results legacy 形状
        "not-base64!!",
        base64.urlsafe_b64encode(b"{}").decode(),  # 非 dict 结构字段缺失
        _run_token(ns="other"),  # 命名空间不符
        _run_token(cur=["a", "b"]),  # 边界长度不符（results 形状）
        _run_token(v=1),  # 版本不符
        _run_token(v="2"),  # 版本类型不符
        _raw_token(["not", "a", "dict"]),  # 顶层非 dict
        _raw_token("just-a-string"),  # 顶层非 dict
    ],
)
def test_run_cursor_rejects_foreign_and_malformed(bad):
    with pytest.raises(EvaluationValidationError):
        _parse_run_scores_cursor(bad)


@pytest.mark.parametrize(
    "overrides",
    [
        # fp：缺失 / 空串 / 非字符串
        {"fp": _MISSING},
        {"fp": ""},
        {"fp": 123},
        {"fp": None},
        # snap：缺失 / null / 空串 / 无时区 / 非法日期
        {"snap": _MISSING},
        {"snap": None},
        {"snap": ""},
        {"snap": "   "},
        {"snap": "2026-11-24T00:00:00"},
        {"snap": "2026-11-24T00:00:00+07:00", "cur": ["bad-ts", "svc", "r"]},
        {"snap": "not-a-date+00:00"},
        # cur：长度不符 / 非字符串元素 / 空字段 / 非法时间
        {"cur": []},
        {"cur": ["a"]},
        {"cur": ["a", "b"]},
        {"cur": ["a", "b", "c", "d"]},
        {"cur": ["a", "b", None]},
        {"cur": [123, "svc", "r"]},
        {"cur": ["", "svc", "r"]},
        {"cur": ["2026-11-23T10:00:00+00:00", "", "r"]},
        {"cur": ["2026-11-23T10:00:00+00:00", "svc", "   "]},
        {"cur": ["2026-11-23T10:00:00", "svc", "r"]},  # 无时区
        {"cur": ["not-a-date", "svc", "r"]},  # 非法日期
    ],
)
def test_run_cursor_rejects_invalid_fields(overrides):
    token = _run_token(**overrides)
    with pytest.raises(EvaluationValidationError):
        _parse_run_scores_cursor(token)


# ---------------------------------------------------------------------------
# 过滤指纹
# ---------------------------------------------------------------------------


def test_run_fingerprint_stable():
    fp = _run_scores_filter_fingerprint(_normalized_filters())
    assert fp == _run_scores_filter_fingerprint(_normalized_filters())


@pytest.mark.parametrize(
    "override",
    [
        {"definition_id": "def-1"},
        {"definition_version": "v2"},
        {"provenance": "auto"},
        {"status": "value"},
        {"created_from": "2026-11-01T00:00:00+00:00"},
        {"created_to": "2026-11-30T00:00:00+00:00"},
    ],
)
def test_run_fingerprint_changes_per_allowed_filter_field(override):
    base_fp = _run_scores_filter_fingerprint(_normalized_filters())
    changed_fp = _run_scores_filter_fingerprint(_normalized_filters(**override))
    assert base_fp != changed_fp


def test_run_fingerprint_binds_namespace_vs_results_fingerprint():
    # 同一组规范化过滤，run-scores 与 results 指纹必须不同（ns 隔离）
    filters = _normalized_filters()
    assert _run_scores_filter_fingerprint(filters) != _results_filter_fingerprint(**filters)
    filters_with_values = _normalized_filters(status="value", provenance="auto")
    assert (
        _run_scores_filter_fingerprint(filters_with_values)
        != _results_filter_fingerprint(**filters_with_values)
    )


def test_run_fingerprint_changes_when_fixed_scene_differs():
    fp = _run_scores_filter_fingerprint(_normalized_filters())
    assert fp != _run_scores_filter_fingerprint(
        _normalized_filters(evaluation_scene="experiment")
    )


# ---------------------------------------------------------------------------
# 聚合分页集成用例（query_run_scores_page_counted / query_run_scores_page）
# ---------------------------------------------------------------------------

# 固定快照上界（晚于所有种子时间戳，早于真实时钟，保证确定性）
_SNAP = "2026-11-21T00:00:00+00:00"


def _ts(step: int) -> str:
    """确定性种子时间戳（2026-11-20 起，分钟步进）。"""
    return f"2026-11-20T{10 + step // 60:02d}:{step % 60:02d}:00+00:00"


def _late_ts(step: int) -> str:
    """晚于 _SNAP 的确定性时间戳（翻页间追加用）。"""
    return f"2026-11-22T{10 + step // 60:02d}:{step % 60:02d}:00+00:00"


def _run_target(run_id, session_id=None, service="n-agent") -> dict:
    """agent_run 目标（run_id 可为空串/None 模拟缺失身份）。"""
    target = {
        "service": service,
        "kind": "agent_run",
        "subject_id": f"subject-{run_id or 'blank'}",
        "subject_revision": "rev-1",
    }
    if run_id is not None:
        target["run_id"] = run_id
    if session_id is not None:
        target["session_id"] = session_id
    return target


def _metric_of(row, result_id):
    return next(m for m in row["metrics"] if m["result_id"] == result_id)


def _assert_metric_shape(metric):
    # T8 投影：成员行带 skip_reason/detail_code（值行为 None）
    assert set(metric) == {
        "result_id", "metric_name", "typed_value", "passed",
        "status", "provenance", "created_at",
        "skip_reason", "detail_code",
    }


async def _seed_auto_raw(
    store, *, ts, run_id, session_id=None, result_id=None,
    metric_name="answer_relevance", definition_id="def-A",
    definition_version="v1", status="value", typed_value=0.87,
    supersedes_result_id=None, service="n-agent", provenance="automatic",
):
    """可控时间戳/身份/结果 id 的自动结果种子，返回 result_id。"""
    target = _run_target(run_id, session_id, service)
    with _fixed_store_now(ts):
        await store.save_definition(_definition_payload(
            definition_id=definition_id,
            version=definition_version,
            metric_name=metric_name,
        ))
        sample_id = await store.save_sample(_sample_payload(
            producer_event_id=uuid4().hex, target=target, service=service,
        ))
        job_id = await store.save_job(_job_payload(
            sample_id,
            definition_id=definition_id,
            definition_version=definition_version,
            idempotency_key=uuid4().hex,
        ))
        payload = _auto_result_payload(
            job_id,
            metric_name=metric_name,
            metric_version=definition_version,
            status=status,
            typed_value=typed_value,
            provenance=provenance,
        )
        if result_id is not None:
            payload["result_id"] = result_id
        if supersedes_result_id is not None:
            payload["supersedes_result_id"] = supersedes_result_id
        return await store.save_result(payload)


@pytest.mark.asyncio
async def test_run_scores_groups_by_service_and_run(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    run1_a = await _seed_auto_raw(
        store, ts=_ts(1), run_id="run-1", session_id="sess-1",
        definition_id="def-faith", metric_name="faithfulness",
    )
    run1_b = await _seed_auto_raw(
        store, ts=_ts(2), run_id="run-1", session_id="sess-1",
        definition_id="def-rel", metric_name="answer_relevance",
    )
    await _seed_auto_raw(store, ts=_ts(3), run_id="run-2", session_id="sess-2")
    await _seed_auto_raw(store, ts=_ts(4), run_id="run-3")  # 无 session_id
    # 缺失身份行：run 身份空串，不得成组
    await _seed_auto_raw(
        store, ts=_ts(5), run_id="", session_id="sess-orphan",
    )
    # 历史线上结果可能含有现已仅适用于实验的参考答案指标。
    await _seed_auto_raw(
        store, ts=_ts(6), run_id="run-1", session_id="sess-1",
        definition_id="agent.answer_correctness", metric_name="agent.answer_correctness",
    )
    await _seed_auto_raw(
        store, ts=_ts(7), run_id="run-experiment-only",
        definition_id="agent.answer_completeness", metric_name="agent.answer_completeness",
    )

    page = await store.query_run_scores_page_counted()
    assert page["total_count"] == 3
    assert page["total_pages"] == 1
    assert page["next_cursor"] is None
    by_run = {row["run_id"]: row for row in page["items"]}
    assert set(by_run) == {"run-1", "run-2", "run-3"}

    run1 = by_run["run-1"]
    assert run1["target_service"] == "n-agent"
    assert run1["result_count"] == 2 == len(run1["metrics"])
    assert run1["session_id"] == "sess-1"
    assert run1["last_created_at"] == _ts(2)
    # metrics 按 created_at DESC
    assert [m["metric_name"] for m in run1["metrics"]] == [
        "answer_relevance", "faithfulness",
    ]
    assert run1["metrics"][0]["result_id"] == run1_b
    assert run1["metrics"][1]["result_id"] == run1_a
    for metric in run1["metrics"]:
        _assert_metric_shape(metric)
        assert metric["provenance"] == "automatic"
        assert metric["status"] == "value"

    assert by_run["run-3"]["session_id"] is None  # 前端走未关联回退
    assert by_run["run-2"]["session_id"] == "sess-2"
    for row in page["items"]:
        assert row["result_count"] == len(row["metrics"])


@pytest.mark.asyncio
async def test_run_scores_session_conflict_returns_null(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    await _seed_auto_raw(store, ts=_ts(1), run_id="run-9", session_id="sess-A")
    await _seed_auto_raw(store, ts=_ts(2), run_id="run-9", session_id="sess-B")
    page = await store.query_run_scores_page_counted()
    assert page["total_count"] == 1
    row = page["items"][0]
    assert row["run_id"] == "run-9"
    assert row["result_count"] == 2
    assert row["session_id"] is None  # 冲突回退 None


@pytest.mark.asyncio
async def test_run_scores_keyset_pagination_no_overlap(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    # run-a 多结果（ts1/ts2），run-b 与 run-a 同 last_created_at（ts2），
    # run-c / run-d 各一条，共 4 组，limit=1 逐页翻完
    run_a_1 = await _seed_auto_raw(store, ts=_ts(1), run_id="run-a",
                                   definition_id="def-a1", metric_name="m1")
    run_a_2 = await _seed_auto_raw(store, ts=_ts(2), run_id="run-a",
                                   definition_id="def-a2", metric_name="m2")
    run_b = await _seed_auto_raw(store, ts=_ts(2), run_id="run-b")
    await _seed_auto_raw(store, ts=_ts(3), run_id="run-c")
    await _seed_auto_raw(store, ts=_ts(4), run_id="run-d")

    # 同 last_created_at 的两组按 (target_service DESC, run_id DESC)：
    # run-b 先于 run-a
    expected_runs = ["run-d", "run-c", "run-b", "run-a"]
    seen: list[str] = []
    totals: list[int] = []
    cursor = None
    for _ in range(4):
        page = await store.query_run_scores_page_counted(limit=1, cursor=cursor)
        totals.append(page["total_count"])
        assert page["total_pages"] == 4
        assert len(page["items"]) == 1
        row = page["items"][0]
        seen.append(row["run_id"])
        if row["run_id"] == "run-a":
            # 单 run metrics 不被截断
            assert row["result_count"] == 2 == len(row["metrics"])
            assert {m["result_id"] for m in row["metrics"]} == {run_a_1, run_a_2}
        cursor = page["next_cursor"]
    assert seen == expected_runs
    assert cursor is None
    assert totals == [4, 4, 4, 4]  # total_count 恒定


@pytest.mark.asyncio
async def test_run_scores_filters_apply_before_grouping(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    ok_id = await _seed_auto_raw(store, ts=_ts(1), run_id="run-1",
                                 session_id="sess-1", status="value")
    err_id = await _seed_auto_raw(store, ts=_ts(2), run_id="run-1",
                                  session_id="sess-1", status="error")
    await _seed_auto_raw(store, ts=_ts(3), run_id="run-2", status="value")

    unfiltered = await store.query_run_scores_page_counted()
    assert unfiltered["total_count"] == 2
    run1 = next(r for r in unfiltered["items"] if r["run_id"] == "run-1")
    assert run1["result_count"] == 2
    assert run1["last_created_at"] == _ts(2)

    filtered = await store.query_run_scores_page_counted(status="value")
    assert filtered["total_count"] == 2  # run-1/run-2 仍在，各剩 1 条
    run1_f = next(r for r in filtered["items"] if r["run_id"] == "run-1")
    assert run1_f["result_count"] == 1 == len(run1_f["metrics"])
    assert run1_f["metrics"][0]["result_id"] == ok_id
    assert run1_f["last_created_at"] == _ts(1)  # 同步收敛

    error_only = await store.query_run_scores_page_counted(status="error")
    assert error_only["total_count"] == 1
    assert error_only["items"][0]["run_id"] == "run-1"
    assert [m["result_id"] for m in error_only["items"][0]["metrics"]] == [err_id]


@pytest.mark.asyncio
async def test_run_scores_excludes_experiment_results(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    online = await _seed_auto_raw(store, ts=_ts(1), run_id="run-1",
                                  session_id="sess-1")
    with _fixed_store_now(_ts(2)):
        await store.save_definition(_definition_payload(
            definition_id="def-exp", version="v1",
        ))
        sample_id = await store.save_sample(_sample_payload(
            producer_event_id=uuid4().hex,
            target=_run_target("run-1", "sess-1"),
        ))
        job_id = await store.save_job(_job_payload(
            sample_id, definition_id="def-exp", definition_version="v1",
            idempotency_key=uuid4().hex, experiment_id="exp-1",
        ))
        await store.save_result(_auto_result_payload(job_id))

    page = await store.query_run_scores_page_counted()
    assert page["total_count"] == 1  # 实验场景结果不进入 run-scores 聚合
    row = page["items"][0]
    assert row["run_id"] == "run-1"
    assert row["result_count"] == 1 == len(row["metrics"])
    assert row["metrics"][0]["result_id"] == online


@pytest.mark.asyncio
async def test_run_scores_cursor_invalid_cases(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    await _seed_auto_raw(store, ts=_ts(1), run_id="run-1")
    await _seed_auto_raw(store, ts=_ts(2), run_id="run-2")
    page = await store.query_run_scores_page_counted(limit=1)
    assert page["next_cursor"] is not None

    # 旧 results v2 游标不得被 run-scores 接受
    results_page = await store.query_results_page_counted(limit=1)
    assert results_page["next_cursor"] is not None
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page_counted(
            cursor=results_page["next_cursor"])

    # 篡改过滤后旧 token（fingerprint 不匹配）
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page_counted(
            status="value", cursor=page["next_cursor"])

    # 非法 snap（无时区）
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page_counted(
            cursor=_run_token(snap="2026-11-20T10:00:00"))

    # 空字符串 cursor 是显式非法游标
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page_counted(cursor="")


@pytest.mark.asyncio
async def test_run_scores_supersede_and_tombstone_visible(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    old = await _seed_auto_raw(store, ts=_ts(1), run_id="run-1",
                               session_id="sess-1")
    current = await _seed_auto_raw(store, ts=_ts(2), run_id="run-1",
                                   session_id="sess-1",
                                   supersedes_result_id=old)
    doomed = await _seed_auto_raw(store, ts=_ts(3), run_id="run-2")
    await store.record_deletion_tombstone({
        "subject_kind": "result", "subject_id": doomed,
    })

    page = await store.query_run_scores_page_counted()
    assert page["total_count"] == 1  # 被 supersede 与 tombstone 的不参与聚合
    row = page["items"][0]
    assert row["run_id"] == "run-1"
    assert row["result_count"] == 1 == len(row["metrics"])
    assert row["metrics"][0]["result_id"] == current


@pytest.mark.asyncio
async def test_run_scores_page_triple_matches_counted(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    await _seed_auto_raw(store, ts=_ts(1), run_id="run-1")
    await _seed_auto_raw(store, ts=_ts(2), run_id="run-2")
    await _seed_auto_raw(store, ts=_ts(3), run_id="run-3")

    with _fixed_store_now(_SNAP):
        items, cursor, snap = await store.query_run_scores_page(limit=2)
        counted = await store.query_run_scores_page_counted(limit=2)
    assert snap == _SNAP
    assert items == counted["items"]
    assert cursor == counted["next_cursor"]
    assert snap == counted["snapshot_at"]
    assert len(items) == 2
    assert counted["total_count"] == 3

    items2, cursor2, snap2 = await store.query_run_scores_page(
        limit=2, cursor=cursor)
    assert snap2 == _SNAP  # 翻页复用 token 内快照上界
    assert [row["run_id"] for row in items2] == ["run-1"]
    assert cursor2 is None

    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page(limit=0)


@pytest.mark.asyncio
async def test_run_scores_empty_set_limit_bounds_and_full_last_page(tmp_path):
    empty_store = SQLiteEvaluationStore(str(tmp_path / "empty.db"))
    page = await empty_store.query_run_scores_page_counted()
    assert page["items"] == []
    assert page["next_cursor"] is None
    assert (page["total_count"], page["total_pages"]) == (0, 1)

    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    for step, run_id in enumerate(("run-a", "run-b", "run-c"), start=1):
        await _seed_auto_raw(store, ts=_ts(step), run_id=run_id)

    # 末页恰满：无 cursor
    full = await store.query_run_scores_page_counted(limit=3)
    assert len(full["items"]) == 3
    assert full["next_cursor"] is None
    assert full["total_pages"] == 1
    partial = await store.query_run_scores_page_counted(limit=2)
    assert partial["next_cursor"] is not None

    # 同时间不同服务同名 run：服务是分组键一部分，两独立组
    with _fixed_store_now(_ts(9)):
        await _seed_auto_raw(store, ts=_ts(9), run_id="run-x",
                             service="svc-b", definition_id="def-xb")
        await _seed_auto_raw(store, ts=_ts(9), run_id="run-x",
                             service="svc-a", definition_id="def-xa")
    tie = await store.query_run_scores_page_counted(limit=100)
    tie_rows = [r for r in tie["items"] if r["run_id"] == "run-x"]
    assert len(tie_rows) == 2
    assert {r["target_service"] for r in tie_rows} == {"svc-a", "svc-b"}
    # 同 last_created_at 同 run_id 时按 target_service DESC：svc-b 在前
    assert [r["target_service"] for r in tie_rows[:2]] == ["svc-b", "svc-a"]


@pytest.mark.asyncio
async def test_run_scores_limit_cap_and_default(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    for step in range(201):
        await _seed_auto_raw(store, ts=_ts(step + 1), run_id=f"run-{step:03d}")

    # limit=201 封顶 200 后计算页数
    capped = await store.query_run_scores_page_counted(limit=201)
    assert len(capped["items"]) == 200
    assert capped["total_count"] == 201
    assert capped["total_pages"] == 2
    assert capped["next_cursor"] is not None

    # 默认 50
    default = await store.query_run_scores_page_counted()
    assert len(default["items"]) == 50
    assert default["total_count"] == 201
    assert default["total_pages"] == 5

    for bad_limit in (0, -1, "50", True, 1.5):
        with pytest.raises(EvaluationValidationError):
            await store.query_run_scores_page_counted(limit=bad_limit)


@pytest.mark.asyncio
async def test_run_scores_snapshot_excludes_late_and_midpage_mutations(
    tmp_path,
):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    run_z = await _seed_auto_raw(store, ts=_ts(0), run_id="run-z")
    run_a_1 = await _seed_auto_raw(store, ts=_ts(1), run_id="run-a",
                                   definition_id="def-a1", metric_name="m1")
    run_a_2 = await _seed_auto_raw(store, ts=_ts(2), run_id="run-a",
                                   definition_id="def-a2", metric_name="m2")
    await _seed_auto_raw(store, ts=_ts(3), run_id="run-b")

    with _fixed_store_now(_SNAP):
        first = await store.query_run_scores_page_counted(limit=1)
    assert first["snapshot_at"] == _SNAP
    assert first["total_count"] == 3
    assert first["items"][0]["run_id"] == "run-b"

    # 翻页间变化：supersede run-a 的 ts2 结果（替代者晚于 snap）+ 追加新 run
    await _seed_auto_raw(store, ts=_late_ts(1), run_id="run-a",
                         definition_id="def-a3", metric_name="m3",
                         supersedes_result_id=run_a_2)
    await _seed_auto_raw(store, ts=_late_ts(2), run_id="run-new")

    second = await store.query_run_scores_page_counted(
        limit=1, cursor=first["next_cursor"])
    # 晚于 snap 的追加结果被排除；被取代的 ts2 结果退出当前视图
    assert second["snapshot_at"] == _SNAP
    assert second["total_count"] == 3  # run-b + run-a + run-z，run-new 不计入
    row = second["items"][0]
    assert row["run_id"] == "run-a"
    assert row["result_count"] == 1 == len(row["metrics"])
    assert row["metrics"][0]["result_id"] == run_a_1

    # 翻页间 tombstone 仍生效：run-a 仅存结果被删后彻底消失
    await store.record_deletion_tombstone({
        "subject_kind": "result", "subject_id": run_a_1,
    })
    third = await store.query_run_scores_page_counted(
        limit=1, cursor=second["next_cursor"])
    assert third["total_count"] == 2
    assert [r["run_id"] for r in third["items"]] == ["run-z"]
    assert third["items"][0]["metrics"][0]["result_id"] == run_z
    assert third["next_cursor"] is None


@pytest.mark.asyncio
async def test_run_scores_member_tiebreak_and_identity_fallback(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    # 同 created_at 按 result_id 倒序；同名指标不同 result_id 保留
    c_id = await _seed_auto_raw(store, ts=_ts(1), run_id="run-m",
                                result_id="c" * 32, definition_id="def-c",
                                metric_name="dup_metric")
    b_id = await _seed_auto_raw(store, ts=_ts(2), run_id="run-m",
                                result_id="b" * 32, definition_id="def-b",
                                metric_name="m2")
    a_id = await _seed_auto_raw(store, ts=_ts(2), run_id="run-m",
                                result_id="a" * 32, definition_id="def-a2",
                                metric_name="m1")
    page = await store.query_run_scores_page_counted()
    row = page["items"][0]
    assert row["run_id"] == "run-m"
    assert [m["result_id"] for m in row["metrics"]] == ["b" * 32, "a" * 32,
                                                        "c" * 32]
    assert [m["metric_name"] for m in row["metrics"]] == ["m2", "m1",
                                                          "dup_metric"]

    # sample 空 run_id 回退身份表（含 session 回退）
    target = _run_target("", None)
    target["session_id"] = ""
    with _fixed_store_now(_ts(3)):
        await store.save_definition(_definition_payload())
        sample_id = await store.save_sample(_sample_payload(
            producer_event_id=uuid4().hex, target=target))
        job_id = await store.save_job(_job_payload(
            sample_id, idempotency_key=uuid4().hex))
        recovered = await store.save_result(_auto_result_payload(job_id))
    await store.save_sample_identity(
        sample_id, "sess-rec", "run-rec", "audit", {})

    page2 = await store.query_run_scores_page_counted()
    assert page2["total_count"] == 2
    rec = next(r for r in page2["items"] if r["run_id"] == "run-rec")
    assert rec["session_id"] == "sess-rec"
    assert [m["result_id"] for m in rec["metrics"]] == [recovered]

    # 最终 NULL 身份排除：target 完全无 run_id 且无身份旁表
    await _seed_auto_raw(store, ts=_ts(4), run_id=None, session_id="sess-bare",
                         definition_id="def-bare")
    bare_store_rows = await store.query_run_scores_page_counted()
    assert bare_store_rows["total_count"] == 2  # NULL run_id 不成组
    assert {r["run_id"] for r in bare_store_rows["items"]} == {
        "run-m", "run-rec"}


@pytest.mark.asyncio
async def test_run_scores_identity_tombstone_hides_fallback_group(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    with _fixed_store_now(_ts(1)):
        await store.save_definition(_definition_payload())
        sample_id = await store.save_sample(_sample_payload(
            producer_event_id=uuid4().hex, target=_run_target("", None)))
        job_id = await store.save_job(_job_payload(
            sample_id, idempotency_key=uuid4().hex))
        await store.save_result(_auto_result_payload(job_id))
    await store.save_sample_identity(sample_id, None, "run-rec", "audit", {})

    page = await store.query_run_scores_page_counted()
    assert page["total_count"] == 1
    assert page["items"][0]["run_id"] == "run-rec"

    # 身份 tombstone 经 si JOIN 可见性隐藏回退组（结果行未被 tombstone）
    await store.record_deletion_tombstone({
        "subject_kind": "agent_run", "subject_id": "run-rec",
    })
    after = await store.query_run_scores_page_counted()
    assert after["total_count"] == 0
    assert after["items"] == []


@pytest.mark.asyncio
async def test_run_scores_definition_filters_and_human_auto_mix(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    v1_id = await _seed_auto_raw(store, ts=_ts(1), run_id="run-1",
                                 session_id="sess-1",
                                 definition_id="def-A", definition_version="v1")
    v2_id = await _seed_auto_raw(store, ts=_ts(2), run_id="run-1",
                                 session_id="sess-1",
                                 definition_id="def-A", definition_version="v2")
    human_id = await _seed_human_result(
        store, definition_id="def-H", definition_version="v1",
        metric_name="human_metric",
        target=_run_target("run-1", "sess-1"),
    )

    page = await store.query_run_scores_page_counted()
    assert page["total_count"] == 1
    row = page["items"][0]
    assert row["run_id"] == "run-1"
    assert row["target_service"] == "n-agent"  # 自动与人评同服务同组
    assert row["session_id"] == "sess-1"
    assert row["result_count"] == 3 == len(row["metrics"])
    assert [m["result_id"] for m in row["metrics"]] == [
        human_id, v2_id, v1_id]
    assert {m["provenance"] for m in row["metrics"]} == {"automatic", "human"}
    assert _metric_of(row, human_id)["provenance"] == "human"
    assert _metric_of(row, human_id)["typed_value"] == 0.5

    versioned = await store.query_run_scores_page_counted(
        definition_version="v2")
    assert versioned["total_count"] == 1
    assert versioned["items"][0]["result_count"] == 1
    assert versioned["items"][0]["metrics"][0]["result_id"] == v2_id

    human_only = await store.query_run_scores_page_counted(provenance="human")
    assert human_only["total_count"] == 1
    assert [m["result_id"] for m in human_only["items"][0]["metrics"]] == [
        human_id]

    auto_only = await store.query_run_scores_page_counted(
        provenance="automatic")
    assert auto_only["items"][0]["result_count"] == 2

    from_created = await store.query_run_scores_page_counted(
        created_from=_ts(2))
    assert from_created["items"][0]["result_count"] == 2
    assert [m["result_id"] for m in from_created["items"][0]["metrics"]] == [
        human_id, v2_id]

    to_created = await store.query_run_scores_page_counted(
        created_to=_ts(2))  # 半开区间 [from, to)
    assert to_created["total_count"] == 1
    assert [m["result_id"] for m in to_created["items"][0]["metrics"]] == [
        v1_id]


@pytest.mark.asyncio
async def test_composite_inputs_prefer_latest_result_and_include_pending(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    relevance = "agent.answer_relevance"
    for result_id, value in (("result-a", 0.9), ("result-z", 0.7)):
        await _seed_auto_raw(
            store, ts=_ts(1), run_id="run-composite", session_id="session",
            metric_name=relevance, result_id=result_id, typed_value=value,
            definition_id=relevance, provenance="calibration",
        )
    with _fixed_store_now(_ts(2)):
        faithfulness = "agent.answer_faithfulness"
        await store.save_definition(
            _definition_payload(definition_id=faithfulness, metric_name=faithfulness)
        )
        sample_id = await store.save_sample(_sample_payload(
            producer_event_id="pending", target=_run_target("run-composite", "session"),
            snapshot_ref="latest-snapshot",
        ))
        await store.save_job(_job_payload(sample_id, definition_id=faithfulness))
        await store.save_job(_job_payload(
            sample_id, definition_id=relevance, idempotency_key="newer-relevance",
        ))

    keys = [("n-agent", "run-composite")]
    latest = await store.query_composite_run_inputs(keys, snapshot_at=_ts(3))
    assert latest[0]["snapshot_ref"] == "latest-snapshot"
    assert latest[0]["session_id"] == "session"
    metrics = {row["metric_name"]: row for row in latest[0]["metrics"]}
    assert metrics[relevance]["typed_value"] == 0.7
    assert metrics[relevance]["provenance"] == "calibration"
    assert metrics[faithfulness]["status"] == "queued"

    old = await store.query_composite_run_inputs(
        [("n-agent", "session")], by_session=True, snapshot_at=_ts(2)
    )
    assert [row["metric_name"] for row in old[0]["metrics"]] == [relevance]
    assert old[0]["snapshot_ref"] != "latest-snapshot"


@pytest.mark.asyncio
async def test_composite_run_inputs_session_filter(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    relevance = "agent.answer_relevance"
    faithfulness = "agent.answer_faithfulness"

    async def seed_snapshot(*, ts, run_id, session_id, snapshot_ref,
                            metrics, producer_event_id):
        """显式 snapshot_ref 的单样本种子；metrics 为
        (definition_id, metric_name, typed_value) 三元组列表。"""
        with _fixed_store_now(ts):
            for definition_id, metric_name, _ in metrics:
                await store.save_definition(_definition_payload(
                    definition_id=definition_id, metric_name=metric_name,
                ))
            sample_id = await store.save_sample(_sample_payload(
                producer_event_id=producer_event_id,
                target=_run_target(run_id, session_id),
                snapshot_ref=snapshot_ref,
            ))
            return [
                await store.save_result(_auto_result_payload(
                    await store.save_job(_job_payload(
                        sample_id, definition_id=definition_id,
                        definition_version="v1",
                        idempotency_key=f"{producer_event_id}-{metric_name}",
                    )),
                    metric_name=metric_name, metric_version="v1",
                    typed_value=typed_value,
                ))
                for definition_id, metric_name, typed_value in metrics
            ]

    # 同服务同 run 跨两个会话：A 与 B 快照引用、relevance 值均不同，
    # B 独有 faithfulness
    await seed_snapshot(
        ts=_ts(1), run_id="run-composite", session_id="sess-A",
        snapshot_ref="snap-a", producer_event_id="sample-a",
        metrics=[(relevance, relevance, 0.9)],
    )
    await seed_snapshot(
        ts=_ts(2), run_id="run-composite", session_id="sess-B",
        snapshot_ref="snap-b", producer_event_id="sample-b",
        metrics=[(relevance, relevance, 0.7),
                 (faithfulness, faithfulness, 0.8)],
    )
    # 单会话正常 run（sess-A），用于区分 by_run 过滤与 by_session 守卫
    await seed_snapshot(
        ts=_ts(3), run_id="run-solo", session_id="sess-A",
        snapshot_ref="snap-solo", producer_event_id="sample-solo",
        metrics=[(relevance, relevance, 0.6)],
    )

    snap = _ts(4)
    # 无过滤（省略）：跨会话 run 命中最新样本 B，指标含 faithfulness
    unfiltered = await store.query_composite_run_inputs(
        [("n-agent", "run-composite")], snapshot_at=snap)
    assert len(unfiltered) == 1
    assert unfiltered[0]["snapshot_ref"] == "snap-b"
    assert unfiltered[0]["session_id"] is None  # 跨会话组不暴露 session_id
    assert {m["metric_name"] for m in unfiltered[0]["metrics"]} == {
        relevance, faithfulness}
    assert next(m for m in unfiltered[0]["metrics"]
                if m["metric_name"] == relevance)["typed_value"] == 0.7

    # 空串归一化：与省略结果一致
    blank = await store.query_composite_run_inputs(
        [("n-agent", "run-composite")], session_id="", snapshot_at=snap)
    assert blank == unfiltered

    # 筛 sess-A：只返回一个 A 组，排除 B 独有指标
    filtered = await store.query_composite_run_inputs(
        [("n-agent", "run-composite")], session_id="sess-A", snapshot_at=snap)
    assert len(filtered) == 1
    assert filtered[0]["snapshot_ref"] == "snap-a"
    assert filtered[0]["session_id"] == "sess-A"
    assert {m["metric_name"] for m in filtered[0]["metrics"]} == {relevance}
    assert next(m for m in filtered[0]["metrics"]
                if m["metric_name"] == relevance)["typed_value"] == 0.9

    # by_run + 会话过滤：单会话正常 run 保留
    both = await store.query_composite_run_inputs(
        [("n-agent", "run-composite"), ("n-agent", "run-solo")],
        session_id="sess-A", snapshot_at=snap)
    assert {(row["target_service"], row["run_id"]) for row in both} == {
        ("n-agent", "run-composite"), ("n-agent", "run-solo")}

    # by_session=True：跨会话冲突 run 被排除，单会话 run 保留
    by_session = await store.query_composite_run_inputs(
        [("n-agent", "sess-A")], by_session=True, snapshot_at=snap)
    assert {(row["target_service"], row["run_id"]) for row in by_session} == {
        ("n-agent", "run-solo")}

    # 无匹配为空
    assert await store.query_composite_run_inputs(
        [("n-agent", "run-composite")], session_id="sess-missing",
        snapshot_at=snap) == []

    # 快照上界后新增的 A 样本不参与
    await seed_snapshot(
        ts=_late_ts(1), run_id="run-composite", session_id="sess-A",
        snapshot_ref="snap-late", producer_event_id="sample-late",
        metrics=[(relevance, relevance, 0.1)],
    )
    late = await store.query_composite_run_inputs(
        [("n-agent", "run-composite")], session_id="sess-A", snapshot_at=snap)
    assert late == filtered


@pytest.mark.asyncio
async def test_composite_session_page_includes_sample_and_feedback_only_sessions(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    with _fixed_store_now(_ts(2)):
        await store.save_sample(_sample_payload(
            producer_event_id="sample-only", target=_run_target("run-pending", "a-session"),
        ))
        result_id = await _seed_human_result(store, target={
            "service": "n-agent", "kind": "session_feedback", "subject_id": "z-session",
            "subject_revision": "v1",
        })
    with _fixed_store_now(_ts(3)):
        first = await store.query_composite_session_page(limit=1)
    assert first["total_count"] == 2
    assert first["items"][0]["session_id"] == "a-session"
    assert first["items"][0]["human_feedback"] == []
    assert first["next_cursor"]

    with _fixed_store_now(_ts(4)):
        await store.save_sample(_sample_payload(
            producer_event_id="newer", target=_run_target("run-newer", "new-session"),
        ))
        second = await store.query_composite_session_page(
            cursor=first["next_cursor"], limit=1,
        )
        with pytest.raises(EvaluationValidationError):
            await store.query_composite_session_page(
                cursor=first["next_cursor"], created_from=_ts(2), limit=1,
            )
    amended = await store.query_composite_session_page(created_from=_ts(3))

    assert second["total_count"] == 2
    assert second["items"][0]["session_id"] == "z-session"
    assert second["items"][0]["human_feedback"][0]["result_id"] == result_id
    assert second["next_cursor"] is None
    assert [row["session_id"] for row in amended["items"]] == ["new-session"]


# ---------------------------------------------------------------------------
# session_id 过滤（运行评分分页）：分组前作用于成员行 + 游标指纹矩阵
# ---------------------------------------------------------------------------

async def _seed_session_matrix(store) -> dict:
    """会话过滤种子矩阵：同服务 run-1 的 sess-A(t1,t2)/sess-B(t5)、
    run-2 的 sess-A(t3)、另一服务同名 run-1 的 sess-A(t4)、仅 sess-B
    的 run-3(t6)。返回 result_id 索引。"""
    return {
        "a1": await _seed_auto_raw(
            store, ts=_ts(1), run_id="run-1", session_id="sess-A"),
        "a2": await _seed_auto_raw(
            store, ts=_ts(2), run_id="run-1", session_id="sess-A"),
        "a3": await _seed_auto_raw(
            store, ts=_ts(3), run_id="run-2", session_id="sess-A"),
        "a4": await _seed_auto_raw(
            store, ts=_ts(4), run_id="run-1", session_id="sess-A",
            service="other-svc"),
        "b5": await _seed_auto_raw(
            store, ts=_ts(5), run_id="run-1", session_id="sess-B"),
        "b6": await _seed_auto_raw(
            store, ts=_ts(6), run_id="run-3", session_id="sess-B"),
    }


# 冻结的 run-scores 指纹载荷基座（测试内独立编码，不调用待测指纹函数）：
# 旧键为 12 个过滤键，固定 evaluation_scene=online、target_kind=agent_run，
# 其余空键保留，另加 ns=run；session_id 不在基座中（改动前无此键）。
_RUN_SCORES_FROZEN_BASE = {
    "ns": "run",
    "target_service": None,
    "target_kind": "agent_run",
    "target_subject_id": None,
    "target_subject_revision": None,
    "definition_id": None,
    "definition_version": None,
    "experiment_id": None,
    "evaluation_scene": "online",
    "status": None,
    "provenance": None,
    "created_from": None,
    "created_to": None,
}


def _frozen_run_scores_fp(**session) -> str:
    """冻结指纹：不传 session_id 表示旧载荷（键省略）；传空串或具体值
    分别构造不同 fp。SHA-256 前 16 位，与生产序列化约定一致。"""
    payload = dict(_RUN_SCORES_FROZEN_BASE)
    payload.update(session)
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()).hexdigest()[:16]


def _frozen_run_scores_token(fp: str, cur, snap: str = _SNAP) -> str:
    """冻结 run-scores v2 token：urlsafe base64 JSON（v/ns/fp/snap/cur）。"""
    raw = json.dumps(
        {"v": 2, "ns": "run", "fp": fp, "snap": snap, "cur": list(cur)},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _assert_group_shape(group, service, run_id, session_id, last, count,
                        metric_ids):
    """逐组断言完整键与分组/成员语义。"""
    assert set(group) == {
        "target_service", "run_id", "session_id", "last_created_at",
        "result_count", "metrics",
    }
    assert group["target_service"] == service
    assert group["run_id"] == run_id
    assert group["session_id"] == session_id
    assert group["last_created_at"] == last
    assert group["result_count"] == count == len(group["metrics"])
    assert [m["result_id"] for m in group["metrics"]] == metric_ids
    for metric in group["metrics"]:
        _assert_metric_shape(metric)


@pytest.mark.asyncio
async def test_run_scores_session_filter_before_grouping(tmp_path):
    """session_id 过滤在分组前作用于成员行：筛 sess-A 后 sess-B 的
    t5/t6 不进入任何组，组序/last_created_at/计数/metrics 均按筛选后
    成员计算；快照上界固定，首查后的新写入不穿透本次分页。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    ids = await _seed_session_matrix(store)

    # 首查（counted 入口）：快照上界固定为 _SNAP，晚于种子
    with _fixed_store_now(_SNAP):
        page = await store.query_run_scores_page_counted(
            session_id="sess-A", limit=1)
    assert page["total_count"] == 3
    assert page["total_pages"] == 3
    snap = page["snapshot_at"]
    assert snap == _SNAP

    # 首查后追加 sess-A 新记录（created_at 晚于快照上界）：不穿透本次分页
    late_id = await _seed_auto_raw(
        store, ts=_late_ts(1), run_id="run-late", session_id="sess-A")

    # 三页依次为另一服务 run-1(t4)、本服务 run-2(t3)、本服务 run-1(t1,t2)
    expected_pages = [
        ("other-svc", "run-1", "sess-A", _ts(4), 1, [ids["a4"]]),
        ("n-agent", "run-2", "sess-A", _ts(3), 1, [ids["a3"]]),
        ("n-agent", "run-1", "sess-A", _ts(2), 2, [ids["a2"], ids["a1"]]),
    ]
    seen: list[tuple[str, str]] = []
    all_metric_ids: list[str] = []
    cursor = page["next_cursor"]
    for index, expected in enumerate(expected_pages):
        if index:
            page = await store.query_run_scores_page_counted(
                session_id="sess-A", cursor=cursor, limit=1)
            # 追加行被快照上界隔离：总数与总页数恒定，快照复用
            assert page["total_count"] == 3
            assert page["total_pages"] == 3
            assert page["snapshot_at"] == snap
            cursor = page["next_cursor"]
        assert len(page["items"]) == 1
        group = page["items"][0]
        _assert_group_shape(group, *expected)
        seen.append((group["target_service"], group["run_id"]))
        all_metric_ids.extend(m["result_id"] for m in group["metrics"])
    # 末页空游标；无重复遗漏；sess-B 行（t5/t6）与追加行均不出现
    assert cursor is None
    assert seen == [("other-svc", "run-1"), ("n-agent", "run-2"),
                    ("n-agent", "run-1")]
    assert set(all_metric_ids) == {ids["a1"], ids["a2"], ids["a3"], ids["a4"]}
    assert ids["b5"] not in all_metric_ids
    assert ids["b6"] not in all_metric_ids
    assert late_id not in all_metric_ids

    # 普通入口（三元组）同序：解包 items、next_cursor、snapshot_at
    with _fixed_store_now(_SNAP):
        items, next_cursor, triple_snap = await store.query_run_scores_page(
            session_id="sess-A", limit=1)
    assert triple_snap == _SNAP
    assert [(g["target_service"], g["run_id"]) for g in items] \
        == [("other-svc", "run-1")]
    assert next_cursor is not None


@pytest.mark.asyncio
async def test_run_scores_session_filter_cursor_matrix(tmp_path):
    """run-scores 游标矩阵：冻结旧载荷（无 session 键）省略或显式空串
    session_id 均准确续页、携带 session 过滤拒绝；携带 session 过滤的
    新 token 同值翻页、改 B/移除键/传空串均拒绝；cur 边界为最近时间、
    服务、run_id。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    ids = await _seed_session_matrix(store)

    fp_old = _frozen_run_scores_fp()
    fp_a = _frozen_run_scores_fp(session_id="sess-A")
    fp_b = _frozen_run_scores_fp(session_id="sess-B")
    fp_empty = _frozen_run_scores_fp(session_id="")

    # 无 session 过滤首页：真实游标与冻结旧载荷逐字段一致（含 cur 边界）
    items, next_cursor, snap_out = await store.query_run_scores_page(limit=1)
    assert [(g["target_service"], g["run_id"]) for g in items] \
        == [("n-agent", "run-3")]
    assert json.loads(base64.urlsafe_b64decode(next_cursor)) == {
        "v": 2, "ns": "run", "fp": fp_old, "snap": snap_out,
        "cur": [_ts(6), "n-agent", "run-3"],
    }

    # 冻结旧 token：省略或显式空串 session_id 均准确返回后续页（顺序：
    # run-1(t5) -> other-svc run-1(t4) -> run-2(t3)，末页空游标；cur 为
    # 各页末组边界 [最近时间, 服务, run_id]）
    old_token = _frozen_run_scores_token(fp_old, [_ts(6), "n-agent", "run-3"])
    expected_pages = [
        ("n-agent", "run-1", [_ts(5), "n-agent", "run-1"]),
        ("other-svc", "run-1", [_ts(4), "other-svc", "run-1"]),
        ("n-agent", "run-2", None),
    ]
    seen: list[tuple[str, str]] = []
    cursor = old_token
    for service, run_id, expected_cur in expected_pages:
        items, cursor, _ = await store.query_run_scores_page(
            cursor=cursor, limit=1)
        assert [(g["target_service"], g["run_id"]) for g in items] \
            == [(service, run_id)]
        seen.append((service, run_id))
        if expected_cur is None:
            assert cursor is None
        else:
            assert json.loads(base64.urlsafe_b64decode(cursor))["cur"] \
                == expected_cur
    assert seen == [(s, r) for s, r, _ in expected_pages]

    items_empty, _, _ = await store.query_run_scores_page(
        cursor=old_token, session_id="", limit=1)
    assert [(g["target_service"], g["run_id"]) for g in items_empty] \
        == [("n-agent", "run-1")]

    # 旧 token + session 过滤：指纹不匹配拒绝（普通入口与 counted 入口）
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page(
            cursor=old_token, session_id="sess-A", limit=1)
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page_counted(
            cursor=old_token, session_id="sess-A", limit=1)

    # 携带 session 过滤的真实首页：指纹与冻结新载荷一致，cur 为末组边界
    items_a, cursor_a, snap_a = await store.query_run_scores_page(
        session_id="sess-A", limit=1)
    assert [(g["target_service"], g["run_id"]) for g in items_a] \
        == [("other-svc", "run-1")]
    assert json.loads(base64.urlsafe_b64decode(cursor_a)) == {
        "v": 2, "ns": "run", "fp": fp_a, "snap": snap_a,
        "cur": [_ts(4), "other-svc", "run-1"],
    }

    # 冻结新 A token（cur 为会话筛选首页末组边界）：同值翻页准确，
    # 后续页指纹延续、末页空游标
    token_a = _frozen_run_scores_token(fp_a, [_ts(4), "other-svc", "run-1"])
    items_p2, cursor_p2, snap_p2 = await store.query_run_scores_page(
        session_id="sess-A", cursor=token_a, limit=1)
    assert [(g["target_service"], g["run_id"]) for g in items_p2] \
        == [("n-agent", "run-2")]
    assert snap_p2 == _SNAP
    token_p2 = json.loads(base64.urlsafe_b64decode(cursor_p2))
    assert token_p2["fp"] == fp_a
    assert token_p2["cur"] == [_ts(3), "n-agent", "run-2"]
    items_p3, cursor_p3, _ = await store.query_run_scores_page(
        session_id="sess-A", cursor=cursor_p2, limit=1)
    assert [(g["target_service"], g["run_id"]) for g in items_p3] \
        == [("n-agent", "run-1")]
    assert cursor_p3 is None

    # 新 A token 篡改：改 B、移除 session 键（退化为旧指纹）、传空串
    # 均拒绝；query 侧会话值变更同样拒绝
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page(
            session_id="sess-A",
            cursor=_frozen_run_scores_token(
                fp_b, [_ts(4), "other-svc", "run-1"]), limit=1)
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page(
            session_id="sess-A",
            cursor=_frozen_run_scores_token(
                fp_old, [_ts(4), "other-svc", "run-1"]), limit=1)
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page(
            session_id="sess-A",
            cursor=_frozen_run_scores_token(
                fp_empty, [_ts(4), "other-svc", "run-1"]), limit=1)
    with pytest.raises(EvaluationValidationError):
        await store.query_run_scores_page(
            session_id="sess-B", cursor=token_a, limit=1)


# ---------------------------------------------------------------------------
# session_id 过滤（会话评分分页）：sessions 外层求交 + 游标指纹矩阵
# ---------------------------------------------------------------------------

async def _seed_session_scores_matrix(store) -> dict:
    """会话评分过滤种子矩阵：n-agent/sess-A 含样本(t1)+人评(t2)、
    other-svc/sess-A 仅旧 session_feedback(t3, target 无 session_id 经
    target_subject_id 回退)、n-agent/sess-B 仅样本(t4)。返回人评
    result_id 索引。"""
    await _seed_auto_raw(store, ts=_ts(1), run_id="run-1", session_id="sess-A")
    with _fixed_store_now(_ts(2)):
        human_a = await _seed_human_result(store, target={
            "service": "n-agent", "kind": "session_feedback",
            "subject_id": "subject-a", "subject_revision": "rev-1",
            "session_id": "sess-A",
        })
    with _fixed_store_now(_ts(3)):
        human_old_a = await _seed_human_result(store, target={
            "service": "other-svc", "kind": "session_feedback",
            "subject_id": "sess-A", "subject_revision": "rev-1",
        })
    await _seed_auto_raw(store, ts=_ts(4), run_id="run-2", session_id="sess-B")
    return {"human_a": human_a, "human_old_a": human_old_a}


def _frozen_session_scores_fp(**session) -> str:
    """冻结会话评分指纹：规范化日期字典（无日期为 {}，session 非空时
    另加 session_id 键）经 canonical_json_bytes 后 SHA-256 前 16 位，
    不调用待测指纹逻辑。"""
    return hashlib.sha256(canonical_json_bytes(dict(session))).hexdigest()[:16]


def _frozen_session_scores_token(fp: str, cur, snap: str = _SNAP) -> str:
    """冻结会话评分 v2 token：urlsafe base64 JSON（v/ns/fp/snap/cur），
    cur 为 [最近活动时间, target_service, session_id]。"""
    raw = json.dumps(
        {"v": 2, "ns": "session", "fp": fp, "snap": snap, "cur": list(cur)},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()
    return base64.urlsafe_b64encode(raw).decode("ascii")


_SESSION_PAGE_ITEM_KEYS = {
    "target_service", "session_id", "last_created_at", "human_feedback", "is_e2e",
}


@pytest.mark.asyncio
async def test_session_scores_session_filter_pages(tmp_path):
    """session_id 过滤在 sessions 外层求交（计数与当前页共用）：同名
    A 跨服务两页各自的服务/会话/最近活动时间/人评 result_id 正确，
    旧 session_feedback 经 target_subject_id 回退命中；日期左闭右开
    与会话求交，未知 ID 空页，筛选生效时日期仍校验。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    ids = await _seed_session_scores_matrix(store)

    # 首查：快照上界固定为 _SNAP，晚于种子
    with _fixed_store_now(_SNAP):
        page = await store.query_composite_session_page(
            session_id="sess-A", limit=1)
    assert page["total_count"] == 2
    assert page["total_pages"] == 2
    snap = page["snapshot_at"]
    assert snap == _SNAP
    assert page["next_cursor"]

    # 日期左闭右开与会话求交（独立快照；不能在 _fixed_store_now 内执行，
    # 固定时钟会把 created_from/created_to 规范化值一并改写为固定值）：
    # created_from=_ts(2) 左闭含 n-agent A；created_to=_ts(3) 右开排除
    # 恰在 _ts(3) 的 other-svc A
    from_left = await store.query_composite_session_page(
        session_id="sess-A", created_from=_ts(2), limit=10)
    assert [(r["target_service"], r["session_id"])
            for r in from_left["items"]] \
        == [("other-svc", "sess-A"), ("n-agent", "sess-A")]
    to_right = await store.query_composite_session_page(
        session_id="sess-A", created_to=_ts(3), limit=10)
    assert [(r["target_service"], r["session_id"])
            for r in to_right["items"]] == [("n-agent", "sess-A")]

    # 未知会话 ID 返回空页；携带会话筛选时日期仍校验
    unknown = await store.query_composite_session_page(
        session_id="sess-Z", limit=10)
    assert unknown["items"] == []
    assert unknown["total_count"] == 0
    assert unknown["next_cursor"] is None
    with pytest.raises(EvaluationValidationError):
        await store.query_composite_session_page(
            session_id="sess-A", created_from="not-a-date", limit=1)

    # 首查后追加 sess-A 新样本（created_at 晚于快照上界）：不穿透本次分页
    late_id = await _seed_auto_raw(
        store, ts=_late_ts(1), run_id="run-late", session_id="sess-A")

    # 两页依次为 other-svc A(t3, 旧人评回退)、n-agent A(t2, 样本+人评)
    expected_pages = [
        ("other-svc", "sess-A", _ts(3), [ids["human_old_a"]]),
        ("n-agent", "sess-A", _ts(2), [ids["human_a"]]),
    ]
    seen: list[tuple[str, str]] = []
    all_feedback_ids: list[str] = []
    cursor = page["next_cursor"]
    for index, expected in enumerate(expected_pages):
        if index:
            page = await store.query_composite_session_page(
                session_id="sess-A", cursor=cursor, limit=1)
            # 追加样本被快照上界隔离：总数与总页数恒定，快照复用
            assert page["total_count"] == 2
            assert page["total_pages"] == 2
            assert page["snapshot_at"] == snap
            cursor = page["next_cursor"]
        assert len(page["items"]) == 1
        row = page["items"][0]
        assert set(row) == _SESSION_PAGE_ITEM_KEYS
        service, session, last, feedback_ids = expected
        assert row["target_service"] == service
        assert row["session_id"] == session
        assert row["last_created_at"] == last
        assert [f["result_id"] for f in row["human_feedback"]] == feedback_ids
        seen.append((service, session))
        all_feedback_ids.extend(feedback_ids)
    # 末页空游标；sess-B 与追加样本均不出现
    assert cursor is None
    assert seen == [("other-svc", "sess-A"), ("n-agent", "sess-A")]
    assert late_id not in all_feedback_ids


@pytest.mark.asyncio
async def test_session_scores_session_filter_cursor_matrix(tmp_path):
    """session-scores 游标矩阵：冻结旧载荷（无 session 键）省略或显式
    空串 session_id 均准确续页、携带 session 过滤拒绝；携带 session
    过滤的新 token 同值翻页、改 B/移除键/传空串均拒绝；cur 边界为
    最近活动时间、服务、会话 ID。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    await _seed_session_scores_matrix(store)

    fp_old = _frozen_session_scores_fp()
    fp_a = _frozen_session_scores_fp(session_id="sess-A")
    fp_b = _frozen_session_scores_fp(session_id="sess-B")
    fp_empty = _frozen_session_scores_fp(session_id="")

    # 无 session 过滤首页：真实游标与冻结旧载荷逐字段一致（含 cur 边界）
    with _fixed_store_now(_SNAP):
        unfiltered = await store.query_composite_session_page(limit=1)
    assert unfiltered["snapshot_at"] == _SNAP
    assert json.loads(base64.urlsafe_b64decode(unfiltered["next_cursor"])) == {
        "v": 2, "ns": "session", "fp": fp_old, "snap": _SNAP,
        "cur": [_ts(4), "n-agent", "sess-B"],
    }
    old_token = _frozen_session_scores_token(fp_old, [_ts(4), "n-agent", "sess-B"])

    # A 筛选首页：真实游标与冻结新载荷逐字段一致（禁止借用无筛选游标）
    with _fixed_store_now(_SNAP):
        first_a = await store.query_composite_session_page(
            session_id="sess-A", limit=1)
    assert first_a["next_cursor"]
    assert first_a["snapshot_at"] == _SNAP
    assert json.loads(base64.urlsafe_b64decode(first_a["next_cursor"])) == {
        "v": 2, "ns": "session", "fp": fp_a, "snap": _SNAP,
        "cur": [_ts(3), "other-svc", "sess-A"],
    }
    token_a = _frozen_session_scores_token(fp_a, [_ts(3), "other-svc", "sess-A"])

    # 首查后追加 sess-A 新样本（晚于 _SNAP）：不穿透两次分页的上界
    await _seed_auto_raw(
        store, ts=_late_ts(1), run_id="run-late", session_id="sess-A")

    # 冻结旧 token：省略 session_id 准确返回后续页（other-svc A ->
    # n-agent A，末页空游标；总数为未筛选的 3，追加样本被快照隔离）
    expected_old_pages = [
        ("other-svc", "sess-A", [_ts(3), "other-svc", "sess-A"]),
        ("n-agent", "sess-A", None),
    ]
    seen: list[tuple[str, str]] = []
    cursor = old_token
    for service, session, expected_cur in expected_old_pages:
        page = await store.query_composite_session_page(cursor=cursor, limit=1)
        assert page["total_count"] == 3
        assert page["total_pages"] == 3
        assert page["snapshot_at"] == _SNAP
        assert len(page["items"]) == 1
        row = page["items"][0]
        assert set(row) == _SESSION_PAGE_ITEM_KEYS
        assert (row["target_service"], row["session_id"]) == (service, session)
        seen.append((service, session))
        if expected_cur is None:
            assert page["next_cursor"] is None
        else:
            assert json.loads(
                base64.urlsafe_b64decode(page["next_cursor"]))["cur"] \
                == expected_cur
        cursor = page["next_cursor"]
    assert seen == [(s, c) for s, c, _ in expected_old_pages]

    # 旧 token + 显式空串 session_id：同样准确返回后续页（空串归 None）
    page_empty = await store.query_composite_session_page(
        cursor=old_token, session_id="", limit=1)
    assert [(r["target_service"], r["session_id"])
            for r in page_empty["items"]] == [("other-svc", "sess-A")]

    # 旧 token + session 过滤：指纹不匹配拒绝
    with pytest.raises(EvaluationValidationError):
        await store.query_composite_session_page(
            cursor=old_token, session_id="sess-A", limit=1)

    # 冻结新 A token：同值翻页准确，快照复用，末页空游标
    with _fixed_store_now(_SNAP):
        page_a2 = await store.query_composite_session_page(
            session_id="sess-A", cursor=token_a, limit=1)
    assert [(r["target_service"], r["session_id"])
            for r in page_a2["items"]] == [("n-agent", "sess-A")]
    assert page_a2["total_count"] == 2
    assert page_a2["total_pages"] == 2
    assert page_a2["snapshot_at"] == _SNAP
    assert page_a2["next_cursor"] is None

    # 新 A token 篡改：改 B、移除 session 键（退化为旧指纹）、传空串
    # 均拒绝；query 侧会话值变更/置空同样拒绝
    with pytest.raises(EvaluationValidationError):
        await store.query_composite_session_page(
            session_id="sess-A",
            cursor=_frozen_session_scores_token(
                fp_b, [_ts(3), "other-svc", "sess-A"]), limit=1)
    with pytest.raises(EvaluationValidationError):
        await store.query_composite_session_page(
            session_id="sess-A",
            cursor=_frozen_session_scores_token(
                fp_old, [_ts(3), "other-svc", "sess-A"]), limit=1)
    with pytest.raises(EvaluationValidationError):
        await store.query_composite_session_page(
            session_id="sess-A",
            cursor=_frozen_session_scores_token(
                fp_empty, [_ts(3), "other-svc", "sess-A"]), limit=1)
    with pytest.raises(EvaluationValidationError):
        await store.query_composite_session_page(
            session_id="sess-B", cursor=token_a, limit=1)
    with pytest.raises(EvaluationValidationError):
        await store.query_composite_session_page(
            session_id="", cursor=token_a, limit=1)


@pytest.mark.asyncio
async def test_composite_inputs_carry_winning_job_snapshot_and_definition(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    task = "agent.task_success"
    relevance = "agent.answer_relevance"
    with _fixed_store_now(_ts(1)):
        await store.save_definition(_definition_payload(
            definition_id=task, metric_name=task, output_type="boolean",
        ))
        await store.save_definition(_definition_payload(
            definition_id=relevance, metric_name=relevance,
            version="v4",
        ))
        old_sample = await store.save_sample(_sample_payload(
            producer_event_id="old-task", target=_run_target("run-1", "sess-1"),
            snapshot_ref="task-ref",
        ))
        old_job = await store.save_job(_job_payload(
            old_sample, definition_id=task, definition_version="v1",
            idempotency_key="task-old",
        ))
        await store.save_result(_auto_result_payload(
            old_job, metric_name=task, metric_version="v1",
            status="skipped", typed_value=None, skip_reason="evidence_missing",
        ))
    with _fixed_store_now(_ts(2)):
        latest_sample = await store.save_sample(_sample_payload(
            producer_event_id="latest-pending", target=_run_target("run-1", "sess-1"),
            snapshot_ref="latest-ref",
        ))
        # 最新样本上的任务作业尚未有结果，不得取代旧胜出结果及其快照引用
        await store.save_job(_job_payload(
            latest_sample, definition_id=task, definition_version="v1",
            idempotency_key="task-latest-pending",
        ))
        relevance_job = await store.save_job(_job_payload(
            latest_sample, definition_id=relevance, definition_version="v4",
            idempotency_key="relevance-latest",
        ))
        await store.save_result(_auto_result_payload(
            relevance_job, metric_name=relevance, metric_version="v4",
            typed_value=0.9,
        ))

    rows = await store.query_composite_run_inputs(
        [("n-agent", "run-1")], snapshot_at=_ts(3),
    )
    assert len(rows) == 1
    assert rows[0]["snapshot_ref"] == "latest-ref"
    metrics = {metric["metric_name"]: metric for metric in rows[0]["metrics"]}
    assert metrics[task]["status"] == "skipped"
    assert metrics[task]["skip_reason"] == "evidence_missing"
    assert metrics[task]["snapshot_ref"] == "task-ref"
    assert metrics[task]["definition_id"] == task
    assert metrics[task]["definition_version"] == "v1"
    assert metrics[relevance]["typed_value"] == 0.9
    assert metrics[relevance]["snapshot_ref"] == "latest-ref"
    assert metrics[relevance]["definition_id"] == relevance
    assert metrics[relevance]["definition_version"] == "v4"


@pytest.mark.asyncio
async def test_composite_input_metric_refs_survive_same_ref_invalid_ref_cross_session_and_deleted(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    task = "agent.task_success"

    async def seed_task(ts, *, event, run_id, session_id, ref, value,
                        experiment_id=None, status="value", definition_version="v1"):
        with _fixed_store_now(ts):
            await store.save_definition(_definition_payload(
                definition_id=task, metric_name=task, output_type="boolean",
            ))
            sample_id = await store.save_sample(_sample_payload(
                producer_event_id=event, target=_run_target(run_id, session_id),
                snapshot_ref=ref,
            ))
            job_id = await store.save_job(_job_payload(
                sample_id, definition_id=task, definition_version=definition_version,
                idempotency_key=event, experiment_id=experiment_id,
            ))
            await store.save_result(_auto_result_payload(
                job_id, metric_name=task, metric_version=definition_version,
                status=status, typed_value=value,
                skip_reason="evidence_missing" if status == "skipped" else None,
            ))
            return sample_id

    # 同 ref 多样本：旧样本胜出结果为 value=False（后续同 ref 样本只放 pending）
    await seed_task(_ts(1), event="same-old", run_id="run-ref", session_id="sess",
                    ref="shared-ref", value=False)
    with _fixed_store_now(_ts(2)):
        sample = await store.save_sample(_sample_payload(
            producer_event_id="same-new", target=_run_target("run-ref", "sess"),
            snapshot_ref="shared-ref",
        ))
        await store.save_job(_job_payload(
            sample, definition_id=task, definition_version="v1",
            idempotency_key="same-new-pending",
        ))
    # 失效 ref：存储层原样透传
    await seed_task(_ts(3), event="invalid-ref", run_id="run-ref", session_id="sess",
                    ref="missing/ref.json", value=True)

    # 跨会话：同 run 两个会话各自保留自己的胜出快照引用
    await seed_task(_ts(1), event="sess-a", run_id="run-cross", session_id="A",
                    ref="ref-a", value=True)
    await seed_task(_ts(2), event="sess-b", run_id="run-cross", session_id="B",
                    ref="ref-b", value=False)

    # 实验样本不参与：最新实验样本不得覆盖线上样本引用
    await seed_task(_ts(4), event="experiment", run_id="run-exp", session_id="sess",
                    ref="exp-ref", value=True, experiment_id="exp-1")
    await seed_task(_ts(1), event="online", run_id="run-exp", session_id="sess",
                    ref="online-ref", value=False)

    # 删除样本：tombstoned 样本不参与
    deleted_sample = await seed_task(
        _ts(5), event="deleted", run_id="run-deleted", session_id="sess",
        ref="deleted-ref", value=True,
    )
    await store.record_deletion_tombstone({
        "subject_kind": "sample", "subject_id": deleted_sample,
    })

    # 同 ref 多样本：结果更新者胜出，指标行仍透传同一样本 ref
    await seed_task(_ts(1), event="shared-a", run_id="run-same-ref", session_id="sess",
                    ref="shared-ref", value=True)
    await seed_task(_ts(2), event="shared-b", run_id="run-same-ref", session_id="sess",
                    ref="shared-ref", value=False)

    snap = _ts(9)
    shared = await store.query_composite_run_inputs(
        [("n-agent", "run-same-ref")], snapshot_at=snap,
    )
    assert shared[0]["snapshot_ref"] == "shared-ref"
    assert shared[0]["metrics"][0]["snapshot_ref"] == "shared-ref"
    assert shared[0]["metrics"][0]["typed_value"] is False

    same = await store.query_composite_run_inputs(
        [("n-agent", "run-ref")], snapshot_at=snap,
    )
    by_name = {m["metric_name"]: m for m in same[0]["metrics"]}
    # run-ref 有两条样本线：shared-ref 旧结果胜出；invalid ref 结果来自另一个样本
    # 两条样本按 created_at 排名，最新样本（invalid-ref）结果为 value=True
    assert same[0]["snapshot_ref"] == "missing/ref.json"
    assert by_name[task]["snapshot_ref"] == "missing/ref.json"
    assert by_name[task]["typed_value"] is True

    cross_a = await store.query_composite_run_inputs(
        [("n-agent", "run-cross")], session_id="A", snapshot_at=snap,
    )
    assert cross_a[0]["metrics"][0]["snapshot_ref"] == "ref-a"
    cross_b = await store.query_composite_run_inputs(
        [("n-agent", "run-cross")], session_id="B", snapshot_at=snap,
    )
    assert cross_b[0]["metrics"][0]["snapshot_ref"] == "ref-b"

    exp = await store.query_composite_run_inputs(
        [("n-agent", "run-exp")], snapshot_at=snap,
    )
    assert exp[0]["snapshot_ref"] == "online-ref"
    assert exp[0]["metrics"][0]["snapshot_ref"] == "online-ref"

    deleted = await store.query_composite_run_inputs(
        [("n-agent", "run-deleted")], snapshot_at=snap,
    )
    assert deleted == []


@pytest.mark.asyncio
async def test_composite_inputs_propagate_result_detail_code(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluation.db"))
    metric = "agent.answer_relevance"
    with _fixed_store_now(_ts(1)):
        await store.save_definition(_definition_payload(
            definition_id=metric, version="v4", metric_name=metric,
        ))
        sample_id = await store.save_sample(_sample_payload(
            producer_event_id="detail-code",
            target=_run_target("run-detail", "session-detail"),
            snapshot_ref="snap-detail",
        ))
        job_id = await store.save_job(_job_payload(
            sample_id, definition_id=metric, definition_version="v4",
            idempotency_key="detail-code",
        ))
        await store.save_result(_auto_result_payload(
            job_id, metric_name=metric, metric_version="v4",
            status="skipped", typed_value=None, passed=None,
            skip_reason="evidence_missing", detail_code="capability_disabled",
        ))
    rows = await store.query_composite_run_inputs(
        [("n-agent", "run-detail")], snapshot_at=_ts(2),
    )
    rows_by_metric = {row["metric_name"]: row for row in rows[0]["metrics"]}
    assert rows_by_metric[metric]["detail_code"] == "capability_disabled"

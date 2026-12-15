# run_context.v1 领域模型测试：对照 spec-261214 "Data Model" 校验
# RunContext / RunContextItem 的构造期不变量、to_content 键序与字节上限、
# run_context_from_content 读侧严格校验（缺键返回 None、显式 null 非法）。
from __future__ import annotations

import pytest

from app.domain.evaluation.models import (
    EVIDENCE_SNAPSHOT_MAX_BYTES,
    EvidenceSnapshot,
    EvidenceSnapshotOversizedError,
    canonical_json_bytes,
)
from app.domain.evaluation.run_context import (
    RUN_CONTEXT_MAX_BYTES,
    RUN_CONTEXT_MAX_ITEMS,
    RUN_CONTEXT_POLICY_VISIBLE,
    RUN_CONTEXT_SCHEMA_VERSION,
    RunContext,
    RunContextItem,
    RunContextValidationError,
    run_context_from_content,
)


SPEC_EXAMPLE_CONTENT: dict = {
    "run_context": {
        "schema": "run_context.v1",
        "policy": "visible.v1",
        "status": "complete",
        "call_index": 2,
        "items": [
            {
                "kind": "memory",
                "position": 0,
                "text": "用户目前喜欢西瓜",
                "observed_at": "2026-11-14T02:56:00Z",
            }
        ],
        "omitted": {"budget": 0, "policy": 0, "unverified": 0},
    }
}


def _memory_item(position=0, text="用户目前喜欢西瓜", observed_at=None):
    return RunContextItem(
        kind="memory", position=position, text=text, observed_at=observed_at
    )


def _complete_rc(**overrides):
    kwargs = {
        "status": "complete",
        "call_index": 2,
        "items": (_memory_item(),),
        "omitted_budget": 0,
        "omitted_policy": 0,
        "omitted_unverified": 0,
    }
    kwargs.update(overrides)
    return RunContext(**kwargs)


def _inner_bytes(content: dict) -> int:
    return len(canonical_json_bytes(content["run_context"]))


def _raw_limited_content(target_bytes: int) -> dict:
    """构造规范编码恰为 target_bytes 字节的合法 run_context 原始内容。

    用 7 个纯 CJK 文本的 tool 项打底，最后一个项用 CJK 粗调、ASCII
    尾缀细调（每字符 1 字节），迭代收敛到目标字节数。"""

    def build(k: int, a: int, b: int) -> dict:
        items = [
            {
                "kind": "tool",
                "position": i,
                "text": "果" * k,
                "tool_name": "t",
                "field_path": "f",
            }
            for i in range(7)
        ]
        items.append(
            {
                "kind": "tool",
                "position": 7,
                "text": "果" * a + "x" * b,
                "tool_name": "t",
                "field_path": "f",
            }
        )
        return {
            "run_context": {
                "schema": "run_context.v1",
                "policy": "visible.v1",
                "status": "complete",
                "call_index": 1,
                "items": items,
                "omitted": {"budget": 0, "policy": 0, "unverified": 0},
            }
        }

    k, a = 300, 400
    for _ in range(200):
        probe = build(k, a, 0)
        b = target_bytes - _inner_bytes(probe)
        if 0 <= b and a + b <= 512:
            content = build(k, a, b)
            assert _inner_bytes(content) == target_bytes
            return content
        if b < 0:
            # 字节超限：缩小最后一个项的 CJK 数（每字符 3 字节）
            a -= (-b + 2) // 3
        else:
            # ASCII 预算不够：增大 CJK 数压小 b（每字符 3 字节）
            a += (a + b - 512 + 1) // 2
    raise AssertionError(f"无法收敛到目标字节 {target_bytes}")


# ---------------------------------------------------------------------------
# spec 示例：合法构造与 to_content 同构
# ---------------------------------------------------------------------------


class TestSpecExample:
    def test_spec_example_construction(self):
        rc = run_context_from_content(dict(SPEC_EXAMPLE_CONTENT))
        assert rc.status == "complete"
        assert rc.call_index == 2
        assert len(rc.items) == 1
        item = rc.items[0]
        assert item.kind == "memory"
        assert item.position == 0
        assert item.text == "用户目前喜欢西瓜"
        assert item.observed_at == "2026-11-14T02:56:00Z"
        assert item.tool_name is None
        assert item.field_path is None
        assert rc.omitted_budget == 0
        assert rc.omitted_policy == 0
        assert rc.omitted_unverified == 0

    def test_to_content_matches_spec_example(self):
        rc = RunContext(
            status="complete",
            call_index=2,
            items=(
                RunContextItem(
                    kind="memory",
                    position=0,
                    text="用户目前喜欢西瓜",
                    observed_at="2026-11-14T02:56:00Z",
                ),
            ),
        )
        assert rc.to_content() == SPEC_EXAMPLE_CONTENT

    def test_to_content_key_order(self):
        rc = _complete_rc()
        inner = rc.to_content()["run_context"]
        assert list(inner.keys()) == [
            "schema",
            "policy",
            "status",
            "call_index",
            "items",
            "omitted",
        ]
        assert list(inner["omitted"].keys()) == ["budget", "policy", "unverified"]
        assert list(inner["items"][0].keys()) == ["kind", "position", "text"]
        with_time = RunContext(
            status="complete",
            call_index=1,
            items=(
                RunContextItem(
                    kind="tool",
                    position=0,
                    text="结果",
                    observed_at="2026-11-14T02:56:00Z",
                    tool_name="weather",
                    field_path="temp",
                ),
            ),
        )
        assert list(with_time.to_content()["run_context"]["items"][0].keys()) == [
            "kind",
            "position",
            "text",
            "observed_at",
            "tool_name",
            "field_path",
        ]

    def test_schema_policy_constants_exact(self):
        assert RUN_CONTEXT_SCHEMA_VERSION == "run_context.v1"
        assert RUN_CONTEXT_POLICY_VISIBLE == "visible.v1"
        rc = _complete_rc()
        inner = rc.to_content()["run_context"]
        assert inner["schema"] == "run_context.v1"
        assert inner["policy"] == "visible.v1"

    def test_spec_example_within_byte_limit(self):
        assert _inner_bytes(SPEC_EXAMPLE_CONTENT) <= RUN_CONTEXT_MAX_BYTES


# ---------------------------------------------------------------------------
# 状态不变量：items / omitted / 绑定矩阵
# ---------------------------------------------------------------------------


class TestStatusInvariants:
    def test_complete_requires_items_and_zero_omissions(self):
        # complete 有条目且零遗漏
        rc = _complete_rc()
        assert rc.status == "complete"
        # 反测：complete 无条目
        with pytest.raises(RunContextValidationError):
            _complete_rc(items=())
        # 反测：complete 带正遗漏
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_budget=1)
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_policy=1)
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_unverified=1)
        # 反测：complete 遗漏数量未知（未知不等于零）
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_unverified=None)

    def test_partial_requires_items_and_omission_or_unknown(self):
        # partial 有条目且有遗漏
        rc = RunContext(
            status="partial",
            call_index=1,
            items=(_memory_item(),),
            omitted_budget=1,
        )
        assert rc.status == "partial"
        # partial 有条目且遗漏数量未知
        rc_unknown = RunContext(
            status="partial",
            call_index=1,
            items=(_memory_item(),),
            omitted_unverified=None,
        )
        assert rc_unknown.omitted_unverified is None
        # 反测：partial 有条目但零遗漏且未知数为 0
        with pytest.raises(RunContextValidationError):
            RunContext(status="partial", call_index=1, items=(_memory_item(),))
        # 反测：partial 无条目
        with pytest.raises(RunContextValidationError):
            RunContext(
                status="partial", call_index=1, items=(), omitted_budget=1
            )

    def test_empty_requires_no_items_and_zero_omissions(self):
        rc = RunContext(status="empty", call_index=1, items=())
        assert rc.status == "empty"
        # 反测：empty 带条目
        with pytest.raises(RunContextValidationError):
            RunContext(status="empty", call_index=1, items=(_memory_item(),))
        # 反测：empty 带遗漏
        with pytest.raises(RunContextValidationError):
            RunContext(status="empty", call_index=1, items=(), omitted_budget=1)
        with pytest.raises(RunContextValidationError):
            RunContext(status="empty", call_index=1, items=(), omitted_policy=1)
        with pytest.raises(RunContextValidationError):
            RunContext(
                status="empty", call_index=1, items=(), omitted_unverified=1
            )
        # 反测：empty 遗漏数量未知
        with pytest.raises(RunContextValidationError):
            RunContext(
                status="empty", call_index=1, items=(), omitted_unverified=None
            )

    def test_unavailable_requires_no_items(self):
        # 已绑定 unavailable：budget=1、其他为 0 的合法反例
        rc = RunContext(
            status="unavailable",
            call_index=1,
            items=(),
            omitted_budget=1,
            omitted_policy=0,
            omitted_unverified=0,
        )
        assert rc.status == "unavailable"
        # 已绑定 unavailable：未知遗漏合法
        RunContext(
            status="unavailable", call_index=1, items=(), omitted_unverified=None
        )
        # 反测：unavailable 带条目
        with pytest.raises(RunContextValidationError):
            RunContext(
                status="unavailable", call_index=1, items=(_memory_item(),),
                omitted_budget=1,
            )
        # 反测：已绑定 unavailable 零遗漏且未知数为 0（须有遗漏或未知）
        with pytest.raises(RunContextValidationError):
            RunContext(status="unavailable", call_index=1, items=())

    def test_unbound_only_unavailable(self):
        # 无法绑定：unavailable、call_index=None、unverified=None 合法
        rc = RunContext(
            status="unavailable",
            call_index=None,
            items=(),
            omitted_unverified=None,
        )
        assert rc.call_index is None
        # 反测：无绑定时其他状态非法
        with pytest.raises(RunContextValidationError):
            _complete_rc(call_index=None)
        with pytest.raises(RunContextValidationError):
            RunContext(status="partial", call_index=None, items=())
        with pytest.raises(RunContextValidationError):
            RunContext(status="empty", call_index=None, items=())
        # 反测：无绑定时 unverified 非法（禁止把未知当零）
        with pytest.raises(RunContextValidationError):
            RunContext(
                status="unavailable", call_index=None, items=(),
                omitted_unverified=0,
            )

    def test_bound_call_index_strict_positive_int(self):
        # 已绑定 call_index 为严格正整数
        rc = _complete_rc(call_index=1)
        assert rc.call_index == 1
        for bad in (0, -1, True, False, "2", 1.0):
            with pytest.raises(RunContextValidationError):
                _complete_rc(call_index=bad)

    def test_invalid_status_rejected(self):
        for bad in ("done", "", None, 1):
            with pytest.raises(RunContextValidationError):
                _complete_rc(status=bad)


# ---------------------------------------------------------------------------
# 条目校验：kind / 工具字段 / position / text
# ---------------------------------------------------------------------------


class TestItemValidation:
    def test_kind_enum(self):
        for bad in ("tool_v2", "", None, 1, "Memory"):
            with pytest.raises(RunContextValidationError):
                RunContextItem(kind=bad, position=0, text="内容")
        for good in ("memory", "history_user", "history_assistant", "tool"):
            if good == "tool":
                item = RunContextItem(
                    kind=good, position=0, text="内容",
                    tool_name="weather", field_path="temp",
                )
            else:
                item = RunContextItem(kind=good, position=0, text="内容")
            assert item.kind == good

    def test_non_tool_must_not_carry_tool_fields(self):
        with pytest.raises(RunContextValidationError):
            RunContextItem(
                kind="memory", position=0, text="内容", tool_name="weather"
            )
        with pytest.raises(RunContextValidationError):
            RunContextItem(
                kind="history_user", position=0, text="内容", field_path="a.b"
            )

    def test_tool_requires_non_empty_tool_name_and_field_path(self):
        # 合法 tool 项
        item = RunContextItem(
            kind="tool", position=0, text="内容",
            tool_name="weather", field_path="temp",
        )
        assert item.tool_name == "weather"
        # 缺 tool_name / field_path
        with pytest.raises(RunContextValidationError):
            RunContextItem(kind="tool", position=0, text="内容",
                           field_path="temp")
        with pytest.raises(RunContextValidationError):
            RunContextItem(kind="tool", position=0, text="内容",
                           tool_name="weather")
        # 空串
        with pytest.raises(RunContextValidationError):
            RunContextItem(kind="tool", position=0, text="内容",
                           tool_name="", field_path="temp")
        with pytest.raises(RunContextValidationError):
            RunContextItem(kind="tool", position=0, text="内容",
                           tool_name="weather", field_path="")
        # 非字符串
        with pytest.raises(RunContextValidationError):
            RunContextItem(kind="tool", position=0, text="内容",
                           tool_name=1, field_path="temp")

    def test_position_strictly_ascending_unique(self):
        # 升序合法
        rc = _complete_rc(
            items=(
                _memory_item(position=0, text="一"),
                _memory_item(position=2, text="二"),
            )
        )
        assert [i.position for i in rc.items] == [0, 2]
        # 重复 position
        with pytest.raises(RunContextValidationError):
            _complete_rc(
                items=(
                    _memory_item(position=0, text="一"),
                    _memory_item(position=0, text="二"),
                )
            )
        # 非升序
        with pytest.raises(RunContextValidationError):
            _complete_rc(
                items=(
                    _memory_item(position=1, text="一"),
                    _memory_item(position=0, text="二"),
                )
            )

    def test_position_type(self):
        for bad in (True, False, "0", 1.0, None):
            with pytest.raises(RunContextValidationError):
                RunContextItem(kind="memory", position=bad, text="内容")
        # 负数
        with pytest.raises(RunContextValidationError):
            RunContextItem(kind="memory", position=-1, text="内容")
        # 零基合法
        assert RunContextItem(kind="memory", position=0, text="内容").position == 0

    def test_text_validation(self):
        # 非字符串
        for bad in (None, 1, ["a"], 1.5):
            with pytest.raises(RunContextValidationError):
                RunContextItem(kind="memory", position=0, text=bad)
        # 全空白
        for bad in ("", "   ", "\n\t ", "　"):
            with pytest.raises(RunContextValidationError):
                RunContextItem(kind="memory", position=0, text=bad)
        # 512 码点合法（按 len(str) 计）
        assert len("果" * 512) == 512
        item = RunContextItem(kind="memory", position=0, text="果" * 512)
        assert len(item.text) == 512
        # 513 码点拒绝
        with pytest.raises(RunContextValidationError):
            RunContextItem(kind="memory", position=0, text="果" * 513)
        # 增补码面字符按 1 码点计
        item = RunContextItem(kind="memory", position=0, text="\U0001F34E" * 512)
        assert len(item.text) == 512


# ---------------------------------------------------------------------------
# 数量与字节上限
# ---------------------------------------------------------------------------


class TestLimits:
    def test_max_items(self):
        assert RUN_CONTEXT_MAX_ITEMS == 8
        items = tuple(
            _memory_item(position=i, text=f"第{i}条") for i in range(8)
        )
        rc = _complete_rc(items=items)
        assert len(rc.items) == 8
        nine = tuple(
            _memory_item(position=i, text=f"第{i}条") for i in range(9)
        )
        with pytest.raises(RunContextValidationError):
            _complete_rc(items=nine)

    def test_items_must_be_run_context_item(self):
        with pytest.raises(RunContextValidationError):
            _complete_rc(items=({"kind": "memory", "position": 0, "text": "x"},))
        with pytest.raises(RunContextValidationError):
            _complete_rc(items=("memory",))

    def test_byte_limit_exact_boundary(self):
        assert RUN_CONTEXT_MAX_BYTES == 8192
        at_limit = _raw_limited_content(RUN_CONTEXT_MAX_BYTES)
        rc = run_context_from_content(at_limit)
        # 恰达上限可收，且重建字节一致
        assert _inner_bytes(rc.to_content()) == RUN_CONTEXT_MAX_BYTES

    def test_byte_limit_exceeded(self):
        at_limit = _raw_limited_content(RUN_CONTEXT_MAX_BYTES)
        over = {
            "run_context": {
                **at_limit["run_context"],
                "items": [
                    {
                        **at_limit["run_context"]["items"][0],
                        "text": at_limit["run_context"]["items"][0]["text"] + "x",
                    }
                ]
                + at_limit["run_context"]["items"][1:],
            }
        }
        assert _inner_bytes(over) == RUN_CONTEXT_MAX_BYTES + 1
        with pytest.raises(RunContextValidationError):
            run_context_from_content(over)


# ---------------------------------------------------------------------------
# observed_at：可选 UTC RFC3339 源时间
# ---------------------------------------------------------------------------


class TestObservedAt:
    def test_none_allowed(self):
        item = RunContextItem(kind="memory", position=0, text="内容")
        assert item.observed_at is None

    def test_valid_utc_forms(self):
        for value in (
            "2026-11-14T02:56:00Z",
            "2026-11-14T02:56:00.123456Z",
            "2026-11-14T02:56:00+00:00",
        ):
            item = RunContextItem(
                kind="memory", position=0, text="内容", observed_at=value
            )
            assert item.observed_at == value

    def test_non_utc_offset_rejected(self):
        with pytest.raises(RunContextValidationError):
            RunContextItem(
                kind="memory", position=0, text="内容",
                observed_at="2026-11-14T02:56:00+08:00",
            )

    def test_non_rfc3339_shapes_rejected(self):
        # 紧凑格式不是合法 RFC3339（full-date 必须为 YYYY-MM-DD）
        with pytest.raises(RunContextValidationError):
            RunContextItem(
                kind="memory", position=0, text="内容",
                observed_at="20261114T025600Z",
            )
        # RFC3339 要求 T 分隔符，空格分隔拒绝
        with pytest.raises(RunContextValidationError):
            RunContextItem(
                kind="memory", position=0, text="内容",
                observed_at="2026-11-14 02:56:00Z",
            )

    def test_invalid_calendar_date_rejected(self):
        with pytest.raises(RunContextValidationError):
            RunContextItem(
                kind="memory", position=0, text="内容",
                observed_at="2026-02-30T00:00:00Z",
            )

    def test_naive_and_non_string_rejected(self):
        # 无时区的裸时间不是 RFC3339
        with pytest.raises(RunContextValidationError):
            RunContextItem(
                kind="memory", position=0, text="内容",
                observed_at="2026-11-14T02:56:00",
            )
        for bad in (1, 20261114, ["2026"]):
            with pytest.raises(RunContextValidationError):
                RunContextItem(
                    kind="memory", position=0, text="内容", observed_at=bad
                )


# ---------------------------------------------------------------------------
# omitted 计数校验与 null 纪律
# ---------------------------------------------------------------------------


class TestOmittedValidation:
    def test_negative_counts_rejected(self):
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_budget=-1)
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_policy=-1)
        with pytest.raises(RunContextValidationError):
            RunContext(
                status="partial", call_index=1, items=(_memory_item(),),
                omitted_unverified=-1,
            )

    def test_bool_counts_rejected(self):
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_budget=True)
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_policy=False)
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_unverified=True)

    def test_non_int_counts_rejected(self):
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_budget="1")
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_policy=1.0)
        with pytest.raises(RunContextValidationError):
            _complete_rc(omitted_unverified=1.0)


# ---------------------------------------------------------------------------
# 读侧 run_context_from_content
# ---------------------------------------------------------------------------


class TestFromContent:
    def test_missing_key_returns_none(self):
        # 旧快照缺键合法，返回 None，不补默认值
        assert run_context_from_content({}) is None
        assert run_context_from_content({"other": 1}) is None

    def test_explicit_null_illegal(self):
        with pytest.raises(RunContextValidationError):
            run_context_from_content(None)
        with pytest.raises(RunContextValidationError):
            run_context_from_content({"run_context": None})

    def test_non_mapping_rejected(self):
        for bad in ("run_context", 1, [1], ("a",)):
            with pytest.raises(RunContextValidationError):
                run_context_from_content(bad)

    def test_payload_non_mapping_rejected(self):
        with pytest.raises(RunContextValidationError):
            run_context_from_content({"run_context": "v1"})
        with pytest.raises(RunContextValidationError):
            run_context_from_content({"run_context": []})

    def test_missing_required_keys_rejected(self):
        base = SPEC_EXAMPLE_CONTENT["run_context"]
        for key in ("schema", "policy", "status", "call_index", "items",
                    "omitted"):
            payload = {k: v for k, v in base.items() if k != key}
            with pytest.raises(RunContextValidationError):
                run_context_from_content({"run_context": payload})

    def test_unknown_keys_rejected(self):
        base = SPEC_EXAMPLE_CONTENT["run_context"]
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "extra": 1}}
            )
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "omitted": {"budget": 0,
                                                     "policy": 0,
                                                     "unverified": 0,
                                                     "other": 1}}}
            )
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "items": [
                    {**base["items"][0], "extra": 1}]}}
            )

    def test_schema_policy_exact_values(self):
        base = SPEC_EXAMPLE_CONTENT["run_context"]
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "schema": "run_context.v2"}}
            )
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "policy": "redacted.v1"}}
            )
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "schema": 1}}
            )

    def test_omitted_structure_rejected(self):
        base = SPEC_EXAMPLE_CONTENT["run_context"]
        # omitted 缺键
        for key in ("budget", "policy", "unverified"):
            omitted = {k: v for k, v in base["omitted"].items() if k != key}
            with pytest.raises(RunContextValidationError):
                run_context_from_content(
                    {"run_context": {**base, "omitted": omitted}}
                )
        # omitted 非 Mapping
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "omitted": [0, 0, 0]}}
            )

    def test_items_structure_rejected(self):
        base = SPEC_EXAMPLE_CONTENT["run_context"]
        # items 非列表
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "items": {"kind": "memory"}}}
            )
        # 条目非 Mapping
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "items": ["memory"]}}
            )
        # 条目缺必填键
        for key in ("kind", "position", "text"):
            item = {k: v for k, v in base["items"][0].items() if k != key}
            with pytest.raises(RunContextValidationError):
                run_context_from_content(
                    {"run_context": {**base, "items": [item]}}
                )

    def test_optional_field_explicit_null_rejected(self):
        base = SPEC_EXAMPLE_CONTENT["run_context"]
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "items": [
                    {**base["items"][0], "observed_at": None}]}}
            )
        # 工具字段显式 null 同样拒绝（tool 项缺工具字段）
        tool_base = {
            **base,
            "items": [{
                "kind": "tool", "position": 0, "text": "内容",
                "tool_name": "weather", "field_path": "temp",
            }],
        }
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**tool_base, "items": [
                    {**tool_base["items"][0], "tool_name": None}]}}
            )
        # call_index / unverified 之外的 null：omitted.budget=null 非法
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "omitted": {"budget": None,
                                                     "policy": 0,
                                                     "unverified": 0}}}
            )

    def test_unverified_null_allowed_on_read(self):
        base = SPEC_EXAMPLE_CONTENT["run_context"]
        payload = {
            **base,
            "status": "partial",
            "omitted": {"budget": 0, "policy": 0, "unverified": None},
        }
        rc = run_context_from_content({"run_context": payload})
        assert rc.omitted_unverified is None

    def test_read_side_enforces_status_and_item_rules(self):
        base = SPEC_EXAMPLE_CONTENT["run_context"]
        # 读侧同样拒绝违反状态约束的内容
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "items": []}}
            )
        # 读侧同样拒绝非法条目（text 全空白）
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "items": [
                    {**base["items"][0], "text": "   "}]}}
            )
        # 读侧同样拒绝非法时间
        with pytest.raises(RunContextValidationError):
            run_context_from_content(
                {"run_context": {**base, "items": [
                    {**base["items"][0],
                     "observed_at": "2026-11-14T02:56:00+08:00"}]}}
            )

    def test_roundtrip(self):
        rc = _complete_rc(
            items=(
                RunContextItem(
                    kind="tool",
                    position=0,
                    text="结果",
                    observed_at="2026-11-14T02:56:00Z",
                    tool_name="weather",
                    field_path="temp",
                ),
                _memory_item(position=1),
            )
        )
        restored = run_context_from_content(rc.to_content())
        assert restored == rc


# ---------------------------------------------------------------------------
# 确定性：相同输入相同字节
# ---------------------------------------------------------------------------


class TestDeterminism:
    def test_same_input_same_bytes(self):
        first = _complete_rc().to_content()
        second = _complete_rc().to_content()
        assert canonical_json_bytes(first) == canonical_json_bytes(second)

    def test_from_content_then_to_content_deterministic(self):
        content = SPEC_EXAMPLE_CONTENT
        first = run_context_from_content(dict(content)).to_content()
        second = run_context_from_content(dict(content)).to_content()
        assert canonical_json_bytes(first) == canonical_json_bytes(second)


# ---------------------------------------------------------------------------
# T10 S1.4：边界补齐
# ---------------------------------------------------------------------------


class TestBoundaryComplements:
    """边界补齐（plan T10 S1.4）：512/513 码点、多字节 CJK 边界、
    2MiB 快照临界、call_index=null 与 unverified=null 组合矩阵、
    8 项临界的读侧补齐。"""

    def test_512_codepoints_at_multibyte_cjk_boundary(self):
        """512 码点以码点计不以字节计：截断边界落在多字节 CJK 字符
        中间时仍按码点数判定。"""
        # 511 个 ASCII + 1 个 CJK：恰 512 码点，UTF-8 字节 514 > 512
        text = "x" * 511 + "果"
        assert len(text) == 512
        assert len(text.encode("utf-8")) == 514
        item = RunContextItem(kind="memory", position=0, text=text)
        assert len(item.text) == 512
        # 511 个 CJK + 1 个 ASCII：恰 512 码点（字节 1534），可收
        text2 = "果" * 511 + "x"
        assert len(text2) == 512
        RunContextItem(kind="memory", position=0, text=text2)
        # 512 个纯 CJK：512 码点、1536 字节，仍按码点计可收
        RunContextItem(kind="memory", position=0, text="果" * 512)
        # 513 码点（多字节形态）拒绝
        with pytest.raises(RunContextValidationError):
            RunContextItem(kind="memory", position=0, text="果" * 512 + "x")
        with pytest.raises(RunContextValidationError):
            RunContextItem(kind="memory", position=0, text="x" * 512 + "果")

    def test_multibyte_boundary_read_side_roundtrip(self):
        """多字节边界正文经读侧重建逐字节一致（码点语义贯通两侧）。"""
        text = "x" * 511 + "果"
        content = {
            "run_context": {
                **SPEC_EXAMPLE_CONTENT["run_context"],
                "items": [{"kind": "memory", "position": 0, "text": text}],
            }
        }
        rc = run_context_from_content(content)
        assert rc.items[0].text == text
        restored = run_context_from_content(rc.to_content())
        assert canonical_json_bytes(restored.to_content()) == (
            canonical_json_bytes(rc.to_content())
        )

    def test_unbound_unavailable_null_combination_matrix(self):
        """call_index=null + unverified=null 组合矩阵：budget/policy 允许
        已知正数或全零，unverified 必须为 null；非 unavailable 状态拒绝。"""
        # 全零遗漏（选择器对无法绑定的标准输出形态）
        rc = RunContext(
            status="unavailable", call_index=None, items=(),
            omitted_unverified=None,
        )
        assert rc.omitted_budget == 0 and rc.omitted_policy == 0
        # budget=1、policy=1、unverified=null 的合法组合
        RunContext(
            status="unavailable", call_index=None, items=(),
            omitted_budget=1, omitted_policy=1, omitted_unverified=None,
        )
        # 反测：unbound 携带 unverified=0（未知当零）
        with pytest.raises(RunContextValidationError):
            RunContext(
                status="unavailable", call_index=None, items=(),
                omitted_budget=1, omitted_unverified=0,
            )
        # 反测：unbound + 非 null unverified 的其他状态在状态矩阵已拒绝
        with pytest.raises(RunContextValidationError):
            RunContext(
                status="partial", call_index=None,
                items=(_memory_item(),), omitted_unverified=None,
            )

    def test_eight_items_read_side_exact_boundary(self):
        """8 项临界的读侧补齐：from_content 恰 8 项可收、9 项拒绝。"""
        base = SPEC_EXAMPLE_CONTENT["run_context"]

        def build(count: int) -> dict:
            return {
                "run_context": {
                    **base,
                    "items": [
                        {"kind": "memory", "position": i, "text": f"第{i}条"}
                        for i in range(count)
                    ],
                }
            }

        rc = run_context_from_content(build(8))
        assert len(rc.items) == 8
        with pytest.raises(RunContextValidationError):
            run_context_from_content(build(9))

    def test_snapshot_2mib_exact_boundary(self):
        """整份快照 2MiB 临界：恰达上限可收，超出 1 字节拒绝。"""
        limit = EVIDENCE_SNAPSHOT_MAX_BYTES
        # 规范编码结构开销：{"answer":"<pad>"} = 12 字节固定骨架
        skeleton = canonical_json_bytes({"answer": ""})
        pad = "x" * (limit - len(skeleton))
        at_limit = EvidenceSnapshot(
            content={"answer": pad}, redaction_version="redact-v1"
        )
        assert len(at_limit.canonical_bytes) == limit
        assert len(
            canonical_json_bytes({"answer": pad + "x"})
        ) == limit + 1
        with pytest.raises(EvidenceSnapshotOversizedError):
            EvidenceSnapshot(
                content={"answer": pad + "x"}, redaction_version="redact-v1"
            )

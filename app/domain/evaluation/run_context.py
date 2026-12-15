# app/domain/evaluation/run_context.py
"""run_context.v1 领域模型：单次调用可见上下文的声明式投影。

本模块是评估快照可选扩展 run_context（spec-261214 "Data Model"）的领域
契约基础：记录该次调用实际可见的记忆/历史/工具字段条目与遗漏计数，
供 application 选择策略（写入侧）与 judge 消费（读取侧）共用同一套
校验与常量。全部为 frozen dataclass + 构造期不变量校验，零 IO。

语义要点（spec-261214）：
- call_index 从 1 起，无法绑定时为 null；position 是源片段在该次输入中
  的零基序号，唯一且按升序输出；kind 枚举四种；tool 额外必带
  tool_name 与 field_path 两个非空字符串，非 tool 不得携带工具字段。
- observed_at 是可选 UTC RFC3339 源事件时间，未知就省略，禁止用召回
  时刻推断新旧。
- 仅允许两处 null：call_index=None（无法绑定）与 omitted.unverified=None
  （来源总数无法确知，禁止当零）。
- 整份 run_context 规范 JSON 上限 8192 UTF-8 字节，恰达上限可收。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from app.domain.evaluation.models import (
    EvaluationValidationError,
    canonical_json_bytes,
)

# schema 与 policy 精确值（spec-261214：双向校验，未知值拒绝）
RUN_CONTEXT_SCHEMA_VERSION = "run_context.v1"
RUN_CONTEXT_POLICY_VISIBLE = "visible.v1"

# 单条目正文码点上限（512 Unicode 码点按 len(str) 计）
RUN_CONTEXT_ITEM_MAX_CODEPOINTS = 512
# 条目数上限（候选范围：前 8 条记忆事实等，最多 8 项）
RUN_CONTEXT_MAX_ITEMS = 8
# 整份 run_context 规范 JSON 字节上限（恰达可收）
RUN_CONTEXT_MAX_BYTES = 8192

# kind 枚举：记忆 / 历史用户 / 历史助手 / 工具字段（历史两种角色合为一个来源）
RUN_CONTEXT_KINDS: tuple[str, ...] = (
    "memory",
    "history_user",
    "history_assistant",
    "tool",
)

# 状态枚举：有条目零遗漏 / 可核验无候选 / 有条目有遗漏 / 取证失败或全部舍弃
RUN_CONTEXT_STATUSES: tuple[str, ...] = (
    "complete",
    "empty",
    "partial",
    "unavailable",
)

# UTC RFC3339 源事件时间格式：YYYY-MM-DDTHH:MM:SS + 可选小数秒 + Z / +00:00
_RFC3339_UTC_PATTERN = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|\+00:00)"
)


class RunContextValidationError(EvaluationValidationError):
    """run_context 契约不变量被违反（写入与读取共用同一套校验）。"""


def _describe_value(value: Any) -> str:
    """错误消息用受限值描述：不回显原文，缩小异常消息泄漏面。

    非字符串值只报类型名；字符串/容器只报类型与长度；正文/载荷原文
    不得进入异常消息（捕获侧 exc_info 日志可能整体落盘）。"""
    if isinstance(value, str):
        return f"str(len={len(value)})"
    if isinstance(value, Mapping):
        return f"Mapping(len={len(value)})"
    if isinstance(value, (list, tuple, set)):
        return f"{type(value).__name__}(len={len(value)})"
    return type(value).__name__


def _require_rfc3339_utc(value: Any, label: str) -> None:
    """可选源事件时间校验：UTC RFC3339 字符串（Z / +00:00 结尾）。

    强制 full-date=YYYY-MM-DD 与 T 分隔符、必带秒、可选小数秒；拒绝
    紧凑格式（20261114T025600Z）、空格分隔符、非 UTC 偏移、无时区裸
    时间与无效日历日期。"""
    if (
        not isinstance(value, str)
        or _RFC3339_UTC_PATTERN.fullmatch(value) is None
    ):
        raise RunContextValidationError(
            f"{label} 必须是 UTC RFC3339 字符串（YYYY-MM-DDTHH:MM:SS[.frac]Z "
            f"或 +00:00 结尾）: {value!r}"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise RunContextValidationError(
            f"{label} 不是合法 RFC3339 时间: {value!r}"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise RunContextValidationError(
            f"{label} 必须携带时区偏移: {value!r}"
        )


def _require_non_negative_int(value: Any, label: str) -> None:
    """非负整数校验（bool 不是整数），失败抛 RunContextValidationError。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RunContextValidationError(f"{label} 必须是非负整数: {value!r}")


def _require_non_empty_str(value: Any, label: str) -> None:
    if not isinstance(value, str) or not value:
        raise RunContextValidationError(
            f"{label} 必须是非空字符串: {value!r}"
        )


@dataclass(frozen=True)
class RunContextItem:
    """run_context 单条目：来源片段的只读投影。

    必填 kind / position / text；observed_at 是可选的源事件时间（未知
    省略）；仅 kind=tool 携带 tool_name 与 field_path（采集时按注册的
    名称与路径组合精确匹配），其余 kind 禁止工具字段。
    """

    kind: str
    position: int
    text: str
    observed_at: str | None = None
    tool_name: str | None = None
    field_path: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in RUN_CONTEXT_KINDS:
            raise RunContextValidationError(
                f"非法 kind: {self.kind!r}，仅允许 {RUN_CONTEXT_KINDS}"
            )
        if (
            isinstance(self.position, bool)
            or not isinstance(self.position, int)
            or self.position < 0
        ):
            raise RunContextValidationError(
                f"position 必须是非负整数（bool 拒绝）: {self.position!r}"
            )
        if not isinstance(self.text, str) or not self.text.strip():
            raise RunContextValidationError(
                f"text 必须是非空白字符串（实际: {_describe_value(self.text)}）"
            )
        if len(self.text) > RUN_CONTEXT_ITEM_MAX_CODEPOINTS:
            raise RunContextValidationError(
                f"text 超过 {RUN_CONTEXT_ITEM_MAX_CODEPOINTS} 码点上限: "
                f"{len(self.text)} 码点"
            )
        if self.observed_at is not None:
            _require_rfc3339_utc(self.observed_at, "observed_at")
        if self.kind == "tool":
            _require_non_empty_str(self.tool_name, "tool_name")
            _require_non_empty_str(self.field_path, "field_path")
        else:
            if self.tool_name is not None or self.field_path is not None:
                raise RunContextValidationError(
                    f"非 tool 条目不得携带工具字段（kind={self.kind!r}）"
                )


@dataclass(frozen=True)
class RunContext:
    """单次调用可见上下文投影（spec-261214 "Data Model"）。

    status 与 items / omitted / 绑定状态的合法组合：
    - complete：有条目且全部遗漏为零（未知不等于零，unverified 须为 0）；
    - empty：可核验且无候选，无条目且零遗漏；
    - partial：有条目且有遗漏（已知正数或数量未知）；
    - unavailable：无条目；已绑定时必须有遗漏或未知计数。
    无法绑定时必须为 unavailable、call_index=None、omitted.unverified=None。
    整份 to_content 规范 JSON 超 RUN_CONTEXT_MAX_BYTES 拒绝构造。
    """

    status: str
    call_index: int | None
    items: tuple[RunContextItem, ...]
    omitted_budget: int = 0
    omitted_policy: int = 0
    omitted_unverified: int | None = 0

    def __post_init__(self) -> None:
        if self.status not in RUN_CONTEXT_STATUSES:
            raise RunContextValidationError(
                f"非法 status: {self.status!r}，仅允许 {RUN_CONTEXT_STATUSES}"
            )
        if self.call_index is not None:
            if (
                isinstance(self.call_index, bool)
                or not isinstance(self.call_index, int)
                or self.call_index < 1
            ):
                raise RunContextValidationError(
                    f"call_index 必须是 >= 1 的整数或 None: {self.call_index!r}"
                )
        items = tuple(self.items)
        for item in items:
            if not isinstance(item, RunContextItem):
                raise RunContextValidationError(
                    f"items 条目必须是 RunContextItem（实际: "
                    f"{_describe_value(item)}）"
                )
        if len(items) > RUN_CONTEXT_MAX_ITEMS:
            raise RunContextValidationError(
                f"items 超过 {RUN_CONTEXT_MAX_ITEMS} 条上限: {len(items)} 条"
            )
        previous_position: int | None = None
        for item in items:
            if previous_position is not None and item.position <= previous_position:
                raise RunContextValidationError(
                    "position 必须严格升序且唯一: "
                    f"{previous_position} -> {item.position}"
                )
            previous_position = item.position
        object.__setattr__(self, "items", items)
        _require_non_negative_int(self.omitted_budget, "omitted.budget")
        _require_non_negative_int(self.omitted_policy, "omitted.policy")
        if self.omitted_unverified is not None:
            _require_non_negative_int(
                self.omitted_unverified, "omitted.unverified"
            )
        # 无法绑定：仅 unavailable，且未知遗漏数不得当零
        if self.call_index is None:
            if self.status != "unavailable":
                raise RunContextValidationError(
                    f"call_index=None（无法绑定）仅允许 unavailable 状态: "
                    f"{self.status!r}"
                )
            if self.omitted_unverified is not None:
                raise RunContextValidationError(
                    "无法绑定时 omitted.unverified 必须为 None（禁止当零）"
                )
        self._validate_status_matrix()
        # 字节上限按规范 JSON 计（恰达可收）
        payload_bytes = len(canonical_json_bytes(self.to_content()["run_context"]))
        if payload_bytes > RUN_CONTEXT_MAX_BYTES:
            raise RunContextValidationError(
                f"run_context 超限: {payload_bytes} 字节 > "
                f"{RUN_CONTEXT_MAX_BYTES} 字节上限"
            )

    def _validate_status_matrix(self) -> None:
        """status 与 items / omitted 的组合不变量（构造与读取共用）。"""
        has_items = len(self.items) > 0
        has_omission = (
            self.omitted_budget > 0
            or self.omitted_policy > 0
            or (self.omitted_unverified is not None and self.omitted_unverified > 0)
            or self.omitted_unverified is None
        )
        if self.status == "complete":
            if not has_items or has_omission:
                raise RunContextValidationError(
                    "complete 必须有条目且全部遗漏为零（未知不等于零）"
                )
        elif self.status == "empty":
            if has_items or has_omission:
                raise RunContextValidationError(
                    "empty 必须无条目且全部遗漏为零"
                )
        elif self.status == "partial":
            if not has_items or not has_omission:
                raise RunContextValidationError(
                    "partial 必须有条目且有遗漏或遗漏数量未知"
                )
        else:  # unavailable
            if has_items:
                raise RunContextValidationError("unavailable 不得携带条目")
            if self.call_index is not None and not has_omission:
                raise RunContextValidationError(
                    "已绑定的 unavailable 必须有遗漏或未知计数"
                )

    def to_content(self) -> dict[str, Any]:
        """投影为快照内容映射（键序与 spec 示例一致；None 可选字段省略）。"""
        item_maps: list[dict[str, Any]] = []
        for item in self.items:
            item_map: dict[str, Any] = {
                "kind": item.kind,
                "position": item.position,
                "text": item.text,
            }
            if item.observed_at is not None:
                item_map["observed_at"] = item.observed_at
            if item.kind == "tool":
                item_map["tool_name"] = item.tool_name
                item_map["field_path"] = item.field_path
            item_maps.append(item_map)
        return {
            "run_context": {
                "schema": RUN_CONTEXT_SCHEMA_VERSION,
                "policy": RUN_CONTEXT_POLICY_VISIBLE,
                "status": self.status,
                "call_index": self.call_index,
                "items": item_maps,
                "omitted": {
                    "budget": self.omitted_budget,
                    "policy": self.omitted_policy,
                    "unverified": self.omitted_unverified,
                },
            }
        }


# to_content / 读侧映射的键集合（扩展与条目只允许上述字段）
_RUN_CONTEXT_KEYS: tuple[str, ...] = (
    "schema",
    "policy",
    "status",
    "call_index",
    "items",
    "omitted",
)
_RUN_CONTEXT_ITEM_KEYS: tuple[str, ...] = (
    "kind",
    "position",
    "text",
    "observed_at",
    "tool_name",
    "field_path",
)
_RUN_CONTEXT_ITEM_REQUIRED_KEYS: tuple[str, ...] = ("kind", "position", "text")
_RUN_CONTEXT_ITEM_OPTIONAL_KEYS: tuple[str, ...] = (
    "observed_at",
    "tool_name",
    "field_path",
)
_RUN_CONTEXT_OMITTED_KEYS: tuple[str, ...] = ("budget", "policy", "unverified")


def _reject_unknown_and_missing_keys(
    mapping: Mapping[str, Any],
    allowed_keys: tuple[str, ...],
    required_keys: tuple[str, ...],
    label: str,
) -> None:
    """键集合双向校验：未知键与缺失必填键一律拒绝。"""
    unknown = set(mapping) - set(allowed_keys)
    if unknown:
        raise RunContextValidationError(
            f"{label} 含未知键: {sorted(unknown)}，仅允许 {allowed_keys}"
        )
    missing = set(required_keys) - set(mapping)
    if missing:
        raise RunContextValidationError(
            f"{label} 缺少必填键: {sorted(missing)}"
        )


def _item_from_mapping(entry: Mapping[str, Any]) -> RunContextItem:
    """从映射重建单条目；可选字段显式 null 拒绝（仅两处合法 null 不含它们）。"""
    _reject_unknown_and_missing_keys(
        entry, _RUN_CONTEXT_ITEM_KEYS, _RUN_CONTEXT_ITEM_REQUIRED_KEYS, "run_context 条目"
    )
    kwargs: dict[str, Any] = {
        "kind": entry["kind"],
        "position": entry["position"],
        "text": entry["text"],
    }
    for key in _RUN_CONTEXT_ITEM_OPTIONAL_KEYS:
        if key in entry:
            if entry[key] is None:
                raise RunContextValidationError(
                    f"run_context 条目可选字段 {key} 不得显式为 null"
                )
            kwargs[key] = entry[key]
    return RunContextItem(**kwargs)


def run_context_from_content(mapping: Mapping[str, Any] | None) -> RunContext | None:
    """读侧入口：从快照内容映射还原 RunContext。

    - mapping 缺 "run_context" 键：旧快照合法，返回 None（不补默认值）；
    - mapping 为 None 或 "run_context" 显式 null：非法，抛
      RunContextValidationError（缺键与显式 null 由调用方区分）；
    - 其余情形经与写入侧完全相同的构造期校验后重建，任何违规抛
      RunContextValidationError。
    """
    if mapping is None:
        raise RunContextValidationError(
            "run_context_from_content 不接受 None（显式 run_context=null 非法）"
        )
    if not isinstance(mapping, Mapping):
        raise RunContextValidationError(
            f"快照内容必须是 Mapping（实际: {_describe_value(mapping)}）"
        )
    if "run_context" not in mapping:
        return None
    payload = mapping["run_context"]
    if payload is None:
        raise RunContextValidationError("显式 run_context=null 非法")
    if not isinstance(payload, Mapping):
        raise RunContextValidationError(
            f"run_context 必须是 Mapping（实际: {_describe_value(payload)}）"
        )
    _reject_unknown_and_missing_keys(
        payload, _RUN_CONTEXT_KEYS, _RUN_CONTEXT_KEYS, "run_context"
    )
    if payload["schema"] != RUN_CONTEXT_SCHEMA_VERSION:
        raise RunContextValidationError(
            f"非法 schema: {payload['schema']!r}，仅允许 {RUN_CONTEXT_SCHEMA_VERSION}"
        )
    if payload["policy"] != RUN_CONTEXT_POLICY_VISIBLE:
        raise RunContextValidationError(
            f"非法 policy: {payload['policy']!r}，仅允许 {RUN_CONTEXT_POLICY_VISIBLE}"
        )
    omitted = payload["omitted"]
    if not isinstance(omitted, Mapping):
        raise RunContextValidationError(
            f"omitted 必须是 Mapping: {omitted!r}"
        )
    _reject_unknown_and_missing_keys(
        omitted, _RUN_CONTEXT_OMITTED_KEYS, _RUN_CONTEXT_OMITTED_KEYS, "omitted"
    )
    raw_items = payload["items"]
    if not isinstance(raw_items, list):
        raise RunContextValidationError(
            f"items 必须是列表（实际: {_describe_value(raw_items)}）"
        )
    items = tuple(_item_from_mapping(entry) for entry in raw_items)
    return RunContext(
        status=payload["status"],
        call_index=payload["call_index"],
        items=items,
        omitted_budget=omitted["budget"],
        omitted_policy=omitted["policy"],
        omitted_unverified=omitted["unverified"],
    )

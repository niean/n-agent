# app/application/run_context_selection.py
"""run_context 选择策略（visible.v1）：有界候选 -> RunContext 纯函数。

实现 spec-261214 Data Flow 2-3 的选择口径：源端仅传前 8 记忆、最近
4 历史、最近 4 工具的有界描述符与来源总数，超窗数由总数算出；总数
未知令 omitted.unverified=None（未知，禁止当零）。每项只计一次，依次
判定：超窗（budget）、来源无法核验（unverified）、策略拒绝或脱敏后
无有效正文（policy）、脱敏后超长或超量（budget）。

轮询口径：三组内部排序为 记忆=正序（注入顺序，source_rank 递增）、
历史与工具=从近到远（source_rank 0 最近）；轮询次序固定 记忆->历史->
工具，首轮各取该组第一候选，之后循环，组耗尽即跳过。每次试放先按
position 排序，以"当前已选 + 该候选 + 假设其余有效项全省略"推导
状态并构造 RunContext 实测规范字节（恰达 8192 可收），放不下跳过
继续试后续较小项；被跳过项计 budget。配额（8 项）满即停。

选择器为纯函数：零 IO、零时钟、零模型调用，相同输入逐字节相同。
position 是最终输入中的出现序（输入字段，选择器只按它排序输出，
拒收后不重编号，不跨来源去重）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from app.application.run_context_projection import (
    RunContextCandidate,
    redact_candidate_text,
)
from app.domain.evaluation.run_context import (
    RUN_CONTEXT_ITEM_MAX_CODEPOINTS,
    RUN_CONTEXT_MAX_ITEMS,
    RunContext,
    RunContextItem,
    RunContextValidationError,
)

# 掩码 token 大小写不敏感（LogSanitizer 用 [REDACTED]，内建层用 [redacted]）
_MASK_TOKEN_PATTERN = re.compile(r"\[redacted\]", re.IGNORECASE)

# 注入脱敏器签名：任意 (str) -> str 实现；默认实现为
# run_context_projection.redact_candidate_text（组合根可再包一层精确值规则）
Redactor = Callable[[str], str]

_HISTORY_KINDS: frozenset[str] = frozenset({"history_user", "history_assistant"})


# ---------------------------------------------------------------------------
# 输入投影（不可变）
# ---------------------------------------------------------------------------

# RunContextCandidate 由 run_context_projection 定义（T4 收集器与选择器
# 共用同一形状），此处经导入复用，导入名保持不变。

@dataclass(frozen=True)
class RunContextSourceDescriptor:
    """单来源有界描述符：窗口内候选 + 来源总数。

    total 是该来源的完整条数（含窗口外）；None 表示总数无法确知，
    其遗漏将进入 unverified 未知（null）。超窗数 = total - 候选数。
    """

    candidates: tuple[RunContextCandidate, ...]
    total: int | None

    def __post_init__(self) -> None:
        for candidate in self.candidates:
            if not isinstance(candidate, RunContextCandidate):
                raise ValueError(
                    f"候选必须是 RunContextCandidate: {candidate!r}"
                )
        if self.total is not None and (
            isinstance(self.total, bool)
            or not isinstance(self.total, int)
            or self.total < 0
        ):
            raise ValueError(f"total 必须是非负整数或 None: {self.total!r}")
        if self.total is not None and self.total < len(self.candidates):
            raise ValueError(
                f"total 不得小于窗口候选数: {self.total} < "
                f"{len(self.candidates)}"
            )


@dataclass(frozen=True)
class RunContextProjection:
    """选择器输入投影：调用绑定 + 来源描述符 + 取证失败 sentinel。

    evidence_failed=True 表示取证失败（输入 sentinel）：整体退为
    unavailable、无条目、unverified=None。call_index=None（无法绑定）
    同样强制 unavailable 且 unverified=None。
    """

    call_index: int | None
    sources: tuple[RunContextSourceDescriptor, ...]
    evidence_failed: bool = False


# ---------------------------------------------------------------------------
# 选择器
# ---------------------------------------------------------------------------

def _is_blank_or_mask(text: str) -> bool:
    """脱敏后正文无效判定：全空白或仅剩掩码 token。"""
    return not _MASK_TOKEN_PATTERN.sub("", text).strip()


def _derive_status(
    kept_count: int,
    omitted_budget: int,
    omitted_policy: int,
    omitted_unverified: int | None,
) -> str:
    """按最终语义推导状态（与 RunContext 状态矩阵一致）。"""
    has_omission = (
        omitted_budget > 0
        or omitted_policy > 0
        or omitted_unverified is None
        or omitted_unverified > 0
    )
    if kept_count:
        return "partial" if has_omission else "complete"
    return "unavailable" if has_omission else "empty"


def _poll_order(
    pool: list[tuple[RunContextCandidate, RunContextItem]],
) -> list[tuple[RunContextCandidate, RunContextItem]]:
    """轮询序：记忆->历史->工具依次各试首项再循环，组内按
    source_rank 升序（并列按 position，保证确定性）。"""
    def _sort_key(entry: tuple[RunContextCandidate, RunContextItem]) -> tuple[int, int]:
        candidate = entry[0]
        return (candidate.source_rank, candidate.position)

    memory = sorted(
        (e for e in pool if e[0].kind == "memory"), key=_sort_key,
    )
    history = sorted(
        (e for e in pool if e[0].kind in _HISTORY_KINDS), key=_sort_key,
    )
    tool = sorted(
        (e for e in pool if e[0].kind == "tool"), key=_sort_key,
    )
    ordered: list[tuple[RunContextCandidate, RunContextItem]] = []
    i = j = k = 0
    while i < len(memory) or j < len(history) or k < len(tool):
        if i < len(memory):
            ordered.append(memory[i])
            i += 1
        if j < len(history):
            ordered.append(history[j])
            j += 1
        if k < len(tool):
            ordered.append(tool[k])
            k += 1
    return ordered


def select_run_context(
    projection: RunContextProjection,
    *,
    redact: Redactor | None = None,
) -> RunContext:
    """从有界候选投影选择 run_context（纯函数，无额外模型调用）。

    ``redact`` 为注入的共用脱敏函数（run_context_projection 提供，
    组合根可再包一层精确值规则）；未注入时退回内建形态脱敏。
    每个已核验候选脱敏一次：空白/仅掩码/脱敏失败计 policy，脱敏后
    超 512 码点计 budget，禁止先截短再脱敏。
    """
    redactor: Redactor = redact or redact_candidate_text
    if projection.evidence_failed or projection.call_index is None:
        # 取证失败 / 无法绑定：整体退为 unavailable，一切未知
        return RunContext(
            status="unavailable",
            call_index=projection.call_index,
            items=(),
            omitted_budget=0,
            omitted_policy=0,
            omitted_unverified=None,
        )

    # 分组收集 + 超窗计数 + 未知总数标记
    out_of_window = 0
    unknown_total = False
    in_window: list[RunContextCandidate] = []
    for source in projection.sources:
        if source.total is None:
            unknown_total = True
        else:
            out_of_window += source.total - len(source.candidates)
        in_window.extend(source.candidates)

    positions = [candidate.position for candidate in in_window]
    if len(set(positions)) != len(positions):
        raise ValueError(
            f"窗口内候选 position 必须唯一（不重编号）: "
            f"{sorted(positions)}"
        )

    # 核验失败 -> unverified（唯一归因，不进脱敏、不计 policy）
    verification_failed_count = sum(
        1 for candidate in in_window if not candidate.verified
    )
    omitted_unverified: int | None = (
        None if unknown_total else verification_failed_count
    )

    # 脱敏分类（仅已核验候选）：构造 RunContextItem 顺带完成条目级
    # 契约校验（时间格式等），违规属上游投影契约破坏，立即失败
    pool: list[tuple[RunContextCandidate, RunContextItem]] = []
    omitted_policy = 0
    omitted_oversize = 0
    for candidate in in_window:
        if not candidate.verified:
            continue
        try:
            redacted = redactor(candidate.text)
        except Exception:
            # 脱敏失败即无法安全脱敏：整项舍弃计 policy，不记录正文
            omitted_policy += 1
            continue
        if _is_blank_or_mask(redacted):
            omitted_policy += 1
            continue
        if len(redacted) > RUN_CONTEXT_ITEM_MAX_CODEPOINTS:
            # 脱敏后超长：整项省略计 budget（禁止先截短再脱敏）
            omitted_oversize += 1
            continue
        try:
            item = RunContextItem(
                kind=candidate.kind,
                position=candidate.position,
                text=redacted,
                observed_at=candidate.observed_at,
                tool_name=candidate.tool_name,
                field_path=candidate.field_path,
            )
        except RunContextValidationError as exc:
            raise ValueError(
                f"候选投影违反 run_context 条目契约: {exc}"
            ) from exc
        pool.append((candidate, item))

    # 轮询试放：每次试放以"已选 + 该候选 + 其余有效项暂计 budget"
    # 构造 RunContext 实测规范字节；policy 计数独立传递（不并入
    # budget，保持逐项唯一归因），末次试放与最终重算的字节一致。
    # 条目契约已在 pool 构造期校验，配额在循环前检查，故构造失败
    # 只可能来自字节超限 -> 跳过
    ordered_pool = _poll_order(pool)
    kept: list[tuple[RunContextCandidate, RunContextItem]] = []
    for candidate, item in ordered_pool:
        if len(kept) >= RUN_CONTEXT_MAX_ITEMS:
            break  # 配额满：其余有效项全部计 budget
        tentative_budget = (
            out_of_window + omitted_oversize + len(pool) - len(kept) - 1
        )
        tentative_items = sorted(
            [entry[1] for entry in kept] + [item],
            key=lambda entry: entry.position,
        )
        try:
            RunContext(
                status=_derive_status(
                    len(tentative_items),
                    tentative_budget,
                    omitted_policy,
                    omitted_unverified,
                ),
                call_index=projection.call_index,
                items=tuple(tentative_items),
                omitted_budget=tentative_budget,
                omitted_policy=omitted_policy,
                omitted_unverified=omitted_unverified,
            )
        except RunContextValidationError:
            continue  # 放不下：跳过继续试后续较小项
        kept.append((candidate, item))

    # 最终按保留集重算状态与计数（被跳过/配额外有效项并入 budget）
    final_budget = out_of_window + omitted_oversize + len(pool) - len(kept)
    final_items = tuple(
        item
        for _candidate, item in sorted(
            kept, key=lambda entry: entry[1].position,
        )
    )
    return RunContext(
        status=_derive_status(
            len(final_items),
            final_budget,
            omitted_policy,
            omitted_unverified,
        ),
        call_index=projection.call_index,
        items=final_items,
        omitted_budget=final_budget,
        omitted_policy=omitted_policy,
        omitted_unverified=omitted_unverified,
    )


def degrade_run_context_for_snapshot(run_context: RunContext) -> RunContext | None:
    """2MiB 降级：快照仅因新增 run_context 超限时调用。

    清空条目、保留调用号、原保留项数并入 budget、退为 unavailable；
    原本无保留项时返回 None（调用方直接省略扩展并计数）。
    """
    if not run_context.items:
        return None
    return RunContext(
        status="unavailable",
        call_index=run_context.call_index,
        items=(),
        omitted_budget=run_context.omitted_budget + len(run_context.items),
        omitted_policy=run_context.omitted_policy,
        omitted_unverified=run_context.omitted_unverified,
    )

# tests/application/test_run_context_selection.py
"""run_context 选择策略测试（spec-261214 Data Flow 2-3 / Data Model）。

覆盖：轮询选择（记忆正序、历史与工具从近到远，三组轮询）、position 升序
输出、历史双角色合源、512 码点边界、8192 字节试放（恰达可收 / 放不下
跳过）、脱敏归因（policy / budget / unverified 唯一归因）、unverified
未知数、状态矩阵（complete / empty / partial / unavailable）、2MiB 降级
与纯函数确定性。
"""
from __future__ import annotations

import pytest

from app.application.run_context_selection import (
    RunContextCandidate,
    RunContextProjection,
    RunContextSourceDescriptor,
    degrade_run_context_for_snapshot,
    select_run_context,
)
from app.domain.evaluation.models import canonical_json_bytes
from app.domain.evaluation.run_context import (
    RUN_CONTEXT_MAX_BYTES,
    RunContext,
    RunContextItem,
)


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------

def _cand(
    kind: str,
    position: int,
    text: str,
    *,
    rank: int = 0,
    verified: bool = True,
    observed_at: str | None = None,
    tool_name: str | None = None,
    field_path: str | None = None,
) -> RunContextCandidate:
    return RunContextCandidate(
        kind=kind,
        position=position,
        text=text,
        source_rank=rank,
        verified=verified,
        observed_at=observed_at,
        tool_name=tool_name,
        field_path=field_path,
    )


def _full_projection(history_total: int = 4) -> RunContextProjection:
    """S1.1 基准投影：8 记忆 + 4 历史 + 4 工具。

    记忆按注入顺序（position 0-7，rank 0-7）；历史与工具从近到远：
    rank 0 最近（position 最大），rank 3 最早。历史双角色交替。
    """
    memories = tuple(
        _cand("memory", i, f"memory-{i}", rank=i) for i in range(8)
    )
    history_roles = ("history_user", "history_assistant")
    histories = tuple(
        _cand(
            history_roles[r % 2],
            11 - r,
            f"history-{r}",
            rank=r,
        )
        for r in range(4)
    )
    tools = tuple(
        _cand(
            "tool",
            15 - r,
            f"tool-{r}",
            rank=r,
            tool_name="eval_probe",
            field_path="result.summary",
        )
        for r in range(4)
    )
    return RunContextProjection(
        call_index=1,
        sources=(
            RunContextSourceDescriptor(candidates=memories, total=8),
            RunContextSourceDescriptor(candidates=histories, total=history_total),
            RunContextSourceDescriptor(candidates=tools, total=4),
        ),
    )


# ---------------------------------------------------------------------------
# S1：候选数据结构与轮询选择
# ---------------------------------------------------------------------------

class TestPollingSelection:
    def test_quota_round_robin_keeps_3_memory_3_history_2_tool(self):
        """16 候选配额 8：轮询自然产出 前 3 记忆 / 最近 3 历史 / 最近 2 工具，
        输出按 position 升序，omitted.budget=8。"""
        rc = select_run_context(_full_projection())

        assert rc.status == "partial"
        assert rc.call_index == 1
        assert rc.omitted_budget == 8
        assert rc.omitted_policy == 0
        assert rc.omitted_unverified == 0
        # 历史双角色交替：kept ranks 0/1/2 -> user/assistant/user，
        # position 与 rank 反向（rank 0 最近，position 11 最大）
        assert [(i.kind, i.position, i.text) for i in rc.items] == [
            ("memory", 0, "memory-0"),
            ("memory", 1, "memory-1"),
            ("memory", 2, "memory-2"),
            ("history_user", 9, "history-2"),
            ("history_assistant", 10, "history-1"),
            ("history_user", 11, "history-0"),
            ("tool", 14, "tool-1"),
            ("tool", 15, "tool-0"),
        ]

    def test_older_history_out_of_window_keeps_set_and_budget_grows(self):
        """再加两条更早历史：窗口候选不变，保留集逐字节不变，budget=10。"""
        baseline = select_run_context(_full_projection())
        grown = select_run_context(_full_projection(history_total=6))

        assert grown.omitted_budget == 10
        assert [i.position for i in grown.items] == [
            i.position for i in baseline.items
        ]
        assert [i.text for i in grown.items] == [i.text for i in baseline.items]
        assert grown.status == "partial"

    def test_history_two_roles_share_single_polling_source(self):
        """历史 user/assistant 合为一个来源参与轮询：
        若按角色拆源，8 配额下将得到 2/2/2/2 分布而非 3/3/2。"""
        rc = select_run_context(_full_projection())
        history_items = [i for i in rc.items if i.kind.startswith("history")]
        assert len(history_items) == 3

    def test_optional_observed_at_and_tool_fields_carried(self):
        projection = RunContextProjection(
            call_index=2,
            sources=(
                RunContextSourceDescriptor(
                    candidates=(
                        _cand(
                            "memory",
                            0,
                            "with time",
                            observed_at="2026-12-14T02:56:00Z",
                        ),
                    ),
                    total=1,
                ),
                RunContextSourceDescriptor(
                    candidates=(
                        _cand(
                            "tool",
                            1,
                            "tool text",
                            tool_name="eval_probe",
                            field_path="result.summary",
                        ),
                    ),
                    total=1,
                ),
            ),
        )
        rc = select_run_context(projection)
        assert rc.status == "complete"
        memory_item = next(i for i in rc.items if i.kind == "memory")
        assert memory_item.observed_at == "2026-12-14T02:56:00Z"
        tool_item = next(i for i in rc.items if i.kind == "tool")
        assert (tool_item.tool_name, tool_item.field_path) == (
            "eval_probe",
            "result.summary",
        )


# ---------------------------------------------------------------------------
# S2：边界与计数
# ---------------------------------------------------------------------------

class TestCodepointBoundary:
    def test_512_codepoints_kept_513_omitted_as_budget(self):
        projection = RunContextProjection(
            call_index=1,
            sources=(
                RunContextSourceDescriptor(
                    candidates=(
                        _cand("memory", 0, "a" * 512, rank=0),
                        _cand("memory", 1, "a" * 513, rank=1),
                    ),
                    total=2,
                ),
            ),
        )
        rc = select_run_context(projection)

        assert [i.text for i in rc.items] == ["a" * 512]
        assert rc.omitted_budget == 1
        assert rc.omitted_policy == 0
        assert rc.status == "partial"


class TestByteBudget:
    @staticmethod
    def _single_candidate_bytes(text_len: int) -> int:
        projection = RunContextProjection(
            call_index=1,
            sources=(
                RunContextSourceDescriptor(
                    candidates=(_cand("memory", 0, "x" * text_len, rank=0),),
                    total=1,
                ),
            ),
        )
        rc = select_run_context(projection)
        return len(canonical_json_bytes(rc.to_content()["run_context"]))

    def test_exact_fit_is_accepted(self):
        """恰达 8192 字节可收：以一次实测推导增量长度后精确命中上限。"""
        bytes_for_one = self._single_candidate_bytes(1)
        # 多候选场景在"5 个满码点中文 + 1 个可变 ASCII"投影下推 exact-fit
        big = "测" * 512  # 512 码点 = 1536 UTF-8 字节
        big_cands = tuple(
            _cand("memory", i, big, rank=i) for i in range(5)
        )

        def _select_with_tail(tail_len: int) -> RunContext:
            cands = big_cands + (
                _cand("memory", 5, "x" * tail_len, rank=5),
            )
            projection = RunContextProjection(
                call_index=1,
                sources=(
                    RunContextSourceDescriptor(candidates=cands, total=6),
                ),
            )
            return select_run_context(projection)

        probe = _select_with_tail(1)
        assert [i.position for i in probe.items] == [0, 1, 2, 3, 4, 5]
        base = len(canonical_json_bytes(probe.to_content()["run_context"]))
        tail_len = 1 + (RUN_CONTEXT_MAX_BYTES - base)
        assert 1 <= tail_len <= 512

        exact = _select_with_tail(tail_len)
        assert len(exact.items) == 6
        assert exact.omitted_budget == 0
        assert exact.status == "complete"
        payload = canonical_json_bytes(exact.to_content()["run_context"])
        assert len(payload) == RUN_CONTEXT_MAX_BYTES

    def test_overflow_skipped_smaller_later_item_kept(self):
        """放不下跳过并继续试后续较小项：6 个满码点中文候选只收 5 个，
        第 6 个整项省略计 budget；最终规范字节不超上限。"""
        big = "测" * 512
        cands = tuple(
            _cand("memory", i, big, rank=i) for i in range(6)
        )
        projection = RunContextProjection(
            call_index=1,
            sources=(RunContextSourceDescriptor(candidates=cands, total=6),),
        )
        rc = select_run_context(projection)

        assert len(rc.items) == 5
        assert rc.omitted_budget == 1
        assert all(i.text == big for i in rc.items)
        payload = canonical_json_bytes(rc.to_content()["run_context"])
        assert len(payload) <= RUN_CONTEXT_MAX_BYTES


class TestRedactionAttribution:
    def _projection_with(
        self,
        *candidates: RunContextCandidate,
        total: int | None,
    ) -> RunContextProjection:
        return RunContextProjection(
            call_index=1,
            sources=(
                RunContextSourceDescriptor(
                    candidates=candidates, total=total,
                ),
            ),
        )

    def test_blank_after_redaction_counts_policy(self):
        calls: list[str] = []

        def redact(text: str) -> str:
            calls.append(text)
            return "   "

        rc = select_run_context(
            self._projection_with(
                _cand("memory", 0, "secret-ish", rank=0), total=1,
            ),
            redact=redact,
        )

        assert rc.items == ()
        assert rc.omitted_policy == 1
        assert rc.omitted_budget == 0
        assert rc.status == "unavailable"
        assert calls == ["secret-ish"]

    def test_mask_only_after_redaction_counts_policy(self):
        rc = select_run_context(
            self._projection_with(
                _cand("memory", 0, "whole secret", rank=0), total=1,
            ),
            redact=lambda _text: "[REDACTED]",
        )
        assert rc.omitted_policy == 1
        assert rc.omitted_budget == 0

    def test_redaction_failure_counts_policy_not_crash(self):
        def redact(_text: str) -> str:
            raise ValueError("无法安全分割")

        rc = select_run_context(
            self._projection_with(
                _cand("memory", 0, "text", rank=0), total=1,
            ),
            redact=redact,
        )
        assert rc.omitted_policy == 1
        assert rc.items == ()

    def test_oversize_after_redaction_counts_budget(self):
        """脱敏后超长计 budget：禁止先截短再脱敏，整项省略。"""
        rc = select_run_context(
            self._projection_with(
                _cand("memory", 0, "short input", rank=0), total=1,
            ),
            redact=lambda _text: "a" * 513,
        )
        assert rc.items == ()
        assert rc.omitted_budget == 1
        assert rc.omitted_policy == 0

    def test_out_of_window_counts_budget_even_when_unverifiable(self):
        """超窗且无法核验只计 budget：total=None 源仍有保留项，另一源超窗。"""
        projection = RunContextProjection(
            call_index=1,
            sources=(
                RunContextSourceDescriptor(
                    candidates=(_cand("memory", 0, "kept memory"),),
                    total=None,
                ),
                RunContextSourceDescriptor(
                    candidates=(
                        _cand("history_user", 1, "kept history", rank=0),
                    ),
                    total=3,
                ),
            ),
        )
        rc = select_run_context(projection)

        assert rc.omitted_budget == 2  # 历史源超窗 2 条，不论可否核验
        assert rc.omitted_unverified is None  # 记忆源总数未知
        assert rc.omitted_policy == 0
        assert rc.status == "partial"

    def test_verification_failure_counts_unverified_only(self):
        """核验失败且（若核验通过会）策略拒绝：只计 unverified 一次，
        不计 policy、不计 budget，且不进入脱敏。"""
        calls: list[str] = []

        def redact(text: str) -> str:
            calls.append(text)
            if "secret" in text or "rejected" in text:
                return "[REDACTED]"
            return text

        rc = select_run_context(
            self._projection_with(
                _cand(
                    "memory", 0, "whole secret", rank=0, verified=False,
                ),
                _cand("memory", 1, "rejected upstream", rank=1),
                _cand("memory", 2, "kept text", rank=2),
                total=3,
            ),
            redact=redact,
        )
        # position 0：核验失败 -> unverified；position 1：脱敏仅掩码 -> policy；
        # position 2：保留
        assert rc.omitted_unverified == 1
        assert rc.omitted_policy == 1
        assert rc.omitted_budget == 0
        assert [i.text for i in rc.items] == ["kept text"]
        assert sorted(calls) == ["kept text", "rejected upstream"]

    def test_redaction_runs_once_per_verified_candidate(self):
        calls: list[str] = []

        def redact(text: str) -> str:
            calls.append(text)
            return text

        projection = self._projection_with(
            _cand("memory", 0, "m0", rank=0),
            _cand("history_user", 1, "h0", rank=0),
            _cand("memory", 2, "m1", rank=1, verified=False),
            total=3,
        )
        select_run_context(projection, redact=redact)
        assert sorted(calls) == ["h0", "m0"]


class TestUnverifiedAndStatus:
    def test_unknown_total_keeps_items_partial_unverified_null(self):
        projection = RunContextProjection(
            call_index=1,
            sources=(
                RunContextSourceDescriptor(
                    candidates=(
                        _cand("memory", 0, "m0", rank=0),
                        _cand("memory", 1, "m1", rank=1),
                    ),
                    total=None,
                ),
            ),
        )
        rc = select_run_context(projection)

        assert rc.omitted_unverified is None
        assert [i.text for i in rc.items] == ["m0", "m1"]
        assert rc.status == "partial"

    def test_unknown_total_no_items_unavailable(self):
        projection = RunContextProjection(
            call_index=1,
            sources=(
                RunContextSourceDescriptor(candidates=(), total=None),
            ),
        )
        rc = select_run_context(projection)

        assert rc.status == "unavailable"
        assert rc.items == ()
        assert rc.omitted_unverified is None

    def test_complete_empty_unavailable_matrix(self):
        complete = select_run_context(
            RunContextProjection(
                call_index=1,
                sources=(
                    RunContextSourceDescriptor(
                        candidates=(_cand("memory", 0, "only", rank=0),),
                        total=1,
                    ),
                ),
            )
        )
        assert complete.status == "complete"
        assert complete.omitted_budget == 0
        assert complete.omitted_policy == 0
        assert complete.omitted_unverified == 0

        empty = select_run_context(
            RunContextProjection(
                call_index=1,
                sources=(RunContextSourceDescriptor(candidates=(), total=0),),
            )
        )
        assert empty.status == "empty"
        assert empty.items == ()
        assert empty.omitted_budget == 0
        assert empty.omitted_unverified == 0

        # 取证失败 sentinel：即使有可保留候选也整体退为 unavailable
        unavailable = select_run_context(
            RunContextProjection(
                call_index=1,
                evidence_failed=True,
                sources=(
                    RunContextSourceDescriptor(
                        candidates=(_cand("memory", 0, "m0", rank=0),),
                        total=1,
                    ),
                ),
            )
        )
        assert unavailable.status == "unavailable"
        assert unavailable.items == ()
        assert unavailable.omitted_unverified is None

    def test_unbound_call_index_forces_unavailable(self):
        projection = RunContextProjection(
            call_index=None,
            sources=(
                RunContextSourceDescriptor(
                    candidates=(_cand("memory", 0, "m0", rank=0),),
                    total=1,
                ),
            ),
        )
        rc = select_run_context(projection)
        assert rc.status == "unavailable"
        assert rc.call_index is None
        assert rc.omitted_unverified is None


class TestDegradation:
    def test_degrade_merges_kept_items_into_budget(self):
        rc = select_run_context(_full_projection())
        degraded = degrade_run_context_for_snapshot(rc)

        assert degraded is not None
        assert degraded.status == "unavailable"
        assert degraded.items == ()
        assert degraded.call_index == rc.call_index
        assert degraded.omitted_budget == rc.omitted_budget + len(rc.items)
        assert degraded.omitted_policy == rc.omitted_policy
        assert degraded.omitted_unverified == rc.omitted_unverified

    def test_degrade_without_items_signals_extension_omission(self):
        empty = RunContext(status="empty", call_index=1, items=())
        assert degrade_run_context_for_snapshot(empty) is None


class TestPurityAndDeterminism:
    def test_repeated_runs_are_byte_identical(self):
        projection = _full_projection(history_total=6)
        first = select_run_context(projection)
        second = select_run_context(projection)

        assert canonical_json_bytes(first.to_content()) == (
            canonical_json_bytes(second.to_content())
        )

    def test_selector_does_no_io(self):
        """选择器为纯函数：注入的脱敏即唯一外部交互；本测试用纯内存
        stub 即可完整驱动（无网络/文件/时钟依赖）。"""
        rc = select_run_context(_full_projection(), redact=lambda t: t)
        assert len(rc.items) == 8


class TestInputContractViolations:
    def test_duplicate_positions_rejected(self):
        projection = RunContextProjection(
            call_index=1,
            sources=(
                RunContextSourceDescriptor(
                    candidates=(
                        _cand("memory", 0, "m0", rank=0),
                        _cand("history_user", 0, "h0", rank=0),
                    ),
                    total=2,
                ),
            ),
        )
        with pytest.raises(ValueError, match="position"):
            select_run_context(projection)

    def test_total_smaller_than_window_rejected(self):
        # 描述符构造期即校验 total >= 窗口候选数（fail-fast）
        with pytest.raises(ValueError, match="total"):
            RunContextSourceDescriptor(
                candidates=(_cand("memory", 0, "m0", rank=0),),
                total=0,
            )

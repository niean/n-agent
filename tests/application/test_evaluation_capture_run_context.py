"""app/application/evaluation_capture 的 run_context 嵌入测试（plan T6 S1）。

覆盖：
- 开关关：快照无 run_context 键，规范字节与主分支完全一致。
- 开关开：经 select_run_context 生成 run_context 嵌入快照顶层；候选
  整体为空 + 无绑定退为 unavailable（call_index=null、unverified=null）。
- 嵌入不改变既有键与 capture_completeness.evidence_drops；候选不经
  buffer.record_* 登记。
- 选择时机门控：开关关、捕获总闸关闭、来源拒绝、未抽中均不调用选择器。
- 局部隔离：选择器失败保留合法基础快照；候选契约破坏（total 小于
  窗口候选数、窗口内重复 position）fail-fast 计 run_context_failed
  且基础快照照常入队；满队列仍 put_nowait 仅计丢弃。
- 2MiB 决策表：仅因扩展超限降级 unavailable（items=[]、保留项数并入
  budget、保留 call_index）；连降级状态都放不下或本来无项则省略扩展并
  计数；基础快照自身超限沿用原失败路径且不误计省略。
- 计数：CAPTURE_COUNTERS 与 PRODUCER_MEASURES 同步；未知遗漏不当零；
  producer_event_id 由最终 content_sha256 派生（内容变化 / 重复编码 /
  回退路径）。
"""
from __future__ import annotations

import pytest

from app.application.evaluation_capture import (
    CAPTURE_COUNTERS,
    EvaluationCaptureService,
    EvaluationSamplingPolicy,
)
from app.application.evaluation_telemetry import PRODUCER_MEASURES
from app.application.run_context_projection import RunContextCandidateSnapshot
from app.application.run_context_selection import (
    RunContextCandidate,
    RunContextProjection,
    RunContextSourceDescriptor,
    degrade_run_context_for_snapshot,
    select_run_context,
)
from app.domain.evaluation.models import (
    EVIDENCE_SNAPSHOT_MAX_BYTES,
    EvidenceSnapshot,
    canonical_json_bytes,
)
from app.domain.evaluation.run_context import (
    RunContext,
    run_context_from_content,
)


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------


def make_rc_service(
    *,
    rate: float = 1.0,
    run_context_enabled: bool = False,
    run_context_selector=None,
    policy_provider=None,
    allowlist: tuple[str, ...] | None = None,
    maxsize: int = 100,
):
    return EvaluationCaptureService(
        policy=EvaluationSamplingPolicy(
            rate=rate, session_source_allowlist=allowlist,
        ),
        policy_provider=policy_provider,
        queue_maxsize=maxsize,
        run_context_enabled=run_context_enabled,
        run_context_selector=run_context_selector,
    )


def _memory_candidate(
    position: int,
    text: str,
    *,
    rank: int = 0,
    verified: bool = True,
) -> RunContextCandidate:
    return RunContextCandidate(
        kind="memory", position=position, text=text,
        source_rank=rank, verified=verified,
    )


_UNSET = object()


def _snapshot(
    memory=(),
    memory_total=_UNSET,
    history=(),
    history_total=_UNSET,
    tool=(),
    tool_total=_UNSET,
) -> RunContextCandidateSnapshot:
    return RunContextCandidateSnapshot(
        memory=tuple(memory),
        memory_total=len(memory) if memory_total is _UNSET else memory_total,
        history=tuple(history),
        history_total=len(history) if history_total is _UNSET else history_total,
        tool=tuple(tool),
        tool_total=len(tool) if tool_total is _UNSET else tool_total,
    )


def _capture(
    service: EvaluationCaptureService,
    *,
    candidates=None,
    call_index=None,
    evidence_failed: bool = False,
    source=None,
    **overrides,
) -> None:
    kwargs = dict(
        subject_id="sess-1:abcd",
        session_id="sess-1",
        run_id="run-1",
        query="q",
        final_answer="a",
        source=source,
        failed=False,
        finish_reason="stop",
        run_context_candidates=candidates,
        run_context_call_index=call_index,
        run_context_evidence_failed=evidence_failed,
    )
    kwargs.update(overrides)
    service.capture_agent_run(**kwargs)


def _queued_content(service: EvaluationCaptureService) -> dict:
    items = service.queue.queued_items()
    assert len(items) == 1
    return items[0].snapshot.content


class RecordingSelector:
    """打桩选择器：记录调用并返回固定 RunContext 或抛错。"""

    def __init__(self, *, result: RunContext | None = None, error=None):
        self.calls: list[RunContextProjection] = []
        self.redactors = []
        self._result = result
        self._error = error

    def __call__(self, projection, *, redact=None):
        self.calls.append(projection)
        self.redactors.append(redact)
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return self._result
        return select_run_context(projection, redact=redact)


# ---------------------------------------------------------------------------
# 2MiB 垫长求解（ASCII 垫，斜率恰为 1 字节/字符）
# ---------------------------------------------------------------------------

_PADS_PER_RECORD = 10
_PAD_SOLVE_CACHE: dict[int, tuple[int, ...]] = {}


def _records_from_pads(pads) -> list[dict]:
    records = []
    for start in range(0, len(pads), _PADS_PER_RECORD):
        record: dict = {"tool": "big"}
        for offset, length in enumerate(pads[start:start + _PADS_PER_RECORD]):
            record[f"p{start + offset:03d}"] = "-" * length
        records.append(record)
    return records


def _measure_base_bytes(pads) -> int:
    """以给定垫长组合测量无扩展基础快照的规范字节数。"""
    service = make_rc_service()
    for record in _records_from_pads(pads):
        service.buffer.record_tool("sess-1", record)
    _capture(service)
    items = service.queue.queued_items()
    assert len(items) == 1
    return len(items[0].snapshot.canonical_bytes)


def _base_pad_plan(target: int) -> tuple[int, ...]:
    """求解垫长组合使基础快照规范字节恰为 target（实测校正收敛）。"""
    cached = _PAD_SOLVE_CACHE.get(target)
    if cached is not None:
        return cached
    pads: list[int] = []
    for _ in range(12):
        measured = _measure_base_bytes(pads)
        diff = target - measured
        if diff == 0:
            _PAD_SOLVE_CACHE[target] = tuple(pads)
            return tuple(pads)
        if not pads:
            pads = [8192] * max(1, diff // 8194)
            continue
        adjusted = pads[-1] + diff
        if 0 <= adjusted <= 8192:
            if adjusted == 0 and len(pads) > 1:
                pads.pop()
            else:
                pads[-1] = adjusted
            continue
        if adjusted > 8192:
            pads[-1] = 8192
            pads.append(adjusted - 8192 - 12)  # 结构开销粗估，下轮实测校正
            continue
        pads.pop()  # adjusted < 0：弹垫重测校正
    raise AssertionError(f"垫长求解未收敛: target={target}")


def _extension_bytes(
    snapshot: RunContextCandidateSnapshot, call_index,
) -> tuple[int, RunContext]:
    """按捕获侧同构投影预演选择，返回扩展规范字节数与 RunContext。"""
    projection = RunContextProjection(
        call_index=call_index,
        sources=(
            RunContextSourceDescriptor(
                candidates=snapshot.memory, total=snapshot.memory_total,
            ),
            RunContextSourceDescriptor(
                candidates=snapshot.history, total=snapshot.history_total,
            ),
            RunContextSourceDescriptor(
                candidates=snapshot.tool, total=snapshot.tool_total,
            ),
        ),
    )
    rc = select_run_context(projection)
    return len(canonical_json_bytes(rc.to_content()["run_context"])), rc


def _capture_with_pads(
    pads, *, run_context_enabled: bool, candidates=None, call_index=None,
) -> EvaluationCaptureService:
    service = make_rc_service(run_context_enabled=run_context_enabled)
    for record in _records_from_pads(pads):
        service.buffer.record_tool("sess-1", record)
    _capture(service, candidates=candidates, call_index=call_index)
    return service


# ---------------------------------------------------------------------------
# 嵌入与降级
# ---------------------------------------------------------------------------


class TestRunContextEmbedding:
    def test_switch_off_snapshot_bytes_identical_to_main_branch(self):
        """开关关：快照无 run_context 键，字节与主分支完全一致。"""
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, "用户目前喜欢西瓜"),),
        )
        disabled_plain = make_rc_service(run_context_enabled=False)
        disabled_with_candidates = make_rc_service(run_context_enabled=False)
        _capture(disabled_plain)
        _capture(disabled_with_candidates, candidates=candidates)
        left = disabled_plain.queue.queued_items()[0].snapshot
        right = disabled_with_candidates.queue.queued_items()[0].snapshot
        assert "run_context" not in left.content
        assert "run_context" not in right.content
        assert left.canonical_bytes == right.canonical_bytes

    def test_switch_on_embeds_complete_run_context(self):
        service = make_rc_service(run_context_enabled=True)
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, "用户目前喜欢西瓜"),),
        )
        _capture(service, candidates=candidates, call_index=2)
        content = _queued_content(service)
        rc_content = content["run_context"]
        assert rc_content["schema"] == "run_context.v1"
        assert rc_content["policy"] == "visible.v1"
        assert rc_content["status"] == "complete"
        assert rc_content["call_index"] == 2
        assert rc_content["items"] == [
            {"kind": "memory", "position": 1_000_000, "text": "用户目前喜欢西瓜"},
        ]
        assert rc_content["omitted"] == {"budget": 0, "policy": 0, "unverified": 0}
        # 读侧校验可通过（T1 契约）
        from app.domain.evaluation.run_context import run_context_from_content

        assert run_context_from_content(content) is not None
        counters = service.counters.snapshot()
        assert counters["run_context_complete"] == 1

    def test_switch_on_without_candidates_embeds_unavailable(self):
        """开关开但未收到运行候选投影：按取证失败处理，不声明 empty。"""
        service = make_rc_service(run_context_enabled=True)
        _capture(service)
        rc_content = _queued_content(service)["run_context"]
        assert rc_content["status"] == "unavailable"
        assert rc_content["items"] == []
        assert rc_content["call_index"] is None
        assert rc_content["omitted"]["unverified"] is None

    def test_empty_candidates_without_binding_is_unavailable(self):
        """候选整体为空 + 无绑定：unavailable、call_index=null、unverified=null。"""
        service = make_rc_service(run_context_enabled=True)
        _capture(service, candidates=_snapshot(), call_index=None)
        rc_content = _queued_content(service)["run_context"]
        assert rc_content["status"] == "unavailable"
        assert rc_content["call_index"] is None
        assert rc_content["items"] == []
        assert rc_content["omitted"]["unverified"] is None

    def test_bound_empty_candidates_status_empty(self):
        """有绑定且可核验无候选：empty。"""
        service = make_rc_service(run_context_enabled=True)
        _capture(service, candidates=_snapshot(), call_index=3)
        rc_content = _queued_content(service)["run_context"]
        assert rc_content["status"] == "empty"
        assert rc_content["call_index"] == 3
        assert rc_content["omitted"] == {"budget": 0, "policy": 0, "unverified": 0}
        counters = service.counters.snapshot()
        assert counters["run_context_empty"] == 1

    def test_existing_keys_and_evidence_drops_unchanged(self):
        """嵌入不改变既有键与 evidence_drops；候选不经 buffer 登记。"""
        enabled = make_rc_service(run_context_enabled=True)
        base = make_rc_service()
        tool_record = {
            "call_id": "call-1", "tool": "calculator", "status": "success",
            "duration_ms": 5, "terminal": False, "result_excerpt": "3",
        }
        retrieval_record = {
            "kb_id": "kb-1", "query": "deploy", "retrieval_id": "ret-1",
            "corpus_revision": "corpus-r1",
            "chunks": [{"rank": 1, "chunk_id": "chunk-1", "document_id": "doc-1",
                        "document_revision": "r2", "content_hash": "c" * 64,
                        "score": 0.9, "excerpt": "deploy content"}],
        }
        for service in (enabled, base):
            service.buffer.record_tool("sess-1", tool_record)
            service.buffer.record_retrieval("sess-1", retrieval_record)
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, "用户目前喜欢西瓜"),),
        )
        _capture(enabled, candidates=candidates, call_index=2)
        _capture(base)
        extended = _queued_content(enabled)
        base_content = _queued_content(base)
        assert "run_context" in extended
        without_extension = {
            key: value for key, value in extended.items()
            if key != "run_context"
        }
        assert without_extension == base_content
        # 可选投影的预定筛选不计 evidence_drops
        assert extended["capture_completeness"]["evidence_drops"] == 0
        assert base_content["capture_completeness"]["evidence_drops"] == 0
        # 候选不进按 session_id drain 的工具缓冲
        assert enabled.buffer.drain("sess-1") == {
            "retrievals": [], "tools": [], "drops": 0,
        }
        assert "用户目前喜欢西瓜" not in base.queue.queued_items()[
            0
        ].snapshot.canonical_bytes.decode("utf-8")

    def test_candidate_text_redacted_in_snapshot(self):
        """嵌入后走既有兜底脱敏：凭据形态在条目正文中被掩码。"""
        service = make_rc_service(run_context_enabled=True)
        secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7r8"
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, f"token {secret} saved"),),
        )
        _capture(service, candidates=candidates, call_index=1)
        rc_content = _queued_content(service)["run_context"]
        assert rc_content["status"] == "complete"
        item_text = rc_content["items"][0]["text"]
        assert secret not in item_text
        assert "[redacted]" in item_text

    def test_mask_only_candidate_counts_policy(self):
        """整项仅剩掩码：计 policy 遗漏，退为 unavailable。"""
        service = make_rc_service(run_context_enabled=True)
        secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7r8"
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, secret),),
        )
        _capture(service, candidates=candidates, call_index=2)
        rc_content = _queued_content(service)["run_context"]
        assert rc_content["status"] == "unavailable"
        assert rc_content["items"] == []
        assert rc_content["call_index"] == 2
        assert rc_content["omitted"]["policy"] == 1
        counters = service.counters.snapshot()
        assert counters["run_context_omitted_policy"] == 1

    def test_unknown_total_counts_unverified_unknown_not_zero(self):
        """来源总数未知：omitted.unverified=null，未知不当零。"""
        service = make_rc_service(run_context_enabled=True)
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, "用户目前喜欢西瓜"),),
            memory_total=None,
        )
        _capture(service, candidates=candidates, call_index=2)
        rc_content = _queued_content(service)["run_context"]
        assert rc_content["status"] == "partial"
        assert rc_content["omitted"]["unverified"] is None
        counters = service.counters.snapshot()
        assert counters["run_context_unverified_unknown"] == 1
        assert counters["run_context_omitted_unverified"] == 0
        assert counters["run_context_partial"] == 1


# ---------------------------------------------------------------------------
# 选择时机门控
# ---------------------------------------------------------------------------


class TestRunContextGating:
    def test_selector_not_called_when_switch_off(self):
        selector = RecordingSelector()
        service = make_rc_service(run_context_enabled=False, run_context_selector=selector)
        _capture(
            service,
            candidates=_snapshot(memory=(_memory_candidate(1, "m"),)),
            call_index=2,
        )
        assert selector.calls == []
        assert "run_context" not in _queued_content(service)

    def test_selector_not_called_when_capture_gate_closed(self):
        selector = RecordingSelector()
        service = make_rc_service(
            rate=1.0,
            run_context_enabled=True,
            run_context_selector=selector,
            policy_provider=lambda: None,  # C 类总闸关闭
        )
        _capture(
            service,
            candidates=_snapshot(memory=(_memory_candidate(1, "m"),)),
            call_index=2,
        )
        assert selector.calls == []
        assert service.queue.queued_items() == []

    def test_selector_not_called_when_source_rejected(self):
        selector = RecordingSelector()
        service = make_rc_service(
            run_context_enabled=True,
            run_context_selector=selector,
            allowlist=("cli",),
        )
        _capture(
            service,
            candidates=_snapshot(memory=(_memory_candidate(1, "m"),)),
            call_index=2,
            source="feishu",
        )
        assert selector.calls == []
        assert service.queue.queued_items() == []

    def test_selector_not_called_when_not_sampled(self):
        selector = RecordingSelector()
        service = make_rc_service(
            rate=0.0,
            run_context_enabled=True,
            run_context_selector=selector,
        )
        _capture(
            service,
            candidates=_snapshot(memory=(_memory_candidate(1, "m"),)),
            call_index=2,
        )
        assert selector.calls == []

    def test_selector_receives_projection_after_gates_pass(self):
        selector = RecordingSelector()
        service = make_rc_service(run_context_enabled=True, run_context_selector=selector)
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, "用户目前喜欢西瓜"),),
        )
        _capture(service, candidates=candidates, call_index=2)
        assert len(selector.calls) == 1
        projection = selector.calls[0]
        assert isinstance(projection, RunContextProjection)
        assert projection.call_index == 2
        assert projection.evidence_failed is False
        assert projection.sources[0].candidates == candidates.memory
        assert projection.sources[0].total == 1
        # 注入的脱敏函数可用于候选正文兜底
        assert callable(selector.redactors[0])


# ---------------------------------------------------------------------------
# 局部隔离
# ---------------------------------------------------------------------------


class TestRunContextIsolation:
    def test_selector_failure_keeps_base_snapshot(self):
        selector = RecordingSelector(error=RuntimeError("selector down"))
        service = make_rc_service(run_context_enabled=True, run_context_selector=selector)
        _capture(
            service,
            candidates=_snapshot(memory=(_memory_candidate(1, "m"),)),
            call_index=2,
        )
        content = _queued_content(service)
        assert "run_context" not in content
        counters = service.counters.snapshot()
        assert counters["run_context_failed"] == 1
        assert counters["captured"] == 1
        assert counters["capture_error"] == 0

    def test_queue_full_still_put_nowait_and_counts_drop(self):
        service = make_rc_service(run_context_enabled=True, maxsize=1)
        candidates = _snapshot(memory=(_memory_candidate(1_000_000, "用户目前喜欢西瓜"),))
        _capture(service, candidates=candidates, call_index=2)
        _capture(service, candidates=candidates, call_index=2)
        counters = service.counters.snapshot()
        assert counters["captured"] == 1
        assert counters["queue_full"] == 1
        assert counters["capture_error"] == 0

    def test_descriptor_total_below_window_fails_and_keeps_base_snapshot(self):
        """候选契约破坏（total < 窗口候选数）：描述符 fail-fast，
        计 run_context_failed，基础快照照常入队。"""
        service = make_rc_service(run_context_enabled=True)
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, "用户目前喜欢西瓜"),),
            memory_total=0,
        )
        _capture(service, candidates=candidates, call_index=2)
        content = _queued_content(service)
        assert "run_context" not in content
        counters = service.counters.snapshot()
        assert counters["run_context_failed"] == 1
        assert counters["captured"] == 1
        assert counters["capture_error"] == 0

    def test_duplicate_position_fails_and_keeps_base_snapshot(self):
        """窗口内重复 position：选择器 fail-fast，计 run_context_failed，
        基础快照照常入队。"""
        service = make_rc_service(run_context_enabled=True)
        candidates = _snapshot(memory=(
            _memory_candidate(1_000_000, "用户目前喜欢西瓜"),
            _memory_candidate(1_000_000, "用户也喜欢樱桃"),
        ))
        _capture(service, candidates=candidates, call_index=2)
        content = _queued_content(service)
        assert "run_context" not in content
        counters = service.counters.snapshot()
        assert counters["run_context_failed"] == 1
        assert counters["captured"] == 1
        assert counters["capture_error"] == 0


# ---------------------------------------------------------------------------
# 2MiB 决策表
# ---------------------------------------------------------------------------


class TestRunContextSnapshotOversize:
    def _memory_items(self, count: int, chars: int):
        return tuple(
            _memory_candidate(1_000_000 + index * 10, "瓜" * chars, rank=index)
            for index in range(count)
        )

    def test_oversize_degrades_to_unavailable(self):
        """仅因扩展超限：降级 unavailable（items=[]、保留项数并入 budget、
        保留 call_index）；重复编码幂等。"""
        limit = EVIDENCE_SNAPSHOT_MAX_BYTES
        candidates = _snapshot(memory=self._memory_items(4, 450))
        extension_bytes, rc = _extension_bytes(candidates, 2)
        pads = _base_pad_plan(limit - 4000)
        base_bytes = _measure_base_bytes(pads)
        degraded = degrade_run_context_for_snapshot(rc)
        assert degraded is not None
        degraded_bytes = len(canonical_json_bytes(
            degraded.to_content()["run_context"]
        ))
        # 前置条件：完整扩展超限、降级形态可收、基础快照自身可收
        assert base_bytes + extension_bytes + 16 > limit
        assert base_bytes + degraded_bytes + 16 <= limit
        assert base_bytes <= limit

        first = make_rc_service(run_context_enabled=True)
        for record in _records_from_pads(pads):
            first.buffer.record_tool("sess-1", record)
        _capture(first, candidates=candidates, call_index=2)
        second = make_rc_service(run_context_enabled=True)
        for record in _records_from_pads(pads):
            second.buffer.record_tool("sess-1", record)
        _capture(second, candidates=candidates, call_index=2)
        left = first.queue.queued_items()
        right = second.queue.queued_items()
        assert len(left) == 1 and len(right) == 1
        assert left[0].producer_event_id == right[0].producer_event_id
        content = left[0].snapshot.content
        rc_content = content["run_context"]
        assert rc_content["status"] == "unavailable"
        assert rc_content["items"] == []
        assert rc_content["call_index"] == 2
        assert rc_content["omitted"]["budget"] == 4
        counters = first.counters.snapshot()
        assert counters["run_context_degraded"] == 1
        assert counters["run_context_unavailable"] == 1
        assert counters["run_context_omitted_budget"] == 4
        assert counters["captured"] == 1
        assert counters["capture_error"] == 0

    def test_degraded_status_wont_fit_omits_extension(self):
        """连降级状态都放不下：省略扩展并计数，基础快照保留。"""
        limit = EVIDENCE_SNAPSHOT_MAX_BYTES
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, "用户唯一最喜欢的水果是西瓜"),),
        )
        extension_bytes, rc = _extension_bytes(candidates, 2)
        degraded = degrade_run_context_for_snapshot(rc)
        assert degraded is not None
        degraded_bytes = len(canonical_json_bytes(
            degraded.to_content()["run_context"]
        ))
        pads = _base_pad_plan(limit - 100)
        base_bytes = _measure_base_bytes(pads)
        # 前置条件：完整与降级形态均放不下，基础快照自身可收
        assert base_bytes + extension_bytes + 16 > limit
        assert base_bytes + degraded_bytes + 16 > limit
        assert base_bytes <= limit

        service = _capture_with_pads(
            pads, run_context_enabled=True, candidates=candidates, call_index=2,
        )
        content = _queued_content(service)
        assert "run_context" not in content
        counters = service.counters.snapshot()
        assert counters["run_context_snapshot_omitted"] == 1
        assert counters["captured"] == 1
        assert counters["capture_error"] == 0
        assert counters["run_context_unavailable"] == 0
        assert counters["run_context_degraded"] == 0

    def test_oversize_without_items_omits_extension(self):
        """本来无保留项：直接省略扩展并计数（不产降级形态）。"""
        limit = EVIDENCE_SNAPSHOT_MAX_BYTES
        secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7r8"
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, secret),),
        )
        extension_bytes, rc = _extension_bytes(candidates, 2)
        assert rc.status == "unavailable" and not rc.items
        assert degrade_run_context_for_snapshot(rc) is None
        pads = _base_pad_plan(limit - 100)
        base_bytes = _measure_base_bytes(pads)
        assert base_bytes + extension_bytes + 16 > limit
        assert base_bytes <= limit

        service = _capture_with_pads(
            pads, run_context_enabled=True, candidates=candidates, call_index=2,
        )
        content = _queued_content(service)
        assert "run_context" not in content
        counters = service.counters.snapshot()
        assert counters["run_context_snapshot_omitted"] == 1
        assert counters["captured"] == 1
        assert counters["capture_error"] == 0

    def test_base_oversize_still_fails_as_before(self):
        """基础快照自身超限：沿用原失败路径（capture_error），不回退原文。"""
        limit = EVIDENCE_SNAPSHOT_MAX_BYTES
        pads = list(_base_pad_plan(limit - 4000)) + [8192] * 8
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, "用户目前喜欢西瓜"),),
        )
        service = _capture_with_pads(
            pads, run_context_enabled=True, candidates=candidates, call_index=2,
        )
        assert service.queue.queued_items() == []
        counters = service.counters.snapshot()
        assert counters["capture_error"] == 1
        assert counters["captured"] == 0
        # 基础内容自身超限：省略/失败计数不误归因（spec Minor 1）
        assert counters["run_context_snapshot_omitted"] == 0
        assert counters["run_context_failed"] == 0


# ---------------------------------------------------------------------------
# 计数与 producer_event_id
# ---------------------------------------------------------------------------


class TestRunContextCounters:
    def test_run_context_counters_registered_in_producer_measures(self):
        """T6 新增计数维度同步登记 PRODUCER_MEASURES（无用户/运行 ID 标签）。"""
        new_fields = {
            "run_context_complete", "run_context_empty",
            "run_context_partial", "run_context_unavailable",
            "run_context_omitted_budget", "run_context_omitted_policy",
            "run_context_omitted_unverified", "run_context_unverified_unknown",
            "run_context_degraded", "run_context_snapshot_omitted",
            "run_context_failed",
        }
        assert new_fields <= set(CAPTURE_COUNTERS)
        assert set(CAPTURE_COUNTERS) == set(PRODUCER_MEASURES)
        counters = EvaluationCaptureService(
            policy=EvaluationSamplingPolicy(rate=1.0),
        ).counters
        snapshot = counters.snapshot()
        assert set(snapshot) == set(PRODUCER_MEASURES)
        assert all(isinstance(value, int) for value in snapshot.values())


class TestRunContextProducerEventId:
    def test_producer_event_id_follows_final_content(self):
        """producer_event_id 由最终 content_sha256 派生：内容变化不同、
        重复编码相同、回退（省略扩展）回到基础内容身份。"""
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, "用户目前喜欢西瓜"),),
        )
        more_candidates = _snapshot(memory=(
            _memory_candidate(1_000_000, "用户目前喜欢西瓜", rank=0),
            _memory_candidate(2_000_000, "用户也喜欢樱桃", rank=1),
        ))
        common = dict(run_context_enabled=True)
        first = make_rc_service(**common)
        _capture(first, candidates=candidates, call_index=2)
        repeat = make_rc_service(**common)
        _capture(repeat, candidates=candidates, call_index=2)
        changed = make_rc_service(**common)
        _capture(changed, candidates=more_candidates, call_index=2)
        fallback = make_rc_service(run_context_enabled=False)
        _capture(fallback)
        left = first.queue.queued_items()[0].producer_event_id
        right = repeat.queue.queued_items()[0].producer_event_id
        changed_id = changed.queue.queued_items()[0].producer_event_id
        base_id = fallback.queue.queued_items()[0].producer_event_id
        assert left == right  # 重复编码：同内容同 ID
        assert left != changed_id  # 内容变化：ID 随最终 content 变化
        assert left != base_id  # 扩展参与哈希输入
        assert changed_id != base_id


# ---------------------------------------------------------------------------
# T10 S1.1：逐字节兼容矩阵
# ---------------------------------------------------------------------------


class TestByteCompatibility:
    """逐字节兼容（spec-261214 "评分契约与兼容性" / plan T10 S1.1）：
    旧快照加载后规范编码字节、哈希不变；新采集关闭时与旧基线相同；
    开启时允许扩展及派生哈希改变，剔除扩展后基础内容逐字节一致。"""

    def _legacy_content(self) -> dict:
        """旧格式（evaluation.snapshot.v1，无 run_context 键）基础内容。"""
        return {
            "schema_version": "evaluation.snapshot.v1",
            "query": "我最喜欢的水果是什么颜色",
            "answer": "你最喜欢的是西瓜，瓜瓤通常是红色",
            "chunks": [],
            "contexts": [],
            "tool_calls": [],
            "capture_completeness": {
                "evidence_drops": 0,
                "retrieval_count": 0,
                "tool_trace_count": 0,
            },
        }

    def _capture_baseline(self, **overrides) -> EvidenceSnapshot:
        """旧基线：开关关闭（主分支路径）的采集输出。"""
        service = make_rc_service(run_context_enabled=False)
        _capture(service, **overrides)
        items = service.queue.queued_items()
        assert len(items) == 1
        return items[0].snapshot

    def test_old_snapshot_load_reencodes_identical_bytes_and_hash(self):
        """直接加载旧快照再规范编码：字节与哈希均不变，不补默认值。"""
        content = self._legacy_content()
        first = EvidenceSnapshot(content=content, redaction_version="redact-v1")
        second = EvidenceSnapshot(content=content, redaction_version="redact-v1")
        assert first.canonical_bytes == canonical_json_bytes(content)
        assert second.canonical_bytes == first.canonical_bytes
        assert second.content_sha256 == first.content_sha256
        # 旧快照缺 run_context 键合法：读侧返回 None，不改写内容
        assert run_context_from_content(first.content) is None
        assert "run_context" not in dict(first.content)

    def test_switch_off_matches_legacy_baseline_bytes(self):
        """新采集关闭（默认）时快照字节与旧基线确定性一致。"""
        common = dict(
            query=self._legacy_content()["query"],
            final_answer=self._legacy_content()["answer"],
        )
        left = self._capture_baseline(**common)
        right = self._capture_baseline(**common)
        assert left.canonical_bytes == right.canonical_bytes
        assert left.content_sha256 == right.content_sha256

    def test_switch_on_extension_changes_hash_and_base_bytes_identical(self):
        """开启时扩展参与哈希（派生哈希改变）；剔除扩展后基础内容与
        旧基线逐字节一致。"""
        memory_text = "用户唯一最喜欢的水果是西瓜"
        candidates = _snapshot(
            memory=(_memory_candidate(1_000_000, memory_text),),
        )
        common = dict(
            candidates=candidates,
            call_index=2,
            query="我最喜欢的水果是什么颜色",
            final_answer="你最喜欢的是西瓜，瓜瓤通常是红色",
        )
        baseline = self._capture_baseline(
            query=common["query"], final_answer=common["final_answer"],
        )
        service = make_rc_service(run_context_enabled=True)
        _capture(service, **common)
        extended = service.queue.queued_items()[0].snapshot
        # 扩展参与快照规范编码与哈希：派生哈希改变
        assert "run_context" in extended.content
        assert extended.canonical_bytes != baseline.canonical_bytes
        assert extended.content_sha256 != baseline.content_sha256
        # 剔除扩展后基础内容逐字节一致
        stripped = {
            key: value
            for key, value in extended.content.items()
            if key != "run_context"
        }
        assert canonical_json_bytes(stripped) == baseline.canonical_bytes
        stripped_snapshot = EvidenceSnapshot(
            content=stripped, redaction_version="redact-v1",
        )
        assert stripped_snapshot.content_sha256 == baseline.content_sha256

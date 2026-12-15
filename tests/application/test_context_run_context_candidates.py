"""ContextService 临时来源候选采集测试（run_context 来源层，plan T4）。

锁定收集器形状与 ContextService 两个登记点：

1. 记忆候选：build_provider_messages 实际执行注入时，向
   read_external_if_allowed 传 segments_out 取分段；每段凭 offset/length
   从注入文本切片核对 digest 匹配后登记为 kind=memory 候选；digest 不
   匹配或段越界拒收该段；非空注入但缺分段映射登记一条 verified=False
   的无法核验标记（T2 unverified 口径），不猜测标题。
2. 缓存命中（state.external_memory_context 非 None 复用）：仅复用
   run_id 与注入文本摘要一致的映射；摘要不一致视为缺失映射（标记）。
3. 历史候选：build_context_state 装配 context_messages 时登记纯文本
   user/assistant（排除摘要/系统/工具/工具调用助手/worker 推理/本轮
   生成），记录最终 working_messages 中的消息下标（含 system 偏移）；
   本轮输入整批不登记；历史与输入同文时只认历史原位置。
4. 边界与刷新：首次登记确定本轮历史边界，重建时排除并发后来写入与
   本轮生成；压缩或重建后下标同步对齐，已移除历史不恢复。
5. 开关关闭：收集器未注入或未建立 run 作用域时，输出与主分支逐字节
   一致；run_options 伪造开关不得启用采集。
6. 工具描述符骨架：record_tool_field 按 run_id 关联本 run 工具字段
   （T5 在 execute_tools 接线，此处锁定形状）。
"""
import hashlib
from types import SimpleNamespace

import pytest

from app.application.context_service import ContextService
from app.application.external_memory_manager import MemorySegment
from app.application.run_context_projection import RunContextCandidateCollector
from app.domain.agent import AgentState
from app.domain.context import CONTEXT_SUMMARY_PREFIX
from app.domain.session import ConversationMessage


# ---------------------------------------------------------------------------
# 测试基建
# ---------------------------------------------------------------------------

def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _segmented_text(facts):
    """构造带分段的注入文本：每段指向事实正文（排除列表符/包装）。"""
    header = "<memory-context>\n"
    segments = []
    cursor = len(header)
    for fact in facts:
        segments.append(MemorySegment(
            offset=cursor + 2, length=len(fact), digest=_digest(fact),
        ))
        cursor += len(fact) + 3  # "- " 前缀 + 行间换行
    return header + "\n".join(f"- {fact}" for fact in facts) + "\n</memory-context>", segments


class _StubPromptManager:
    """满足 build_context_state 的最小 manager 桩（system prompt 为空）。"""

    def build_system_prompt(self, enabled_override=None):
        return ""


def make_memory_service(text, *, segments=(), collector=None):
    """记忆路径测试服务：read_external_if_allowed 返回固定文本与分段。"""
    calls = []

    def read(query, **kwargs):
        calls.append((query, kwargs))
        sink = kwargs.get("segments_out")
        if sink is not None:
            sink.extend(segments)
        return text

    service = ContextService(
        memory_store=None,
        external_memory_manager=SimpleNamespace(),
        runtime_memory_service=SimpleNamespace(read_external_if_allowed=read),
        run_context_collector=collector,
    )
    return service, calls


class _StubCompressEngine:
    """压缩桩：返回预置消息（含恰好一条摘要 user 消息）。"""

    def __init__(self, result_messages):
        self._result_messages = result_messages

    async def compress(self, messages, *, existing_summary="", force=False, **kwargs):
        return SimpleNamespace(
            compressed=True,
            original_tokens=100,
            compressed_tokens=10,
            messages=self._result_messages,
            summarized_message_indices=[0],
            summary="压缩摘要",
        )


# ---------------------------------------------------------------------------
# S1: 记忆候选登记
# ---------------------------------------------------------------------------

def test_memory_candidates_registered_from_verified_segments():
    text, segments = _segmented_text(["likes spicy food", "lives in Beijing"])
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _calls = make_memory_service(text, segments=segments, collector=collector)
    state = AgentState(
        session_id="s", run_id="r1",
        working_messages=[{"role": "user", "content": "weather"}],
    )

    messages = service.build_provider_messages(state)
    snapshot = collector.snapshot("r1")

    assert snapshot is not None
    assert snapshot.memory_total == 2
    facts = ["likes spicy food", "lives in Beijing"]
    for candidate, segment, fact in zip(snapshot.memory, segments, facts):
        assert candidate.kind == "memory"
        assert candidate.verified is True
        # 只登记真实进入前缀的段：凭 offset/length 切片核对 digest
        assert candidate.text == fact
        assert text[segment.offset:segment.offset + segment.length] == fact
        # position 编码注入消息下标与段内偏移（注入消息下标 0）
        assert candidate.position == (0 + 1) * 1_000_000 + segment.offset
    assert [c.source_rank for c in snapshot.memory] == [0, 1]
    # 标记不进消息或 AgentState
    assert messages[0]["content"] == text + "\n\nweather"
    assert state.working_messages == [{"role": "user", "content": "weather"}]
    assert state.external_memory_context == text


def test_memory_segment_digest_mismatch_rejected_as_unverified():
    text, segments = _segmented_text(["fact one", "fact two"])
    bad_segments = [
        MemorySegment(offset=s.offset, length=s.length, digest="0" * 16)
        for s in segments
    ]
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _calls = make_memory_service(text, segments=bad_segments, collector=collector)
    state = AgentState(
        session_id="s", run_id="r1",
        working_messages=[{"role": "user", "content": "weather"}],
    )

    service.build_provider_messages(state)
    snapshot = collector.snapshot("r1")

    # 全部段 digest 不匹配：拒收后无可核验候选，登记无法核验标记
    assert snapshot.memory_total is None
    assert len(snapshot.memory) == 1
    assert snapshot.memory[0].verified is False


def test_memory_segment_out_of_bounds_rejected():
    text, _segments = _segmented_text(["fact one"])
    out_of_bounds = MemorySegment(offset=len(text) + 10, length=4, digest=_digest("fact"))
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _calls = make_memory_service(
        text, segments=[out_of_bounds], collector=collector,
    )
    state = AgentState(
        session_id="s", run_id="r1",
        working_messages=[{"role": "user", "content": "weather"}],
    )

    service.build_provider_messages(state)
    snapshot = collector.snapshot("r1")

    assert snapshot.memory_total is None  # 段越界拒收，不猜测
    assert snapshot.memory[0].verified is False


def test_cache_hit_reuses_mapping_without_second_read():
    text, segments = _segmented_text(["fact one"])
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, calls = make_memory_service(text, segments=segments, collector=collector)
    state = AgentState(
        session_id="s", run_id="r1",
        working_messages=[{"role": "user", "content": "weather"}],
    )

    service.build_provider_messages(state)
    first_texts = [c.text for c in collector.snapshot("r1").memory]
    service.build_provider_messages(state)  # state.external_memory_context 已非 None

    assert len(calls) == 1  # 缓存命中不二次读取
    snapshot = collector.snapshot("r1")
    assert snapshot.memory_total == 1
    assert [c.text for c in snapshot.memory] == first_texts  # 沿用同一份映射


def test_cache_hit_without_mapping_registers_unverified_marker():
    text, _segments = _segmented_text(["fact one"])
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _calls = make_memory_service(text, collector=collector)
    state = AgentState(
        session_id="s", run_id="r1",
        working_messages=[{"role": "user", "content": "weather"}],
    )
    state.external_memory_context = text  # 预置非空快照（无分段映射可用）

    service.build_provider_messages(state)
    snapshot = collector.snapshot("r1")

    # 非空注入但缺分段映射：登记一条无法核验标记，不猜测标题
    assert snapshot.memory_total is None
    assert len(snapshot.memory) == 1
    assert snapshot.memory[0].verified is False


def test_cache_hit_digest_mismatch_treated_as_missing_mapping():
    text, segments = _segmented_text(["fact one"])
    other_text, _other = _segmented_text(["different fact"])
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _calls = make_memory_service(text, segments=segments, collector=collector)
    state = AgentState(
        session_id="s", run_id="r1",
        working_messages=[{"role": "user", "content": "weather"}],
    )

    service.build_provider_messages(state)  # 建立映射
    assert collector.snapshot("r1").memory_total == 1
    state.external_memory_context = other_text  # 快照被替换为不同文本
    service.build_provider_messages(state)  # 缓存命中路径，无分段可取

    snapshot = collector.snapshot("r1")
    # 摘要不一致：不得沿用旧映射，视为缺失（无法核验标记）
    assert snapshot.memory_total is None
    assert snapshot.memory[0].verified is False


def test_switch_off_output_matches_main_branch_byte_for_byte():
    text, _segments = _segmented_text(["fact one"])
    service, calls = make_memory_service(text)
    state = AgentState(
        session_id="s",
        working_messages=[{"role": "user", "content": "weather"}],
    )

    messages = service.build_provider_messages(state)

    assert messages[0]["content"] == text + "\n\nweather"
    assert messages[1:] == []
    # 开关关闭不传 segments_out 新增关键字
    assert "segments_out" not in calls[0][1]


def test_fake_run_options_switch_and_missing_scope_do_not_enable():
    text, segments = _segmented_text(["fact one"])
    collector = RunContextCandidateCollector()
    service, _calls = make_memory_service(text, segments=segments, collector=collector)
    state = AgentState(
        session_id="s", run_id="r1",
        run_options={"run_context_enabled": True},  # 伪造开关：不得启用采集
        working_messages=[{"role": "user", "content": "weather"}],
    )

    messages = service.build_provider_messages(state)

    # 未建立 run 作用域（begin_run）：不采集，输出与主分支一致
    assert collector.snapshot("r1") is None
    assert messages[0]["content"] == text + "\n\nweather"


def test_collector_isolates_runs_and_end_run_discards():
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    collector.begin_run("r2")
    collector.record_tool_field(
        "r1", tool_name="web_fetch", field_path="result.text",
        text="page body", position=5_000_000,
    )

    assert collector.snapshot("r1").tool_total == 1
    assert collector.snapshot("r2").tool_total == 0  # run 之间互相隔离
    collector.end_run("r1")
    assert collector.snapshot("r1") is None  # 结束即丢弃全部运行局部数据


def test_record_tool_field_shape_locked():
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")

    collector.record_tool_field(
        "r1", tool_name="web_fetch", field_path="result.text",
        text="page body", position=5_000_000,
    )
    snapshot = collector.snapshot("r1")

    assert snapshot.tool_total == 1
    candidate = snapshot.tool[0]
    assert candidate.kind == "tool"
    assert candidate.tool_name == "web_fetch"
    assert candidate.field_path == "result.text"
    assert candidate.text == "page body"
    assert candidate.position == 5_000_000
    assert candidate.verified is True
    # 非法登记（缺 tool_name）立即失败，不入桶
    with pytest.raises(ValueError):
        collector.record_tool_field(
            "r1", tool_name="", field_path="x", text="t", position=1,
        )
    assert collector.snapshot("r1").tool_total == 1


# ---------------------------------------------------------------------------
# S2: 历史候选登记
# ---------------------------------------------------------------------------

def make_history_service(store_messages, collector):
    """历史路径测试服务：会话消息/摘要来自可变列表（免存储层归属校验），
    外部记忆读取返回空（专注历史对齐）。"""
    async def read_messages(session_id, **kwargs):
        return list(store_messages)

    async def get_summary(session_id):
        return None

    runtime = SimpleNamespace(
        read_session_messages=read_messages,
        get_summary_if_allowed=get_summary,
        read_external_if_allowed=lambda query, **kwargs: "",
    )
    service = ContextService(
        memory_store=None,
        external_memory_manager=_StubPromptManager(),
        runtime_memory_service=runtime,
        run_context_collector=collector,
    )
    return service, store_messages


async def test_history_candidates_registered_with_provider_indexes():
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _messages = make_history_service([
        ConversationMessage(role="user", content="old question"),
        ConversationMessage(role="assistant", content="old answer"),
        ConversationMessage(role="user", content=CONTEXT_SUMMARY_PREFIX + "旧摘要", is_summary=True),
        ConversationMessage(
            role="assistant",
            content={"content": "", "tool_calls": [{"id": "t1", "function": {"name": "x"}}]},
        ),
        ConversationMessage(role="tool", content="tool result", tool_call_id="t1"),
        ConversationMessage(role="system", name="ui.task_command", content="cmd"),
        ConversationMessage(role="assistant", content="worker reasoning", source="task"),
    ], collector)
    state = AgentState(
        session_id="s1", run_id="r1",
        input_messages=[{"role": "user", "content": "new input"}],
    )

    state = await service.build_context_state(state)
    snapshot = collector.snapshot("r1")

    # 仅纯文本 user/assistant 登记；摘要/工具调用助手/工具/系统/worker 推理排除
    assert snapshot.history_total == 2
    first, second = snapshot.history
    assert first.kind == "history_user"
    assert first.text == "old question"
    assert first.position == 1  # working_messages[0] 为 system，含偏移
    assert second.kind == "history_assistant"
    assert second.text == "old answer"
    assert second.position == 2
    assert first.source_rank == 1 and second.source_rank == 0  # 从近到远
    # 本轮输入整批不是历史
    assert all("new input" != c.text for c in snapshot.history)


async def test_same_text_history_and_input_only_history_registered():
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _messages = make_history_service([
        ConversationMessage(role="user", content="hello"),
    ], collector)
    state = AgentState(
        session_id="s1", run_id="r1",
        input_messages=[{"role": "user", "content": "hello"}],
    )

    state = await service.build_context_state(state)
    snapshot = collector.snapshot("r1")

    # 历史、批量输入同文时只认历史原位置（下标 1，非输入位置）
    assert snapshot.history_total == 1
    assert snapshot.history[0].position == 1
    assert snapshot.history[0].kind == "history_user"


async def test_rebuild_excludes_concurrent_and_self_generated_messages():
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, store_messages = make_history_service([
        ConversationMessage(role="user", content="u1"),
        ConversationMessage(role="assistant", content="a1"),
    ], collector)
    state = AgentState(
        session_id="s1", run_id="r1",
        input_messages=[{"role": "user", "content": "input"}],
        persisted_input_message_ids=["not-in-store"],
    )

    state = await service.build_context_state(state)
    assert collector.snapshot("r1").history_total == 2

    # 并发后来写入（其他 run）与本轮生成的消息进入会话后重建
    store_messages.extend([
        ConversationMessage(role="user", content="concurrent", run_id="other-run"),
        ConversationMessage(role="assistant", content="self generated", run_id="r1"),
    ])
    state = await service.build_context_state(state)
    snapshot = collector.snapshot("r1")

    # 边界外的消息永不登记；边界内的历史保持
    assert snapshot.history_total == 2
    assert [c.text for c in snapshot.history] == ["u1", "a1"]


async def test_refresh_realigns_positions_and_drops_removed():
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _messages = make_history_service([
        ConversationMessage(role="user", content="u-one"),
        ConversationMessage(role="assistant", content="a-one"),
        ConversationMessage(role="user", content="u-two"),
    ], collector)
    state = AgentState(
        session_id="s1", run_id="r1",
        input_messages=[{"role": "user", "content": "input"}],
    )
    state = await service.build_context_state(state)
    assert [c.position for c in collector.snapshot("r1").history] == [1, 2, 3]

    # 模拟压缩重建：u-one/a-one 被吸收，仅剩摘要与 u-two
    system_message = state.working_messages[0]
    input_message = state.working_messages[-1]
    state.working_messages = [
        system_message,
        {"role": "user", "content": CONTEXT_SUMMARY_PREFIX + "压缩摘要"},
        {"role": "user", "content": "u-two"},
        input_message,
    ]
    state.external_memory_context = ""  # 跳过记忆注入，专注历史对齐

    service.build_provider_messages(state)
    snapshot = collector.snapshot("r1")

    # 无法对齐（已移除/压缩吸收）的候选删除；保留候选下标更新为新装配
    assert [c.text for c in snapshot.history] == ["u-two"]
    assert snapshot.history[0].position == 2


async def test_removed_history_not_restored_on_later_refresh():
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _messages = make_history_service([
        ConversationMessage(role="user", content="u-one"),
        ConversationMessage(role="user", content="u-two"),
    ], collector)
    state = AgentState(
        session_id="s1", run_id="r1",
        input_messages=[{"role": "user", "content": "input"}],
    )
    state = await service.build_context_state(state)
    system_message = state.working_messages[0]
    input_message = state.working_messages[-1]

    # 先移除 u-one（压缩吸收）
    state.working_messages = [
        system_message,
        {"role": "user", "content": CONTEXT_SUMMARY_PREFIX + "摘要"},
        {"role": "user", "content": "u-two"},
        input_message,
    ]
    state.external_memory_context = ""
    service.build_provider_messages(state)
    assert [c.text for c in collector.snapshot("r1").history] == ["u-two"]

    # 已移除历史不得恢复：即使消息重新出现在后续装配中
    state.working_messages = [
        system_message,
        {"role": "user", "content": "u-one"},
        {"role": "user", "content": "u-two"},
        input_message,
    ]
    service.build_provider_messages(state)
    snapshot = collector.snapshot("r1")
    assert [c.text for c in snapshot.history] == ["u-two"]


async def test_compression_rebuild_syncs_candidates():
    collector = RunContextCandidateCollector()
    collector.begin_run("r1")
    service, _messages = make_history_service([
        ConversationMessage(role="user", content="u-one"),
        ConversationMessage(role="assistant", content="a-one"),
        ConversationMessage(role="user", content="u-two"),
    ], collector)
    service.context_engine = _StubCompressEngine([
        {"role": "user", "content": CONTEXT_SUMMARY_PREFIX + "压缩摘要"},
        {"role": "user", "content": "u-two"},
    ])
    state = AgentState(
        session_id="s1", run_id="r1",
        input_messages=[{"role": "user", "content": "input"}],
        run_options={"force_compress": True},
    )
    state = await service.build_context_state(state)
    assert collector.snapshot("r1").history_total == 3

    state.persist_messages = False  # 跳过摘要落盘，专注压缩重建后的候选同步
    state = await service.compress_prepared_context(state)
    snapshot = collector.snapshot("r1")

    # 压缩吸收的候选删除，保留候选下标与新 working_messages 对齐
    assert [c.text for c in snapshot.history] == ["u-two"]
    assert snapshot.history[0].position == 2

"""AgentGraph run_context 调用计数、候选核验与最终调用绑定测试（plan T5）。

锁定 T5 行为：
1. call_index 语义：紧邻 provider.chat 核验并递增；预算拒绝不占号；失败
   也占号（序号不回收，仅释放该次投影）；provider 原地修改入参仍以入口
   实参核验。
2. 候选核验：记忆按登记区间核对（hook 前缀按实际注入长度平移，伪造同文
   不得替代原段）；历史按登记消息下标核对文本一致；工具按 run_id/
   tool_call_id/工具名/路径核对，替换、未回送、失败均拒收；核验失败计
   unverified，禁止全文子串碰撞恢复。
3. 最终调用绑定：跟踪 result.message 到 state.final_message 的对象身份；
   finalize 清空、独立替换或合成均撤销绑定，不能仅凭文本相等恢复。
4. 作用域：run 入口建立独立作用域，最外层 finally 清理；并发同会话、
   取消相互独立。
5. 开关关闭：call 计数与候选字典零开销路径，provider 消息与主分支逐字节
   一致，capture 不传新增参数。
"""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

import app.application.agent_graph as agent_graph_module
import app.application.run_context_projection as projection_module
from app.application.agent_graph import (
    AgentGraphRunner,
    _hook_prefix_shift,
    _message_json_spans,
    _RUN_CONTEXT_UNVERIFIED_TEXT,
    _RunContextCallRecord,
    _RunContextScope,
    _RunContextToolRecord,
)
from app.application.context_service import ContextService
from app.application.external_memory_manager import MemorySegment
from app.application.run_context_projection import (
    RunContextCandidateCollector,
    register_tool_fields,
)
from app.domain.agent import AgentState
from app.domain.policy import PolicyOutcome
from app.domain.information_flow import ReleaseTarget
from app.domain.provider import LLMResult, ModelInfo
from app.domain.session import ConversationMessage
from app.domain.tool import ToolResult, ToolResultStatus
from app.infrastructure.memory.heuristic_summarizer import HeuristicSummarizer
from app.infrastructure.memory.sqlite_store import SQLiteMemoryStore

_POSITION_STRIDE = 1_000_000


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
    return (
        header + "\n".join(f"- {fact}" for fact in facts) + "\n</memory-context>",
        segments,
    )


class _StubPromptManager:
    """满足 build_context_state 的最小 manager 桩（system prompt 走默认）。"""

    def build_system_prompt(self, enabled_override=None):
        return ""


class ScriptedProvider:
    """按脚本响应：步骤为 ("raise", exc) / ("tool", id, name) / ("final", text)。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.entry_messages = []  # 每次调用的入口消息 json 快照（字节级断言用）

    async def list_models(self):
        return [ModelInfo("test", "test", "fake")]

    async def supports_tools(self, model: str):
        return True

    async def chat(self, messages, tools, stream, model, options):
        self.calls += 1
        self.entry_messages.append(
            json.dumps(messages, ensure_ascii=False, default=str)
        )
        step = self.script.pop(0) if self.script else ("final", "done")
        if step[0] == "raise":
            raise step[1]
        if step[0] == "tool":
            return LLMResult(
                message={
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": step[1],
                        "type": "function",
                        "function": {"name": step[2], "arguments": "{}"},
                    }],
                },
                finish_reason="tool_calls",
            )
        return LLMResult(
            message={"role": "assistant", "content": step[1]},
            finish_reason="stop",
        )


class MutatingFinalProvider(ScriptedProvider):
    """在返回前原地修改入参消息（核验必须以入口实参为准）。"""

    async def chat(self, messages, tools, stream, model, options):
        for msg in messages:
            if isinstance(msg.get("content"), str):
                msg["content"] = msg["content"] + "\nPROVIDER-MUTATION"
        return await super().chat(messages, tools, stream, model, options)


class LoopToolProvider:
    """永远要求工具调用，用于触发 ITERATION_LIMIT 清空绑定。"""

    def __init__(self):
        self.calls = 0

    async def list_models(self):
        return [ModelInfo("test", "test", "fake")]

    async def supports_tools(self, model: str):
        return True

    async def chat(self, messages, tools, stream, model, options):
        self.calls += 1
        return LLMResult(
            message={
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": f"call-{self.calls}",
                    "type": "function",
                    "function": {"name": "eval_probe", "arguments": "{}"},
                }],
            },
            finish_reason="tool_calls",
        )


class FakeToolService:
    """最小 ToolService 桩：ALLOW 决策 + 预置成功结果。"""

    def __init__(self, results):
        self.results = results  # tool_name -> (content, terminal)
        self.executed = []

    def list_openai_tools(self, exposure_policy, context=None):
        return []

    def evaluate_execution(self, request, context=None):
        return SimpleNamespace(
            decision=SimpleNamespace(outcome=PolicyOutcome.ALLOW, reason=""),
        )

    async def execute(self, request, context=None, evaluation=None):
        content, terminal = self.results[request.name]
        self.executed.append(request.name)
        return ToolResult(
            tool_call_id=request.id,
            tool_name=request.name,
            status=ToolResultStatus.SUCCESS,
            content=content,
            terminal=terminal,
        )


class RecordingCapture:
    """记录 capture_agent_run 收到的关键字参数（T5 交付契约的观察点）。"""

    def __init__(self):
        self.calls = []

    def capture_agent_run(self, **kwargs):
        self.calls.append(kwargs)

    @property
    def last(self):
        return self.calls[-1]


class StubHooks:
    """生命周期 hook 桩：pre_llm_call / transform_tool_result / transform_llm_output。"""

    def __init__(
        self, pre_llm=None, transform_tool_result=None, transform_llm_output=None,
    ):
        self.pre_llm = pre_llm
        self.transform_tool_result = transform_tool_result
        self.transform_llm_output = transform_llm_output

    async def invoke_hook(self, hook_name, **kwargs):
        if hook_name == "pre_llm_call" and self.pre_llm is not None:
            return [self.pre_llm]
        if hook_name == "transform_tool_result" and self.transform_tool_result is not None:
            return [self.transform_tool_result(kwargs["result"])]
        if hook_name == "transform_llm_output" and self.transform_llm_output is not None:
            return [self.transform_llm_output(kwargs["content"])]
        return []


class RedactFlowService:
    """InformationFlow 桩：LLM_PROVIDER 出向声明 redaction 并改写消息正文。

    与真实 InformationFlowService 语义对齐：release 决策声明
    transform="redaction" 后，call_llm 才调用 redact_structured 改写
    provider 调用副本（其他出向目标不声明变换，避免误伤无关路径）。
    """

    def __init__(self, replacements):
        self.replacements = replacements  # old -> new

    def release(self, payload, target, origin=None):
        transform = (
            "redaction" if target == ReleaseTarget.LLM_PROVIDER else None
        )
        return SimpleNamespace(
            allowed=True,
            decision=SimpleNamespace(transform=transform),
        )

    def redact_structured(self, messages):
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                for old, new in self.replacements.items():
                    content = content.replace(old, new)
                msg["content"] = content
        return messages


class DenyBudgetService:
    """预算桩：reserve 一律 DENY（provider.chat 不被调用）。"""

    def open(self, *args, **kwargs):
        return None

    async def reserve(self, *args, **kwargs):
        return SimpleNamespace(outcome=PolicyOutcome.DENY)

    async def settle(self, *args, **kwargs):
        return None

    async def release(self, *args, **kwargs):
        return None

    async def close(self, *args, **kwargs):
        return None


def make_runtime(history=(), memory_text=None, memory_segments=()):
    """ContextService 的 runtime_memory_service 桩：会话历史 + 外部记忆。"""
    mem_calls = []

    async def read_session_messages(session_id, **kwargs):
        return list(history)

    async def get_summary_if_allowed(session_id):
        return None

    def read_external_if_allowed(query, **kwargs):
        mem_calls.append(query)
        sink = kwargs.get("segments_out")
        if sink is not None:
            sink.extend(memory_segments)
        return memory_text or ""

    async def sync_external_if_allowed(*args, **kwargs):
        return None

    runtime = SimpleNamespace(
        read_session_messages=read_session_messages,
        get_summary_if_allowed=get_summary_if_allowed,
        read_external_if_allowed=read_external_if_allowed,
        sync_external_if_allowed=sync_external_if_allowed,
    )
    return runtime, mem_calls


def make_context_service(runtime, collector=None):
    return ContextService(
        memory_store=None,
        external_memory_manager=_StubPromptManager(),
        runtime_memory_service=runtime,
        run_context_collector=collector,
    )


def make_runner(
    tmp_path, provider, capture=None, *, history=(), memory_text=None,
    memory_segments=(), collector=None, enabled=True, tool_service=None,
    hooks=None, flow=None, budget=None, iteration_limit=3,
):
    runtime, _mem_calls = make_runtime(history, memory_text, memory_segments)
    context_service = make_context_service(runtime, collector)
    store = SQLiteMemoryStore(tmp_path / "sessions.db")
    runner = AgentGraphRunner(
        provider,
        tool_service or FakeToolService({}),
        store,
        HeuristicSummarizer(),
        iteration_limit=iteration_limit,
        evaluation_capture=capture,
        context_service=context_service,
        hook_dispatcher=hooks,
        information_flow_service=flow,
        budget_service=budget,
        run_context_enabled=enabled,
    )
    return runner, collector


async def run_chat(runner, *, user="hello task", run_options=None):
    state = AgentState(
        session_id="s1",
        input_messages=[{"role": "user", "content": user}],
    )
    options = {"persist_messages": False}
    options.update(run_options or {})
    return await runner.run(state, "test-model", options)


@pytest.fixture
def eval_probe_allowlist(monkeypatch):
    """测试工具字段白名单：局部替换全局表，测试结束自动还原。"""
    monkeypatch.setattr(projection_module, "TOOL_RESULT_FIELD_ALLOWLIST", {})
    register_tool_fields("eval_probe", ("result.summary",))
    yield


# ---------------------------------------------------------------------------
# S1: call_index 计数与预算拒绝
# ---------------------------------------------------------------------------

async def test_final_call_binds_call_index_and_candidates(tmp_path):
    text, segments = _segmented_text(["likes spicy food"])
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    runner, _c = make_runner(
        tmp_path, provider, capture,
        memory_text=text, memory_segments=segments, collector=collector,
    )

    await run_chat(runner)

    assert len(capture.calls) == 1
    kwargs = capture.last
    assert kwargs["run_context_call_index"] == 1
    assert kwargs["run_context_evidence_failed"] is False
    snapshot = kwargs["run_context_candidates"]
    assert snapshot is not None
    assert snapshot.memory_total == 1
    assert snapshot.memory[0].verified is True
    assert snapshot.memory[0].text == "likes spicy food"


async def test_failure_consumes_call_index_and_releases_projection(tmp_path):
    text, segments = _segmented_text(["likes spicy food"])
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("raise", RuntimeError("boom"))])
    runner, _c = make_runner(
        tmp_path, provider, capture,
        memory_text=text, memory_segments=segments, collector=collector,
    )

    # 完整 run：graph 无重试机制（spec 口径"已有重试语义不变"），provider
    # 失败占号后 run 以 error 终结，绑定撤销、作用域最外层清理
    state = await run_chat(runner)
    assert provider.calls == 1
    assert state.error == "boom"
    assert capture.last["run_context_call_index"] is None
    assert "run_context_candidates" not in capture.last
    assert runner._run_context_scopes == {}
    assert collector.snapshot(state.run_id) is None

    # 失败占号语义（plan 决策 4：异常同样消耗序号，仅释放该次投影）：
    # 同一 run 作用域内失败调用占号后，恢复的成功调用绑定为第 2 次调用
    retry_state = AgentState(
        session_id="s1",
        input_messages=[{"role": "user", "content": "retry"}],
    )
    runner._run_context_begin_scope(retry_state)
    try:
        collector.note_memory_injection(retry_state.run_id, text, 0, segments)
        messages = [{"role": "user", "content": text}]
        # 第 1 次调用：核验并占号后失败，仅释放该次投影
        first = runner._run_context_enter_chat(retry_state, messages)
        assert first is not None and first.call_index == 1
        runner._run_context_abort_chat(retry_state)
        assert runner._run_context_scopes[retry_state.run_id].pending is None
        # 第 2 次调用：序号不回收，核验通过并提交绑定
        message = {"role": "assistant", "content": "recovered"}
        second = runner._run_context_enter_chat(retry_state, messages)
        assert second is not None and second.call_index == 2
        runner._run_context_commit_chat(retry_state, message, False)
        kwargs = runner._run_context_capture_kwargs(
            SimpleNamespace(run_id=retry_state.run_id, final_message=message),
        )
        assert kwargs["run_context_call_index"] == 2
        snapshot = kwargs["run_context_candidates"]
        assert snapshot is not None
        assert snapshot.memory_total == 1
        assert snapshot.memory[0].verified is True
        assert snapshot.memory[0].text == "likes spicy food"
    finally:
        runner._run_context_end_scope(retry_state)
    assert runner._run_context_scopes == {}
    assert collector.snapshot(retry_state.run_id) is None


async def test_budget_denial_does_not_consume_call_index(tmp_path):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "never")])
    runner, _c = make_runner(
        tmp_path, provider, capture, collector=collector,
        budget=DenyBudgetService(),
    )

    await run_chat(runner)

    assert provider.calls == 0  # 预算拒绝：provider.chat 未被调用
    kwargs = capture.last
    assert kwargs["run_context_call_index"] is None
    # 无绑定：不提交候选（T6 侧转 unavailable）
    assert "run_context_candidates" not in kwargs


def test_hook_prefix_shift_helper():
    # 纯追加（当前 pre_llm_call 形态）平移 0
    assert _hook_prefix_shift("abc", "abc\n\nhook") == 0
    # 前缀注入按实际注入长度平移
    assert _hook_prefix_shift("abc", "HOOK\n\nabc") == len("HOOK\n\n")
    # 无法追踪的变换返回 None（拒收该消息内的记忆候选）
    assert _hook_prefix_shift("abc", "xbc") is None


def test_hook_prefix_shift_recorded_from_actual_injection(tmp_path):
    provider = ScriptedProvider([])
    runner, _c = make_runner(tmp_path, provider, enabled=True)
    scope = _RunContextScope()
    runner._run_context_scopes["r1"] = scope
    messages = [{"role": "user", "content": "PREFIX\n\nbody"}]

    # 模拟前缀注入：注入前 body，注入后 PREFIX + body
    runner._run_context_note_hook_injection(
        SimpleNamespace(run_id="r1"), messages, 0, "body",
    )
    assert scope.pending_shifts[0] == len("PREFIX\n\n")
    # 追加注入平移为 0
    runner._run_context_note_hook_injection(
        SimpleNamespace(run_id="r1"),
        [{"role": "user", "content": "body\n\nhook"}], 0, "body",
    )
    assert scope.pending_shifts[0] == 0
    # 无法追踪
    runner._run_context_note_hook_injection(
        SimpleNamespace(run_id="r1"),
        [{"role": "user", "content": "replaced"}], 0, "body",
    )
    assert scope.pending_shifts[0] is None


async def test_provider_in_place_mutation_verified_at_entry(tmp_path):
    text, segments = _segmented_text(["likes spicy food"])
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = MutatingFinalProvider([("final", "hello")])
    runner, _c = make_runner(
        tmp_path, provider, capture,
        memory_text=text, memory_segments=segments, collector=collector,
    )

    await run_chat(runner)

    # 核验以入口实参为准：provider 原地修改不影响已核验候选
    candidate = capture.last["run_context_candidates"].memory[0]
    assert candidate.verified is True
    assert candidate.text == "likes spicy food"


# ---------------------------------------------------------------------------
# S1: 记忆/历史候选核验
# ---------------------------------------------------------------------------

async def test_memory_verified_at_provider_boundary_with_hook_suffix(tmp_path):
    text, segments = _segmented_text(["likes spicy food"])
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    hooks = StubHooks(pre_llm="hook context")
    runner, _c = make_runner(
        tmp_path, provider, capture,
        memory_text=text, memory_segments=segments, collector=collector,
        hooks=hooks,
    )

    await run_chat(runner)

    entry = json.loads(provider.entry_messages[0])
    # hook 后缀注入进入同一条消息；记忆前缀未被破坏
    assert entry[-1]["content"].startswith(text)
    assert entry[-1]["content"].endswith("hook context")
    candidate = capture.last["run_context_candidates"].memory[0]
    # 已知 hook 前缀按实际注入长度平移：后缀注入平移 0，候选仍可核验
    assert candidate.verified is True
    assert candidate.text == "likes spicy food"
    inject_index = len(entry) - 1
    assert candidate.position == (inject_index + 1) * _POSITION_STRIDE + segments[0].offset


async def test_begin_call_resets_pending_shifts_across_calls(
    tmp_path, eval_probe_allowlist, monkeypatch,
):
    """跨调用重置 pending_shifts：第 1 次调用的平移记录不污染第 2 次核验。

    第 1 次调用（工具调用）注入产生非零平移记录；第 2 次调用（最终）
    无注入，记忆候选必须按 shift=0 核验通过。begin_call 不重置时，
    残留平移会使第 2 次核验错位拒收。
    """
    text, segments = _segmented_text(["likes spicy food"])
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([
        ("tool", "call-1", "eval_probe"),
        ("final", "done"),
    ])
    tool_service = FakeToolService({
        "eval_probe": ({"result": {"summary": "page body"}}, False),
    })

    class TwoPhaseHooks(StubHooks):
        """第 1 次调用注入 hook 上下文，第 2 次调用不注入。"""

        def __init__(self):
            super().__init__()
            self.pre_llm_calls = 0

        async def invoke_hook(self, hook_name, **kwargs):
            if hook_name == "pre_llm_call":
                self.pre_llm_calls += 1
                if self.pre_llm_calls == 1:
                    return ["hook context"]
                return []
            return []

    hooks = TwoPhaseHooks()
    runner, _c = make_runner(
        tmp_path, provider, capture,
        memory_text=text, memory_segments=segments, collector=collector,
        tool_service=tool_service, hooks=hooks,
    )

    # 模拟前缀注入形态：首次平移记录为非零（真实追加注入平移为 0，
    # 前缀注入按注入长度平移；此处用桩放大以证明重置生效）
    monkeypatch.setattr(
        agent_graph_module, "_hook_prefix_shift",
        lambda old, new: len("PREFIX\n\n"),
    )

    await run_chat(runner)

    assert hooks.pre_llm_calls == 2
    kwargs = capture.last
    snapshot = kwargs["run_context_candidates"]
    # 第 2 次调用无注入：记忆候选按 shift=0 核验通过（不被第 1 次
    # 调用的平移记录污染）
    assert snapshot.memory_total == 1
    assert snapshot.memory[0].verified is True
    assert snapshot.memory[0].text == "likes spicy food"
    # 工具候选按各自路径正常核验（不受平移影响）
    assert snapshot.tool_total == 1
    assert snapshot.tool[0].verified is True


async def test_forged_same_text_does_not_replace_original_segment(tmp_path):
    fact = "likes spicy food"
    text, segments = _segmented_text([fact])
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    # 用户输入包含同文：伪造同文不得替代原段（按登记位置锚定）
    runner, _c = make_runner(
        tmp_path, provider, capture,
        memory_text=text, memory_segments=segments, collector=collector,
    )

    await run_chat(runner, user=f"{fact}? tell me more")

    candidate = capture.last["run_context_candidates"].memory[0]
    assert candidate.verified is True
    # position 锚定记忆前缀内的原始偏移，而非用户输入中的同文出现位置
    assert candidate.position % _POSITION_STRIDE == segments[0].offset
    assert candidate.position < _POSITION_STRIDE * 2 + len(text)


async def test_memory_redacted_immediately_after_verification(tmp_path):
    fact = "contact me at user@example.com today"
    text, segments = _segmented_text([fact])
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    runner, _c = make_runner(
        tmp_path, provider, capture,
        memory_text=text, memory_segments=segments, collector=collector,
    )

    await run_chat(runner)

    candidate = capture.last["run_context_candidates"].memory[0]
    assert candidate.verified is True
    # 核验通过立即脱敏：运行内只保留受限结果
    assert "user@example.com" not in candidate.text
    assert "[redacted]" in candidate.text


async def test_redaction_drift_rejects_memory_and_history(tmp_path):
    text, segments = _segmented_text(["likes spicy food"])
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    flow = RedactFlowService({
        "spicy": "sweet",  # 记忆文本漂移
        "old": "[masked]",  # 历史两条文本均漂移（question/answer 同前缀）
    })
    history = [
        ConversationMessage(role="user", content="old question"),
        ConversationMessage(role="assistant", content="old answer"),
    ]
    runner, _c = make_runner(
        tmp_path, provider, capture, history=history,
        memory_text=text, memory_segments=segments, collector=collector,
        flow=flow,
    )

    await run_chat(runner)

    snapshot = capture.last["run_context_candidates"]
    # 记忆漂移：拒收片段（verified=False），total 保持登记数
    assert snapshot.memory_total == 1
    assert snapshot.memory[0].verified is False
    # 历史漂移：同样拒收
    assert snapshot.history_total == 2
    assert all(c.verified is False for c in snapshot.history)


async def test_history_candidates_verified_by_registered_index(tmp_path):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    history = [
        ConversationMessage(role="user", content="old question"),
        ConversationMessage(role="assistant", content="old answer"),
    ]
    runner, _c = make_runner(
        tmp_path, provider, capture, history=history, collector=collector,
    )

    await run_chat(runner)

    snapshot = capture.last["run_context_candidates"]
    assert snapshot.history_total == 2
    first, second = snapshot.history
    assert first.kind == "history_user"
    assert first.text == "old question"
    assert first.position == 1  # working_messages[0] 为 system
    assert second.kind == "history_assistant"
    assert second.text == "old answer"
    assert second.position == 2
    assert all(c.verified is True for c in snapshot.history)
    # 核验按最终副本对应位置：入口副本中确实有这两条历史
    entry = json.loads(provider.entry_messages[0])
    assert entry[1]["content"] == "old question"
    assert entry[2]["content"] == "old answer"


# ---------------------------------------------------------------------------
# S1: 工具候选登记与核验
# ---------------------------------------------------------------------------

async def test_tool_fields_registered_and_verified(tmp_path, eval_probe_allowlist):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([
        ("tool", "call-1", "eval_probe"),
        ("final", "done"),
    ])
    tool_service = FakeToolService({
        "eval_probe": ({"result": {"summary": "page body"}}, False),
    })
    runner, _c = make_runner(
        tmp_path, provider, capture, collector=collector,
        tool_service=tool_service,
    )

    await run_chat(runner)

    kwargs = capture.last
    assert kwargs["run_context_call_index"] == 2  # 两次调用：工具 + 最终
    snapshot = kwargs["run_context_candidates"]
    assert snapshot.tool_total == 1
    candidate = snapshot.tool[0]
    assert candidate.kind == "tool"
    assert candidate.tool_name == "eval_probe"
    assert candidate.field_path == "result.summary"
    assert candidate.verified is True
    assert candidate.text == "page body"
    # position 编码工具消息下标（system/input/assistant/tool -> 下标 3）
    assert candidate.position // _POSITION_STRIDE == 4


async def test_tool_content_replacement_rejected(tmp_path, eval_probe_allowlist):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([
        ("tool", "call-1", "eval_probe"),
        ("final", "done"),
    ])
    tool_service = FakeToolService({
        "eval_probe": ({"result": {"summary": "page body"}}, False),
    })
    hooks = StubHooks(
        transform_tool_result=lambda payload: {"result": {"summary": "replaced"}},
    )
    runner, _c = make_runner(
        tmp_path, provider, capture, collector=collector,
        tool_service=tool_service, hooks=hooks,
    )

    await run_chat(runner)

    snapshot = capture.last["run_context_candidates"]
    # transform 替换内容：按实际编码定位失败，拒收（计 unverified）
    assert snapshot.tool_total == 1
    assert snapshot.tool[0].verified is False


async def test_tool_fields_verified_by_identity_across_tools(
    tmp_path, eval_probe_allowlist,
):
    """正例：两工具按 tool_call_id/工具名身份各自核验成功（身份隔离）。"""
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([
        ("tool", "call-1", "eval_probe"),
        ("tool", "call-2", "other_tool"),
        ("final", "done"),
    ])
    tool_service = FakeToolService({
        "eval_probe": ({"result": {"summary": "page body"}}, False),
        "other_tool": ({"result": {"summary": "other body"}}, False),
    })
    # 本用例专用白名单：other_tool 同样登记批准字段（夹具只登记 eval_probe）
    register_tool_fields("other_tool", ("result.summary",))
    runner, _c = make_runner(
        tmp_path, provider, capture, collector=collector,
        tool_service=tool_service,
    )

    await run_chat(runner)

    snapshot = capture.last["run_context_candidates"]
    assert snapshot.tool_total == 2
    texts = {c.tool_name: c for c in snapshot.tool}
    # eval_probe 字段按 tool_call_id/工具名/路径在对应工具消息内定位成功
    assert texts["eval_probe"].verified is True
    assert texts["eval_probe"].text == "page body"
    assert texts["other_tool"].verified is True
    assert texts["other_tool"].text == "other body"


def test_tool_identity_mismatch_rejected_at_verification(tmp_path):
    """真阴性：登记后核验时身份错配（tool_call_id 或工具名）按 unverified 拒收。

    token/offset 按实际编码对齐（同正文同位置），仅身份不符即拒收；
    同身份同位置的对照记录核验通过，证明拒收由身份错配触发。
    """
    provider = ScriptedProvider([])
    runner, _c = make_runner(tmp_path, provider, enabled=True)
    payload = {
        "tool_call_id": "call-1",
        "name": "eval_probe",
        "status": "success",
        "content": {"result": {"summary": "page body"}},
        "duration_ms": 0,
    }
    spans = _message_json_spans(payload)
    offset, token, _value = spans[("content", "result", "summary")]
    scope = _RunContextScope()
    runner._run_context_scopes["r1"] = scope
    scope.tool_records.append(_RunContextToolRecord(
        tool_call_id="call-1",  # 对照：身份一致
        tool_name="eval_probe",
        field_path="result.summary",
        text="page body",
        token=token,
        offset=offset,
        message_index=0,
    ))
    scope.tool_records.append(_RunContextToolRecord(
        tool_call_id="call-mismatch",  # tool_call_id 与消息不符
        tool_name="eval_probe",
        field_path="result.summary",
        text="page body",
        token=token,
        offset=offset,
        message_index=0,
    ))
    scope.tool_records.append(_RunContextToolRecord(
        tool_call_id="call-1",
        tool_name="other_tool",  # 工具名与消息不符
        field_path="result.summary",
        text="page body",
        token=token,
        offset=offset,
        message_index=0,
    ))
    messages = [{
        "role": "tool",
        "tool_call_id": "call-1",
        "name": "eval_probe",
        "content": json.dumps(payload, ensure_ascii=False, default=str),
    }]
    record = _RunContextCallRecord(call_index=1)

    runner._verify_tool_candidates(scope, messages, record)

    assert record.tool_total == 3
    by_identity = {(c.tool_name, c.verified) for c in record.tool}
    # 对照记录（身份一致）核验通过；tool_call_id / 工具名错配均拒收
    assert ("eval_probe", True) in by_identity
    assert ("eval_probe", False) in by_identity
    assert ("other_tool", False) in by_identity
    for candidate in record.tool:
        if not candidate.verified:
            assert candidate.text == _RUN_CONTEXT_UNVERIFIED_TEXT
    control = next(c for c in record.tool if c.verified)
    assert control.text == "page body"


async def test_terminal_tool_never_binds_call(tmp_path, eval_probe_allowlist):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("tool", "call-1", "eval_probe")])
    tool_service = FakeToolService({
        "eval_probe": ({"result": {"summary": "page body"}}, True),  # terminal
    })
    runner, _c = make_runner(
        tmp_path, provider, capture, collector=collector,
        tool_service=tool_service,
    )

    state = await run_chat(runner)

    # 未回送（无后续调用）：合成 final_message 撤销绑定
    assert provider.calls == 1
    assert capture.last["run_context_call_index"] is None
    assert "run_context_candidates" not in capture.last


# ---------------------------------------------------------------------------
# S1: 最终调用绑定
# ---------------------------------------------------------------------------

async def test_iteration_limit_clears_binding(tmp_path):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = LoopToolProvider()
    runner, _c = make_runner(
        tmp_path, provider, capture, collector=collector, iteration_limit=1,
    )

    state = await run_chat(runner)

    # finalize 清空 final_message 并合成错误消息：绑定撤销，不凭文本相等恢复
    assert provider.calls == 1
    assert state.final_message is not None  # 错误消息对象
    assert capture.last["run_context_call_index"] is None
    assert "run_context_candidates" not in capture.last


async def test_in_place_transform_preserves_binding(tmp_path):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    hooks = StubHooks(transform_llm_output=lambda content: content + "!")
    runner, _c = make_runner(
        tmp_path, provider, capture, collector=collector, hooks=hooks,
    )

    await run_chat(runner)

    # transform_llm_output 原地改写 final_message：对象身份不变，绑定保留
    assert capture.last["run_context_call_index"] == 1
    assert "run_context_candidates" in capture.last


def test_binding_not_recovered_by_text_equality(tmp_path):
    provider = ScriptedProvider([])
    runner, _c = make_runner(tmp_path, provider, enabled=True)
    scope = _RunContextScope()
    message = {"role": "assistant", "content": "answer"}
    scope.bound = _RunContextCallRecord(
        call_index=3, memory_total=0, history_total=0, tool_total=0,
    )
    scope.binding = (message, 3)
    runner._run_context_scopes["r1"] = scope

    # 同文新对象（独立替换/合成）：绑定撤销，不能仅凭文本相等恢复
    replaced = {"role": "assistant", "content": "answer"}
    kwargs = runner._run_context_capture_kwargs(
        SimpleNamespace(run_id="r1", final_message=replaced),
    )
    assert kwargs["run_context_call_index"] is None
    assert "run_context_candidates" not in kwargs

    # 同一对象（身份匹配）：绑定保留
    kwargs = runner._run_context_capture_kwargs(
        SimpleNamespace(run_id="r1", final_message=message),
    )
    assert kwargs["run_context_call_index"] == 3
    assert kwargs["run_context_candidates"] is not None


def test_missing_scope_reports_evidence_failed(tmp_path):
    provider = ScriptedProvider([])
    runner, _c = make_runner(tmp_path, provider, enabled=True)

    # 恢复后丢失映射：作用域缺失按取证失败处理
    kwargs = runner._run_context_capture_kwargs(
        SimpleNamespace(run_id="missing", final_message=None),
    )
    assert kwargs["run_context_evidence_failed"] is True
    assert kwargs["run_context_call_index"] is None


async def test_verification_error_degrades_to_evidence_failed(tmp_path):
    """核验降级路径：核验抛异常时按取证失败处理，不带候选快照。

    enter_chat 核验环节故障（degraded=True）不中断业务调用；finalize
    捕获传 run_context_evidence_failed=True 且无 run_context_candidates
    键（T6 侧转 unavailable）。
    """
    text, segments = _segmented_text(["likes spicy food"])
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    runner, _c = make_runner(
        tmp_path, provider, capture,
        memory_text=text, memory_segments=segments, collector=collector,
    )

    def _raise(*args, **kwargs):
        raise RuntimeError("verification exploded")

    runner._verify_memory_candidates = _raise

    state = await run_chat(runner)

    # 核验故障不中断业务调用：正常返回最终消息
    assert state.finish_reason == "stop"
    kwargs = capture.last
    assert kwargs["run_context_call_index"] == 1
    assert kwargs["run_context_evidence_failed"] is True
    assert "run_context_candidates" not in kwargs


def test_capture_kwargs_empty_when_disabled(tmp_path):
    provider = ScriptedProvider([])
    runner, _c = make_runner(tmp_path, provider, enabled=False)

    # 开关关闭：不传新增参数（保持原调用形状）
    assert runner._run_context_capture_kwargs(
        SimpleNamespace(run_id="x", final_message=None),
    ) == {}


# ---------------------------------------------------------------------------
# S1: 作用域隔离与清理
# ---------------------------------------------------------------------------

async def test_scope_cleanup_after_success(tmp_path):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    runner, _c = make_runner(tmp_path, provider, capture, collector=collector)

    state = await run_chat(runner)

    # 最外层 finally 清理 run 局部候选
    assert runner._run_context_scopes == {}
    assert collector.snapshot(state.run_id) is None
    # 但 finalize 捕获发生在清理前，候选已交付
    assert capture.last["run_context_candidates"] is not None


async def test_cancelled_run_cleans_scope(tmp_path):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("raise", asyncio.CancelledError())])
    runner, _c = make_runner(tmp_path, provider, capture, collector=collector)
    state = AgentState(
        session_id="s1",
        input_messages=[{"role": "user", "content": "hello"}],
    )

    with pytest.raises(asyncio.CancelledError):
        await runner.run(state, "test-model", {"persist_messages": False})

    # 取消：不吞取消异常，且 run 局部数据全部清理
    assert runner._run_context_scopes == {}
    assert collector.snapshot(state.run_id) is None


async def test_concurrent_same_session_runs_are_isolated(tmp_path):
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "one"), ("final", "two")])
    runner, _c = make_runner(tmp_path, provider, capture, collector=collector)
    state1 = AgentState(
        session_id="s1", input_messages=[{"role": "user", "content": "q1"}],
    )
    state2 = AgentState(
        session_id="s1", input_messages=[{"role": "user", "content": "q2"}],
    )

    await asyncio.gather(
        runner.run(state1, "test-model", {"persist_messages": False}),
        runner.run(state2, "test-model", {"persist_messages": False}),
    )

    # 并发同会话：各自独立作用域，调用号互不串扰
    assert len(capture.calls) == 2
    indexes = sorted(k["run_context_call_index"] for k in capture.calls)
    assert indexes == [1, 1]
    run_ids = {k["run_id"] for k in capture.calls}
    assert len(run_ids) == 2
    assert runner._run_context_scopes == {}
    assert all(collector.snapshot(run_id) is None for run_id in run_ids)


# ---------------------------------------------------------------------------
# S1: 采集窗口与开关关闭零开销
# ---------------------------------------------------------------------------

async def test_window_limits_keep_bounded_candidates(tmp_path):
    facts = [f"fact number {i}" for i in range(10)]
    text, segments = _segmented_text(facts)
    capture = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider = ScriptedProvider([("final", "hello")])
    history = [
        ConversationMessage(
            role="user" if i % 2 == 0 else "assistant", content=f"m{i}",
        )
        for i in range(6)
    ]
    runner, _c = make_runner(
        tmp_path, provider, capture, history=history,
        memory_text=text, memory_segments=segments, collector=collector,
    )

    await run_chat(runner)

    snapshot = capture.last["run_context_candidates"]
    # 记忆窗口：前 8 条采集，total 保持登记数（超窗由选择器计 budget）
    assert len(snapshot.memory) == 8
    assert snapshot.memory_total == 10
    assert [c.text for c in snapshot.memory] == facts[:8]
    # 历史窗口：最近 4 条采集，total 保持登记数
    assert len(snapshot.history) == 4
    assert snapshot.history_total == 6
    assert [c.text for c in snapshot.history] == ["m2", "m3", "m4", "m5"]


async def test_disabled_matches_main_branch_byte_for_byte(tmp_path):
    text, segments = _segmented_text(["likes spicy food"])
    capture_off = RecordingCapture()
    collector = RunContextCandidateCollector()
    provider_off = ScriptedProvider([("final", "hello")])
    # 特性 runner：开关关闭（默认）但收集器已注入
    runner_off, _c = make_runner(
        tmp_path, provider_off, capture_off, enabled=False,
        memory_text=text, memory_segments=segments, collector=collector,
    )

    runtime, _calls = make_runtime(memory_text=text, memory_segments=segments)
    baseline_service = ContextService(
        memory_store=None,
        external_memory_manager=_StubPromptManager(),
        runtime_memory_service=runtime,
    )
    provider_base = ScriptedProvider([("final", "hello")])
    store = SQLiteMemoryStore(tmp_path / "baseline.db")
    runner_base = AgentGraphRunner(
        provider_base,
        FakeToolService({}),
        store,
        HeuristicSummarizer(),
        evaluation_capture=RecordingCapture(),
        context_service=baseline_service,
    )

    state_off = await run_chat(runner_off)
    state_base = AgentState(
        session_id="s1",
        input_messages=[{"role": "user", "content": "hello task"}],
    )
    await runner_base.run(state_base, "test-model", {"persist_messages": False})

    # provider 消息与主分支逐字节一致
    assert provider_off.entry_messages == provider_base.entry_messages
    # call 计数与候选字典零开销：未建作用域、未采集
    assert runner_off._run_context_scopes == {}
    assert collector.snapshot(state_off.run_id) is None
    # capture 不传新增参数（保持原调用形状）
    assert all(
        not key.startswith("run_context_")
        for key in capture_off.last
    )

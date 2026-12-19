from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime, timezone
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Optional, Protocol, runtime_checkable

if TYPE_CHECKING:
    from app.application.skill_evolution_service import SkillEvolutionService
    from app.application.telemetry_semantics import SemanticsTelemetry

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, StateGraph

from app.application.telemetry_details import project_details
from app.application.budget_service import BudgetService
from app.application.browser_tool_audit import project_browser_tool_arguments
from app.application.context_service import ContextService
from app.application.events import ChatEvent, ChatEventType
from app.application.agent_run_service import AgentRunService, RunExecution
from app.application.evaluation_capture import (
    RequestMediaHandover,
    derive_agent_run_subject,
    freeze_request_media,
)
from app.application.external_memory_manager import ExternalMemoryManager
from app.application.information_flow_service import InformationFlowService
from app.application.policy_snapshot import (
    BudgetPolicyConfig,
    InformationFlowPolicyConfig,
    RunPolicySnapshot,
)
from app.application.runtime_memory_service import RuntimeMemoryService
from app.application.run_context_projection import (
    ProjectedToolField,
    RunContextCandidate,
    RunContextCandidateCollector,
    RunContextCandidateSnapshot,
    _provider_candidate_text,
    project_tool_result,
    redact_candidate_text,
)
from app.application.telemetry_semantics import NoopTelemetry, capture_trace_context, clear_run_context
from app.domain.agent_run import RunBinding, RunCancelledError, bind_run, check_current_run, current_run
from app.application.tool_service import (
    ToolExecutionEvaluation,
    ToolNotFoundError,
    ToolService,
)
from app.domain.agent import AgentState, EndReason, RunStatus
from app.domain.budget import (
    BudgetActualUsage,
    BudgetReserveKind,
    BudgetReserveRequest,
)
from app.domain.context import ContextEngine
from app.domain.information_flow import ReleaseTarget, SecretCatalog
from app.domain.llm_policy import (
    LLMConfig,
    LLMPolicy,
    ModelRequirements,
    ProviderCapability,
    ProviderConstraints,
)
from app.domain.memory import MemoryStore, Summarizer
from app.domain.policy import ExecutionMode, PolicyOutcome
from app.domain.provider import LLMEventType, LLMProvider, LLMResult, ModelUnavailableError, resolve_model
from app.domain.session import TaskState, ToolCall
from app.domain.tool import (
    ApprovalDecision,
    ApprovalRequest,
    RiskLevel,
    ToolCallRequest,
    ToolExecutionContext,
    ToolResult,
    ToolResultStatus,
)
from app.domain.turn_policy import (
    TurnDecision,
    TurnEvaluationInput,
    TurnNextStep,
    TurnPolicy,
)
from app.utils.content_utils import extract_text, has_image_part
from app.utils.memory_scrubber import scrub_memory_context


logger = logging.getLogger(__name__)


async def run_isolated(coro):
    """Await ``coro`` detached from the caller's run/iteration telemetry
    context (resident background tasks must not attribute their work to a
    user session)."""
    clear_run_context()
    with bind_run(None):
        return await coro

# Internal control keys in options that are NOT generation params and must
# not be recorded as part of the Provider Request. Mirrors the filter in
# OpenAICompatibleProvider._INTERNAL_OPTION_KEYS; duplicated here to keep
# the application layer free of infrastructure imports.
_INTERNAL_OPTION_KEYS = {
    "tool_execution_context",
    "tool_exposure_policy",
    "execution_context_mode",
    "external_memory_enabled",
    "stream_event_sink",
    "_policy_snapshot",
    "_agent_run_execution",
    "force_compress",
    "max_iterations",
    "persist_messages",
    "dashboard_approval_event_queue",
    "activated_skills",
}

# Conversational artifact tools whose structured SUCCESS result materializes a
# ui.artifact card (spec line 205). Read-only tools (artifact_read/list/
# list_revisions/diff) are excluded -- they never write a card.
_ARTIFACT_WRITE_TOOLS = frozenset({
    "artifact_create",
    "artifact_update",
    "artifact_rollback",
    "artifact_publish",
})


# ---------------------------------------------------------------------------
# run_context 采集（T5，spec-261214）
# ---------------------------------------------------------------------------

# 位置编码步长（镜像 run_context_projection 的记忆注入编码：
# position = (消息下标 + 1) * 步长 + 消息内容内偏移）
_RUN_CONTEXT_POSITION_STRIDE = 1_000_000
# 采集窗口（spec：前 8 记忆、最近 4 历史、最近 4 工具字段）
_RUN_CONTEXT_MEMORY_WINDOW = 8
_RUN_CONTEXT_HISTORY_WINDOW = 4
_RUN_CONTEXT_TOOL_WINDOW = 4
# 核验失败标记候选的占位正文（T2 unverified 口径，不猜测标题）
_RUN_CONTEXT_UNVERIFIED_TEXT = "[unverified]"


def _hook_prefix_shift(old_content: str, new_content: str) -> int | None:
    """计算 hook 注入后消息内容的前缀平移（码点）。

    纯追加（当前 pre_llm_call 注入形态）平移为 0；前缀注入按实际注入
    长度平移；无法追踪的变换返回 None（调用方拒收该消息内的记忆候选）。
    """
    if new_content.startswith(old_content):
        return 0
    if new_content.endswith(old_content):
        return len(new_content) - len(old_content)
    return None


def _message_json_spans(payload: Any) -> dict[tuple[str, ...], tuple[int, str, Any]]:
    """按 json.dumps(payload, ensure_ascii=False, default=str) 的实际布局
    遍历叶子，返回 {点路径元组: (起始码点偏移, 转义 token, 原值)}。

    与工具消息 content 的实际编码（默认分隔符、插入序键、default=str）
    逐字节对齐，供工具候选按实际编码定位；非字符串键等无法对齐的载荷
    抛 ValueError 由调用方整体拒收。
    """

    def _token_len(value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=False, default=str))

    spans: dict[tuple[str, ...], tuple[int, str, Any]] = {}

    def _walk(node: Any, prefix: tuple[str, ...], offset: int) -> None:
        if isinstance(node, Mapping):
            keys = list(node.keys())
            if any(not isinstance(key, str) for key in keys):
                raise ValueError(f"载荷含非字符串键: {keys!r}")
            pos = offset + 1  # '{'
            for index, key in enumerate(keys):
                child = node[key]
                # 键 token 后跟 ': '（json.dumps 默认分隔符）
                start = (
                    pos
                    + len(json.dumps(key, ensure_ascii=False))
                    + 2
                )
                _walk(child, prefix + (key,), start)
                pos = start + _token_len(child)
                if index < len(keys) - 1:
                    pos += 2  # ', '
        elif isinstance(node, (list, tuple)):
            pos = offset + 1  # '['
            for index, item in enumerate(node):
                start = pos
                _walk(item, prefix + (str(index),), start)
                pos = start + _token_len(item)
                if index < len(node) - 1:
                    pos += 2  # ', '
        else:
            spans[prefix] = (
                offset,
                json.dumps(node, ensure_ascii=False, default=str),
                node,
            )

    _walk(payload, (), 0)
    return spans


@dataclass
class _RunContextToolRecord:
    """工具字段的待核验登记（post_tool_call 前登记，调用边界核对）。"""

    tool_call_id: str
    tool_name: str
    field_path: str
    text: str  # 批准字段原文（登记时与结果载荷逐字比对）
    token: str  # JSON 转义形态（工具消息 content 中的定位窗口）
    offset: int  # token 起始码点偏移（工具消息 content 内）
    message_index: int  # 工具消息在 working_messages 中的下标
    # 登记后在 transform_tool_result/编码定位环节已确认漂移（被替换、
    # 无法按实际编码定位）：核验时无条件拒收（unverified）
    rejected: bool = False


@dataclass
class _RunContextCallRecord:
    """单次 provider 调用的已核验候选投影（窗口内、已脱敏）。"""

    call_index: int
    memory: list[RunContextCandidate] = field(default_factory=list)
    memory_total: int | None = None
    history: list[RunContextCandidate] = field(default_factory=list)
    history_total: int = 0
    tool: list[RunContextCandidate] = field(default_factory=list)
    tool_total: int = 0
    degraded: bool = False  # 核验环节故障降级（按取证失败处理）


@dataclass
class _RunContextScope:
    """单 run 的调用计数与绑定状态（per-run dict，并发/重试/换模型隔离）。"""

    call_counter: int = 0
    pending_shifts: dict[int, int | None] = field(default_factory=dict)
    pending: _RunContextCallRecord | None = None
    bound: _RunContextCallRecord | None = None
    # 绑定：成功最终调用返回的 message 对象（按对象身份核对，非文本相等）
    binding: tuple[Any, int] | None = None
    tool_records: list[_RunContextToolRecord] = field(default_factory=list)


# Mapping from Domain EndReason to OpenAI-compatible finish_reason strings.
# Used by finalize to set state.finish_reason from TurnPolicy's end_reason.
_END_REASON_TO_FINISH_REASON: dict[EndReason, str] = {
    EndReason.STOP: "stop",
    EndReason.ERROR: "error",
    EndReason.ITERATION_LIMIT: "length",
    EndReason.LENGTH: "length",
    EndReason.CANCELLED: "error",
    EndReason.DEADLINE: "length",
    EndReason.BUDGET_EXHAUSTED: "length",
    EndReason.TOOL_CALLS: "tool_calls",
}
# Telemetry end_reason is mapped from the Domain EndReason at finalize
# (trusted server-side fact) -- NOT reverse-engineered from the collapsed
# finish_reason string, which cannot distinguish LENGTH/DEADLINE/
# BUDGET_EXHAUSTED (all "length") or TOOL_CALLS (no mapping at all).
_END_REASON_TO_TELEMETRY: dict[EndReason, str] = {
    EndReason.STOP: "completed",
    EndReason.ERROR: "error",
    EndReason.ITERATION_LIMIT: "max_iterations",
    EndReason.LENGTH: "length",
    EndReason.CANCELLED: "cancelled",
    EndReason.DEADLINE: "deadline",
    EndReason.BUDGET_EXHAUSTED: "budget_denied",
    EndReason.TOOL_CALLS: "tool_calls",
}


@runtime_checkable
class HookDispatcherProtocol(Protocol):
    """Duck-typed dispatcher for plugin lifecycle hooks.

    PluginService implements this protocol. Kept as a Protocol to avoid
    importing PluginService into agent_graph.py (circular import / DDD).
    When None, all hook dispatch is skipped (backward-compatible).
    """

    async def invoke_hook(self, hook_name: str, **kwargs: Any) -> list[Any]:
        ...


class AgentGraphRunner:
    def __init__(
        self,
        llm_provider: LLMProvider,
        tool_service: ToolService,
        memory_store: MemoryStore,
        summarizer: Summarizer,
        iteration_limit: int = 10,
        turn_timeout_seconds: float = 900.0,
        external_memory_manager: ExternalMemoryManager | None = None,
        vision_capability: Optional[Callable[[], bool]] = None,
        context_engine: ContextEngine | None = None,
        context_service: ContextService | None = None,
        usage_service: Any = None,
        skill_service: Any = None,
        information_flow_service: InformationFlowService | None = None,
        runtime_memory_service: RuntimeMemoryService | None = None,
        budget_service: BudgetService | None = None,
        llm_policy: LLMPolicy | None = None,
        browser_guidance: str | None = None,
        artifact_guidance: str | None = None,
        llm_config: LLMConfig | None = None,
        evolution_service: SkillEvolutionService | None = None,
        nudge_interval: int = 10,
        curator_service: Any | None = None,
        hook_dispatcher: HookDispatcherProtocol | None = None,
        browser_dashboard_service: Any = None,
        browser_host_grant_ttl_seconds: int = 300,
        telemetry: "SemanticsTelemetry | None" = None,
        agent_run_service: AgentRunService | None = None,
        evaluation_capture: Any = None,
        run_context_enabled: bool = False,
        run_context_collector: "RunContextCandidateCollector | None" = None,
        run_context_redactor: Callable[[str], str] | None = None,
    ):
        self.llm_provider = llm_provider
        self.tool_service = tool_service
        self.memory_store = memory_store
        self.summarizer = summarizer
        self.iteration_limit = iteration_limit
        self._turn_timeout_seconds = turn_timeout_seconds
        self._turn_policy = TurnPolicy()
        self._run_start_times: dict[str, float] = {}
        self._ledger_end_reasons: dict[str, str] = {}
        self.external_memory_manager = external_memory_manager
        self.vision_capability = vision_capability
        self.usage_service = usage_service
        self.skill_service = skill_service
        self._hook_dispatcher = hook_dispatcher
        self._browser_dashboard_service = browser_dashboard_service
        self._browser_host_grant_ttl_seconds = browser_host_grant_ttl_seconds
        self._information_flow_service = information_flow_service or InformationFlowService(
            InformationFlowPolicyConfig(),
            SecretCatalog(),
        )
        self._runtime_memory = runtime_memory_service or RuntimeMemoryService(
            memory_store,
            external_memory_manager=external_memory_manager,
        )
        self._budget_service = budget_service or BudgetService(BudgetPolicyConfig())
        self._llm_policy = llm_policy or LLMPolicy()
        self._llm_config = llm_config or LLMConfig()
        # T5（spec-261214）：run_context 采集开关（B 类语义，T9 组合根接线
        # 真实 evaluation_run_context_enabled；默认 False 零开销）。开关关闭
        # 时不建 per-run 作用域、不计数、不核验，provider 消息与主分支一致。
        self._run_context_enabled = run_context_enabled
        self._run_context_scopes: dict[str, _RunContextScope] = {}
        self._run_context_redactor = run_context_redactor or redact_candidate_text
        self.context_service = context_service or ContextService(
            memory_store,
            tool_service=tool_service,
            external_memory_manager=external_memory_manager,
            context_engine=context_engine,
            usage_service=usage_service,
            skill_service=skill_service,
            is_cancelled=self.is_cancelled,
            runtime_memory_service=self._runtime_memory,
            browser_guidance=browser_guidance,
            artifact_guidance=artifact_guidance,
            telemetry=telemetry,
            run_context_collector=run_context_collector,
        )
        # 与 ContextService 共享 T4 收集器：显式参数优先，否则复用注入
        # ContextService 上的同一实例（保证登记与核验读写同一来源）
        if run_context_collector is not None:
            self._run_context_collector = run_context_collector
        else:
            self._run_context_collector = getattr(
                self.context_service, "run_context_collector", None,
            )
        self._telemetry = telemetry if telemetry is not None else NoopTelemetry()
        self.agent_run_service = agent_run_service
        # Telemetry end reason per run_id, set by finalize from the Domain
        # EndReason (trusted) and consumed by run()'s finally block.
        self._run_end_reasons: dict[str, str] = {}
        # Iteration of the chat that produced the pending tool calls, per
        # run_id: execute_tools runs after call_llm already incremented
        # iteration_count, so the tool spans need the requesting chat's
        # iteration threaded explicitly to match its chat span.
        self._pending_tool_iterations: dict[str, int] = {}
        self.graph = self._build_graph()
        self._running_tasks: dict[str, asyncio.Task] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        # Strong refs to detached-run cleanup waiters so the event loop does
        # not GC them while the detached run is still completing.
        self._detached_run_waiters: set[asyncio.Task] = set()
        self.evolution_service = evolution_service
        self.nudge_interval = nudge_interval
        self.curator_service = curator_service
        self._last_finalize_at: datetime | None = None
        # T16: 线上评估捕获（best-effort；鸭子类型 EvaluationCaptureService，
        # None 缺省时 finalize 路径零感知）
        self.evaluation_capture = evaluation_capture
        # T16: 每次 run 的模型名（finalize 捕获快照需要；随 run_id 记录并在
        # finalize 捕获时清除；容量超限按插入序淘汰最旧，不清空全部——
        # 并发在途 run 的条目不被误伤）
        self._run_models: OrderedDict[str, str] = OrderedDict()
        # T2: 每次 run 冻结的本轮请求媒体清单（预处理前冻结，finalize
        # 捕获消费；run 级注册表与 _run_models 同模式）
        self._run_request_media: OrderedDict[str, RequestMediaHandover] = OrderedDict()

    # T16: 模型名容量上限（异常路径残留的条目按插入序淘汰）
    _RUN_MODELS_MAX = 1024
    # T2: 冻结媒体清单容量上限（清单持有图片字节，上限小于模型名表；
    # 异常路径残留的条目按插入序淘汰）
    _RUN_REQUEST_MEDIA_MAX = 64

    def _freeze_request_media(self, state: AgentState) -> None:
        """T2: 预处理前冻结本轮可信请求媒体（原图数/位置/逐项摘要）。

        数据来源仅限本次 run 的 input_messages，禁止事后从会话历史的最后
        一条 user 消息恢复；评估捕获未接线（evaluation_capture is None）时
        不冻结（文本 run 零开销）。冻结失败 best-effort 跳过，绝不影响业务。
        """
        if self.evaluation_capture is None:
            return
        try:
            inventory = freeze_request_media(state.input_messages)
        except Exception:
            logger.warning(
                "evaluation request media freeze failed for session=%s",
                state.session_id,
                exc_info=True,
            )
            return
        if len(self._run_request_media) >= self._RUN_REQUEST_MEDIA_MAX:
            self._run_request_media.popitem(last=False)
        self._run_request_media[state.run_id] = inventory

    def _chat_options_with_media(
        self, state: AgentState, options: dict[str, Any],
    ) -> dict[str, Any]:
        """T2: 在模型实际提交边界交接本轮冻结媒体句柄（内部键）。

        经 ``_INTERNAL_OPTION_KEYS`` 过滤，绝不进入 Provider SDK 出站参数；
        无冻结清单时原样返回（零开销路径）。
        """
        media = self._run_request_media.get(state.run_id)
        if media is None or not isinstance(options, dict):
            return options
        chat_options = dict(options)
        chat_options["evaluation_request_media"] = media
        return chat_options

    def _remember_run_model(self, run_id: str, model: str) -> None:
        """按插入序记录 run 模型名；容量超限淘汰最旧，不清空全部
        （并发在途 run 的条目不被误伤）。"""
        if len(self._run_models) >= self._RUN_MODELS_MAX:
            self._run_models.popitem(last=False)
        self._run_models[run_id] = model

    def register_run(self, session_id: str, task: asyncio.Task) -> None:
        if self.agent_run_service is not None:
            return
        self._running_tasks[session_id] = task
        self._cancel_events[session_id] = asyncio.Event()

    def interrupt(self, session_id: str) -> bool:
        if self.agent_run_service is not None:
            return self.agent_run_service.cancel_session(session_id)
        if session_id not in self._running_tasks:
            return False
        event = self._cancel_events.get(session_id)
        if event is not None:
            event.set()
        task = self._running_tasks.get(session_id)
        if task is not None and not task.done():
            task.cancel()
        return True

    def is_cancelled(self, session_id: str) -> bool:
        if self.agent_run_service is not None and current_run.get() is not None:
            return self.agent_run_service.is_cancelled(current_run.get().run_id)
        event = self._cancel_events.get(session_id)
        return event is not None and event.is_set()

    def clear_run(self, session_id: str) -> None:
        self._running_tasks.pop(session_id, None)
        self._cancel_events.pop(session_id, None)

    def _detach_run(self, state: AgentState, run_task: asyncio.Task) -> None:
        """Let a client-disconnected run finish in the background.

        Keeps the run registry entry until completion so interrupt() still
        works on a detached run; on completion closes the budget account
        (same idempotent safety net as the inline finally) and clears the
        registry -- only when the registry still points at THIS run, so a
        newer run in the same session is never clobbered.
        """

        async def _wait_and_cleanup() -> None:
            with suppress(asyncio.CancelledError, Exception):
                await run_task
            await self._budget_service.close(state.run_id)
            if self._running_tasks.get(state.session_id) is run_task:
                self.clear_run(state.session_id)

        waiter = asyncio.create_task(_wait_and_cleanup())
        self._detached_run_waiters.add(waiter)
        waiter.add_done_callback(self._detached_run_waiters.discard)

    async def _dispatch_hook(self, hook_name: str, **kwargs: Any) -> list[Any]:
        """Dispatch a lifecycle hook via the configured dispatcher.

        Returns the list of non-None results from invoke_hook, or [] when
        no dispatcher is configured (backward-compatible no-op).
        """
        if self._hook_dispatcher is None:
            return []
        try:
            return await self._hook_dispatcher.invoke_hook(hook_name, **kwargs)
        except Exception:
            logger.warning(
                "hook %s dispatch failed", hook_name, exc_info=True,
            )
            return []

    def _build_graph(self):
        graph = StateGraph(AgentState)
        graph.add_node("prepare_context", self.prepare_context)
        graph.add_node("call_llm", self.call_llm)
        graph.add_node("execute_tools", self.execute_tools)
        graph.add_node("update_memory", self.update_memory)
        graph.add_node("finalize", self.finalize)
        graph.set_entry_point("prepare_context")
        graph.add_edge("prepare_context", "call_llm")
        graph.add_conditional_edges(
            "call_llm",
            self._after_llm,
            {"tools": "execute_tools", "memory": "update_memory", "finalize": "finalize"},
        )
        graph.add_edge("execute_tools", "update_memory")
        graph.add_conditional_edges(
            "update_memory",
            self._after_memory,
            {"continue": "call_llm", "finalize": "finalize"},
        )
        graph.add_edge("finalize", END)
        return graph.compile()

    async def run(
        self, state: AgentState, model: str, options: dict[str, Any] | None = None,
        *, provider_override: LLMProvider | None = None,
    ) -> AgentState:
        options = dict(options or {})
        execution = options.pop("_agent_run_execution", None)
        if self.agent_run_service is None:
            return await self._run(state, model, options, provider_override=provider_override)
        if not isinstance(execution, RunExecution):
            raise RuntimeError("agent_run_registration_required")
        binding = execution.binding
        execution.graph_owns_terminal = True
        activated = False
        with bind_run(binding):
            try:
                if binding.run_id != state.run_id or binding.session_id != state.session_id:
                    raise ValueError("agent_run_identity_mismatch")
                await self.agent_run_service.activate(binding, asyncio.current_task())
                activated = True
                result = await self._run(state, model, options, provider_override=provider_override)
            except RunCancelledError as exc:
                # Activation can report an already-persisted pending cancel.
                # Do not replace that known terminal with a failed write.
                if activated:
                    own_cancel = exc.run_id == binding.run_id
                    await self._finish_failed_execution(
                        binding, "cancelled" if own_cancel else "failed",
                        "cancelled" if own_cancel else "error", exc,
                    )
                raise
            except asyncio.CancelledError as exc:
                explicit_cancel = self.agent_run_service.was_cancel_requested(state.run_id)
                reason = self._ledger_end_reasons.pop(state.run_id, "cancelled")
                await self._finish_failed_execution(binding, "cancelled", reason, exc)
                if explicit_cancel:
                    raise RunCancelledError(state.run_id) from exc
                raise
            except BaseException as exc:
                reason = self._ledger_end_reasons.pop(state.run_id, "error")
                await self._finish_failed_execution(binding, "failed", reason, exc)
                raise
            reason = self._ledger_end_reasons.pop(state.run_id, result.finish_reason or "stop")
            await self.agent_run_service.finish(
                binding, "failed" if result.error or result.run_status == RunStatus.FAILED else "completed",
                reason, error="execution_error" if result.error else None,
            )
            return result

    async def _finish_failed_execution(
        self, binding: RunBinding, status: str, reason: str, primary: BaseException,
    ) -> None:
        """Record a known failure without replacing the failure being reported."""
        try:
            await self.agent_run_service.finish(binding, status, reason, error=type(primary).__name__)
        except Exception as cleanup_error:
            primary.add_note(f"agent_run_terminal_write_failed: {type(cleanup_error).__name__}")
            logger.error(
                "agent run failure persistence failed: run_id=%s error_type=%s",
                binding.run_id, type(cleanup_error).__name__,
            )

    async def _run(
        self, state: AgentState, model: str, options: dict[str, Any] | None = None,
        *, provider_override: LLMProvider | None = None,
    ) -> AgentState:
        state.run_options = dict(options or {})
        # T16: 记录本次 run 的模型名供 finalize 捕获快照使用（异常路径未
        # 被 finalize 清除的残留条目按插入序淘汰最旧，不误伤并发在途 run）
        self._remember_run_model(state.run_id, model)
        # Mirror persist_messages from options into the state field so that
        # update_memory / finalize / execute_tools can read it without re-checking
        # run_options. Caller may set either AgentState.persist_messages directly
        # (e.g. tests) or pass it via options (ChatCompletionService path).
        # Options wins to keep a single source of truth per run.
        opt_persist = state.run_options.get("persist_messages")
        if opt_persist is not None:
            state.persist_messages = bool(opt_persist)
        snapshot = self._policy_snapshot(state)
        self._budget_service.open(
            state.run_id,
            snapshot.budget if snapshot is not None else None,
        )
        self._run_start_times[state.run_id] = time.monotonic()
        # T10: on_turn_start -- at run() graph entry (also covers stream_events
        # which reuses this path, so no duplicate dispatch in stream_events).
        await self._dispatch_hook(
            "on_turn_start", session_id=state.session_id, metadata={},
        )
        finish_reason = "error"
        error: str | None = None
        cancelled = False
        result_state: AgentState | None = None
        run_tel = self._telemetry.agent_run(
            session_id=state.session_id,
            source=snapshot.run_context.source if snapshot is not None else (state.message_source or "api"),
            run_id=state.run_id,
            message_count=len(state.input_messages),
        )
        with run_tel as run_handle:
            if self.agent_run_service is not None:
                try:
                    carrier = capture_trace_context()
                    trace_id = carrier.get("traceparent", "").split("-")[1] if carrier else None
                    if trace_id:
                        self.agent_run_service.link_trace("agent_run", state.run_id, trace_id)
                        row = self.agent_run_service.get(state.run_id)
                        if row and row.get("task_run_id") is not None:
                            self.agent_run_service.link_trace("task_run", str(row["task_run_id"]), trace_id)
                        if row and row.get("schedule_execution_id") is not None:
                            self.agent_run_service.link_trace("scheduled_task_execution", str(row["schedule_execution_id"]), trace_id)
                except Exception:
                    logger.warning("agent run trace association failed", exc_info=True)
            try:
                if not isinstance(self._telemetry, NoopTelemetry):
                    last_user = next((m for m in reversed(state.input_messages) if m.get('role') == 'user'), None)
                    run_handle.details.update(project_details(user_message=last_user))
            except Exception:
                pass
            # T5: run 入口建立独立作用域（子任务/委派不继承父绑定）；
            # 最外层 finally（本 try 的 finally）清理。
            self._run_context_begin_scope(state)
            try:
                cfg: dict[str, Any] = {
                    "configurable": {
                        "model": model, "options": state.run_options,
                        "provider_override": provider_override,
                    },
                }
                max_iter_opt = (
                    state.run_options.get("max_iterations") if state.run_options else None
                )
                iter_limit = int(max_iter_opt) if max_iter_opt else self.iteration_limit
                # LangGraph recursion_limit: 每轮迭代约 2-3 节点（call_llm/execute_tools/
                # update_memory），consolidation fork 传 max_iterations=64 需高限；默认
                # iteration_limit 也给足余量，避免 GraphRecursionError 提前打断。
                cfg["recursion_limit"] = max(iter_limit * 3, 25)
                result = await self.graph.ainvoke(state, cfg)
                result = AgentState(**result) if isinstance(result, dict) else result
                result_state = result
                finish_reason = result.finish_reason or "stop"
                error = result.error
                return result
            except asyncio.CancelledError:
                # Close Budget account on cancel (release unsettled reservations)
                cancelled = True
                error = error or "cancelled"
                await self._budget_service.close(state.run_id)
                raise
            except Exception as exc:
                error = str(exc)
                raise
            finally:
                try:
                    final = result_state or state
                    if final.final_message is not None and not isinstance(self._telemetry, NoopTelemetry):
                        run_handle.details.update(project_details(assistant_message=final.final_message))
                except Exception:
                    pass
                # T10: on_turn_end -- exactly once per turn (normal, provider-exception,
                # tool-exception, cancel, iteration-limit). Observer hook; callers
                # ignore the return value.
                await self._dispatch_hook(
                    "on_turn_end",
                    session_id=state.session_id,
                    finish_reason=finish_reason,
                    error=error,
                )
                self._run_start_times.pop(state.run_id, None)
                # Telemetry end reason (trusted server-side facts only).
                # Priority: Domain EndReason recorded by finalize (exact,
                # distinguishes LENGTH/DEADLINE/BUDGET_EXHAUSTED/TOOL_CALLS)
                # > budget_exhausted flag > cancel flag > error > completed.
                self._pending_tool_iterations.pop(state.run_id, None)
                # T5: 最外层 finally 清理 run 局部候选（取消/异常/finalize 均覆盖）
                self._run_context_end_scope(state)
                try:
                    end_reason = self._run_end_reasons.pop(state.run_id, None)
                    if end_reason is None:
                        final = result_state if result_state is not None else state
                        if getattr(final, "budget_exhausted", False):
                            end_reason = "budget_denied"
                        elif cancelled:
                            end_reason = "cancelled"
                        elif error:
                            end_reason = "error"
                        else:
                            end_reason = "completed"
                    run_handle.end_reason = end_reason
                    if self.agent_run_service is not None:
                        self._ledger_end_reasons[state.run_id] = end_reason
                    final = result_state if result_state is not None else state
                    if cancelled or end_reason == "cancelled":
                        run_handle.outcome = "cancelled"
                    elif end_reason in {"budget_denied", "approval_denied"}:
                        run_handle.outcome = "denied"
                    elif error or final.run_status == RunStatus.FAILED:
                        run_handle.outcome = "error"
                    else:
                        run_handle.outcome = "success"
                except Exception:
                    pass

    def _build_turn_input(self, state: AgentState) -> TurnEvaluationInput:
        """Build TurnEvaluationInput from AgentState + runtime facts.

        Supplies elapsed_seconds from the runner's monotonic clock (NOT
        from Domain). TurnPolicy receives facts as input, never calls
        time.now() itself.
        """
        start = self._run_start_times.get(state.run_id)
        elapsed = (time.monotonic() - start) if start else 0.0
        snapshot = self._policy_snapshot(state)
        turn_config = snapshot.turn if snapshot is not None else None
        return TurnEvaluationInput(
            final_message=state.final_message,
            error=state.error,
            pending_tool_calls=state.pending_tool_calls,
            iteration_count=state.iteration_count,
            cancelled=self.is_cancelled(state.session_id),
            elapsed_seconds=elapsed,
            turn_timeout_seconds=(
                turn_config.turn_timeout_seconds
                if turn_config is not None
                else self._turn_timeout_seconds
            ),
            iteration_limit=(
                turn_config.iteration_limit
                if turn_config is not None
                else (
                    int(state.run_options["max_iterations"])
                    if state.run_options.get("max_iterations")
                    else self.iteration_limit
                )
            ),
            budget_exhausted=state.budget_exhausted,
        )

    @staticmethod
    def _policy_snapshot(state: AgentState) -> RunPolicySnapshot | None:
        snapshot = state.run_options.get("_policy_snapshot")
        return snapshot if isinstance(snapshot, RunPolicySnapshot) else None

    def _evaluate_turn(self, state: AgentState) -> TurnDecision:
        """Run TurnPolicy on the current state. Single decision point."""
        return self._turn_policy.evaluate(self._build_turn_input(state))

    async def compress_session(self, session_id: str) -> dict[str, Any]:
        """Force compress a session's context without LLM call.

 Used by slash command `/compress` and conversational trigger. Loads existing
 messages, forces compression via run_options, persists summary, returns status.
 Does NOT call LLM, does NOT save user message, does NOT run the full graph.
 """
        if self.context_service.context_engine is None:
            return {"compressed": False, "reason": "context_engine_unavailable"}
        state = AgentState(session_id=session_id, input_messages=[])
        state.run_options = {"force_compress": True}
        state = await self.context_service.build_context_state(state)
        state.run_options = {"force_compress": True}
        before_count = len(state.working_messages)
        before_summary = state.summary
        state = await self.context_service.compress_prepared_context(state)
        after_count = len(state.working_messages)
        after_summary = state.summary
        if after_count < before_count or after_summary != before_summary:
            return {"compressed": True, "reason": None}
        return {"compressed": False, "reason": "no_change"}

    def _split_content_for_streaming(self, content: str) -> list[str]:
        """Split content into small chunks for streaming.
        Matches existing streaming pattern used in other code paths.
        """
        chunks: list[str] = []
        line_len = 0
        current = []
        for line in content.splitlines(keepends=True):
            current.append(line)
            line_len += len(line)
            if line_len >= 20:
                chunks.append("".join(current))
                current = []
                line_len = 0
        if current:
            chunks.append("".join(current))
        return chunks

    async def stream_events(
        self, state: AgentState, model: str, options: dict[str, Any] | None = None,
        *, provider_override: LLMProvider | None = None,
    ) -> AsyncIterator[ChatEvent]:
        from app.utils.memory_scrubber import StreamingContextScrubber
        yield ChatEvent(ChatEventType.MESSAGE_START)
        scrubber = StreamingContextScrubber()
        stream_guard = self._information_flow_service.create_stream_guard()
        stream_options = dict(options or {})
        tool_event_queue: asyncio.Queue[ChatEvent] = asyncio.Queue()

        async def emit_tool_event(event: ChatEvent) -> None:
            await tool_event_queue.put(event)

        stream_options["stream_event_sink"] = emit_tool_event
        # Pop the Dashboard approval event queue before run -- it must NEVER
        # reach run()/state.run_options/LLM provider/executor. Belt-and-suspenders:
        # also listed in _INTERNAL_OPTION_KEYS so gen_params filters it if it leaks.
        approval_queue = stream_options.pop("dashboard_approval_event_queue", None)
        provider_args = {"provider_override": provider_override} if provider_override is not None else {}
        run_task = asyncio.create_task(self.run(state, model, stream_options, **provider_args))
        self.register_run(state.session_id, run_task)
        result = None
        detached = False
        try:
            while not run_task.done():
                if approval_queue is not None:
                    # Fan-in: wait on tool_event_queue and approval_queue concurrently,
                    # yield whichever fires first. Approval events are yielded as-is
                    # (already ChatEvent(TOOL_APPROVAL_REQUIRED, metadata=...));
                    # they must NOT pass through scrubber/stream_guard/_redact_tool_event.
                    tool_task = asyncio.ensure_future(tool_event_queue.get())
                    approval_task = asyncio.ensure_future(approval_queue.get())
                    try:
                        done, _pending = await asyncio.wait(
                            [tool_task, approval_task],
                            timeout=0.05,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        # Cancel any still-pending tasks. This handles both the
                        # normal timeout case (neither queue had events) and
                        # GeneratorExit/CancelledError interrupting asyncio.wait.
                        for t in (tool_task, approval_task):
                            if not t.done():
                                t.cancel()
                                with suppress(asyncio.CancelledError):
                                    await t
                    for t in done:
                        if not t.cancelled():
                            yield t.result()
                else:
                    try:
                        yield await asyncio.wait_for(tool_event_queue.get(), timeout=0.05)
                    except asyncio.TimeoutError:
                        continue
            result = await run_task
            while not tool_event_queue.empty():
                yield tool_event_queue.get_nowait()
            if approval_queue is not None:
                while not approval_queue.empty():
                    yield approval_queue.get_nowait()
        except RunCancelledError:
            yield ChatEvent(ChatEventType.ERROR, error="cancelled", finish_reason="cancelled")
            result = None
        except GeneratorExit:
            # SSE client disconnected (page reload/navigation closed the
            # stream via aclose): detach instead of cancelling so the run
            # finishes server-side and the final message is persisted to the
            # session. Persistence happens in the graph nodes
            # (update_memory/finalize), not in this stream layer, so the
            # consumer going away must not kill the run.
            detached = True
            raise
        except asyncio.CancelledError:
            if not run_task.done():
                # Cancellation hit the consumer, not the run: a real SSE
                # disconnect reaches here as CancelledError thrown through
                # the __anext__ await chain (not GeneratorExit), while the
                # suspension point is the fan-in wait -- never run_task.
                # Detach and re-raise so the run finishes server-side.
                detached = True
                raise
            # The run itself was cancelled (interrupt()/shutdown): report it.
            yield ChatEvent(ChatEventType.ERROR, error="cancelled", finish_reason="cancelled")
            result = None
        except Exception as exc:
            logger.error(
                "agent run stream failed: run_id=%s error_type=%s",
                state.run_id, type(exc).__name__,
            )
            yield ChatEvent(ChatEventType.ERROR, error="agent_run_execution_failed", finish_reason="error")
            result = None
        finally:
            if detached and not run_task.done():
                self._detach_run(state, run_task)
            else:
                if not run_task.done():
                    run_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await run_task
                # Close Budget account on any exit (cancel or normal).
                # finalize already closes on terminal; this is a safety net
                # for cancel/interrupt. Idempotent -- safe to call twice.
                try:
                    await self._budget_service.close(state.run_id)
                except Exception as exc:
                    logger.error(
                        "agent run stream budget cleanup failed: run_id=%s error_type=%s",
                        state.run_id, type(exc).__name__,
                    )
                self.clear_run(state.session_id)
        if result is not None:
            if result.error:
                # T9: Use result.finish_reason (set by TurnPolicy/finalize) for
                # consistent finish_reason between stream and non-stream paths.
                yield ChatEvent(ChatEventType.ERROR, error=result.error, finish_reason=result.finish_reason or "error")
                yield ChatEvent(ChatEventType.MESSAGE_DONE, finish_reason=result.finish_reason or "error")
            elif result.final_message:
                content = str(result.final_message.get("content") or "")
                if content:
                    # scrub each chunk: first memory-context tags, then secret values
                    for chunk in self._split_content_for_streaming(content):
                        scrubbed = scrubber.feed(chunk)
                        if scrubbed:
                            try:
                                safe = stream_guard.feed(scrubbed)
                                if safe:
                                    yield ChatEvent(ChatEventType.CONTENT_DELTA, content=safe)
                            except Exception:
                                yield ChatEvent(ChatEventType.ERROR, error="information_release_denied", finish_reason="error")
                                yield ChatEvent(ChatEventType.DONE)
                                return
                    scrubbed_final = scrubber.flush()
                    if scrubbed_final:
                        try:
                            safe = stream_guard.feed(scrubbed_final)
                            if safe:
                                yield ChatEvent(ChatEventType.CONTENT_DELTA, content=safe)
                        except Exception:
                            yield ChatEvent(ChatEventType.ERROR, error="information_release_denied", finish_reason="error")
                            yield ChatEvent(ChatEventType.DONE)
                            return
                    # flush stream guard lookbehind buffer
                    try:
                        guard_final = stream_guard.flush()
                        if guard_final:
                            yield ChatEvent(ChatEventType.CONTENT_DELTA, content=guard_final)
                    except Exception:
                        yield ChatEvent(ChatEventType.ERROR, error="information_release_denied", finish_reason="error")
                        yield ChatEvent(ChatEventType.DONE)
                        return
                yield ChatEvent(ChatEventType.MESSAGE_DONE, finish_reason=result.finish_reason or "stop")
        yield ChatEvent(ChatEventType.DONE)

    async def prepare_context(
        self, state: AgentState, config: Optional[RunnableConfig] = None,
    ) -> AgentState:
        # T2: 预处理前冻结本轮可信请求媒体（原图数/位置/逐项摘要）；
        # 禁止事后从会话历史的最后一条 user 消息恢复
        self._freeze_request_media(state)
        state = await self.context_service.build_context_state(state)
        # T10: on_pre_compress -- only when ContextEngine.should_compress is True
        # AND actually compressing. Check the ContextPlan from build_context_state;
        # compress_prepared_context re-evaluates the plan internally, but the
        # build plan is the best available signal at this point.
        if (
            self._hook_dispatcher is not None
            and self.context_service.context_engine is not None
            and state.context_plan is not None
            and state.context_plan.compression is not None
        ):
            non_system = [
                m for m in state.working_messages if m.get("role") != "system"
            ]
            estimated_tokens = sum(
                len(str(m.get("content", ""))) for m in non_system
            ) // 4
            await self._dispatch_hook(
                "on_pre_compress",
                session_id=state.session_id,
                messages=non_system,
                estimated_tokens=estimated_tokens,
                metadata={},
            )
        configurable = (config or {}).get("configurable", {})
        return await self.context_service.compress_prepared_context(
            state, provider_override=configurable.get("provider_override"),
            model_override=configurable.get("model", ""),
        )

    def _resolve_usage_meta(self, model: str, provider: LLMProvider) -> tuple[str, str | None, str | None, str | None]:
        """Derive (provider_kind, provider_name, real_model, requested_model) for usage recording.

        ActiveProviderHolder exposes current_config (ProviderConfig with
        provider_type, model). The runtime `model` arg may be a placeholder
        id (e.g. "N-Agent") that the provider resolves to its configured model
        internally; for admin-facing usage stats we want the real model name,
        while preserving the originally requested name separately.

        For raw providers without current_config (OpenAICompatibleProvider /
        AnthropicProvider used directly, or test fakes), fall back to
        default_model attr or the local `model` arg.
        """
        requested_model = model or None
        config = getattr(provider, "current_config", None)
        if config is not None:
            provider_type = getattr(config, "provider_type", None)
            provider_kind = "anthropic" if provider_type == "anthropic" else "openai"
            config_model = getattr(config, "model", None) or ""
            real_model = resolve_model(model, config_model) or None
            return provider_kind, provider_type, real_model, requested_model
        default_model = getattr(provider, "default_model", None) or ""
        real_model = resolve_model(model, default_model) or None
        return "openai", None, real_model, requested_model

    def _resolve_trigger_type(self, state: AgentState) -> str:
        """Classify what triggered this LLM call: 'tool' for continuation after
        tool execution, 'user' for the first call in a turn."""
        msgs = state.working_messages or []
        for msg in reversed(msgs):
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
            if role == "tool":
                return "tool"
            if role == "user":
                return "user"
        return "user"

    def _build_provider_capabilities(self, provider_override: LLMProvider | None) -> tuple[ProviderCapability, ...]:
        """Use active configuration without remote model discovery.

        OpenAI-compatible adapters assume tool support; model-list responses
        do not add capability information. Vision remains configuration-owned.
        """
        provider = provider_override if provider_override is not None else self.llm_provider
        config = getattr(provider, "current_config", None)
        supports_vision = getattr(config, "supports_vision", False)
        if provider_override is None and self.vision_capability is not None:
            supports_vision = self.vision_capability()
        return (
            ProviderCapability(
                provider_id=getattr(config, "id", "default"),
                model_id=(getattr(config, "model", "") if config is not None
                          else getattr(provider, "default_model", None) or ""),
                supports_tools=True,
                supports_vision=supports_vision,
            ),
        )

    def _build_model_requirements(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        state: AgentState,
    ) -> ModelRequirements:
        """Project ContextPlan + message content into LLM-owned ModelRequirements.

        - ``tools`` capability: tools list is non-empty.
        - ``vision`` capability: any user message has an image part.
        - ``context_window`` capability: token_need > 0 (from ContextPlan).
        - ``token_need``: from ContextPlan.token_allocation.total.
        """
        caps: set[str] = set()
        if tools:
            caps.add("tools")
        for msg in messages:
            if msg.get("role") == "user" and has_image_part(msg.get("content")):
                caps.add("vision")
                break
        token_need = 0
        plan = state.context_plan
        if plan is not None and plan.token_allocation is not None:
            token_need = plan.token_allocation.total
            if token_need > 0:
                caps.add("context_window")
        return ModelRequirements(
            capabilities=frozenset(caps),
            token_need=token_need,
        )

    @staticmethod
    def _extract_last_user_message(messages: list[dict[str, Any]]) -> str:
        """Extract text content from the last user message in a message list."""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                return extract_text(msg.get("content", ""))
        return ""

    @staticmethod
    def _find_injectable_user_index(messages: list[dict[str, Any]]) -> int | None:
        """Find the last user message with string or list content (injection target)."""
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, (str, list)):
                    return i
        return None

    @staticmethod
    def _inject_context_into_last_user_message(
        messages: list[dict[str, Any]], context: str,
    ) -> bool:
        """Inject merged pre_llm_call context into the last user message (ephemeral).

        String content -> append text with separator.
        Multimodal list content -> append a text part.
        Returns True if injected, False if no user message found.
        """
        index = AgentGraphRunner._find_injectable_user_index(messages)
        if index is None:
            return False
        msg = messages[index]
        content = msg.get("content")
        if isinstance(content, str):
            msg["content"] = content + "\n\n" + context
            return True
        if isinstance(content, list):
            msg["content"] = content + [{"type": "text", "text": context}]
            return True
        return False

    async def call_llm(self, state: AgentState, config: Optional[RunnableConfig] = None) -> AgentState:
        await check_current_run()
        if self.is_cancelled(state.session_id):
            raise asyncio.CancelledError()
        configurable = (config or {}).get("configurable", {})
        model = configurable.get("model", "")
        provider_override = configurable.get("provider_override")
        provider = provider_override if provider_override is not None else self.llm_provider
        options = configurable.get("options") or state.run_options
        call_start = time.monotonic()
        # T5: 每次模型调用重置 hook 前缀平移记录（仅本调用的 CALL COPY 有效）
        self._run_context_begin_call(state)
        try:
            # 1. Build provider context (messages + tools)
            provider_context = self.context_service.build_provider_context(state, options)
            working_messages_for_call = provider_context.messages
            tools = provider_context.tools

            # Serialize request early -- reused for InformationFlow release,
            # payload logging, and usage retention.
            request_json_cache = json.dumps(working_messages_for_call, default=str, ensure_ascii=False)

            # 2. InformationFlow release to LLM_PROVIDER
            # If denied (e.g. secret content with redaction disabled), provider.chat
            # is NOT called (0 calls).  Return a stable error.
            llm_release = self._information_flow_service.release(
                request_json_cache, ReleaseTarget.LLM_PROVIDER, origin="llm_request",
            )
            if not llm_release.allowed:
                state.error = "information_release_denied"
                state.finish_reason = "error"
                return state

            # When the release applied a redaction transform, use the REDACTED
            # messages for provider.chat so secrets do not reach the provider.
            if llm_release.decision.transform == "redaction":
                working_messages_for_call = self._information_flow_service.redact_structured(
                    working_messages_for_call
                )
                # Re-serialize so logging and usage retention also use redacted content.
                request_json_cache = json.dumps(
                    working_messages_for_call, default=str, ensure_ascii=False,
                )

            # 3. ModelSelection via LLMPolicy
            # LLMPolicy checks placeholder resolution, tool/vision/context-window
            # capabilities, and ProviderConstraints (from InformationFlow decision).
            provider_caps = self._build_provider_capabilities(provider_override)
            requirements = self._build_model_requirements(
                working_messages_for_call, tools, state,
            )
            active_provider_id = provider_caps[0].provider_id if provider_caps else ""
            constraints = ProviderConstraints(
                allowed_provider_ids=frozenset({active_provider_id}),
            )
            snapshot = self._policy_snapshot(state)
            llm_config = (
                LLMConfig(fallback_enabled=snapshot.llm.fallback_enabled)
                if snapshot is not None
                else self._llm_config
            )
            selection = self._llm_policy.evaluate(
                model, provider_caps, requirements, constraints, llm_config,
            )
            if selection.verdict is PolicyOutcome.DENY:
                # Vision unsupported -> friendly final reply (NOT 500)
                if selection.reason == "vision_capability_not_supported":
                    state.iteration_count += 1
                    state.final_message = {
                        "role": "assistant",
                        "content": "当前模型不支持图片输入，请切换到支持 vision 的模型后再试。",
                    }
                    state.finish_reason = "stop"
                    state.pending_tool_calls = []
                    return state
                # Other capability deny -> error
                state.error = selection.reason
                state.finish_reason = "error"
                return state

            selected_model = selection.model_id or model

            # 4. Budget reserve (fail-closed: if denied, provider.chat NOT called)
            # Use a rough chars/4 token estimate (matching the codebase's ~4
            # chars/token convention) so max_token_cost has rough enforcement
            # at reserve time.  The settle step adjusts to actual usage.
            estimated_tokens = len(request_json_cache) // 4
            reservation = await self._budget_service.reserve(
                state.run_id,
                BudgetReserveRequest(
                    kind=BudgetReserveKind.LLM_CALL,
                    estimated_tokens=estimated_tokens,
                ),
            )
            if reservation.outcome is PolicyOutcome.DENY:
                # T9: Set budget_exhausted flag; TurnPolicy will route to
                # finalize with BUDGET_EXHAUSTED. Finalize creates the
                # user-facing message.
                state.budget_exhausted = True
                state.pending_tool_calls = []
                return state

            # T10: pre_llm_call -- after working messages prepared (post-release,
            # post-redaction, post-model-selection, post-budget-reserve), before
            # provider.chat. Inject merged context into the provider CALL COPY's
            # last user message (EPHEMERAL: not written back to AgentState,
            # session, summary, or system prompt).
            pre_llm_results = await self._dispatch_hook(
                "pre_llm_call",
                session_id=state.session_id,
                model=selected_model,
                user_message=self._extract_last_user_message(working_messages_for_call),
                conversation_history=working_messages_for_call,
                iteration_count=state.iteration_count,
                metadata={},
            )
            if pre_llm_results and pre_llm_results[0]:
                merged_context = pre_llm_results[0]
                # Shallow-copy so injection does not mutate state.working_messages.
                working_messages_for_call = [dict(m) for m in working_messages_for_call]
                inject_index = self._find_injectable_user_index(working_messages_for_call)
                before_content = (
                    working_messages_for_call[inject_index].get("content")
                    if inject_index is not None else None
                )
                injected = self._inject_context_into_last_user_message(
                    working_messages_for_call, merged_context,
                )
                if injected:
                    # T5: 记录本调用的实际注入平移（记忆候选核验按此对齐）
                    self._run_context_note_hook_injection(
                        state, working_messages_for_call, inject_index, before_content,
                    )
                else:
                    logger.warning(
                        "pre_llm_call context injection skipped: "
                        "no user message in working_messages for session=%s",
                        state.session_id,
                    )

            # 5. provider.chat (Provider Adapter = pure protocol conversion)
            try:
                chat_iteration = state.iteration_count
                with self._telemetry.iteration(chat_iteration, message_count=len(working_messages_for_call)):
                    # T5: 紧邻 provider.chat，按 release/脱敏/选模/预算/
                    # pre_llm_call 后的入口实参核验候选并递增序号
                    self._run_context_enter_chat(state, working_messages_for_call)
                    result = await provider.chat(
                        working_messages_for_call,
                        tools,
                        False,
                        selected_model,
                        self._chat_options_with_media(state, options),
                    )
            except Exception:
                # T5: 调用失败也占号（序号不回收），仅释放该次投影候选
                self._run_context_abort_chat(state)
                # Release budget reservation on provider failure
                await self._budget_service.release(state.run_id, reservation)
                raise

            if not isinstance(result, LLMResult):
                self._run_context_abort_chat(state)
                await self._budget_service.release(state.run_id, reservation)
                state.error = "streaming provider result is not supported inside graph"
                state.finish_reason = "error"
                return state

            # 6. Budget settle (conservative: unknown usage keeps estimate)
            actual_token_cost = None
            if result.usage:
                total = result.usage.get("total_tokens")
                if isinstance(total, int):
                    actual_token_cost = total
            await self._budget_service.settle(
                state.run_id,
                reservation,
                BudgetActualUsage(token_cost=actual_token_cost),
            )

            # 7. Process result (T6/T7 preserved)
            tools_json_cache = json.dumps(tools, default=str, ensure_ascii=False) if tools else None
            gen_params = {k: v for k, v in options.items() if k not in _INTERNAL_OPTION_KEYS} if isinstance(options, dict) else {}
            gen_params_json_cache = json.dumps(gen_params, default=str, ensure_ascii=False) if gen_params else None
            state.iteration_count += 1
            state.final_message = result.message

            # ----- scrub memory context from final_message (T6) -----
            if self.external_memory_manager and state.final_message:
                content = state.final_message.get("content", "")
                if isinstance(content, str):
                    state.final_message["content"] = scrub_memory_context(content)

            state.finish_reason = result.finish_reason
            state.pending_tool_calls = result.message.get("tool_calls") or []
            # T5: 成功调用提交投影；含工具调用的中间答案及时释放，不绑定
            self._run_context_commit_chat(
                state, result.message, bool(state.pending_tool_calls),
            )
            if state.pending_tool_calls:
                state.assistant_tool_messages.append(result.message)
                # Thread the requesting chat's iteration to execute_tools so
                # tool spans carry the same nagent.iteration as this chat span.
                self._pending_tool_iterations[state.run_id] = chat_iteration
            state.working_messages.append(result.message)

            # T10: post_llm_call -- after provider success + protocol normalization
            # (state.final_message set, iteration_count incremented, working_messages
            # updated). Observer hook.
            await self._dispatch_hook(
                "post_llm_call",
                session_id=state.session_id,
                model=selected_model,
                assistant_content=extract_text(result.message.get("content", "")),
                tool_calls=result.message.get("tool_calls") or [],
                usage=result.usage or {},
                iteration_count=state.iteration_count,
            )

            # ----- T3: InformationFlow payload logging -----
            response_json_cache = json.dumps(result.message, default=str, ensure_ascii=False)
            if state.persist_messages:
                log_req = self._information_flow_service.release(
                    request_json_cache, ReleaseTarget.LLM_PAYLOAD_LOG, origin="llm_request",
                )
                log_resp = self._information_flow_service.release(
                    response_json_cache, ReleaseTarget.LLM_PAYLOAD_LOG, origin="llm_response",
                )
                if log_req.allowed and log_req.content is not None:
                    logger.info(
                        "LLM request: session=%s model=%s request=%s",
                        state.session_id, selected_model, log_req.content,
                    )
                if log_resp.allowed and log_resp.content is not None:
                    logger.info(
                        "LLM response: session=%s model=%s response=%s",
                        state.session_id, selected_model, log_resp.content,
                    )

            # ----- T3: usage recording -----
            if state.persist_messages and self.usage_service is not None and result.usage:
                latency_ms = int((time.monotonic() - call_start) * 1000)
                provider_kind, provider_name, real_model, requested_model = self._resolve_usage_meta(model, provider)
                trigger_type = self._resolve_trigger_type(state)
                usage_req = self._information_flow_service.release(
                    request_json_cache, ReleaseTarget.USAGE_RETENTION, origin="llm_request",
                )
                usage_resp = self._information_flow_service.release(
                    response_json_cache, ReleaseTarget.USAGE_RETENTION, origin="llm_response",
                )
                usage_tools_result = None
                if tools_json_cache:
                    usage_tools_result = self._information_flow_service.release(
                        tools_json_cache, ReleaseTarget.USAGE_RETENTION, origin="llm_tools",
                    )
                try:
                    await self.usage_service.record_call(
                        session_id=state.session_id,
                        model=real_model,
                        provider=provider_name,
                        raw_usage=result.usage,
                        latency_ms=latency_ms,
                        provider_kind=provider_kind,
                        requested_model=requested_model,
                        trigger_type=trigger_type,
                        request_messages=usage_req.content if usage_req.allowed else None,
                        response_message=usage_resp.content if usage_resp.allowed else None,
                        tools=usage_tools_result.content if (usage_tools_result and usage_tools_result.allowed) else None,
                        generation_params=gen_params_json_cache,
                        # 尝试冻结的受信计价身份（实例选择期随 LLMResult 携带，
                        # 含 None=未解析）：账本与观测共用同一计价结果，不在
                        # 记录时重读切换后的当前配置
                        billing_identity=result.billing_identity,
                    )
                except Exception:
                    logger.exception(
                        "usage recording failed for session=%s", state.session_id,
                    )
            # ----- end usage recording -----
        except Exception as exc:
            if provider_override is None:
                state.error = str(exc)
            elif isinstance(exc, ModelUnavailableError):
                state.error = "当前模型不可用。请用 /models 查看模型，再用 /model <model> 切换。"
            else:
                state.error = "当前 Provider 请求失败，请稍后重试，或用 /providers 查看其他选项。"
            state.finish_reason = "error"
        return state

    async def execute_tools(self, state: AgentState, config: Optional[RunnableConfig] = None) -> AgentState:
        await check_current_run()
        # The tool-execution node runs OUTSIDE call_llm's iteration scope
        # (and after call_llm already incremented iteration_count); thread
        # the requesting chat's iteration explicitly so execute_tool spans
        # (and denial records) carry the same nagent.iteration as the chat
        # span that requested the tool.
        tool_iteration = self._pending_tool_iterations.pop(
            state.run_id, state.iteration_count
        )
        with self._telemetry.iteration(tool_iteration):
            return await self._execute_tools(state, config)

    async def _execute_tools(self, state: AgentState, config: Optional[RunnableConfig] = None) -> AgentState:
        if self.is_cancelled(state.session_id):
            raise asyncio.CancelledError()
        state.tool_results = []
        context = None
        options = None
        if config:
            options = (config.get("configurable", {}) or {}).get("options")
        if not options:
            options = state.run_options
        raw_context = (options or {}).get("tool_execution_context")
        if isinstance(raw_context, ToolExecutionContext):
            context = raw_context
        terminal_tool_called = False
        for tool_call in state.pending_tool_calls:
            function = tool_call.get("function", {})
            arguments = function.get("arguments", {})
            invalid_arguments = False
            try:
                parsed_arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
            except json.JSONDecodeError:
                parsed_arguments = {}
                invalid_arguments = True
            if not isinstance(parsed_arguments, dict):
                parsed_arguments = {}
                invalid_arguments = True
            tool_id = tool_call.get("id", "")
            tool_name = function.get("name", "")

            # T9/D039: Browser tool argument audit projection. Compute a safe
            # copy for persistence/display/stream/hooks. Original arguments
            # (parsed_arguments) are kept for ToolService.execute and
            # ToolPolicy.authorize_once. Projection failure is fail-closed:
            # the browser tool must NOT execute and must NOT persist raw args.
            projection_failed = False
            if tool_name.startswith("browser_"):
                try:
                    display_arguments = project_browser_tool_arguments(
                        tool_name, parsed_arguments,
                    )
                except Exception:
                    logger.warning(
                        "browser tool argument projection failed for %s",
                        tool_name, exc_info=True,
                    )
                    projection_failed = True
                    display_arguments = {}
            else:
                display_arguments = parsed_arguments

            # T10: pre_tool_call -- before ToolService evaluate_execution.
            # Observer hook (no block). Fires for every tool call including
            # invalid arguments (which skip evaluation but still produce a result).
            await self._dispatch_hook(
                "pre_tool_call",
                session_id=state.session_id,
                tool_call_id=tool_id,
                tool_name=tool_name,
                args=display_arguments,
                metadata={},
            )

            # 工具执行前 - pending 事件
            state.stream_tool_events.append(ChatEvent(
                ChatEventType.TOOL_CALL_DELTA,
                tool_call={
                    "id": tool_id,
                    "name": tool_name,
                    "arguments": display_arguments,
                    "status": "pending",
                },
            ))
            await self._emit_stream_tool_event(state.stream_tool_events[-1], options)

            if projection_failed:
                # T9/D039: fail-closed -- browser tool must NOT execute when
                # argument projection fails, and must NOT persist raw args.
                result = ToolResult(
                    tool_call_id=tool_id,
                    tool_name=tool_name,
                    status=ToolResultStatus.ERROR,
                    content={"error": "browser_argument_projection_failed"},
                )
            elif invalid_arguments:
                result = ToolResult(
                    tool_call_id=tool_id,
                    tool_name=tool_name,
                    status=ToolResultStatus.ERROR,
                    content={"error": "invalid arguments"},
                )
            else:
                request = ToolCallRequest(
                    id=tool_id,
                    name=tool_name,
                    arguments=parsed_arguments,
                )
                try:
                    evaluation = self.tool_service.evaluate_execution(request, context)
                except ToolNotFoundError:
                    result = ToolResult(
                        tool_call_id=tool_id,
                        tool_name=tool_name,
                        status=ToolResultStatus.ERROR,
                        content={"error": "tool not found"},
                    )
                else:
                    decision = evaluation.decision
                    if decision.outcome is PolicyOutcome.ALLOW:
                        result = await self.tool_service.execute(
                            request,
                            context,
                            evaluation=evaluation,
                        )
                        # Browser host_grant_required signal: BrowserToolExecutor
                        # returns PERMISSION_DENIED with approval_kind=host_grant
                        # when a host_cdp session is pending. Route it to the
                        # Chat CONFIRM card flow (reusing _request_tool_approval).
                        if (
                            result.status is ToolResultStatus.PERMISSION_DENIED
                            and isinstance(result.content, dict)
                            and result.content.get("approval_kind") == "host_grant"
                        ):
                            result = await self._request_browser_host_grant_approval(
                                request,
                                state.session_id,
                                context,
                                result.content,
                            )
                    elif decision.outcome is PolicyOutcome.DENY:
                        result = self._permission_denied_result(
                            request,
                            decision.reason,
                        )
                    else:
                        result = await self._request_tool_approval(
                            request,
                            state.session_id,
                            context,
                            evaluation,
                        )

            # 工具执行后 - success/error 事件
            tool_status = "success" if result.status == ToolResultStatus.SUCCESS else "error"
            state.stream_tool_events.append(ChatEvent(
                ChatEventType.TOOL_CALL_DELTA,
                tool_call={
                    "id": tool_id,
                    "name": result.tool_name,
                    "arguments": display_arguments,
                    "status": tool_status,
                    "duration_ms": result.duration_ms,
                },
            ))
            await self._emit_stream_tool_event(state.stream_tool_events[-1], options)

            result_payload = {
                "tool_call_id": result.tool_call_id,
                "name": result.tool_name,
                "status": result.status.value,
                "content": result.content,
                "duration_ms": result.duration_ms,
            }

            # T5: post_tool_call 前对成功结果登记批准字段摘要（按白名单
            # 路径提取，登记原文+摘要；失败/未授权结果不登记）
            pending_tool_fields = self._run_context_register_tool_fields(
                state, result, result_payload,
            )

            # T10: post_tool_call -- after final ToolResult (success/denied/error/
            # timeout). Observer hook. result is a JSON-compatible snapshot;
            # args/metadata are shallow-copied by invoke_hook. Does not expose
            # ToolExecutor or trusted_metadata.
            await self._dispatch_hook(
                "post_tool_call",
                session_id=state.session_id,
                tool_call_id=tool_id,
                tool_name=result.tool_name,
                args=display_arguments,
                result=result_payload,
                duration_ms=result.duration_ms,
                metadata={},
            )

            # T10: transform_tool_result -- after post_tool_call, before tool
            # message encode + persist. Returns first valid value to replace
            # content (string or JSON-compatible dict/list/scalar).
            transform_results = await self._dispatch_hook(
                "transform_tool_result",
                session_id=state.session_id,
                tool_call_id=tool_id,
                tool_name=result.tool_name,
                args=display_arguments,
                result=result_payload,
                duration_ms=result.duration_ms,
                metadata={},
            )
            if transform_results and transform_results[0] is not None:
                result_payload["content"] = transform_results[0]

            # T5: transform_tool_result 后按实际 json.dumps(result_payload,
            # ensure_ascii=False, default=str) 编码定位；被替换、无法定位
            # 均拒收（不登记待核验记录）
            self._run_context_locate_tool_fields(
                state, result_payload, pending_tool_fields,
            )

            state.tool_results.append(result_payload)
            state.working_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": result.tool_call_id,
                    "name": result.tool_name,
                    "content": json.dumps(result_payload, ensure_ascii=False, default=str),
                }
            )
            if state.persist_messages:
                await self._runtime_memory.save_tool_call_if_allowed(
                    ToolCall(
                        id=result.tool_call_id,
                        session_id=state.session_id,
                        tool_name=result.tool_name,
                        arguments=display_arguments,
                        result=result_payload,
                        status=result.status.value,
                        duration_ms=result.duration_ms,
                    )
                )
            # T10: ui.artifact card -- persist a structured card for
            # conversational artifact write tools on SUCCESS only. Reads the
            # original result.content (never the transform_tool_result-mutated
            # payload). Failures, approval rejections, read-only tools and
            # missing-field results write NO card; a CAS conflict (success=
            # false) leaves the previous card untouched. Best-effort: a write
            # failure is logged and never breaks the tool flow.
            if (state.persist_messages
                    and result.status is ToolResultStatus.SUCCESS
                    and result.tool_name in _ARTIFACT_WRITE_TOOLS):
                await self._persist_artifact_card(state, result)
            if result.terminal:
                # Terminal tool semantics are decided by the server-side
                # executor. Stop after persisting this result; do not make a
                # further LLM call that can repeat the same terminal intent.
                terminal_tool_called = True
                break
        state.pending_tool_calls = []
        if terminal_tool_called:
            # TurnPolicy treats a final message without pending calls as STOP.
            # TaskAgentExecutor reads the authoritative task intent event for
            # its outcome and user-facing summary/error.
            state.final_message = {"role": "assistant", "content": ""}
            state.finish_reason = "stop"
        else:
            state.final_message = None
        return state

    async def _persist_artifact_card(
        self, state: AgentState, result: ToolResult,
    ) -> None:
        """Best-effort ui.artifact card for a successful artifact write tool.

        Extracts the structured success payload from ``result.content`` (a JSON
        string emitted by ArtifactToolExecutor) and persists a role=system,
        name=ui.artifact message whose card is exactly
        ``{artifact_id, revision_id, name, kind, revision_number,
        publish_sync_state}`` (spec line 205). Skips silently when the payload
        is not a dict, lacks success, or is missing the required artifact_id /
        revision_id. Never raises: a persistence failure is logged and the
        tool flow continues unaffected.
        """
        content = result.content
        if isinstance(content, str):
            try:
                payload = json.loads(content)
            except (json.JSONDecodeError, TypeError):
                return
        else:
            payload = content
        if not isinstance(payload, dict) or not payload.get("success"):
            return
        artifact_id = payload.get("artifact_id")
        revision_id = payload.get("revision_id")
        if not artifact_id or not revision_id:
            return
        card = {
            "artifact_id": artifact_id,
            "revision_id": revision_id,
            "name": payload.get("name"),
            "kind": payload.get("kind"),
            "revision_number": payload.get("revision_number"),
            "publish_sync_state": payload.get("publish_sync_state"),
        }
        try:
            await self._runtime_memory.append_system_named_message(
                state.session_id,
                "ui.artifact",
                content=f"制品已更新: {payload.get('name') or artifact_id}",
                card=card,
            )
        except Exception:
            logger.warning(
                "ui.artifact card persist failed: tool=%s session=%s",
                result.tool_name, state.session_id, exc_info=True,
            )

    def _permission_denied_result(
        self,
        request: ToolCallRequest,
        reason: str,
    ) -> ToolResult:
        # Policy/approval denial before ToolService.execute: record one short
        # denied-execution span (the executor path records its own).
        result = ToolResult(
            tool_call_id=request.id,
            tool_name=request.name,
            status=ToolResultStatus.PERMISSION_DENIED,
            content={"error": "permission_denied", "reason": reason},
        )
        try:
            self._telemetry.record_tool_denial(tool=request.name, call_id=request.id,
                                             arguments=request.arguments, result=result.content)
        except TypeError:
            try:
                self._telemetry.record_tool_denial(tool=request.name, call_id=request.id)
            except Exception:
                pass
        except Exception:
            pass
        return result

    @staticmethod
    def _project_approval_arguments(
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Project browser tool arguments for approval display.

        Returns a new dict (never the original). For browser tools, sensitive
        arguments (typed text, URL query/fragment) are stripped/redacted.
        ApprovalDecider/authorize_once still bind the original arguments
        via ToolCallRequest; only the displayed ApprovalRequest copy is
        projected.
        """
        if tool_name.startswith("browser_"):
            try:
                return project_browser_tool_arguments(tool_name, arguments)
            except Exception:
                return {}
        return dict(arguments)

    @staticmethod
    def _project_tool_calls_for_persistence(
        tool_calls: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Project browser tool arguments in tool_calls for persistence.

        Creates a shallow copy of tool_calls with projected arguments for
        browser tools (strips typed text, URL query/fragment). Non-browser
        tool_calls are shallow-copied with original arguments. Does not
        mutate the input.
        """
        projected: list[dict[str, Any]] = []
        for tc in tool_calls:
            tc_copy = dict(tc)
            function = dict(tc_copy.get("function", {}))
            tool_name = function.get("name", "")
            raw_args = function.get("arguments", {})
            if tool_name.startswith("browser_"):
                parsed = raw_args
                if isinstance(raw_args, str):
                    try:
                        parsed = json.loads(raw_args)
                    except json.JSONDecodeError:
                        parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {}
                try:
                    safe_args = project_browser_tool_arguments(tool_name, parsed)
                except Exception:
                    safe_args = {}
                function["arguments"] = json.dumps(
                    safe_args, ensure_ascii=False, default=str,
                )
            else:
                function["arguments"] = raw_args
            tc_copy["function"] = function
            projected.append(tc_copy)
        return projected

    async def _request_tool_approval(
        self,
        request: ToolCallRequest,
        state_session_id: str,
        context: ToolExecutionContext | None,
        evaluation: ToolExecutionEvaluation,
    ) -> ToolResult:
        decider = context.approval_decider if context is not None else None
        if decider is None:
            return self._permission_denied_result(request, "approval_required")

        approval = evaluation.approval
        # T9/D039: Project browser tool arguments for approval display.
        # ApprovalDecider/authorize_once still bind the original arguments
        # via ToolCallRequest; only the displayed ApprovalRequest copy is
        # projected.
        approval_request = ApprovalRequest(
            session_id=context.session_id or state_session_id,
            tool_call_id=request.id,
            tool_name=approval.name,
            arguments=self._project_approval_arguments(
                approval.name, request.arguments,
            ),
            description=approval.description,
            risk_level=approval.risk_level,
        )
        try:
            raw_decision = decider(approval_request)
            if isawaitable(raw_decision):
                raw_decision = await raw_decision
        except Exception:
            return self._permission_denied_result(request, "approval_failed")

        if not isinstance(raw_decision, ApprovalDecision):
            return self._permission_denied_result(
                request,
                "invalid_approval_decision",
            )
        if not raw_decision.allowed:
            return self._permission_denied_result(
                request,
                raw_decision.reason or "approval_denied",
            )
        if raw_decision.scope not in {"once", "session"}:
            return self._permission_denied_result(request, "invalid_approval_scope")

        try:
            authorized_context = self.tool_service.authorize_once(
                request,
                context,
                evaluation=evaluation,
            )
        except ValueError:
            return self._permission_denied_result(request, "authorization_failed")
        return await self.tool_service.execute(
            request,
            authorized_context,
            evaluation=evaluation,
        )

    async def _request_browser_host_grant_approval(
        self,
        request: ToolCallRequest,
        state_session_id: str,
        context: ToolExecutionContext | None,
        signal: dict[str, Any],
    ) -> ToolResult:
        """Route a browser host_grant_required signal to the Chat CONFIRM card.

        Reuses _request_tool_approval's decider flow with host-grant metadata
        so claim resolves the Future synchronously (no grant_host in claim).
        After decider returns allowed, execute grant_host in this async context;
        on success re-run the original tool call, on failure return
        PERMISSION_DENIED (host_grant_failed).
        """
        if self._browser_dashboard_service is None:
            return self._permission_denied_result(request, "host_grant_required")

        decider = context.approval_decider if context is not None else None
        if decider is None:
            return self._permission_denied_result(request, "approval_required")

        browser_session_id = signal.get("browser_session_id")
        if not browser_session_id:
            return self._permission_denied_result(request, "host_grant_required")

        approval_request = ApprovalRequest(
            session_id=context.session_id or state_session_id,
            tool_call_id=request.id,
            tool_name=request.name,
            arguments=self._project_approval_arguments(
                request.name, request.arguments,
            ),
            description="授予主机浏览器访问权限。批准后 Agent 可操作专用 Chrome 窗口。",
            risk_level=RiskLevel.CONFIRM,
            metadata={
                "approval_kind": "host_grant",
                "browser_session_id": browser_session_id,
            },
        )
        try:
            raw_decision = decider(approval_request)
            if isawaitable(raw_decision):
                raw_decision = await raw_decision
        except Exception:
            return self._permission_denied_result(request, "approval_failed")

        if not isinstance(raw_decision, ApprovalDecision):
            return self._permission_denied_result(request, "invalid_approval_decision")
        if not raw_decision.allowed:
            return self._permission_denied_result(
                request, raw_decision.reason or "approval_denied",
            )

        # decider allowed -> execute grant_host in async context.
        from app.domain.browser_policy import BROWSER_POLICY_VERSION
        actor_id = (
            context.trusted_metadata.get("actor_id")
            if context and context.trusted_metadata
            else None
        )
        try:
            grant_result = self._browser_dashboard_service.grant_host(
                browser_session_id,
                context.session_id or state_session_id,
                actor_id,
                BROWSER_POLICY_VERSION,
                self._browser_host_grant_ttl_seconds,
            )
            if isawaitable(grant_result):
                grant_result = await grant_result
        except Exception:
            return self._permission_denied_result(request, "host_grant_failed")

        # grant_host returns dict {ok, error} per BrowserDashboardService.
        ok = bool(grant_result.get("ok")) if isinstance(grant_result, dict) else False
        if not ok:
            return self._permission_denied_result(request, "host_grant_failed")

        # grant succeeded -> re-run the original tool call (session is now active).
        try:
            authorized_context = self.tool_service.authorize_once(
                request, context, evaluation=None,
            )
        except (ValueError, TypeError):
            authorized_context = context
        return await self.tool_service.execute(
            request, authorized_context,
        )

    async def _emit_stream_tool_event(self, event: ChatEvent, options: dict[str, Any] | None) -> None:
        sink = (options or {}).get("stream_event_sink")
        if not callable(sink):
            return
        # Structured redaction of tool call arguments before publishing
        event = self._redact_tool_event(event)
        result = sink(event)
        if isawaitable(result):
            await result
        await asyncio.sleep(0.001)

    def _redact_tool_event(self, event: ChatEvent) -> ChatEvent:
        """Apply structured redaction to tool call arguments in stream events."""
        if not event.tool_call:
            return event
        tool_call = dict(event.tool_call)
        if "arguments" in tool_call:
            tool_call["arguments"] = self._information_flow_service.redact_structured(
                tool_call["arguments"]
            )
        return ChatEvent(
            type=event.type,
            content=event.content,
            tool_call=tool_call,
            finish_reason=event.finish_reason,
            error=event.error,
            metadata=event.metadata,
        )

    async def update_memory(self, state: AgentState) -> AgentState:
        await check_current_run()
        if self.is_cancelled(state.session_id):
            raise asyncio.CancelledError()
        assistant_messages = [*state.assistant_tool_messages]
        # T10: final_message is NOT persisted here; finalize persists it after
        # transform_llm_output. This ensures DB content matches client-visible
        # content (both use the transformed text). Previously, final_message
        # was appended here, which pre-empted the transform.
        persist = state.persist_messages
        assistant_source = state.message_source
        for assistant_message in assistant_messages:
            content = assistant_message.get("content", "")
            tool_calls = assistant_message.get("tool_calls") or []
            if tool_calls:
                # T9/D039: Project browser tool arguments in tool_calls for
                # persistence to prevent sensitive args (typed text, URL
                # query/fragment) from leaking into persisted assistant messages.
                projected_tool_calls = self._project_tool_calls_for_persistence(tool_calls)
                content = {"content": content, "tool_calls": projected_tool_calls}
            if persist:
                await self._runtime_memory.append_assistant_message(
                    state.session_id, content, source=assistant_source,
                )
        state.assistant_tool_messages = []
        for result in state.tool_results:
            if persist:
                await self._runtime_memory.append_tool_message(
                    state.session_id,
                    json.dumps(result, ensure_ascii=False, default=str),
                    tool_call_id=result.get("tool_call_id"),
                    name=result.get("name"),
                )
        state.tool_results = []
        if state.persist_messages:
            await self._runtime_memory.save_task_state_if_allowed(
                TaskState(
                    session_id=state.session_id,
                    status="failed" if state.error else "running",
                    iteration_count=state.iteration_count,
                    last_error=state.error,
                )
            )
        return state

    def _extract_user_content(self, input_messages: list[dict[str, Any]]) -> str:
        """Extract concatenated user content from input_messages."""
        contents: list[str] = []
        for msg in input_messages:
            if msg.get("role") == "user":
                text = extract_text(msg.get("content", ""))
                if text:
                    contents.append(text)
                elif has_image_part(msg.get("content")):
                    contents.append("[用户发送了图片]")
        return "\n".join(contents)

    def _extract_assistant_content(self, final_message: dict[str, Any]) -> str:
        """Extract assistant content from final_message."""
        return extract_text(final_message.get("content", ""))

    # ------------------------------------------------------------------
    # run_context 采集（T5，spec-261214）：调用计数、候选核验、最终调用
    # 绑定与作用域管理。所有采集点局部隔离故障（只捕 Exception），不吞
    # 业务异常或取消（CancelledError 为 BaseException 天然穿透）。
    # ------------------------------------------------------------------

    def _run_context_begin_scope(self, state: AgentState) -> None:
        """run 入口建立独立作用域；开关关闭或收集器缺失时零开销跳过。"""
        if not self._run_context_enabled or self._run_context_collector is None:
            return
        self._run_context_collector.begin_run(state.run_id)
        self._run_context_scopes[state.run_id] = _RunContextScope()

    def _run_context_end_scope(self, state: AgentState) -> None:
        """最外层 finally 清理 run 局部候选（取消/异常/finalize 均覆盖）。"""
        if not self._run_context_enabled or self._run_context_collector is None:
            return
        self._run_context_collector.end_run(state.run_id)
        self._run_context_scopes.pop(state.run_id, None)

    def _run_context_begin_call(self, state: AgentState) -> None:
        """每次模型调用开始：重置本调用的 hook 前缀平移记录。

        平移只对本次调用的 CALL COPY 有效（注入是临时副本，不落回
        working_messages），跨调用残留会错误平移核验窗口。
        """
        if not self._run_context_enabled:
            return
        scope = self._run_context_scopes.get(state.run_id)
        if scope is not None:
            scope.pending_shifts = {}

    def _run_context_note_hook_injection(
        self,
        state: AgentState,
        messages: list[dict[str, Any]],
        inject_index: int | None,
        before_content: Any,
    ) -> None:
        """记录本调用 pre_llm_call 注入的实际前缀平移（按注入前后内容推导）。

        无法追踪的变换（多模态注入、内容替换）记为 None，核验时拒收该
        消息内的记忆候选，禁止猜测恢复。
        """
        if not self._run_context_enabled or inject_index is None:
            return
        scope = self._run_context_scopes.get(state.run_id)
        if scope is None:
            return
        try:
            after_content = messages[inject_index].get("content")
            if isinstance(before_content, str) and isinstance(after_content, str):
                scope.pending_shifts[inject_index] = _hook_prefix_shift(
                    before_content, after_content,
                )
            else:
                scope.pending_shifts[inject_index] = None
        except Exception:
            scope.pending_shifts[inject_index] = None

    def _run_context_enter_chat(
        self, state: AgentState, messages: list[dict[str, Any]],
    ) -> _RunContextCallRecord | None:
        """紧邻 provider.chat：核验候选并递增调用序号（失败也占号）。

        预算拒绝等路径在调用本方法前已返回，不占号。核验按入口实参
        进行（provider 原地修改入参不影响已核验结果）。
        """
        if not self._run_context_enabled:
            return None
        scope = self._run_context_scopes.get(state.run_id)
        if scope is None:
            return None
        record = _RunContextCallRecord(call_index=scope.call_counter + 1)
        scope.call_counter = record.call_index
        try:
            self._verify_call_candidates(scope, state, messages, record)
        except Exception:
            # 采集点局部隔离：核验故障降级为该次取证失败，不影响业务调用
            logger.warning(
                "run_context candidate verification degraded; call=%d",
                record.call_index,
                exc_info=True,
            )
            record.degraded = True
            record.memory = []
            record.memory_total = None
            record.history = []
            record.history_total = 0
            record.tool = []
            record.tool_total = 0
        scope.pending = record
        return record

    def _run_context_abort_chat(self, state: AgentState) -> None:
        """调用失败：释放该次投影候选，序号不回收（失败也占号）。"""
        if not self._run_context_enabled:
            return
        scope = self._run_context_scopes.get(state.run_id)
        if scope is None:
            return
        scope.pending = None

    def _run_context_commit_chat(
        self, state: AgentState, message: Any, intermediate: bool,
    ) -> None:
        """成功调用提交投影；含工具调用的中间答案及时释放，不绑定。"""
        if not self._run_context_enabled:
            return
        scope = self._run_context_scopes.get(state.run_id)
        if scope is None:
            return
        record = scope.pending
        scope.pending = None
        if record is None or intermediate:
            return
        scope.bound = record
        scope.binding = (message, record.call_index)

    def _run_context_capture_kwargs(self, state: AgentState) -> dict[str, Any]:
        """组装 finalize 捕获的 run_context 绑定参数。

        开关关闭返回空 dict（保持原调用形状）。绑定按 state.final_message
        与成功调用返回 message 的对象身份核对；finalize 清空、独立替换或
        合成的对象身份不匹配，撤销绑定，不能仅凭文本相等恢复
        （call_index=None，T6 侧转 unavailable）。作用域缺失（恢复后丢失
        映射）按取证失败处理（run_context_evidence_failed=True）。
        """
        if not self._run_context_enabled:
            return {}
        scope = self._run_context_scopes.get(state.run_id)
        call_index: int | None = None
        evidence_failed = False
        record: _RunContextCallRecord | None = None
        if scope is None:
            # 恢复后丢失映射：作用域缺失按取证失败处理
            evidence_failed = True
        else:
            binding = scope.binding
            if (
                binding is not None
                and scope.bound is not None
                and state.final_message is not None
                and binding[0] is state.final_message
            ):
                record = scope.bound
                call_index = binding[1]
        kwargs: dict[str, Any] = {
            "run_context_call_index": call_index,
            "run_context_evidence_failed": evidence_failed,
        }
        if record is not None:
            if record.degraded:
                kwargs["run_context_evidence_failed"] = True
            else:
                kwargs["run_context_candidates"] = RunContextCandidateSnapshot(
                    memory=tuple(record.memory),
                    memory_total=record.memory_total,
                    history=tuple(record.history),
                    history_total=record.history_total,
                    tool=tuple(record.tool),
                    tool_total=record.tool_total,
                )
        return kwargs

    def _verify_call_candidates(
        self,
        scope: _RunContextScope,
        state: AgentState,
        messages: list[dict[str, Any]],
        record: _RunContextCallRecord,
    ) -> None:
        """按最终调用副本核验记忆/历史/工具候选（位置锚定，禁止子串恢复）。"""
        collector = self._run_context_collector
        snapshot = (
            collector.snapshot(state.run_id) if collector is not None else None
        )
        if snapshot is not None:
            self._verify_memory_candidates(scope, messages, snapshot, record)
            self._verify_history_candidates(messages, snapshot, record)
        self._verify_tool_candidates(scope, messages, record)

    def _finalize_candidate(
        self, candidate: RunContextCandidate, matches: bool,
    ) -> RunContextCandidate:
        """核验通过立即脱敏；失败或脱敏异常退为 unverified 标记（拒收）。"""
        if not matches:
            return replace(candidate, text=_RUN_CONTEXT_UNVERIFIED_TEXT, verified=False)
        try:
            redacted = self._run_context_redactor(candidate.text)
        except Exception:
            # 脱敏失败不得回退原文：整项退为 unverified
            return replace(candidate, text=_RUN_CONTEXT_UNVERIFIED_TEXT, verified=False)
        return replace(candidate, text=redacted)

    def _memory_segment_matches(
        self,
        scope: _RunContextScope,
        messages: list[dict[str, Any]],
        candidate: RunContextCandidate,
    ) -> bool:
        """按登记区间（消息下标 + 段偏移）在最终副本核对长度与文本。

        已知 hook 前缀按实际注入长度平移；位置对不上即拒收（伪造同文
        不得替代原段）。
        """
        idx, offset = divmod(candidate.position, _RUN_CONTEXT_POSITION_STRIDE)
        msg_index = idx - 1
        if not (0 <= msg_index < len(messages)):
            return False
        msg = messages[msg_index]
        if not isinstance(msg, Mapping) or msg.get("role") != "user":
            return False
        content = msg.get("content")
        if not isinstance(content, str):
            return False
        shift = scope.pending_shifts.get(msg_index, 0)
        if shift is None:
            return False  # 无法追踪的注入变换：拒收
        start = offset + shift
        return content[start : start + len(candidate.text)] == candidate.text

    def _verify_memory_candidates(
        self,
        scope: _RunContextScope,
        messages: list[dict[str, Any]],
        snapshot: RunContextCandidateSnapshot,
        record: _RunContextCallRecord,
    ) -> None:
        record.memory_total = snapshot.memory_total
        for candidate in snapshot.memory:
            if not candidate.verified:
                # T4 缺映射标记：直接保留（选择器计 unverified，总数未知）
                record.memory.append(candidate)
                continue
            if (record.memory_total is not None
                    and len(record.memory) >= _RUN_CONTEXT_MEMORY_WINDOW):
                continue  # 窗口外：计入 total 的遗漏，不采集不核验
            matches = self._memory_segment_matches(scope, messages, candidate)
            record.memory.append(self._finalize_candidate(candidate, matches))

    def _verify_history_candidates(
        self,
        messages: list[dict[str, Any]],
        snapshot: RunContextCandidateSnapshot,
        record: _RunContextCallRecord,
    ) -> None:
        """按登记的消息序号在最终副本对应位置核验文本一致。"""
        record.history_total = snapshot.history_total
        for candidate in snapshot.history:
            if candidate.source_rank >= _RUN_CONTEXT_HISTORY_WINDOW:
                continue  # 窗口外：计入 total 的遗漏，不采集不核验
            matches = False
            index = candidate.position
            if 0 <= index < len(messages):
                matches = (
                    _provider_candidate_text(messages[index]) == candidate.text
                )
            record.history.append(self._finalize_candidate(candidate, matches))

    def _verify_tool_candidates(
        self,
        scope: _RunContextScope,
        messages: list[dict[str, Any]],
        record: _RunContextCallRecord,
    ) -> None:
        """按 run_id、tool_call_id、工具名和路径核验工具候选。

        在工具消息 content 的登记偏移处核对转义 token；消息缺失（未回
        送）、身份不符、被替换或压缩移除均拒收（unverified）；登记后已
        确认漂移的 rejected 记录无条件拒收，禁止凭 token 碰撞恢复。
        """
        record.tool_total = len(scope.tool_records)
        recent = scope.tool_records[-_RUN_CONTEXT_TOOL_WINDOW:]
        for rank, rec in enumerate(reversed(recent)):
            matches = False
            if not rec.rejected:
                index = rec.message_index
                if 0 <= index < len(messages):
                    msg = messages[index]
                    if isinstance(msg, Mapping):
                        content = msg.get("content")
                        matches = (
                            msg.get("role") == "tool"
                            and msg.get("tool_call_id") == rec.tool_call_id
                            and msg.get("name") == rec.tool_name
                            and isinstance(content, str)
                            and content[rec.offset : rec.offset + len(rec.token)] == rec.token
                        )
            candidate = RunContextCandidate(
                kind="tool",
                position=(rec.message_index + 1) * _RUN_CONTEXT_POSITION_STRIDE + rec.offset,
                text=rec.text,
                source_rank=rank,  # 从近到远：0 最近
                tool_name=rec.tool_name,
                field_path=rec.field_path,
            )
            record.tool.append(self._finalize_candidate(candidate, matches))

    def _run_context_register_tool_fields(
        self,
        state: AgentState,
        result: ToolResult,
        result_payload: dict[str, Any],
    ) -> list[ProjectedToolField]:
        """post_tool_call 前登记成功结果的批准字段摘要（按白名单路径）。"""
        if not self._run_context_enabled or result.status is not ToolResultStatus.SUCCESS:
            return []
        scope = self._run_context_scopes.get(state.run_id)
        if scope is None:
            return []
        content = result_payload.get("content")
        if not isinstance(content, Mapping):
            return []
        try:
            return list(project_tool_result(result.tool_name, content))
        except Exception:
            return []  # 投影失败按无字段处理（默认无字段可采）

    def _run_context_locate_tool_fields(
        self,
        state: AgentState,
        result_payload: dict[str, Any],
        pending_fields: list[Any],
    ) -> None:
        """transform_tool_result 后按实际编码定位批准字段。

        以 json.dumps(result_payload, ensure_ascii=False, default=str) 的
        实际布局定位字段 token；字段缺失（被替换）、原文漂移或定位失败
        均拒收——仍按登记数保留 rejected 记录（total 反映登记数，该片段
        在调用边界计 unverified），不静默丢弃登记项。
        """
        if not pending_fields:
            return
        scope = self._run_context_scopes.get(state.run_id)
        if scope is None:
            return
        message_index = len(state.working_messages)  # 追加后的工具消息下标
        try:
            content_str = json.dumps(result_payload, ensure_ascii=False, default=str)
            spans = _message_json_spans(result_payload)
        except Exception:
            # 无法按实际编码定位：全部登记项拒收
            for field_proj in pending_fields:
                scope.tool_records.append(_RunContextToolRecord(
                    tool_call_id=result_payload.get("tool_call_id", ""),
                    tool_name=field_proj.tool_name,
                    field_path=field_proj.field_path,
                    text=field_proj.text,
                    token="",
                    offset=0,
                    message_index=message_index,
                    rejected=True,
                ))
            return
        for field_proj in pending_fields:
            record = _RunContextToolRecord(
                tool_call_id=result_payload.get("tool_call_id", ""),
                tool_name=field_proj.tool_name,
                field_path=field_proj.field_path,
                text=field_proj.text,
                token="",
                offset=0,
                message_index=message_index,
                rejected=True,  # 缺省拒收：仅定位成功且正文一致才保留可核验
            )
            hit = spans.get(("content",) + tuple(field_proj.field_path.split(".")))
            if hit is not None:
                offset, token, value = hit
                if (
                    isinstance(value, str)
                    and value == field_proj.text
                    and content_str[offset : offset + len(token)] == token
                ):
                    record = _RunContextToolRecord(
                        tool_call_id=result_payload.get("tool_call_id", ""),
                        tool_name=field_proj.tool_name,
                        field_path=field_proj.field_path,
                        text=value,
                        token=token,
                        offset=offset,
                        message_index=message_index,
                    )
            scope.tool_records.append(record)

    async def finalize(self, state: AgentState) -> AgentState:
        await check_current_run()
        # T10: pre_finalize -- at finalize node entry, before persisting final
        # message. Observer hook.
        await self._dispatch_hook(
            "pre_finalize",
            session_id=state.session_id,
            content=extract_text(state.final_message.get("content", "")) if state.final_message else "",
            finish_reason=state.finish_reason or "",
            error=state.error,
            metadata={},
        )
        # T9: TurnPolicy confirms terminal + end_reason
        decision = self._evaluate_turn(state)
        if decision.terminal and decision.end_reason is not None:
            end_reason = decision.end_reason
            # Record the exact Domain EndReason for run()'s telemetry
            # finally block (before it collapses into finish_reason).
            self._run_end_reasons[state.run_id] = _END_REASON_TO_TELEMETRY[
                end_reason
            ]
            if end_reason == EndReason.ITERATION_LIMIT and not state.error:
                state.error = "iteration limit reached"
                state.finish_reason = _END_REASON_TO_FINISH_REASON[end_reason]
                # Clear final_message (LLM result with tool_calls) so the
                # error message is created for the user. The LLM result was
                # already saved by update_memory if we went through "memory".
                state.final_message = None
            elif end_reason == EndReason.BUDGET_EXHAUSTED and not state.error:
                state.finish_reason = _END_REASON_TO_FINISH_REASON[end_reason]
                if not state.final_message:
                    state.final_message = {
                        "role": "assistant",
                        "content": "已达到用量上限，请稍后重试或联系管理员。",
                    }
            elif end_reason == EndReason.DEADLINE and not state.error:
                state.error = "turn timeout exceeded"
                state.finish_reason = _END_REASON_TO_FINISH_REASON[end_reason]
                # Edge case: if deadline is hit after a successful LLM call
                # (LLM returned tool_calls) but before the next iteration,
                # routing goes directly to finalize (skipping update_memory).
                # The LLM response was appended to working_messages in
                # call_llm but is NOT persisted via update_memory -> response
                # lost from the store. This is an acceptable edge case for T9.
                # TODO: future graceful handling could route through memory
                # before finalize for DEADLINE (like ITERATION_LIMIT does).
                state.final_message = None
            elif end_reason == EndReason.CANCELLED:
                # Set state.error so run_status = FAILED (not COMPLETED) and
                # the error-message creation path produces a user-facing message.
                state.error = state.error or "cancelled"
                state.finish_reason = _END_REASON_TO_FINISH_REASON[end_reason]
            elif end_reason == EndReason.ERROR:
                state.finish_reason = state.finish_reason or "error"
            elif end_reason == EndReason.STOP:
                state.finish_reason = state.finish_reason or "stop"
        else:
            # Non-terminal at finalize (shouldn't happen): treat as stop
            if not state.finish_reason:
                state.finish_reason = "stop"

        state.run_status = RunStatus.FAILED if state.error else RunStatus.COMPLETED
        if state.error and not state.final_message:
            state.final_message = {"role": "assistant", "content": _error_message_for_user(state)}
            # error message also needs cleaning if it contains any tags
            content = state.final_message.get("content", "")
            if isinstance(content, str):
                state.final_message["content"] = scrub_memory_context(content)
            # T10: persist deferred to after transform_llm_output below.

        # T10: transform_llm_output -- after final assistant text determined,
        # BEFORE persist + send. Returns first non-empty string to replace
        # content. Applied to both normal and error final messages.
        if state.final_message:
            fm_content = state.final_message.get("content")
            if isinstance(fm_content, str) and fm_content:
                transform_results = await self._dispatch_hook(
                    "transform_llm_output",
                    session_id=state.session_id,
                    content=fm_content,
                    finish_reason=state.finish_reason or "",
                    metadata={},
                )
                if transform_results and transform_results[0]:
                    state.final_message["content"] = transform_results[0]

        # T10: Persist final_message after transform_llm_output. Previously,
        # the normal-path final_message was persisted in update_memory and the
        # error-path message was persisted in the error block above. Now both
        # are unified here so DB content matches client-visible text (both use
        # the post-transform content).
        if state.final_message and state.persist_messages:
            persist_content = state.final_message.get("content", "")
            persist_tool_calls = state.final_message.get("tool_calls") or []
            if persist_tool_calls:
                persist_content = {"content": persist_content, "tool_calls": persist_tool_calls}
            await self._runtime_memory.append_assistant_message(
                state.session_id, persist_content, source=state.message_source,
            )

        # ----- 外部记忆同步 -----
        # call_llm 已经清理过 final_message，这里同步的是干净内容
        if state.persist_messages and self.external_memory_manager and state.final_message:
            user_content = self._extract_user_content(state.input_messages)
            assistant_content = self._extract_assistant_content(state.final_message)
            agent_context = "unattended"  # fail-closed default
            enabled_override = None
            tool_ctx = state.run_options.get("tool_execution_context")
            if tool_ctx is not None and isinstance(tool_ctx, ToolExecutionContext):
                agent_context = tool_ctx.trusted_metadata.get("agent_context", "unattended")
                enabled_override = tool_ctx.enabled_override
            # Derive execution_mode from run options for policy evaluation
            mode_str = state.run_options.get("execution_context_mode") or "realtime"
            try:
                execution_mode = ExecutionMode(mode_str)
            except ValueError:
                execution_mode = ExecutionMode.REALTIME
            await self._runtime_memory.sync_external_if_allowed(
                user_content, assistant_content,
                session_id=state.session_id,
                agent_context=agent_context,
                execution_mode=execution_mode,
                enabled_override=enabled_override,
            )
        # ----- 结束新增 -----

        if state.persist_messages:
            await self._runtime_memory.save_task_state_if_allowed(
                TaskState(
                    session_id=state.session_id,
                    status=state.run_status.value,
                    iteration_count=state.iteration_count,
                    last_error=state.error,
                )
            )

        # T9: Close Budget account on terminal (release unsettled reservations)
        await self._budget_service.close(state.run_id)

        # T11: Post-finalize skill self-evolution nudge. Fire-and-forget;
        # _post_finalize_nudge guards on evolution_service is None and on
        # nudge_interval. maybe_trigger spawns a background asyncio task.
        # Wrapped so evolution never breaks the turn finalize path.
        if state.persist_messages and self.evolution_service is not None:
            try:
                await self._post_finalize_nudge(
                    state.session_id,
                    state.iteration_count,
                    state.working_messages,
                )
            except Exception:
                logger.warning(
                    "skill evolution nudge failed for session=%s",
                    state.session_id,
                    exc_info=True,
                )

        # Curator 周期维护：finalize 后若能证明空闲（距上次 finalize）则触发。
        # 首次 finalize（_last_finalize_at is None）无法计算 idle，不自动触发，
        # 避免 min_idle_hours 形同虚设。maybe_run_curator 内部 fire-and-forget
        # 且 never raises。CLI 手动 run 走 run_curator_review，不经此路径。
        if (
            state.persist_messages
            and self.curator_service is not None
            and self._last_finalize_at is not None
        ):
            idle = (
                datetime.now(timezone.utc) - self._last_finalize_at
            ).total_seconds()
            try:
                asyncio.create_task(
                    run_isolated(
                        self.curator_service.maybe_run_curator(idle_for_seconds=idle)
                    )
                )
            except Exception:
                logger.warning(
                    "curator trigger failed for session=%s",
                    state.session_id,
                    exc_info=True,
                )
        if state.persist_messages:
            self._last_finalize_at = datetime.now(timezone.utc)

        # T16: 线上评估捕获钩子（best-effort）。业务 finalize 已完成，捕获
        # 放在最后且整体 try/except 隔离：捕获/入队异常只计 capture_error
        # 并告警，绝不回滚业务成功，也绝不等待网络或 Judge（入队为同步
        # put_nowait，持久化由生命周期托管的后台消费者执行）。
        if self.evaluation_capture is not None:
            try:
                snapshot = self._policy_snapshot(state)
                capture_kwargs: dict[str, Any] = {
                    "subject_id": derive_agent_run_subject(
                        state.session_id, state.input_messages,
                    ),
                    "session_id": state.session_id,
                    "run_id": state.run_id,
                    "source": (snapshot.run_context.source if snapshot is not None
                               else state.message_source),
                    "query": self._extract_user_content(state.input_messages),
                    "final_answer": (
                        extract_text(state.final_message.get("content", ""))
                        if state.final_message else ""
                    ),
                    "model": self._run_models.pop(state.run_id, None),
                    "failed": state.error is not None,
                    "error": state.error,
                    "finish_reason": state.finish_reason,
                    "trace_carrier": capture_trace_context(),
                }
                # T5: 开关开启才附加 run_context 投影参数；关闭保持原调用
                # 形状（零开销）。作用域缺失按取证失败交付（T6 侧转
                # unavailable）。任何投影异常由外层捕获隔离，不吞业务异常
                # 或取消。
                capture_kwargs.update(self._run_context_capture_kwargs(state))
                # T5: 透传本轮 create_task 工具成功结果的 id/goal 摘要，
                # 供已选样本写任务关联（goal 是 create_task 原始请求文本，
                # 约束解析以原始请求为准，工具不得放宽）
                created_tasks = collect_created_tasks(state)
                if created_tasks:
                    capture_kwargs["created_tasks"] = created_tasks
                # T2: 交接预处理前冻结的本轮请求媒体清单（含提交边界核验
                # 结论）；图片数据唯一来源是冻结清单，不从历史恢复
                request_media = self._run_request_media.pop(state.run_id, None)
                if request_media is not None:
                    capture_kwargs["request_media"] = request_media
                self.evaluation_capture.capture_agent_run(**capture_kwargs)
            except Exception:
                logger.warning(
                    "evaluation capture hook failed for session=%s",
                    state.session_id,
                    exc_info=True,
                )

        return state

    async def _post_finalize_nudge(
        self,
        session_id: str,
        turn_count: int,
        recent_messages: list[dict[str, Any]],
    ) -> None:
        """Post-finalize hook for background skill self-evolution.

        Called after a turn finalizes. If evolution_service is configured and
        turn_count hits the nudge_interval, builds a digest from recent
        messages and triggers a background skill review. All exceptions are
        swallowed by maybe_trigger/run_background_review (fire-and-forget).
        """
        if self.evolution_service is None:
            return
        if turn_count % self.nudge_interval != 0:
            return
        parts: list[str] = []
        for msg in recent_messages:
            if not isinstance(msg, dict) or msg.get("role") == "system":
                continue
            content = msg.get("content", "")
            if isinstance(content, str) and content:
                parts.append(content)
        digest = "\n".join(parts)
        if len(digest) > 2000:
            digest = digest[:2000]
        await self.evolution_service.maybe_trigger(session_id, turn_count, digest)

    def _after_llm(self, state: AgentState) -> str:
        """Route after call_llm using TurnPolicy.

        Maps TurnDecision to graph node names:
        - EXECUTE_TOOLS -> "tools"
        - terminal STOP (final_message, no tools) -> "memory" (save, then finalize)
        - terminal ITERATION_LIMIT -> "memory" (save intermediate, then finalize)
        - terminal ERROR/CANCELLED/DEADLINE/BUDGET_EXHAUSTED -> "finalize"
        - non-terminal continue -> "memory" (saves any assistant message)
        """
        decision = self._evaluate_turn(state)
        if decision.next_step is TurnNextStep.EXECUTE_TOOLS:
            return "tools"
        if decision.terminal:
            if decision.end_reason in (EndReason.STOP, EndReason.ITERATION_LIMIT):
                # Save final_message / intermediate via memory before finalize
                return "memory"
            # Error/cancel/deadline/budget: go directly to finalize
            return "finalize"
        return "memory"

    def _after_memory(self, state: AgentState) -> str:
        """Route after update_memory using TurnPolicy.

        Terminal decisions go to finalize; non-terminal continue to call_llm.
        """
        decision = self._evaluate_turn(state)
        if decision.terminal:
            return "finalize"
        return "continue"


def llm_events_to_chat_events(events: AsyncIterator) -> AsyncIterator[ChatEvent]:
    async def convert() -> AsyncIterator[ChatEvent]:
        async for event in events:
            if event.type is LLMEventType.CONTENT_DELTA:
                yield ChatEvent(ChatEventType.CONTENT_DELTA, content=event.content)
            elif event.type is LLMEventType.TOOL_CALL_DELTA:
                yield ChatEvent(ChatEventType.TOOL_CALL_DELTA, tool_call=event.tool_call)
            elif event.type is LLMEventType.MESSAGE_DONE:
                yield ChatEvent(ChatEventType.MESSAGE_DONE, finish_reason=event.finish_reason)
            elif event.type is LLMEventType.ERROR:
                yield ChatEvent(ChatEventType.ERROR, error=event.error, finish_reason="error")
    return convert()


def _error_message_for_user(state: AgentState) -> str:
    if state.error == "iteration limit reached":
        content = _latest_tool_result_summary(state.working_messages)
        if content:
            return f"已达到工具调用上限，模型没有生成最终回答。最近一次工具调用已返回以下结果：\n\n{content}"
        return "已达到工具调用上限，模型没有生成最终回答。请查看工具调用，或缩小问题后重试。"
    return state.error or "error"


def collect_created_tasks(state: AgentState) -> list[dict[str, str]]:
    """T5: 从本轮 working_messages 提取 create_task 工具成功结果。

    只认服务端可信轨迹：assistant tool_calls 中的 create_task 原始请求
    （goal 参数）+ 对应 tool 消息中 ``success=true`` 的结果载荷（task.id）。
    失败/权限拒绝结果、无法解析的载荷、重复 task_id 均排除。任何解析
    异常按"无该条"处理（best-effort 提取，绝不抛错）。

    goal 保留原始请求文本：约束解析以原始请求为准，工具不得放宽。
    """
    goals: dict[str, str] = {}
    for message in state.working_messages or ():
        if not isinstance(message, Mapping):
            continue
        for call in message.get("tool_calls") or ():
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            if not isinstance(function, Mapping):
                continue
            if function.get("name") != "create_task":
                continue
            arguments = function.get("arguments")
            if isinstance(arguments, (str, bytes)):
                try:
                    parsed_args = json.loads(arguments)
                except Exception:
                    continue
            elif isinstance(arguments, Mapping):
                parsed_args = dict(arguments)
            else:
                continue
            goal = parsed_args.get("goal") if isinstance(parsed_args, Mapping) else None
            call_id = call.get("id")
            if (
                isinstance(call_id, str) and call_id
                and isinstance(goal, str) and goal.strip()
            ):
                goals[call_id] = goal

    created: list[dict[str, str]] = []
    seen_task_ids: set[str] = set()
    for message in state.working_messages or ():
        if not isinstance(message, Mapping):
            continue
        if message.get("role") != "tool" or message.get("name") != "create_task":
            continue
        call_id = message.get("tool_call_id")
        goal = goals.get(call_id) if isinstance(call_id, str) else None
        if not goal:
            continue
        task_id = _created_task_id_from_tool_message(message.get("content"))
        if not task_id or task_id in seen_task_ids:
            continue
        seen_task_ids.add(task_id)
        created.append({"task_id": task_id, "goal": goal})
    return created


def _created_task_id_from_tool_message(content: Any) -> str | None:
    """解析 tool 消息 content（result_payload JSON）中的 create_task 成功 task.id。

    content = json.dumps({tool_call_id, name, status, content, ...})，其中
    内层 content 是 create_task 执行器的 JSON 文本
    ``{"success": true, "task": {"id": ...}}``。transform_tool_result 可能
    已替换外层字段：任何解析失败按"无成功结果"处理。
    """
    payload = content
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except Exception:
            return None
    if not isinstance(payload, Mapping):
        return None
    inner = payload.get("content")
    if isinstance(inner, (str, bytes)):
        try:
            inner = json.loads(inner)
        except Exception:
            return None
    if not isinstance(inner, Mapping) or inner.get("success") is not True:
        return None
    task = inner.get("task")
    if not isinstance(task, Mapping):
        return None
    task_id = task.get("id")
    return task_id if isinstance(task_id, str) and task_id else None


def _latest_tool_result_summary(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") != "tool":
            continue
        raw = message.get("content", "")
        try:
            payload = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            return str(raw)[:1200]
        content = payload.get("content") if isinstance(payload, dict) else None
        if isinstance(content, dict) and isinstance(content.get("results"), list):
            snippets = []
            for index, item in enumerate(content["results"][:3], start=1):
                title = item.get("title") or item.get("source") or item.get("id") or f"结果 {index}"
                text = str(item.get("content") or item.get("snippet") or "").strip()
                if len(text) > 600:
                    text = text[:600].rstrip() + "..."
                snippets.append(f"{index}. {title}\n{text}")
            return "\n\n".join(snippets)
        return json.dumps(content if content is not None else payload, ensure_ascii=False, indent=2)[:1200]
    return ""

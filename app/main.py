from __future__ import annotations

import asyncio
import functools
import logging
import shutil
import sys
import threading
import urllib.parse
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from datetime import datetime, timedelta, timezone

from app.application.agent_graph import AgentGraphRunner
from app.application.artifact_service import ArtifactService, ArtifactServiceConfig
from app.application.artifact_tools import artifact_tool_definitions
from app.application.budget_service import BudgetService
from app.application.browser_service import BrowserService, BrowserServiceSettings
from app.application.browser_confirmation_service import BrowserConfirmationService
from app.application.browser_dashboard_service import BrowserDashboardService
from app.application.browser_tool_executor import (
    BrowserToolExecutor,
    browser_tool_definitions,
)
from app.application.chat_service import ChatCompletionService
from app.application.feishu_session_llm import FeishuSessionLLM
from app.application.gateway_service import GatewayService
from app.application.gateway_tool_approval_service import GatewayToolApprovalService
from app.application.host_terminal_tool_executor import (
    HostTerminalToolExecutor,
    host_terminal_tool_definition,
)
from app.application.runtime_memory_service import RuntimeMemoryService
from app.application.information_flow_service import InformationFlowService
from app.application.knowledge_service import KnowledgeBaseCreateInput, KnowledgeService, KnowledgeToolExecutor
from app.application.mcp_service import McpManagementToolExecutor, McpService, McpToolExecutor, mcp_management_tool_definitions
from app.application.model_service import ModelService
from app.application.platform_service import PlatformService
from app.application.policy_snapshot import (
    BudgetPolicyConfig,
    RunPolicySnapshotFactory,
    SettingsPolicyProfileProvider,
)
from app.application.policy_audit_service import PolicyAuditService
from app.application.policy_dashboard_service import PolicyDashboardService
from app.application.task_security_dashboard_service import TaskSecurityDashboardService
from app.application.task_config_service import TaskConfigService
from app.application.otel_link_config_service import OtelLinkConfigService
from app.application.config_bundle_service import ConfigBundleService
from app.application.provider_service import ProviderCreateInput, ProviderService
from app.application.runtime_provider import ActiveProviderHolder
from app.application.schedule_run_service import ScheduleRunService
from app.application.schedule_delivery_service import ScheduleDeliveryService
from app.application.schedule_service import ScheduleService
from app.application.scheduled_agent_executor import ScheduledAgentExecutor
from app.application.scheduler_runner import SchedulerRunner
from app.application.session_service import SessionService
from app.application.session_bootstrap import SessionBootstrapReader
from app.application.skill_service import SkillManageToolExecutor, SkillService, SkillToolExecutor, skill_tool_definitions
from app.application.skill_evolution_service import SkillEvolutionService
from app.application.plugin_service import PluginCliCommand, PluginService, PluginToolExecutor
from app.application.prompt_builder import ARTIFACT_GUIDANCE, BROWSER_GUIDANCE, build_system_prompt
from app.application.child_agent_executor import ChildAgentExecutor
from app.application.delegation_parent_adapter import (
    RealtimeDelegationAdapter,
    TaskDelegationAdapter,
)
from app.application.delegation_policy_config import DelegationPolicyConfig
from app.application.delegation_run_service import DelegationRunService
from app.application.delegation_service import DelegationService
from app.application.delegation_tool_executor import (
    DelegateAgentsToolExecutor,
    delegate_agent_tool_definitions,
)
from app.domain.delegation_policy import DelegationPolicy
from app.application.task_agent_executor import TaskAgentExecutor
from app.application.task_run_service import TaskRunService
from app.application.task_runner import TaskRunner, TASK_RUNNER_STARTED_LOG_TEMPLATE, TASK_RUNNER_STOPPED_LOG_TEMPLATE
from app.application.task_service import TaskService
from app.application.task_session import (
    task_execution_session_id,
    task_session_id_fallback,
)
from app.application.task_tools import (
    task_tool_definitions,
    user_task_approval_tool_definitions,
    user_task_tool_definitions,
)
from app.application.tool_service import ToolService, builtin_tool_definitions, schedule_tool_definitions
from app.application.usage_service import UsageService, cache_ttl_facts
from app.application.vision_tool_executor import VisionAnalyzeToolExecutor
from app.config import Settings, parse_model_billing_identity_map
from app.domain.cost import BUCKETS
from app.domain.knowledge import KnowledgeBaseType
from app.domain.llm_policy import LLMConfig, LLMPolicy
from app.domain.platform import Platform, PlatformDescriptor, PlatformKind, PlatformRegistry
from app.domain.provider import ProviderConfig
from app.domain.session import SessionNotFoundError
from app.domain.skill_format import SkillFormatValidator
from app.domain.skill_policy import SkillPolicy
from app.infrastructure.feishu.client import FeishuClient, FeishuConfig
from app.infrastructure.host_terminal.http_client import (
    HostTerminalHttpClient,
    HostTerminalHttpClientConfig,
)
from app.infrastructure.host_terminal.policy_loader import HostTerminalPolicyLoader
from app.application.host_script_grant_service import HostScriptGrantService
from app.infrastructure.host_terminal.script_intent_store import SQLiteHostScriptIntentStore
from app.infrastructure.image_store import LocalImageStore
from app.infrastructure.knowledge.http_adapters import HttpKnowledgeRetrieverConfig, KnowledgeHttpRetrieverFactory
from app.infrastructure.llm.anthropic_provider import AnthropicProvider
from app.infrastructure.llm.openai_compatible import OpenAICompatibleProvider
from app.infrastructure.memory.heuristic_summarizer import HeuristicSummarizer
from app.infrastructure.context.context_compressor import ContextCompressor
from app.infrastructure.mcp.sdk_client import McpClientLimits, McpSdkClient
from app.infrastructure.memory.sqlite_store import SQLiteMemoryStore
from app.infrastructure.registry.config_bundle_readers import build_config_bundle_registries
from app.infrastructure.registry.in_memory_platform_registry import InMemoryPlatformRegistry
from app.infrastructure.registry.sqlite_gateway_registry import SQLiteGatewaySessionRegistry
from app.infrastructure.registry.sqlite_knowledge_registry import SQLiteKnowledgeBaseRegistry
from app.infrastructure.registry.sqlite_mcp_registry import SQLiteMcpSiteRegistry
from app.infrastructure.registry.sqlite_provider_registry import SQLiteProviderRegistry
from app.infrastructure.registry.sqlite_schedule_registry import SQLiteScheduledTaskRegistry
from app.infrastructure.registry.sqlite_skill_registry import SQLiteSkillRegistry
from app.infrastructure.schedule.croniter_calculator import CroniterScheduleCalculator
from app.infrastructure.schedule.outbound import ScheduleOutboundDelivery
from app.infrastructure.schedule.prompt_safety import DeterministicPromptSafetyScanner
from app.infrastructure.session.llm_title_generator import LLMTitleGenerator
from app.infrastructure.session.local_title_generator import LocalTitleGenerator
from app.infrastructure.skill.file_loader import SkillFileLoader, SkillFileLoaderConfig
from app.infrastructure.skill.seed_runner import seed_default_skills
from app.infrastructure.skill.skill_usage_store import SkillUsageStore
from app.infrastructure.skill.skill_pending_store import SkillPendingStore
from app.infrastructure.skill.skill_backup_store import SkillBackupStore
from app.infrastructure.skill.curator_state_store import SqliteCuratorStateStore
from app.domain.curator_policy import CuratorPolicy
from app.application.skill_curator_service import SkillCuratorService
from app.domain.task_policy import TaskPolicy
from app.infrastructure.plugin.file_loader import PluginFileLoader, PluginFileLoaderConfig
from app.infrastructure.plugin.seed_runner import seed_default_plugins
from app.infrastructure.registry.sqlite_plugin_registry import SQLitePluginRegistry
from app.infrastructure.registry.sqlite_delegation_registry import (
    SQLiteDelegationRegistry,
)
from app.infrastructure.registry.sqlite_task_registry import SQLiteTaskRegistry
from app.infrastructure.registry.sqlite_task_config_store import SqliteTaskConfigStore
from app.infrastructure.registry.sqlite_otel_link_config_store import SqliteOtelLinkConfigStore
from app.infrastructure.policy.task_config_logging_sink import TaskConfigLoggingSink
from app.infrastructure.policy.otel_link_config_logging_sink import OtelLinkConfigLoggingSink
from app.infrastructure.tools.builtin import BUILTIN_TOOL_NAMES, build_builtin_tool_executor
from app.infrastructure.tools.composite import CompositeToolExecutor
from app.infrastructure.tools.schedule_management import ScheduleManagementToolExecutor
from app.infrastructure.tools.task_management import TaskManagementToolExecutor
from app.infrastructure.tools.user_task_management import UserTaskToolExecutor
from app.infrastructure.task.outbound import TaskOutboundDelivery
from app.infrastructure.usage.context_breakdown_calculator import ContextBreakdownCalculatorImpl
from app.infrastructure.usage.pricing_catalog import JsonPricingCatalog
from app.infrastructure.usage.pricing_table import CatalogPricingProvider
from app.infrastructure.usage.sqlite_usage_recorder import SqliteUsageRecorder
from app.infrastructure.registry.sqlite_agent_run_registry import SQLiteAgentRunRegistry
from app.application.agent_run_service import AgentRunService
from app.domain.external_memory import ExternalMemoryConfigRegistry
from app.domain.external_memory_provider import ExternalMemoryProviderType
from app.application.external_memory_manager import ExternalMemoryManager
from app.application.external_memory_provider_service import ExternalMemoryProviderService
from app.application.external_memory_service import ExternalMemoryService
from app.application.external_memory_tool_executor import ExternalMemoryToolExecutor
from app.infrastructure.memory.builtin_project import BuiltinProjectMemory
from app.infrastructure.registry.sqlite_external_memory_config import SQLiteExternalMemoryConfig
from app.interfaces.feishu_im_adapter import FeishuImAdapter
from app.interfaces.http.dashboard import STATIC_DIR, create_dashboard_router
from app.interfaces.http.otel_link_config_routes import register_otel_link_config_routes
from app.interfaces.http.dashboard_tool_approval import DashboardToolApprovalBridge
from app.interfaces.http.openai_compatible import create_openai_compatible_router
from app.interfaces.http.platforms import create_platforms_router
from app.infrastructure.sandbox.callback_tools import (
    PatchTool,
    ReadFileTool,
    SearchFilesTool,
    WebExtractTool,
    WebSearchTool,
    WriteFileTool,
)
from app.infrastructure.sandbox.history_registry import SQLiteSandboxExecutionHistoryRegistry
from app.infrastructure.sandbox.manager import SandboxManager
from app.infrastructure.sandbox.released_registry import SQLiteReleasedSandboxRegistry
from app.infrastructure.sandbox.registry import InMemorySandboxCallbackToolRegistry
from app.infrastructure.sandbox.search_provider import DuckDuckGoHtmlSearchProvider
from app.infrastructure.policy.logging_sink import LoggingPolicyAuditSink
from app.application.host_terminal_dashboard_service import HostTerminalDashboardService
from app.application.sandbox_dashboard_service import SandboxDashboardService
from app.application.sandbox_tool_executor import SandboxToolExecutor
from app.application.terminal_tool_executor import TerminalToolExecutor
from app.domain.sandbox_policy import SandboxDomainConfig, SandboxPolicy
from app.domain.tool import RiskLevel, ToolDefinition, ToolSourceType
from app.domain.browser import BrowserBackendType
from app.infrastructure.browser.container_backend import ContainerBrowserBackend
from app.infrastructure.browser.host_cdp_backend import (
    HostCdpBackendConfig,
    HostCdpBrowserBackend,
)
from app.infrastructure.browser.novnc_proxy import BrowserNoVncProxy
from app.infrastructure.browser import host_protocol
from app.infrastructure.browser.screenshot_store import SqliteBrowserScreenshotStore
from app.infrastructure.browser.sqlite_browser_registry import SqliteBrowserSessionRegistry
from app.infrastructure.browser.url_safety import UrlVerifier
from app.domain.browser_policy import BrowserPolicy
from app.domain.artifact import ArtifactAttachmentSource, ArtifactSource
from app.domain.artifact_policy import ArtifactPolicy


async def _lookup_attachment_artifact_id(svc, attachment_id: str) -> str | None:
    """Best-effort: resolve a Task attachment_id to its Artifact id via ArtifactService."""
    art = await svc.get_artifact_by_source(
        ArtifactSource.TASK_ATTACHMENT, attachment_id
    )
    return art.id if art else None


def _make_task_session_resolver(task_registry):
    """Build a task_id -> execution session_id resolver for ArtifactService.

    Used at artifact registration to establish the session-keyed queryable
    association, and by the session-id backfill. Resolves the live Task
    record when present (honoring explicit execution/origin session ids);
    falls back to the deterministic uuid5 session for deleted tasks so
    their artifacts remain reachable.
    """
    async def resolve(task_id: str) -> str | None:
        task = await task_registry.get_task(task_id)
        if task is not None:
            return task_execution_session_id(task)
        return task_session_id_fallback(task_id)
    return resolve


def _make_task_exists_resolver(task_registry):
    """Build a task_id -> exists callback for ArtifactService orphan backfill.

    Unlike the session resolver, this returns a plain bool (task present) with
    no fallback, so the backfill can distinguish deleted tasks from live ones
    and reclaim their orphaned artifacts.
    """
    async def exists(task_id: str) -> bool:
        task = await task_registry.get_task(task_id)
        return task is not None
    return exists
from app.infrastructure.artifact.content_store import LocalArtifactContentStore
from app.infrastructure.artifact.export_converter import convert_to_html
from app.infrastructure.artifact.exporters import ArtifactExporterConfig, OfficeArtifactExporter
from app.infrastructure.registry.sqlite_artifact_registry import SQLiteArtifactRegistry
from app.infrastructure.tools.artifact_management import ArtifactToolExecutor
from app.interfaces.http.published_artifact_routes import register_published_artifact_routes
from app.interfaces.http.delegation_routes import register_delegation_routes

if TYPE_CHECKING:
    from app.infrastructure.sandbox.manager import SandboxManager as _SandboxManager


# Composition-root seed of vetted safe log events (raw record.msg template
# -> fixed event code). Exact template match only; values are never
# interpolated into the projected JSON line or OTel body. Templates are
# shared constants also used by their call sites (main lifespan /
# usage_service), so registration cannot drift from production records.
_SKILL_SCAN_OK_LOG_TEMPLATE = "skill startup scan ok skills=%s warnings=%s"
_PLUGIN_SCAN_OK_LOG_TEMPLATE = "plugin lifespan scan ok"
_ARTIFACT_BACKFILL_LOG_TEMPLATE = "artifact backfill ok processed=%s created=%s skipped=%s failed=%s"
_ARTIFACT_SESSION_BACKFILL_LOG_TEMPLATE = "artifact session backfill ok processed=%s updated=%s skipped=%s failed=%s"
_ARTIFACT_KIND_BACKFILL_LOG_TEMPLATE = "artifact kind backfill ok processed=%s updated=%s skipped=%s failed=%s"
_ARTIFACT_ORPHAN_BACKFILL_LOG_TEMPLATE = "artifact orphan backfill ok processed=%s deleted=%s skipped=%s failed=%s"
_ARTIFACT_REVISION_LOG_TEMPLATE = "artifact revision migration ok processed=%s migrated=%s skipped=%s failed=%s"

_APP_SAFE_LOG_EVENTS: tuple[tuple[str, str], ...] = (
    (_SKILL_SCAN_OK_LOG_TEMPLATE, "skill_scan_ok"),
    (_PLUGIN_SCAN_OK_LOG_TEMPLATE, "plugin_scan_ok"),
    (TASK_RUNNER_STARTED_LOG_TEMPLATE, "task_runner_started"),
    (TASK_RUNNER_STOPPED_LOG_TEMPLATE, "task_runner_stopped"),
    (_ARTIFACT_BACKFILL_LOG_TEMPLATE, "artifact_backfill_completed"),
    (_ARTIFACT_SESSION_BACKFILL_LOG_TEMPLATE, "artifact_session_backfill_completed"),
    (_ARTIFACT_KIND_BACKFILL_LOG_TEMPLATE, "artifact_kind_backfill_completed"),
    (_ARTIFACT_ORPHAN_BACKFILL_LOG_TEMPLATE, "artifact_orphan_backfill_completed"),
    (_ARTIFACT_REVISION_LOG_TEMPLATE, "artifact_revision_migration_completed"),
    ("artifact backfill failed", "artifact_backfill_failed"),
    ("artifact session backfill failed", "artifact_session_backfill_failed"),
    ("artifact kind backfill failed", "artifact_kind_backfill_failed"),
    ("artifact orphan backfill failed", "artifact_orphan_backfill_failed"),
    ("artifact revision migration failed", "artifact_revision_migration_failed"),
    ("skill startup scan failed; dashboard refresh available as fallback", "skill_scan_failed"),
    ("plugin lifespan scan failed; dashboard refresh available as fallback", "plugin_scan_failed"),
    ("TaskRunner start failed", "task_runner_start_failed"),
    ("TaskRunner stop failed", "task_runner_stop_failed"),
    ("dispatch_once tick failed", "task_dispatch_failed"),
    ("worker crashed unexpectedly: task=%s run=%s", "task_worker_crashed"),
    ("worker %s did not cancel within grace; leaving", "task_worker_cancel_timeout"),
)


def _configure_execution_logging() -> None:
    """Bind trusted execution facts without changing external log formatting."""
    from app.application.telemetry_semantics import (
        EXECUTION_LOG_TEMPLATE, execution_log_snapshot,
    )
    from app.infrastructure.observability.logging import (
        configure_execution_context, register_safe_event,
    )
    from app.application.telemetry_details import validate_details, flatten_details, project_details
    from app.application.telemetry_contract import project_execution_attributes, completion_event, EXECUTION_ATTRIBUTE_KEYS, CONTENT_ATTRIBUTE_KEYS
    from app.infrastructure.observability.setup import configure_ring_buffer_attributes, configure_semantics_registry
    from app.application import telemetry_semantics
    from app.domain.usage import compute_normalized_tokens
    configure_semantics_registry(telemetry_semantics)
    telemetry_semantics.set_normalized_token_computer(compute_normalized_tokens)
    configure_ring_buffer_attributes(EXECUTION_ATTRIBUTE_KEYS - CONTENT_ATTRIBUTE_KEYS)
    configure_execution_context(execution_log_snapshot, project_context=project_execution_attributes,
                                completion_event=completion_event, execution_keys=EXECUTION_ATTRIBUTE_KEYS,
                                content_keys=CONTENT_ATTRIBUTE_KEYS, validate_details=validate_details,
                                flatten_details=flatten_details, project_details=project_details)
    register_safe_event(EXECUTION_LOG_TEMPLATE, "execution_completed")
    register_safe_event("budget_denied kind=%s", "nagent.budget.denied")


def _wire_log_sanitizer(information_flow_service, max_bytes: int = 1024000) -> None:
    """Atomically publish the ready log sanitizer + span-attr sanitizer.

    Spec-261027: called only once the InformationFlowService secret catalog
    exists, so the whole security-annotated assembly reaches consumers in one
    publish (no half-wired window). Before this runs, startup logs use the
    baseline credential rules. The same ``LogSanitizer``
    instance backs both the stderr/OTel projection and the span-attribute
    sanitizer, so a known secret is redacted in every outlet.
    """
    from app.application.telemetry_semantics import configure_span_attribute_sanitizer
    from app.application.telemetry_details import configure_details
    from app.infrastructure.observability.logging import (
        LogSanitizer,
        prepare_sanitizer,
    )

    secrets = frozenset()
    try:
        catalog = getattr(information_flow_service, "secrets", None)
        catalog_secrets = getattr(catalog, "secret_values", None)
        if catalog_secrets:
            secrets = frozenset(v for v in catalog_secrets if isinstance(v, str) and v)
    except Exception:
        secrets = frozenset()
    sanitizer = LogSanitizer()
    sanitizer.configure_secret_catalog(secrets)
    prepare_sanitizer(sanitizer, max_bytes=max_bytes)
    configure_span_attribute_sanitizer(sanitizer.sanitize)
    configure_details(sanitizer.sanitize, max_bytes)
    from app.infrastructure.observability.http_capture import configure_capture_limit
    configure_capture_limit(max_bytes)


def _configure_logging() -> None:
    """Configure root logger so application INFO logs are visible.

    uvicorn 0.30+ 默认 LOGGING_CONFIG 不再为 root logger 配置 handler/level，
    导致应用层 logger.info() 因 root logger 无 handler 且 effective level 回落
    到 WARNING 而完全静默（仅 uvicorn.access logger 单独配置仍可见）。这里在
    FastAPI 工厂启动时显式配置 root logger，保证 HTTP 服务的应用日志可见。
    CLI 只复用本模块的服务装配，不应因此开启 INFO 日志。

    日志合同（spec-261024-otel-observability）：应用自有 stderr handler 使用
    安全 JSON formatter（仅白名单字段与事件码，消息正文/参数/异常不外发）；
    已有外部 handler 的格式不被覆盖。观测启用且存在 LoggerProvider 时 root
    恰好附加一个投影副本 OTel bridge（本地 local-only 模式无 LoggerProvider，
    故不附加）。import 本模块无副作用。
    """
    from app.application.usage_service import API_CALL_LOG_TEMPLATE
    from app.infrastructure.observability.logging import (
        SafeEventJsonFormatter,
        SafeLogFilter,
        ensure_sanitizer,
        attach_observability_log_bridge,
        register_safe_event,
    )

    ensure_sanitizer()
    _configure_execution_logging()
    for template, event_code in (
        *_APP_SAFE_LOG_EVENTS,
        (API_CALL_LOG_TEMPLATE, "llm_api_call"),
    ):
        register_safe_event(template, event_code)
    root = logging.getLogger()
    if not root.handlers:
        # basicConfig-equivalent, but with the safe JSON formatter (and
        # skipped entirely when an external consumer already configured
        # handlers -- their formats stay untouched).
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(SafeEventJsonFormatter())
        handler.addFilter(SafeLogFilter())
        root.addHandler(handler)
        root.setLevel(logging.INFO)
    attach_observability_log_bridge()


logger = logging.getLogger(__name__)


class _BuiltinWebFetcherAdapter:
    """WebFetcher shim that reuses BuiltinToolExecutor's _web_fetch impl."""

    def __init__(
        self,
        workspace_root,
        timeout_seconds: float,
        max_bytes: int,
        allow_private_urls: bool,
    ) -> None:
        from app.infrastructure.tools.builtin import BuiltinToolExecutor

        self._executor = BuiltinToolExecutor(
            workspace_root,
            web_fetch_timeout_seconds=timeout_seconds,
            web_fetch_max_bytes=max_bytes,
            web_fetch_allow_private_urls=allow_private_urls,
        )

    async def fetch(self, url: str) -> dict:
        try:
            return self._executor._web_fetch(url, "text")
        except PermissionError as exc:
            return {"status": "error", "error": str(exc)}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}


def _make_provider_factory(settings: Settings, telemetry: Any,
                           billing_identity_map: Any | None = None):
    """Build the provider factory, binding the chat-attempt telemetry
    callback (facade method) into every OpenAI-compatible provider.

    计价身份与 Provider 实例绑定：每个 provider 实例由其配置在工厂期绑定
    自己的身份解析闭包（(配置 ID, 请求模型) -> 受信身份），观测侧 ChatAttempt
    经该闭包冻结的身份永远对应实际服务请求的实例——即使实例选定与迭代消费
    之间发生 active provider 热切换（并发隔离，身份不读切换后的当前配置）。
    """
    from app.application.telemetry_semantics import register_model_name

    telemetry_callback = (
        telemetry.begin_chat_attempt if settings.otel_enabled else None
    )

    def _bind_instance_identity(config_id: str):
        """返回绑定到该 provider 实例配置的遥测回调包装：attempt 的身份
        解析器按本实例的配置 ID 在受信映射中精确查找，不接受调用方覆盖。"""
        def callback(*, model, stream, provider):
            return telemetry.begin_chat_attempt(
                model=model, stream=stream, provider=provider,
                billing_identity_resolver=(
                    lambda requested_model, _provider:
                    billing_identity_map.get((config_id, requested_model))
                ),
            )
        return callback

    def _provider_factory(cfg: ProviderConfig, api_key: str):
        # Bounded registrar: the configured model becomes an allowed value so
        # map_model_name emits its real name instead of "other" (low-card;
        # per-request overrides stay bounded and unregistered -> "other").
        try:
            register_model_name(cfg.model)
        except Exception:  # observability-only, never affects business
            pass
        instance_callback = telemetry_callback
        # 仅在受信身份映射实际配置时绑定实例级解析器；空映射保持直连回调
        # （空映射查询恒 None，与全局 resolver 收口行为一致，不改变既有接线契约）
        if telemetry_callback is not None and billing_identity_map:
            instance_callback = _bind_instance_identity(cfg.id)
        if cfg.provider_type == "openai-compatible":
            return OpenAICompatibleProvider(
                cfg.base_url, api_key, cfg.model,
                telemetry_callback=instance_callback,
                extra_headers=cfg.extra_headers,
            )
        if cfg.provider_type == "anthropic":
            return AnthropicProvider(
                cfg.base_url, api_key, cfg.model, cfg.extra_headers,
                telemetry_callback=instance_callback,
            )
        raise RuntimeError(f"unsupported provider_type: {cfg.provider_type}")

    return _provider_factory


def _provider_factory(cfg: ProviderConfig, api_key: str):
    """Legacy no-telemetry factory kept for direct tests/back-compat."""
    from app.application.telemetry_semantics import NoopTelemetry

    return _make_provider_factory(Settings(), NoopTelemetry())(cfg, api_key)


def _run_sync(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    result = {}

    def runner():
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=runner)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _mask_app_id(app_id: str) -> str:
    return f"{app_id[:4]}****" if len(app_id) > 4 else "****"


class _SystemClock:
    """Production clock: returns the current UTC time as an ISO-8601 string.

    Used by DelegationRunService / ChildAgentExecutor / DelegationService
    which accept an injectable clock for testability.
    """

    def now_iso(self) -> str:
        return datetime.now(timezone.utc).isoformat()


async def _seed_legacy_knowledge_base(service: KnowledgeService, settings: Settings) -> None:
    existing = await service.list_bases()
    if existing or not (settings.kb_enabled and settings.kb_base_url.strip()):
        return
    await service.create_base(
        KnowledgeBaseCreateInput(
            id="legacy-n-kb",
            name="Legacy N-KB",
            description="Legacy N-KB seeded from N_AGENT_KB_* settings.",
            base_type=KnowledgeBaseType.N_KB,
            base_url=settings.kb_base_url,
            dataset_id="",
            enabled=True,
            default_top_k=settings.kb_default_top_k,
            default_min_score=settings.kb_default_min_score,
        )
    )


async def _seed_and_activate(
    registry: SQLiteProviderRegistry,
    holder: ActiveProviderHolder,
    settings: Settings,
) -> None:
    existing = await registry.list_providers()
    if not existing and settings.provider_base_url and settings.provider_model:
        service = ProviderService(registry, holder)
        await service.create_provider(
            ProviderCreateInput(
                name="default",
                base_url=settings.provider_base_url,
                model=settings.provider_model,
                api_key=settings.provider_api_key or "seed",
            )
        )
    active = await registry.get_active()
    if active is None:
        all_providers = await registry.list_providers()
        if all_providers:
            active = await registry.set_active(all_providers[0].id)
    if active is not None:
        secret = await registry.get_secret(active.id) or ""
        await holder.swap(active, secret)


@dataclass(frozen=True)
class ApplicationServices:
    settings: Settings
    memory_store: SQLiteMemoryStore
    provider_registry: SQLiteProviderRegistry
    provider_holder: ActiveProviderHolder
    provider_service: ProviderService
    tool_service: ToolService
    mcp_service: McpService
    chat_service: ChatCompletionService
    session_service: SessionService
    model_service: ModelService
    gateway_registry: SQLiteGatewaySessionRegistry
    gateway_service: GatewayService
    schedule_service: ScheduleService
    schedule_delivery_service: ScheduleDeliveryService
    scheduler_runner: SchedulerRunner
    skill_service: SkillService
    skill_usage_store: SkillUsageStore
    skill_pending_store: SkillPendingStore
    skill_backup_store: SkillBackupStore
    skill_evolution_service: SkillEvolutionService
    skill_curator_service: SkillCuratorService
    curator_state_store: SqliteCuratorStateStore
    plugin_service: PluginService
    knowledge_service: KnowledgeService
    external_memory_service: ExternalMemoryService | None
    external_memory_provider_service: ExternalMemoryProviderService | None
    feishu_im_adapter: FeishuImAdapter | None
    platform_registry: PlatformRegistry
    platform_service: PlatformService
    health_snapshot: Callable[[], dict]
    policy_dashboard_service: PolicyDashboardService
    task_security_dashboard_service: TaskSecurityDashboardService
    task_config_service: TaskConfigService
    tool_approval_service: GatewayToolApprovalService
    image_store: LocalImageStore
    usage_service: UsageService | None = None
    agent_run_service: AgentRunService | None = None
    sandbox_dashboard_service: "SandboxDashboardService | None" = None
    sandbox_manager: "_SandboxManager | None" = None
    host_terminal_dashboard_service: "HostTerminalDashboardService | None" = None
    # Task 子域服务 (T18). schema 迁移失败时 task_registry 为 None，其余服务
    # 也为 None；lifespan 不启动 dispatcher，health 报不健康。
    task_service: TaskService | None = None
    task_run_service: TaskRunService | None = None
    task_runner: TaskRunner | None = None
    # Browser 子域服务 (T10). None when browser_enabled=False.
    browser_service: BrowserService | None = None
    browser_dashboard_service: "BrowserDashboardService | None" = None
    browser_confirmation_service: "BrowserConfirmationService | None" = None
    browser_novnc_proxy: "BrowserNoVncProxy | None" = None
    # Artifact 子域服务 (T14). None when artifacts_enabled=False.
    artifact_service: ArtifactService | None = None
    # Delegation 子域服务 (T6-T14). None when delegation_enabled=False.
    delegation_registry: "SQLiteDelegationRegistry | None" = None
    delegation_service: "DelegationService | None" = None
    delegation_run_service: "DelegationRunService | None" = None
    delegation_tool_executor: "DelegateAgentsToolExecutor | None" = None
    child_agent_executor: "ChildAgentExecutor | None" = None
    # 配置迁移包服务. 默认值形式追加在类尾: 自 usage_service 起本 dataclass 全是
    # 带默认值字段, 无默认值字段追加会触发 TypeError.
    config_bundle_service: ConfigBundleService | None = None
    # Observability (T5): OTel runtime handle + shared semantics facade.
    observability_handle: Any = None
    telemetry: Any = None
    # OTel link config (C 类运行时配置): assembled unconditionally, like
    # task_config_service, so saved overrides apply regardless of the
    # otel_enabled B 类开关.
    otel_link_config_service: OtelLinkConfigService | None = None
    # Evaluation 子域服务 (T20). None when evaluation_enabled=False（B 类
    # 总闸关闭：worker/路由/捕获 hook/Judge 全部缺省，E2E 兼容）。
    evaluation_config_service: Any = None
    evaluation_store: Any = None
    evaluation_ledger_service: Any = None
    evaluation_evidence_store: Any = None
    evaluation_worker: Any = None
    evaluation_delivery_worker: Any = None
    evaluation_capture: Any = None
    evaluation_deletion_service: Any = None
    evaluation_review_service: Any = None
    evaluation_gauge_holder: Any = None
    evaluation_langfuse_sink: Any = None
    # 评估工作台管理面服务（T8 组合根装配；None when evaluation_enabled=
    # False）。HTTP 组合根专用，CLI 容器 EvaluationServices 不承载。
    evaluation_admin_service: Any = None
    evaluation_annotation_service: Any = None
    evaluation_analytics_service: Any = None
    evaluation_execution_service: Any = None
    # 证据闭环装配值（plan T11）：图片副本存储 / 任务终态 reconciler。
    # None when evaluation_enabled=False；终态服务还受 evaluation_task_
    # terminal_enabled（B 类）与 task/artifact 子域门控。
    evaluation_image_store: Any = None
    evaluation_task_terminal_service: Any = None


def _validate_host_terminal_host_mapping(
    settings: Settings, authority_paths: tuple[Path, Path]
) -> None:
    """Validate host path descriptors without touching the host filesystem."""
    host_workspace = settings.host_terminal_host_workspace_root
    host_skills = settings.host_terminal_host_skills_root
    if host_workspace is None or host_skills is None:
        raise ValueError("host_terminal_host_mapping_invalid")
    normalized_workspace = Path(str(host_workspace))
    normalized_skills = Path(str(host_skills))
    if (
        not normalized_workspace.is_absolute()
        or not normalized_skills.is_absolute()
        or normalized_workspace != Path(*normalized_workspace.parts)
        or normalized_skills != Path(*normalized_skills.parts)
        or ".." in normalized_workspace.parts
        or ".." in normalized_skills.parts
    ):
        raise ValueError("host_terminal_host_mapping_invalid")
    try:
        relative_skills = settings.skills_root.relative_to(settings.workspace_root)
    except ValueError as exc:
        raise ValueError("host_terminal_host_mapping_invalid") from exc
    if (
        relative_skills == Path(".")
        or host_workspace / relative_skills != host_skills
    ):
        raise ValueError("host_terminal_host_mapping_invalid")
    if any(
        descriptor == authority
        or descriptor.is_relative_to(authority)
        or authority.is_relative_to(descriptor)
        for descriptor in (host_workspace, host_skills)
        for authority in authority_paths
    ):
        raise ValueError("host_terminal_host_mapping_invalid")


def _attempt_cost_result(
    *,
    status: str,
    reason: str | None,
    pricing_version: str | None = None,
    price_id: str | None = None,
    amount_usd: float = 0.0,
    cost_decimal: str | None = None,
    components: dict | None = None,
    identity: tuple[str, str] | None = None,
) -> dict:
    """AttemptCost 的观测结果 dict（T4 扩展契约，老键语义不变）。

    unknown 沿用旧 0.0 金额占位（观测侧不消费该占位）；estimated 由调用方
    覆盖 amount_usd/cost_decimal/components。currency 固定 USD（Domain 不变量）；
    受信计费身份（已知时）随结果携带，供观测出口做安全投影。
    """
    return {
        "amount_usd": amount_usd,
        "status": status,
        "pricing_version": pricing_version,
        "price_id": price_id,
        "cost_decimal": cost_decimal,
        "components": components,
        "currency": "USD",
        "reason": reason,
        "billing_provider": identity[0] if identity else None,
        "billing_model": identity[1] if identity else None,
    }


def _canonical_decimal_string(value) -> str:
    """规范十进制字符串（无指数、无冗余尾零），供 cost_decimal 三后端逐字节
    一致。金额已通过 double 可表示性判定（有效数字有限，局部高精度安全）。"""
    with localcontext() as ctx:
        ctx.prec = 60
        return format(Decimal(value).normalize(), "f")


# ---------------------------------------------------------------------------
# Evaluation 子域组合根助手（T20）
# ---------------------------------------------------------------------------

# worker 日调用预算启用时的估算参数（无定价目录能力的部署用 token 口径）
DEFAULT_EVALUATION_PER_CALL_TOKENS: int = 2000
# 视觉 Judge 单次调用图片价格上界（USD；plan T4/T11 部署级保守上界）。
# pricing catalog 无图片计价项，组合根以固定保守上界供预算纪律——vision
# 作业预留 = 文本估价 + 本上界；未注入价格上界的 vision 作业一律
# skipped(budget_exhausted, price_unknown)（绝不无上限调用视觉模型）。
EVALUATION_VISION_PRICE_UPPER_BOUND_USD = Decimal("0.50")


def _evaluation_capture_policy(config_service: Any):
    """C 类配置 -> T16 抽样策略（捕获点逐次查询；enabled=False 返回
    None 表示捕获总闸关闭）。current_sync 永不抛错（内部 fail-safe
    last-known-good），捕获路径绝不阻塞业务。"""
    from app.application.evaluation_capture import EvaluationSamplingPolicy

    cfg = config_service.current_sync()
    if not cfg.evaluation_enabled:
        return None
    return EvaluationSamplingPolicy(
        policy_version=cfg.evaluation_sampling_policy_version,
        rate=cfg.evaluation_sampling_rate,
        failure_rate=cfg.evaluation_failure_sampling_rate,
        session_source_allowlist=cfg.evaluation_session_source_allowlist,
    )


def _evaluation_applicability_policy_provider(store: Any):
    """采集端适用性判定的有效启用定义策略（T3，spec-261216 准入与适用性）。

    与 worker 线上选择（``definitions_for_target``）同一语义：agent_run
    目标成员 + 自动方法（deterministic/llm_judge）+ online_enabled=True。
    返回启用 definition_id 集合（空集合合法 = 全部未选）；读取失败返回
    None（采集端按"策略不可用"拒采并计数）。同步直读（捕获入口为同步
    路径，单表查询开销可忽略）。"""
    def _provider():
        try:
            rows = store.list_definitions_with_usage_sync(
                target_kind="agent_run"
            )
        except Exception:
            logger.warning(
                "evaluation applicability policy read failed; capture "
                "refused",
                exc_info=True,
            )
            return None
        return frozenset(
            str(row["definition_id"])
            for row in rows
            if (row.get("usage") or {}).get("online_enabled")
            and row.get("method") in ("deterministic", "llm_judge")
        )

    return _provider


def _evaluation_current_call_ceiling(
    config_service: Any, *, static_fallback: int = 0
) -> int | None:
    """C 类日调用上限热读（worker 预留点逐次查询；#11）。current_sync
    内部 fail-safe（last-known-good），0 = 显式不设上限 -> None；热读
    异常回退启动期静态值（24 项三方审阅 #15——回退 None 会让 worker
    预算预留失效，等于绕过启动期保护）。"""
    try:
        cfg = config_service.current_sync()
    except Exception:
        logger.warning(
            "evaluation call ceiling hot read failed; falling back to "
            "startup static value",
            exc_info=True,
        )
        ceiling = int(static_fallback or 0)
        return ceiling or None
    ceiling = int(cfg.evaluation_daily_call_ceiling or 0)
    return ceiling or None


def _evaluation_capacity_usage(store: Any, snapshots_root: Path):
    """容量探针：pending 作业数（queued/running）+ 证据正文总字节。

    只读直连账本 DB（评估子域独立文件），失败按 0 容量容忍放行——
    探针失败不应阻断捕获（service 层 None=不判定语义不适用于此处，
    返回零值保证保守放行而非误拒）。"""
    import sqlite3 as _sqlite3

    from app.application.evaluation_service import EvaluationCapacityUsage

    try:
        conn = _sqlite3.connect(str(store.path))
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM evaluation_jobs "
                "WHERE status IN ('queued', 'running')"
            ).fetchone()
            pending_jobs = int(row[0] if row else 0)
        finally:
            conn.close()
    except Exception:
        logger.warning("evaluation capacity probe (jobs) failed", exc_info=True)
        pending_jobs = 0
    evidence_bytes = 0
    try:
        if snapshots_root.exists():
            for path in snapshots_root.rglob("*.json"):
                try:
                    evidence_bytes += path.stat().st_size
                except OSError:
                    continue
    except Exception:
        logger.warning("evaluation capacity probe (bytes) failed", exc_info=True)
    return EvaluationCapacityUsage(
        pending_jobs=pending_jobs, evidence_bytes=evidence_bytes
    )


async def _evaluation_evidence_sweep_loop(
    evidence_store: Any,
    *,
    interval_seconds: float = 3600.0,
) -> None:
    """证据 TTL 回收生产调度（#18）：周期执行 evidence_store.sweep()。

    sweep 单轮有界（max_files 预算），失败隔离为 warning 不中断循环；
    停止经任务取消（lifespan 取消语义，与 gauge 刷新循环一致）。此前
    sweep 只有测试调用，生产从未调度——过期证据与崩溃残留临时文件
    永不回收。"""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            report = await evidence_store.sweep()
            deleted = int(report.get("deleted_files", 0) or 0)
            if deleted:
                logger.info(
                    "evaluation evidence sweep: deleted_files=%s", deleted
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "evaluation evidence sweep failed", exc_info=True
            )


# 服务端 fixture 事实（合成测试事实，非个人记忆；plan T7）
_SCENARIO_MEMORY_FACTS = {
    "file_1": "文件记忆1",
    "mem0-e2e-test": "喜欢樱桃",  # 已冻结的 v2–v4
    "mem0-e2e-test-v5": "喜欢西瓜",
}


async def _scenario_prepare_memory(binder: Any, ledger: Any, session_id: str,
                                   alias: str, fact: str, context: Any = None) -> Any:
    """Persist ownership intent before a possibly partial external write."""
    execution_id = str((context or {}).get("execution_id") or "")
    case_id = str((context or {}).get("case_id") or "")
    business_key = None
    if execution_id and case_id and ledger is not None:
        from app.domain.evaluation.scenario_resources import ResourceIntent
        business_key = f"{execution_id}:{case_id}:memory_binding:{session_id}.{alias}"
        await ledger.register_intent(ResourceIntent(
            business_key=business_key, execution_id=execution_id, case_id=case_id,
            resource_kind="memory_binding", release_rule="release_active_resources",
            retention_rule="retain_evidence_default", external_id=f"{session_id}|{alias}",
        ))
    try:
        receipt = await asyncio.to_thread(binder.prepare, session_id, alias, fact=fact)
    except BaseException:
        if business_key:
            await ledger.mark_unknown(business_key, reason="memory prepare failed or cancelled")
        raise
    if business_key:
        ref = str(receipt.get("project_dir") or receipt.get("user_id") or "")
        await ledger.confirm_owned(business_key, external_id=f"{session_id}|{alias}", ref=ref)
    return receipt


async def _scenario_task_agent_runs(service: Any, session_id: str, task_run_ids: set[int]) -> dict[int, list]:
    """Use registered AgentRuns belonging to these TaskRuns, not task IDs."""
    refs: dict[int, list] = {}
    for run in await asyncio.to_thread(service.list_for_session, session_id):
        task_run_id = run.get("task_run_id")
        if task_run_id in task_run_ids and run.get("session_id") == session_id:
            refs.setdefault(task_run_id, []).append({"run_id": run["id"], "session_id": session_id})
    return refs


async def _scenario_artifact_record(service: Any, art: Any) -> dict[str, Any]:
    """Read the actual task artifact body for evaluation, never its summary."""
    kind = art.kind.value if hasattr(art.kind, "value") else str(art.kind)
    row = {"id": art.id, "name": art.name, "kind": kind,
           "origin_ref": next((str(label)[len("origin_ref="):] for label in (art.labels or ())
                               if str(label).startswith("origin_ref=")), None)}
    if kind in ("markdown", "text", "document", "code", "html", "json", "data", "csv"):
        data, _ = await service.get_content(art.id)
        if len(data) > 256 * 1024:
            raise ValueError("artifact evidence exceeds 256 KiB; refusing partial content")
        row["content"] = data.decode("utf-8")
    return row


async def _evaluation_ledger_maintenance_loop(
    ledger: Any,
    *,
    interval_seconds: float = 300.0,
) -> None:
    """场景资源账本生产调度（D110/D111）：周期 expire_retention（保留期
    TTL 到期清理）+ recover_stalled（租约过期的未收敛账目收养恢复）。
    此前两者只有测试与一次性对账调用，生产从未调度——遗留 owned/
    unknown 账目无人收敛、retained 记录 TTL 到期不清理。失败隔离为
    warning 不中断循环；停止经任务取消（与证据 sweep 循环一致）。"""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await ledger.expire_retention()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "evaluation ledger retention sweep failed", exc_info=True
            )
        try:
            await ledger.recover_stalled()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "evaluation ledger stalled recovery failed", exc_info=True
            )


def _langfuse_sink_settings_ready(settings: Settings) -> bool:
    """Langfuse sink 连接完整性校验（B 类四字段同时为空或同时非空）。

    返回 True 表示 sink 已配置；False 表示 sink 关闭；部分设置抛
    ValueError（装配期 fail-fast，不静默降级）。"""
    fields = (
        settings.evaluation_langfuse_base_url,
        settings.evaluation_langfuse_public_key,
        settings.evaluation_langfuse_secret_key,
        settings.evaluation_langfuse_project,
    )
    if all(fields):
        return True
    if not any(fields):
        return False
    raise ValueError(
        "evaluation_langfuse_base_url/public_key/secret_key/project 必须"
        "同时提供或同时为空（B 类启动期绑定）"
    )


def _evaluation_judge_cfg(settings: Settings) -> tuple[str, str, str]:
    """Judge provider B 类三字段元组（判定用单一来源）。

    worker 装配 fail-fast、工作台 judge_ready 与 lifespan 预设注册
    共用同一元组，避免三字段清单多处拷贝漂移。"""
    return (
        settings.evaluation_judge_provider_base_url,
        settings.evaluation_judge_provider_api_key,
        settings.evaluation_judge_provider_model,
    )


def _evaluation_judge_env_ready(settings: Settings) -> bool:
    """Judge env 三字段同时非空判定（不抛错版，单一来源）。

    合并判定场景（admin 就绪 / execution readiness / 启动预算校验）使用
    本函数；partial fail-fast 由 _evaluation_judge_ready 承担。"""
    return all(_evaluation_judge_cfg(settings))


def _evaluation_judge_ready(settings: Settings) -> bool:
    """Judge 是否已配置（对齐 _langfuse_sink_settings_ready 先例）。

    三字段同时非空返回 True；同时为空返回 False（Judge 未配置）；
    部分提供抛 ValueError（装配期 fail-fast，不静默降级）。"""
    fields = _evaluation_judge_cfg(settings)
    if any(fields) and not all(fields):
        raise ValueError(
            "evaluation_judge_provider_base_url/api_key/model 必须同时"
            "提供或同时为空（B 类启动期绑定）"
        )
    return _evaluation_judge_env_ready(settings)


def _redact_base_url_host(raw: str | None) -> str | None:
    """base_url 脱敏投影：仅 scheme://host，剥离 userinfo/端口/路径/
    查询串/片段；IPv6 重建方括号（hostname 已去括号）。无法解析或不
    完整返回 None，绝不回显原始 URL。"""
    try:
        parts = urllib.parse.urlsplit(raw or "")
        if parts.scheme and parts.hostname:
            host_name = parts.hostname
            if ":" in host_name:  # IPv6 重建括号（hostname 已去括号）
                host_name = f"[{host_name}]"
            return f"{parts.scheme}://{host_name}"
    except ValueError:
        pass
    return None


def _evaluation_vision_gate(
    *,
    evaluation_enabled: bool = True,
    vision_enabled: bool,
    data_release_enabled: bool,
    provider_ready: bool,
    budget_sufficient: bool,
) -> tuple[bool, str | None]:
    """视觉 Judge 出站门（plan T4，spec 组件 2）：五条件 AND——

    0. C 类 evaluation_enabled（评估运行开关，关闭即整个评估运行面
       停摆，vision 出站随之拒绝；policy_denied）；
    1. B 类 evaluation_vision_enabled（部署级总闸，env-only）；
    2. C 类 evaluation_vision_data_release_enabled（数据释放策略，允许
       该图发往指定 Provider）；
    3. C 类 evaluation_vision_provider_id 非空且 Provider 就绪
       （openai-compatible + supports_vision=True + secret 存在）；
    4. 预算足够（预算条件由 worker 预留路径单点执行：vision 价格未知/
       预留被拒分别落 price_unknown/budget_insufficient；本门恒 True，
       保持条件 AND 完整可测）。

    任一不满足按条件顺序取最早失败码：policy_denied / capability_
    disabled / policy_denied / vision_unavailable / budget_insufficient
    （码与 domain DETAIL_CODES 词表对齐，复审 2）。组合根闭包注入当前
    配置，Judge 适配器每次发送前重读（授权与出站目标同源：闭包以同一
    次解析的冻结供给快照计算 provider_ready，通过时该快照即本次出站
    唯一目标）。"""
    if not evaluation_enabled:
        return (False, "policy_denied")
    if not vision_enabled:
        return (False, "capability_disabled")
    if not data_release_enabled:
        return (False, "policy_denied")
    if not provider_ready:
        return (False, "vision_unavailable")
    if not budget_sufficient:
        return (False, "budget_insufficient")
    return (True, None)


async def _judge_provider_supply_snapshot(
    provider_id: str,
    provider_service: Any,
    registry: Any,
) -> tuple["Any | None", "JudgeSupplyOverride | None"]:
    """Judge Provider 供给严格读取（T4 判定的单一来源，不吞错）。

    读 provider_id -> 查 provider -> 验类型（openai-compatible）->
    取 secret -> 构造 JudgeSupplyOverride；返回 (provider 记录 | None,
    供给快照 | None)。读取异常向上传播：运行 resolver 在外层捕获回落
    env，投影路径按既有系统错误映射（不伪装缺失）。"""
    if not provider_id:
        return None, None
    from app.infrastructure.evaluation import JudgeSupplyOverride

    provider = await provider_service.get_provider(provider_id)
    if provider is None:
        return None, None
    supply = None
    if (
        provider.provider_type == "openai-compatible"
        and provider.base_url
        and provider.model
    ):
        api_key = await registry.get_secret(provider_id)
        if api_key:
            supply = JudgeSupplyOverride(
                base_url=provider.base_url,
                api_key=api_key,
                model=provider.model,
            )
    return provider, supply


async def _judge_vision_supply_snapshot(
    provider_service: Any,
    registry: Any,
    config_service: Any,
    *,
    provider_id: str | None = None,
) -> "JudgeVisionSupply | None":
    """vision Provider 供给严格读取（plan T4 单一来源，不吞错）。

    仅用独立绑定的 C 类 evaluation_vision_provider_id 与 Provider
    Registry 快照路径（与默认 Judge 供给链独立，不回落 env 基线）：
    查 provider -> 校验 supports_vision=True 与 openai-compatible ->
    取 secret -> 构造 JudgeVisionSupply。未配置/记录不存在/不支持视觉/
    缺 secret 返回 None（适配器落 vision_unavailable）；读取异常向上
    传播（resolver 外层吞为 unavailable，不伪装缺失）。

    ``provider_id`` 显式传入时不再二次读配置——组合根授权闭包以同一份
    cfg 同时取策略条件与 provider_id，保证授权与出站目标严格同源。"""
    if provider_id is None:
        provider_id = (
            await config_service.current()
        ).evaluation_vision_provider_id
    if not provider_id:
        return None
    from app.infrastructure.evaluation import JudgeVisionSupply

    provider = await provider_service.get_provider(provider_id)
    if provider is None or not getattr(provider, "supports_vision", False):
        return None
    if (
        provider.provider_type != "openai-compatible"
        or not provider.base_url
        or not provider.model
    ):
        return None
    api_key = await registry.get_secret(provider_id)
    if not api_key:
        return None
    return JudgeVisionSupply(
        provider_id=provider_id,
        base_url=provider.base_url,
        api_key=api_key,
        model=provider.model,
        supports_vision=True,
    )


async def _judge_supply_projection(
    resolved: Any,
    settings: Settings,
    *,
    provider_service: Any,
    registry: Any,
) -> dict[str, Any]:
    """judge-model 供给投影（T5：GET /chat/evaluations/judge-model 的
    投影函数；入参为路由端点单次严格读的 resolved 快照，同一响应内
    default_provider_id 与 config_version 绑定一致）。

    - 供给命中：复用 _judge_provider_supply_snapshot 严格读取（异常向
      上传播，按既有系统错误响应，不伪装缺失）；命中时 host 取
      provider.base_url，否则 env 基线就绪时取 env base_url，均无 ->
      null（不一直展示 env host 误报当前目标）；
    - judge_ready：env 就绪 OR Provider 完整供给；supply_source 取
      "provider"/"env"/None，effective_model 为有效供给的默认模型
      （partial env 不构成有效供给 -> None）；
    - env_baseline_model：如实投影 env 配置的 model 名，不依赖就绪
      状态（该字段保留不门控，供前端预填/回退显示）；
    - default_provider_missing：仅非空 id 且记录不存在 -> True（缺
      secret/类型不符/读取异常均不冒充"已删除"）；
    - provider_base_url_host：脱敏投影（_redact_base_url_host），密钥
      与原始 URL 绝不进入响应。"""
    provider_id = resolved.config.evaluation_judge_provider_id
    env_ready = _evaluation_judge_env_ready(settings)
    provider: Any | None = None
    supply: Any | None = None
    if provider_id:
        provider, supply = await _judge_provider_supply_snapshot(
            provider_id, provider_service, registry
        )
    if supply is not None:
        judge_ready = True
        supply_source: str | None = "provider"
        effective_model: str | None = supply.model
        host = _redact_base_url_host(supply.base_url)
    else:
        judge_ready = env_ready
        supply_source = "env" if env_ready else None
        effective_model = (
            (settings.evaluation_judge_provider_model or None)
            if env_ready
            else None
        )
        host = (
            _redact_base_url_host(settings.evaluation_judge_provider_base_url)
            if env_ready
            else None
        )
    return {
        "default_provider_id": provider_id,
        "config_version": resolved.version,
        "judge_ready": judge_ready,
        "supply_source": supply_source,
        "effective_model": effective_model,
        "env_baseline_model": settings.evaluation_judge_provider_model or None,
        "provider_base_url_host": host,
        "default_provider_name": (
            provider.name if provider is not None else None
        ),
        "default_provider_model": (
            provider.model if provider is not None else None
        ),
        "default_provider_missing": bool(provider_id) and provider is None,
    }


class _EvaluationJudgeNotConfiguredError(Exception):
    """未配置 Judge 或指标无对应 Judge（n1：专用异常类替代动态贴
    error_type 属性；worker 按 error_type 分类终结 job，不重试）。"""

    error_type = "permanent_error"


class _ScenarioActiveStopper:
    """场景活跃资源停止端口（plan T9：browser 真实关闭）。

    browser：按 browser_session_id 回查会话——不存在或已 closed 视为
    已释放（幂等，不做二次关闭）；活跃会话经其绑定的 n_agent 会话
    调用既有 close_session 真实关闭，并在关闭后复核状态。task/
    acp_process/sandbox 真实停止通道随 T10+ 接入（当前生产装配无该
    类场景账目，返回 stopped 保持端口契约完整）。

    关闭失败不伪装 released：复核未 closed 时抛出，账本记录保持
    owned，由 recover_interrupted 再次收敛。browser_closer 由组合根
    后段回填（BrowserService 在账本之后创建，同
    _ScenarioEvidenceDeleter 的 memory_binder 回填模式）。"""

    def __init__(self) -> None:
        self._browser_closer: Any = None
        self._task_closer: Any = None
        self._acp_closer: Any = None

    def bind_browser_closer(self, closer: Any) -> None:
        self._browser_closer = closer

    def bind_task_closer(self, closer: Any) -> None:
        self._task_closer = closer

    def bind_acp_closer(self, closer: Any) -> None:
        self._acp_closer = closer

    async def stop(
        self, resource_kind: str, external_id: str,
        process_identity: str | None = None,
    ) -> str:
        if resource_kind == "task":
            # T10：回读终态在先——已终态（如固定命令题释放前已 succeeded）
            # 幂等视为已释放，不做二次取消（cancel_task 对终态抛
            # TaskStateError）；非终态取消并回读终态才算释放。取消失败/
            # 未终态抛出，账本记录保持 owned 由 recover_interrupted 再次收敛
            closer = self._task_closer
            if closer is None:
                raise RuntimeError("task stopper 未接线 task_closer")
            last_error: Exception | None = None
            for _ in range(2):
                try:
                    task = await closer.get_task(str(external_id))
                    status = getattr(task, "status", None)
                    value = getattr(status, "value", status)
                    if str(value) in ("cancelled", "succeeded", "failed",
                                      "expired"):
                        return "stopped"
                    await closer.cancel_task(str(external_id))
                    task = await closer.get_task(str(external_id))
                    status = getattr(task, "status", None)
                    value = getattr(status, "value", status)
                    if str(value) in ("cancelled", "succeeded", "failed",
                                      "expired"):
                        return "stopped"
                    last_error = RuntimeError(
                        f"task {external_id} 取消后未回读到终态（当前 {value}）"
                    )
                except Exception as exc:  # noqa: BLE001 - 如实重试
                    last_error = exc
            raise RuntimeError(
                f"task {external_id} 释放失败: {last_error}"
            )
        if resource_kind == "acp_process":
            # T12：按登记进程身份停止进程组（PID 复用防护：启动时刻
            # 不符拒绝杀，manual_attention）。runner 正常路径已在
            # run_target 结束时停止子进程，此处为中断场景安全网。
            closer = self._acp_closer
            if closer is None:
                raise RuntimeError("acp stopper 未接线 acp_closer")
            return await closer(str(external_id), process_identity)
        if resource_kind != "browser":
            return "stopped"
        closer = self._browser_closer
        if closer is None:
            raise RuntimeError("browser stopper 未接线 browser_closer")
        session = await closer.get_session_by_id(str(external_id))
        if session is None:
            return "stopped"
        status = getattr(session, "status", None)
        if getattr(status, "value", status) == "closed":
            return "stopped"
        bound = getattr(session, "bound_n_agent_session_id", None)
        if not bound:
            raise RuntimeError(
                f"browser session {external_id} 缺少绑定的 n_agent 会话"
            )
        last_error: Exception | None = None
        for _ in range(2):
            try:
                await closer.close_session(str(bound))
            except Exception as exc:  # noqa: BLE001 - 关闭失败如实重试
                last_error = exc
                continue
            session = await closer.get_session_by_id(str(external_id))
            if session is None:
                return "stopped"
            status = getattr(session, "status", None)
            if getattr(status, "value", status) == "closed":
                return "stopped"
            last_error = RuntimeError("close_session 后会话仍未 closed")
        raise RuntimeError(
            f"browser session {external_id} 关闭失败: {last_error}"
        )


class _ScenarioWorkspaceFileDeleter:
    """场景工作区文件删除端口（T10）：删除前复核内容 hash。

    hash 变更（清理时 worker 仍写入）返回 hash_changed 拒删；文件已
    不存在视为已释放（幂等）；只删 workspace_root 内的普通文件。"""

    def __init__(self, workspace_root: Any) -> None:
        self._workspace_root = workspace_root

    async def delete_file(self, ref: str, expected_sha256: str) -> str:
        import hashlib as _hashlib
        from pathlib import Path as _Path

        from app.infrastructure.evaluation.workspace_file_reader import (
            WorkspaceFileError,
            read_workspace_file,
        )

        root = _Path(self._workspace_root).resolve()
        relative = _Path(str(ref))
        if (
            relative.is_absolute() or ".." in relative.parts
            or not relative.parts
        ):
            raise WorkspaceFileError("workspace path invalid")
        target = root / relative
        if not target.exists():
            return "deleted"
        if not target.is_file():
            raise WorkspaceFileError("workspace requires regular file")
        data = target.read_bytes()
        digest = _hashlib.sha256(data).hexdigest()
        if expected_sha256 and digest != expected_sha256:
            return "hash_changed"
        target.unlink()
        return "deleted"


class _ScenarioEvidenceDeleter:
    """场景证据清理端口：路由到既有删除传播端口（tombstone/撤销语义
    不变，spec 6.2）。session 走 handle_session_deleted（账本可重入
    守卫防递归）；memory_binding 走场景记忆 binder 精确删除专用空间
    （T7）；未接线的证据类别 fail-fast，不假装删除成功。"""

    def __init__(self, deletion_service: Any, memory_binder: Any = None) -> None:
        self._deletion_service = deletion_service
        self._memory_binder = memory_binder

    async def delete_evidence(self, resource: Any) -> None:
        kind = resource.get("resource_kind")
        if kind == "session" and self._deletion_service is not None:
            await self._deletion_service.handle_session_deleted(
                str(resource.get("external_id") or ""),
                reason="scenario_evidence_cleanup",
            )
            return
        if kind == "memory_binding" and self._memory_binder is not None:
            external_id = str(resource.get("external_id") or "")
            session_id, _, alias = external_id.rpartition("|")
            if not session_id or not alias:
                raise NotImplementedError(
                    f"memory_binding external_id 形状非法: {external_id!r}"
                )
            self._memory_binder.delete(session_id, alias)
            return
        raise NotImplementedError(
            f"场景证据清理端口未接线: {kind!r}（随对应通道任务接入）"
        )


class _EvaluationTerminalManifestReader:
    """终态清单复合读取器（plan T6/T11 组合根装配）。

    权威路径：TaskService.task_terminal_manifest（complete_requested 完成
    意图事件投影——chat create_task 工具路径在 finalize 前落原子意图）。
    直连 finalize 回退：goal 模式 AgentExecutor finalize（TaskRunService
    _finalize_run）不落完成意图事件，按任务日志尾部最近一次 ``finished``
    事件合成完成信号（COMPLETED 结果才计 completion_reported；制品路径
    为空，reconciler 按注册项名精确匹配兜底——既有语义）。无 finished
    事件（取消等无清单终态）返回 None，由 reconciler 判分。"""

    # 尾读窗口：完成/终态事件总在日志尾部附近（终态后不再追加心跳）
    _TAIL_LIMIT = 20

    def __init__(self, primary: Any, task_registry: Any) -> None:
        self._primary = primary
        self._registry = task_registry

    async def load(self, task_id: str) -> dict[str, Any] | None:
        manifest = await self._primary.task_terminal_manifest(task_id)
        events = await self._registry.list_events_tail(
            task_id, self._TAIL_LIMIT
        )
        registrations_finished = set()
        for event in events:  # 尾读新->旧；首个 finished 即最近终态
            if event.kind == "artifact_registration_finished":
                registrations_finished.add(event.run_id)
                continue
            if event.kind != "finished":
                continue
            payload = event.payload if isinstance(event.payload, dict) else {}
            if payload.get("artifact_registration_pending") \
                    and event.run_id not in registrations_finished:
                return None
            traceparent = payload.get("traceparent")
            if manifest is not None:
                return {**manifest, "traceparent": traceparent or manifest.get("traceparent")}
            if str(payload.get("outcome") or "") == "completed":
                return {
                    "task_id": task_id,
                    "completion_reported": True,
                    "summary": str(payload.get("summary") or ""),
                    "artifacts": [],
                    "run_id": event.run_id,
                    "traceparent": traceparent,
                    "requested_at": None,
                }
            return None
        return manifest


class _EvaluationTaskTerminalNotifyAdapter:
    """任务终态通知复合适配器（plan T6/T11 组合根装配）。

    包装既有 TaskNotifier（飞书投递适配器）：先原样投递（既有语义与
    异常传播不变），随后按键唤醒评估终态 reconciler（notify_task_
    terminal 仅唤醒有效 pending 关联，否则丢弃并计数）。唤醒失败隔离
    计数，绝不影响投递结果与任务终态转移。"""

    def __init__(self, inner: Any, terminal_service: Any) -> None:
        self._inner = inner
        self._terminal = terminal_service

    async def deliver(self, task: Any, terminal_event: Any) -> Any:
        result = await self._inner.deliver(task, terminal_event)
        try:
            await self._terminal.notify_task_terminal(task.id)
        except Exception:
            logger.warning(
                "evaluation task terminal notify failed: task_id=%s",
                getattr(task, "id", ""),
                exc_info=True,
            )
        return result


class _EvaluationJudgeDispatch:
    """按 definition.metric_name 路由到 LLMJudgeEvaluator 实例。

    未配置 Judge 或未知指标抛专用异常（error_type='permanent_error'）：
    worker 按 error_type 分类终结 job（不重试），不冒充网络错误。"""

    def __init__(self, by_metric: dict, *, configuration_fingerprint: Any = None) -> None:
        self._by_metric = by_metric
        self._configuration_fingerprint = configuration_fingerprint

    async def evaluate(self, definition: Any, snapshot: Any, **kwargs: Any) -> Any:
        expected = snapshot.content.get("execution_fingerprint") if snapshot is not None else None
        if expected and self._configuration_fingerprint is not None:
            if expected != await self._configuration_fingerprint():
                raise _EvaluationJudgeNotConfiguredError("experiment configuration changed")
        # Stored definitions and queued jobs can still reference the old name.
        metric_name = definition.metric_name
        if metric_name == "rag.faithfulness":
            metric_name = "agent.answer_faithfulness"
        evaluator = self._by_metric.get(metric_name)
        if evaluator is None:
            raise _EvaluationJudgeNotConfiguredError(
                "judge provider 未配置或指标无对应 Judge: "
                f"{definition.metric_name!r}"
            )
        if metric_name != definition.metric_name:
            definition = replace(definition, metric_name=metric_name)
        # kwargs：worker 为 run_context 策略作业提供的本次调用专属检查
        # （T7，可选关键字透传；旧路径无 kwargs 保持两参数调用）
        return await evaluator.evaluate(definition, snapshot, **kwargs)

    async def aclose(self) -> None:
        """关闭全部底层 Judge HTTP 客户端（组合根生命周期收口）。"""
        for evaluator in self._by_metric.values():
            try:
                await evaluator.aclose()
            except Exception:
                logger.warning(
                    "judge evaluator close failed", exc_info=True
                )


async def _evaluation_gauge_refresh_loop(
    holder: Any,
    store: Any,
    *,
    capture_counters: Any = None,
    interval_seconds: float = 30.0,
) -> None:
    """Gauge 快照刷新循环（T10/T20）：读取 store 只读快照 + 本地捕获
    计数合并 producer 五指标，喂给 EvaluationSnapshotHolder。

    - producer 字段口径：store producer_state（N-KB producer 上报的
      高水位）与本地 CAPTURE_COUNTERS（n-agent producer）同键逐项相加
      ——两者是不同 producer 的累计计数，经同一聚合 Gauge 汇总；
    - T17 PRODUCER_INGRESS_COUNTERS（接收端健康键集与五指标不同）不
      并入本 Gauge（口径单源），经 producer_ingress_counters() 只读
      快照供 T21 管理面展示；
    - 刷新失败经 holder.record_refresh_failure 计数（refresh_gauges_
      from_store 内部隔离），不中断循环；停止经任务取消。"""
    from app.application.evaluation_telemetry import refresh_gauges_from_store

    while True:
        try:
            await refresh_gauges_from_store(holder, store)
            if capture_counters is not None:
                producer = dict(holder.get().get("producer") or {})
                local = capture_counters.snapshot()
                merged = {
                    key: int(producer.get(key, 0) or 0)
                    + int(local.get(key, 0) or 0)
                    for key in set(producer) | set(local)
                }
                holder.update(producer=merged)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("evaluation gauge refresh loop error", exc_info=True)
        await asyncio.sleep(interval_seconds)


def build_application_services(
    settings: Settings | None = None, *, observability_handle: Any = None
) -> ApplicationServices:
    settings = settings or Settings()
    if observability_handle is None:
        # Lazy import so tests can patch the setup module; also keeps the
        # disabled path free of any OTel SDK import at module load.
        from app.infrastructure.observability.setup import configure_observability

        _configure_execution_logging()
        observability_handle = configure_observability(settings)
    from app.application.telemetry_semantics import (
        NoopTelemetry, SemanticsTelemetry, _BILLING_IDENTITY_UNSET,
    )

    telemetry = SemanticsTelemetry() if settings.otel_enabled else NoopTelemetry()
    if settings.otel_enabled:
        # Shared by HTTP and independent CLI/ACP processes. Register before
        # constructing SDK clients; FastAPI middleware has its own lifecycle.
        from app.infrastructure.observability.instrumentors import instrument_clients

        instrument_clients(settings=settings)
    # Profiler composition-root wiring (T8): one sampler per Python PID,
    # created lazily per PID (fork-invariant), shared by the HTTP lifespan
    # and application_runtime (both assemble through this builder). Started
    # after construction/fork; registration gives the handle the 2s-bounded
    # stop callback included in the overall shutdown budget. The on_status
    # bridge keeps the profile signal in sync with the sampler (attach,
    # per-window failures/backoff, 3-strikes sampler_disabled). Note: if a
    # later step below raises, the already-started daemon sampler keeps
    # running until process exit -- register-with-handle happens before
    # start() precisely so shutdown still recovers it within its budget.
    if settings.profiling_enabled and observability_handle is not None:
        from app.infrastructure.observability.profiling import get_or_create_profiler

        on_status = getattr(observability_handle, "profiler_on_status", None)
        profiler = get_or_create_profiler(
            settings,
            instance_id=getattr(observability_handle, "instance_id", None),
            **({"on_status": on_status()} if callable(on_status) else {}),
        )
        if profiler is not None:
            profiler.register_with_handle(observability_handle)
            if profiler.start():
                # Clear the assembly-time profiler_not_configured fault:
                # the sampler is attached, so the signal must not keep the
                # overall status permanently degraded.
                mark_attached = getattr(
                    observability_handle, "mark_profiler_attached", None
                )
                if callable(mark_attached):
                    mark_attached()
            else:
                logger.warning(
                    "observability profiler failed to start; profile "
                    "signal stays degraded with the sampler error code"
                )
    memory_store = SQLiteMemoryStore(
        settings.sqlite_path,
        migration_protect_first_n=settings.context_compression_protect_first_n,
        migration_protect_last_n=settings.context_compression_protect_last_n,
    )
    summarizer = HeuristicSummarizer()
    registry = SQLiteProviderRegistry(settings.sqlite_path)
    gateway_registry = SQLiteGatewaySessionRegistry(settings.sqlite_path)
    # 受信计价身份映射：启动期解析一次，同时注入 holder（账本侧实例选择期
    # 解析）与 provider 工厂（观测侧身份与实例绑定），两条路径同源
    billing_identity_map = parse_model_billing_identity_map(
        settings.model_billing_identity_map
    )
    holder = ActiveProviderHolder(
        _make_provider_factory(settings, telemetry, billing_identity_map),
        billing_identity_map=billing_identity_map,
    )
    _run_sync(_seed_and_activate(registry, holder, settings))
    provider_service = ProviderService(registry, holder)
    builtin_executor = build_builtin_tool_executor(
        settings.workspace_root,
        web_fetch_timeout_seconds=settings.web_fetch_timeout_seconds,
        web_fetch_max_bytes=settings.web_fetch_max_bytes,
        web_fetch_allow_private_urls=settings.web_fetch_allow_private_urls,
    )
    # ------------------------------------------------------------------
    # Evaluation 子域（T20）。B 类 evaluation_enabled 总闸：False 时整个
    # 子域不装配（worker/投递 worker/捕获 hook/删除接线/Judge 全部缺省，
    # producer 路由不注册——404 语义与既有 gating 模式一致）；True 时
    # 任何初始化失败向上传播（fail-fast，对齐 task_enabled 模式）。
    # ------------------------------------------------------------------
    evaluation_config_service: Any = None
    evaluation_store: Any = None
    evaluation_ledger_service: Any = None
    evaluation_worker: Any = None
    evaluation_delivery_worker: Any = None
    evaluation_capture: Any = None
    evaluation_deletion_service: Any = None
    evaluation_review_service: Any = None
    evaluation_gauge_holder: Any = None
    evaluation_langfuse_sink: Any = None
    evidence_store: Any = None
    # run_context（spec-261214 T9）共享装配值：评估子域未装配时保持
    # None，业务链路（AgentGraphRunner/ContextService）不引用未初始化
    # 变量（脱敏器与收集器仅在子域分支内创建）
    _evaluation_redactor: Any = None
    _run_context_collector: Any = None
    # 证据闭环装配值（plan T11）：图片副本存储 / 持久化捕获计数（单源）/
    # 约束解析器 / task_api 直接创建监听器 / 任务终态 reconciler。评估
    # 子域未装配时保持 None（终态服务在 task 分支后按 B 类开关装配，
    # 其余在本分支内创建）
    evaluation_image_store: Any = None
    _evaluation_capture_counters: Any = None
    _evaluation_constraint_parser: Any = None
    _evaluation_task_created_listener: Any = None
    evaluation_task_terminal_service: Any = None
    if settings.evaluation_enabled:
        from app.application.evaluation_config import EvaluationConfigService
        from app.application.evaluation_deletion import EvaluationDeletionService
        from app.application.evaluation_service import (
            EvaluationService as EvaluationLedgerService,
        )
        from app.application.evaluation_telemetry import (
            EvaluationSnapshotHolder,
        )
        from app.application.evaluation_worker import EvaluationWorker
        from app.domain.evaluation.config import (
            EvaluationConfigValidationError,
        )
        from app.infrastructure.evaluation.config_store import (
            SqliteEvaluationConfigStore,
        )
        from app.infrastructure.evaluation.delivery_worker import (
            EvaluationDeliveryWorker,
        )
        from app.infrastructure.evaluation.evidence_store import (
            LocalEvidenceStore as EvaluationLocalEvidenceStore,
        )
        from app.infrastructure.evaluation.langfuse_sink import LangfuseScoreSink
        from app.infrastructure.evaluation.store import (
            SQLiteEvaluationStore as EvaluationSQLiteStore,
        )

        # 独立账本 DB（B 类路径配置，测试隔离用 tmp 目录）；schema 迁移
        # 在构造器内完成，失败即 fail-fast
        evaluation_db_path = Path(settings.evaluation_ledger_path)
        evaluation_db_path.parent.mkdir(parents=True, exist_ok=True)
        evaluation_store = EvaluationSQLiteStore(str(evaluation_db_path))
        evaluation_config_store = SqliteEvaluationConfigStore(
            str(evaluation_db_path)
        )
        evaluation_config_service = EvaluationConfigService(
            settings, evaluation_config_store
        )
        # C 类当前解析配置（含 DB 覆盖）：worker 并发/预算在启动期读取
        # 生效；sampling/enabled 由捕获点 per-capture 查询热重载。
        # 严格 get_resolved 校验（T4）：持久化覆盖非法（如 Provider 引用
        # 非空但 ceiling 0）在启动期暴露为 ValueError——运行面 current
        # 的 last-known-good 回退不得掩盖"有引用无预算"
        try:
            _resolved_eval_config = _run_sync(
                evaluation_config_service.get_resolved()
            ).config
        except EvaluationConfigValidationError as exc:
            raise ValueError(
                f"evaluation C 类持久化配置非法: {exc}"
            ) from exc
        # ------------------------------------------------------------------
        # 图片副本存储与约束解析器（plan T2/T5，T11 接线）：评估启用即
        # 装配（"关闭仍接清理与降级报告"——vision B 类关闭时副本仍受
        # 24h TTL 管控、capture 仍绑定受控引用，仅 judge 出站门关闭）。
        # 密钥单一来源（resolve_image_copy_key）：副本 Fernet 与 T5 内容
        # 摘要 HMAC 同源派生（derive_constraint_digest_key 权威公式）。
        # 非法 evaluation_image_copy_key 装配期 fail-fast。
        # ------------------------------------------------------------------
        # #28：本地 producer 捕获计数持久化——重启不归零 + counter epoch
        # 稳定（Gauge 覆盖率口径跨重启一致）。T11：计数单源——capture /
        # worker / 终态 reconciler / 图片副本存储共用同一实例（producer
        # Gauge 只读 capture.counters）
        from app.application.evaluation_capture import (
            PersistingCaptureCounters,
        )

        _evaluation_capture_counters = PersistingCaptureCounters(
            evaluation_store
        )
        from app.application.evaluation_constraints import ConstraintParser
        from app.application.evaluation_image_store import (
            IMAGE_KEY_FILENAME,
            build_evaluation_image_store,
            derive_constraint_digest_key,
            resolve_image_copy_key,
        )

        evaluation_image_store = build_evaluation_image_store(
            configured_key=settings.evaluation_image_copy_key,
            ledger_path=settings.evaluation_ledger_path,
            snapshots_root=settings.evaluation_snapshots_root,
            counters=_evaluation_capture_counters,
        )
        _image_copy_key_bytes = resolve_image_copy_key(
            configured_key=settings.evaluation_image_copy_key,
            key_path=(
                Path(settings.evaluation_ledger_path).parent
                / IMAGE_KEY_FILENAME
            ),
        )
        _evaluation_constraint_parser = ConstraintParser(
            digest_key=derive_constraint_digest_key(_image_copy_key_bytes)
        )
        evidence_store = EvaluationLocalEvidenceStore(
            Path(settings.evaluation_snapshots_root),
            evaluation_store,
            retention=timedelta(days=settings.evaluation_evidence_retention_days),
            # T9（spec-261216）：TTL sweep 扩展图片副本（24h 强制清理）
            image_store=evaluation_image_store,
        )
        # Langfuse sink 就绪判定与投递 sink 清单单源（人评投递登记与
        # 投递 worker 共用，spec 145/262 每 result 投递）；OTel 启用时
        # 追加 otel sink（#13：结果事件同走持久投递闭环，崩溃可恢复）
        _langfuse_settings_ready = _langfuse_sink_settings_ready(settings)
        _otel_sink_ready = bool(settings.otel_enabled)
        _EVALUATION_DELIVERY_SINK_SPECS: tuple[dict[str, str], ...] = (
            (
                ({"sink": "langfuse", "projection_version": "v1"},)
                if _langfuse_settings_ready
                else ()
            )
            + (
                ({"sink": "otel", "projection_version": "v1"},)
                if _otel_sink_ready
                else ()
            )
        )
        evaluation_ledger_service = EvaluationLedgerService(
            evaluation_store,
            enabled=True,
            # 容量探针契约是 Awaitable（CapacityUsageProvider）：同步
            # 探针（sqlite 直读 + 证据目录全量 rglob）经 to_thread 进
            # 工作线程执行，避免阻塞事件循环（T20/C1+m6）
            capacity_usage_provider=lambda: asyncio.to_thread(
                _evaluation_capacity_usage,
                evaluation_store,
                Path(settings.evaluation_snapshots_root),
            ),
            max_pending_jobs=settings.evaluation_max_pending_jobs,
            max_evidence_bytes=settings.evaluation_max_evidence_bytes,
            # 人评投递登记（T22）：与投递 worker 共用同一 sink 清单
            # （spec 145/262：每个 result 都有 sink 投递；无真实身份的
            # unlinked 判定由投递 worker 投影时落）
            delivery_sink_specs=_EVALUATION_DELIVERY_SINK_SPECS,
        )
        # 捕获编排（T16）：sampling/enabled 经 policy_provider 逐次查询
        # C 类配置（热重载即时生效）。m5：评估链路脱敏单源——组合根
        # 构造同一 LogSanitizer redactor 注入 capture 与 langfuse sink；
        # capture 内建凭据形态正则保留为第二层（快照期兜底，覆盖
        # LogSanitizer 固定规则之外的凭据形态），分工明确不漂移
        from app.application.evaluation_capture import EvaluationCaptureService
        from app.application.run_context_projection import (
            TOOL_RESULT_FIELD_ALLOWLIST,
        )
        from app.infrastructure.observability.logging import LogSanitizer

        _evaluation_redactor = LogSanitizer().sanitize

        # run_context 部署级单一授权来源（spec-261214 T9）：B 类开关读
        # 当前 settings 值（B 类按部署生效，不假定环境变量热加载；闭包
        # 逐次读取，Judge 每次发送前重新执行，测试以可变授权读取器模拟
        # 在途撤权）。采集端与 Judge 外发共用同一闭包（授权来源单一）；
        # 关闭即拒绝（fail-closed），来源拒绝/捕获关闭/记忆禁读均不扩大
        # 权限。发送前作业级核实由 worker 承担（T7），组合根只提供部署级
        # 来源（finalize 再查授权由 Judge 侧每次 evaluate 重读本闭包完成）。
        async def _evaluation_run_context_authorized() -> bool:
            return bool(settings.evaluation_run_context_enabled)

        # 工具字段许可谓词（fail-closed）：生产组合根不注册任何工具
        # （TOOL_RESULT_FIELD_ALLOWLIST 保持空），空白名单对任意
        # (tool_name, field_path) 一律拒绝。
        def _evaluation_tool_path_allowed(
            tool_name: str, field_path: str
        ) -> bool:
            return (
                tool_name in TOOL_RESULT_FIELD_ALLOWLIST
                and field_path
                in TOOL_RESULT_FIELD_ALLOWLIST.get(tool_name, ())
            )

        # ------------------------------------------------------------------
        # 视觉 Judge 出站门（plan T4，spec 组件 2）：条件 AND，权威真值
        # 表在模块级 ``_evaluation_vision_gate``（下方闭包注入当前配置）。
        # 预算条件由 worker 预留路径单点执行（vision 价格未知/预留被拒
        # 分别落 price_unknown/budget_insufficient），此处恒 True。
        # ------------------------------------------------------------------
        async def _evaluation_vision_authorize() -> (
            tuple[bool, str | None, "JudgeVisionSupply | None"]
        ):
            """vision 出站授权 + 冻结供给（缺陷 5 修复：授权与出站目标
            同源）。每次发送恰一次解析：单份 cfg 读取同时取运行开关/数
            据释放策略与 evaluation_vision_provider_id，供给快照由该
            provider_id 一次读取产出；provider_ready 由同一快照计算，
            授权通过时该快照即本次出站唯一目标——Judge 不再二次解析，
            C 类热重载在授权与发送之间切换 Provider 也只会沿授权快照
            出站（漂移即 fail-closed）。异常仅记类型名（不拼接异常消息，
            避免 URL/密钥类细节进日志）。"""
            cfg = await evaluation_config_service.current()
            try:
                supply = await _judge_vision_supply_snapshot(
                    provider_service, registry, evaluation_config_service,
                    provider_id=cfg.evaluation_vision_provider_id,
                )
            except Exception as exc:
                logger.warning(
                    "evaluation vision provider readiness failed: "
                    + type(exc).__name__
                )
                supply = None
            allowed, code = _evaluation_vision_gate(
                evaluation_enabled=bool(cfg.evaluation_enabled),
                vision_enabled=bool(settings.evaluation_vision_enabled),
                data_release_enabled=bool(
                    cfg.evaluation_vision_data_release_enabled
                ),
                provider_ready=supply is not None,
                budget_sufficient=True,
            )
            return allowed, code, supply

        async def _evaluation_vision_supply() -> JudgeVisionSupply | None:
            """vision 供给 resolver（T4）：独立绑定的 C 类 vision Provider
            快照路径；Provider 未就绪返回 None（适配器落 vision_unavailable，
            不回落默认 Judge 供给或 env 基线）。"""
            try:
                return await _judge_vision_supply_snapshot(
                    provider_service, registry, evaluation_config_service
                )
            except Exception as exc:
                # 仅追加异常类型名，不拼接异常消息（避免 URL/密钥类细节进日志）
                logger.warning(
                    "evaluation vision supply resolution failed: "
                    + type(exc).__name__
                )
                return None

        evaluation_capture = EvaluationCaptureService(
            e2e_session_source=evaluation_store.e2e_session_source,
            policy_provider=lambda: _evaluation_capture_policy(
                evaluation_config_service
            ),
            applicability_policy_provider=_evaluation_applicability_policy_provider(
                evaluation_store
            ),
            evidence_store=evidence_store,
            evaluation_service=evaluation_ledger_service,
            queue_maxsize=settings.evaluation_capture_queue_maxsize,
            redactor=_evaluation_redactor,
            run_context_enabled=settings.evaluation_run_context_enabled,
            counters=_evaluation_capture_counters,
            # T2（T11 接线）：短期加密图片副本存储——capture 绑定受控
            # 引用，vision B 类关闭时 judge 出站门拒绝（fail-closed）
            image_store=evaluation_image_store,
            # T5（T11 接线）：任务约束解析器（摘要密钥与副本密钥同源）——
            # 已选样本提取 create_task 成功结果后写任务关联
            task_constraints=_evaluation_constraint_parser,
            task_link_store=evaluation_store,
        )
        # run_context 候选收集器（T4/T5）：仅开关开启时创建（关闭零开销，
        # 不建收集器/作用域），AgentGraphRunner 与 ContextService 共享同
        # 一实例；运行作用域由 capture.capture_agent_run 结合当前捕获策略
        # 与来源白名单按既有检查创建。
        if settings.evaluation_run_context_enabled:
            from app.application.run_context_projection import (
                RunContextCandidateCollector,
            )

            _run_context_collector = RunContextCandidateCollector()
        # T5（T11 接线）：task_api 直接创建路径的准入 + 采样 + 任务关联
        # 写入监听器（TaskService 构造时注入 task_created_listener；B 类
        # 关闭时组合根本不装配——TaskService 不注入监听器，零行为）
        from app.application.evaluation_task_linkage import (
            EvaluationTaskLinkageListener,
        )

        _evaluation_task_created_listener = EvaluationTaskLinkageListener(
            policy_provider=lambda: _evaluation_capture_policy(
                evaluation_config_service
            ),
            constraints=_evaluation_constraint_parser,
            store=evaluation_store,
            counters=_evaluation_capture_counters,
        )
        # #12：本地 producer 捕获计数持久化已前移至 capture 构造
        # （T11 计数单源：capture/worker/终态/副本存储共用同一实例）
        # 删除传播（T18）：注册为 session post-delete handler（tombstone
        # 先行，post-delete 失败不阻塞业务删除）；langfuse 就绪时注册其
        # 为 langfuse sink 的外部删除端（DELETE /api/public/scores/{id}，
        # 删除任务经重复回读核对收敛）
        evaluation_langfuse_sink = None
        if _langfuse_settings_ready:
            evaluation_langfuse_sink = LangfuseScoreSink(
                base_url=settings.evaluation_langfuse_base_url,
                public_key=settings.evaluation_langfuse_public_key,
                secret_key=settings.evaluation_langfuse_secret_key,
                project=settings.evaluation_langfuse_project,
                config_store=evaluation_store,
                redactor=_evaluation_redactor,
            )
        # 复核/导出（T21 管理面）：待复核队列与审核后受控导出（金标由
        # 审核人提供、身份键拒绝、T12 fail-fast 校验、审批来源审计落账
        # 本）。数据集根目录按 artifacts_root 同款模式解析：相对路径锚
        # 定 workspace_root，避免 cwd 漂移。
        evaluation_export_datasets_root = Path(
            settings.evaluation_export_datasets_root
        )
        if not evaluation_export_datasets_root.is_absolute():
            evaluation_export_datasets_root = (
                settings.workspace_root / evaluation_export_datasets_root
            )
        evaluation_export_datasets_root = (
            evaluation_export_datasets_root.resolve()
        )
        evaluation_export_datasets_root.mkdir(parents=True, exist_ok=True)
        from app.application.evaluation_review import EvaluationReviewService

        evaluation_review_service = EvaluationReviewService(
            store=evaluation_store,
            datasets_root=evaluation_export_datasets_root,
            # M1/M3：待复核条目附样本真实 query（金标仍只来自审核人）
            evidence_reader=evidence_store,
        )
        # Judge evaluator（B 类三字段同时为空 = Judge env 基线未配置；
        # 部分设置 fail-fast，由 _evaluation_judge_ready 统一判定）。T4：
        # LLMJudgeEvaluator 实例无条件装配（构造值允许空），每次
        # evaluate 经注入的供给 resolver 逐次解析 C 类默认 Provider——
        # Provider 未引用且 env 全空时 evaluate 抛永久错误（worker 按
        # error_type 分类，不重试）。
        _evaluation_judge_ready(settings)  # partial env 装配期 fail-fast
        from app.infrastructure.evaluation import JudgeSupplyOverride
        from app.infrastructure.evaluation.judge_provider import (
            JUDGE_EVALUATOR_FACTORIES,
        )

        # Judge 默认供给热解析（C 类）：读当前生效 Provider 引用
        # （evaluation_judge_provider_id），经 provider_service/registry
        # 解析 openai-compatible Provider 的 base_url/model/secret——
        # 三者齐备才构造 JudgeSupplyOverride；否则 None（回落构造 env
        # 基线）。判定逻辑复用 _judge_provider_supply_snapshot（与 T5
        # 投影共享，不两处漂移）；仅本闭包外层捕获 Exception
        # （CancelledError 等取消语义继续传播），异常返回 None 并输出
        # 不含 Provider URL/密钥的固定诊断——投影路径不共享本吞错策略。
        async def _evaluation_default_judge_supply() -> (
            JudgeSupplyOverride | None
        ):
            try:
                provider_id = (
                    await evaluation_config_service.current()
                ).evaluation_judge_provider_id
                _provider, supply = await _judge_provider_supply_snapshot(
                    provider_id, provider_service, registry
                )
                return supply
            except Exception as exc:
                # 仅追加异常类型名，不拼接异常消息（避免 URL/密钥类细节进日志）
                logger.warning(
                    "evaluation default judge supply resolution failed: "
                    + type(exc).__name__
                )
                return None

        # execution readiness 的 Judge 状态（合并判定）：供给快照就绪即
        # ready（模型取供给模型）；否则回落 env 基线。每次调用重算，不
        # 缓存——Dashboard 切换 Provider 引用后 readiness 即时跟随。
        async def _evaluation_judge_state() -> dict[str, Any]:
            supply = await _evaluation_default_judge_supply()
            if supply is not None:
                return {"ready": True, "model": supply.model}
            return {
                "ready": _evaluation_judge_env_ready(settings),
                "model": settings.evaluation_judge_provider_model or None,
            }

        # T11（vision B 类缝）：vision 出站开启时注入副本读取端口——
        # image_loader（EvaluationImageStore.load，(copy_id, subject_digest)
        # 同形状）与 image_status_loader（status_reason 失效原因投影，
        # expired -> image_expired 细分）。B 类关闭时保持 None（缺省
        # fail-closed：vision 分支一律 policy_denied）。
        if settings.evaluation_vision_enabled:
            _vision_image_loader = evaluation_image_store.load
            _vision_image_status_loader = evaluation_image_store.status_reason
        else:
            _vision_image_loader = None
            _vision_image_status_loader = None
        _judge_evaluators = {
            metric: factory(
                base_url=settings.evaluation_judge_provider_base_url,
                api_key=settings.evaluation_judge_provider_api_key,
                model=settings.evaluation_judge_provider_model,
                timeout_seconds=settings.evaluation_judge_timeout_seconds,
                default_supply_resolver=_evaluation_default_judge_supply,
                run_context_authorized=_evaluation_run_context_authorized,
                tool_path_allowed=_evaluation_tool_path_allowed,
                # 视觉缝（T4/T11）：部署级四条件出站门与独立 vision 供给；
                # image_loader/image_status_loader 仅 B 类开启时注入——
                # 缺省 fail-closed（vision 分支一律 policy_denied）
                image_loader=_vision_image_loader,
                image_status_loader=_vision_image_status_loader,
                vision_supply_resolver=_evaluation_vision_supply,
                vision_authorized=_evaluation_vision_authorize,
            )
            for metric, factory in JUDGE_EVALUATOR_FACTORIES.items()
        }
        # #12 fail-fast：存在任一 Judge 供给来源（env 三字段就绪或 C 类
        # Provider 引用非空）但日调用上限未设（C 类 0 = 不设上限）时拒绝
        # 启动——无上限的自动 Judge 调用会让评估成本失控（spec 13 预算
        # 纪律；条件与 domain validate_evaluation_config 单一来源同口径，
        # 此处是装配期第二层防线）。显式关闭 Judge 请清空 provider 三字段
        # 与 Provider 引用。
        if (
            (
                _evaluation_judge_env_ready(settings)
                or _resolved_eval_config.evaluation_judge_provider_id
            )
            and _resolved_eval_config.evaluation_daily_call_ceiling <= 0
        ):
            raise ValueError(
                "evaluation_daily_call_ceiling 必须为正整数（Judge 已配置，"
                "禁止无日调用上限的自动评估；如需关闭请清空 "
                "evaluation_judge_provider_* 配置）"
            )
        from app.application.evaluation_calibration import (
            calibration_status_from_store,
        )
        async def _execution_configuration_fingerprint():
            from app.infrastructure.evaluation.execution_runtime import execution_configuration
            return await execution_configuration(settings, holder, registry)

        evaluation_worker = EvaluationWorker(
            evaluation_store,
            evaluator=_EvaluationJudgeDispatch(_judge_evaluators, configuration_fingerprint=_execution_configuration_fingerprint),
            evidence_store=evidence_store,
            sinks=(
                [dict(spec) for spec in _EVALUATION_DELIVERY_SINK_SPECS]
            ),
            claimant="n-agent-main",
            lease_seconds=settings.evaluation_worker_lease_seconds,
            shutdown_grace_seconds=(
                float(settings.evaluation_worker_shutdown_grace_seconds)
            ),
            llm_concurrency=_resolved_eval_config.evaluation_worker_concurrency,
            daily_call_ceiling=(
                _resolved_eval_config.evaluation_daily_call_ceiling or None
            ),
            # C 类日调用上限热读（#11）：预留时读当前 C 类配置（Dashboard
            # 编辑即时生效）；并发仍为启动期绑定（重启后生效）
            daily_call_ceiling_provider=lambda: (
                _evaluation_current_call_ceiling(
                    evaluation_config_service,
                    static_fallback=settings.evaluation_daily_call_ceiling,
                )
            ),
            # 校准状态查询注入（#9）：此前生产 worker 从未接线，llm_judge
            # 结果一律按 advisory（calibration）落库，校准报告形同虚设
            calibration_status_provider=lambda definition: (
                calibration_status_from_store(evaluation_store, definition)
            ),
            per_call_token_estimate=DEFAULT_EVALUATION_PER_CALL_TOKENS,
            # T11（vision B 类缝）：vision 价格上界 provider 仅 B 类开启时
            # 注入——未注入时 vision 作业价格未知即 price_unknown 跳过
            vision_price_provider=(
                (lambda: EVALUATION_VISION_PRICE_UPPER_BOUND_USD)
                if settings.evaluation_vision_enabled
                else None
            ),
            # vision 四条件授权门：与 Judge 同源闭包，始终注入——部署
            # 级关闭/策略拒绝/供给未就绪在价格门前按固定码跳过（verify
            # 5.2：关闭时 capability_disabled，而非误记 price_unknown）
            vision_authorized=_evaluation_vision_authorize,
            # T9（T11 接线）：受控副本早期释放端口（vision 作业门在 worker
            # 内部：仅 vision 作业终态提交释放，默认关闭时零行为）
            image_copy_releaser=evaluation_image_store.release,
            # T9（T11 接线）：vision 跳过细分码计数（producer 计数单源）
            counters=_evaluation_capture_counters,
        )
        # Langfuse sink（T9）：实例已在删除传播装配处构造（同一实例供
        # 投递 worker 与外部删除端复用）；四字段同时为空 = sink 关闭。
        # OTel sink（#13）：otel 启用时注册 OtelScoreSink，结果事件走
        # 持久投递闭环（deliveries 行管理，崩溃恢复）。任一出口就绪即
        # 装配投递 worker（仅 langfuse 未配置而 otel 启用也成立）。
        _delivery_sinks: dict[str, Any] = {}
        if evaluation_langfuse_sink is not None:
            _delivery_sinks["langfuse"] = evaluation_langfuse_sink
        if _otel_sink_ready:
            from app.infrastructure.evaluation.otel_sink import OtelScoreSink

            _delivery_sinks["otel"] = OtelScoreSink()
        if _delivery_sinks:
            # T22 收口（T20 遗留接缝）：注入真实可关联状态——账本中的
            # sample 都是捕获/producer 选中的样本（sampled 恒真），OTel
            # 开关取 B 类 settings；缺省 fail-safe（全 unlinked）会让
            # Score 永不出站，闭环死点。
            evaluation_delivery_worker = EvaluationDeliveryWorker(
                evaluation_store,
                sinks=_delivery_sinks,
                claimant="n-agent-main",
                lease_seconds=settings.evaluation_worker_lease_seconds,
                shutdown_grace_seconds=(
                    float(settings.evaluation_worker_shutdown_grace_seconds)
                ),
                linkability_provider=lambda: {
                    "otel_enabled": settings.otel_enabled,
                    "sampled": True,
                },
            )
        # 删除服务在投递 worker 之后构造并注入出口闸（24 项三方审阅
        # #9）：删除期间暂停出口、等待在途发送收敛（spec §14 删除竞态
        # 保护）；无投递 worker（单进程嵌入/测试）时 None 走直接处理
        # 分支
        # plan T4/T5：场景资源账本（共享评估账本 DB；独立释放/保留账目）。
        # TTL 到期清理与用户删除优先撤销共用同一账本；删除传播经
        # scenario_resource_ledger 注入（用户删除始终优先，spec 6.2）
        from app.application.evaluation_scenario_resources import (
            ScenarioResourceLedger,
        )
        from app.infrastructure.evaluation.scenario_store import (
            SQLiteScenarioResourceStore,
        )

        evaluation_scenario_resource_store = SQLiteScenarioResourceStore(
            str(evaluation_store.path)
        )
        evaluation_deletion_service = EvaluationDeletionService(
            store=evaluation_store,
            evidence_store=evidence_store,
            external_deleters=(
                {"langfuse": evaluation_langfuse_sink}
                if evaluation_langfuse_sink is not None
                else None
            ),
            delivery_worker=evaluation_delivery_worker,
            # T9（T11 接线）：删除/撤权传播到图片受控副本（立即释放）
            image_store=evaluation_image_store,
        )
        # 双向依赖拆环：账本证据清理路由到删除传播，删除传播撤销回调
        # 账本——构造后注入（账本可重入守卫防递归，见 ledger 实现）。
        # memory_binder 在组合根后段创建（execution service 装配点），
        # 届时回填到 deleter（T7 memory_binding TTL 到期精确删除）
        _scenario_evidence_deleter = _ScenarioEvidenceDeleter(
            evaluation_deletion_service
        )
        # T9：browser 走真实停止端口（关闭后复核）；BrowserService 在
        # 组合根后段创建，届时回填 browser_closer
        _scenario_active_stopper = _ScenarioActiveStopper()

        from app.infrastructure.evaluation.scenario_process import (
            kill_process_identity as _scenario_kill_process_identity,
        )

        async def _scenario_acp_closer(
            external_id: str, process_identity: str | None,
        ) -> str:
            if not process_identity:
                raise RuntimeError(
                    f"acp_process 账目缺少进程身份（manual_attention）: "
                    f"{external_id!r}"
                )
            return await _scenario_kill_process_identity(process_identity)

        _scenario_active_stopper.bind_acp_closer(_scenario_acp_closer)
        # T10：工作区文件删除端口（hash 复核；清理时 worker 仍写入 ->
        # hash_changed 拒删）
        _scenario_workspace_file_deleter = _ScenarioWorkspaceFileDeleter(
            settings.workspace_root
        )
        # spec 6.1：未知归属回查端口（只查不建）。unknown 账目经回查
        # 收敛到 owned/released；未接线时 release 阶段 fail-closed 使
        # 执行单永久 failed（resource_release_failed）。memory_locator
        # 经闭包晚绑定 binder（组合根后段创建）；binder 未建（评估停用）
        # 时按 ScenarioMemoryError fail-closed。
        from app.infrastructure.evaluation.scenario_adapters import (
            ScenarioResourceProber,
        )
        from app.infrastructure.evaluation.scenario_memory import (
            ScenarioMemoryError as _ScenarioProberMemoryError,
        )

        async def _scenario_cli_session_links(conversation_id: str) -> list:
            from app.domain.gateway import GatewaySessionKey
            from app.domain.session import SessionSource

            session_key = GatewaySessionKey(
                SessionSource.CLI.value, str(conversation_id),
                display_name=str(conversation_id),
            )
            links = await gateway_registry.list_session_links(session_key)
            return [str(link.session_id) for link in links or []]

        async def _scenario_session_exists(session_id: str) -> bool:
            return await memory_store.get_session(str(session_id)) is not None

        def _scenario_memory_locator(session_id: str, alias: str):
            fact = _SCENARIO_MEMORY_FACTS.get(alias)
            if fact is None:
                raise _ScenarioProberMemoryError(
                    f"未知场景记忆别名: {alias!r}"
                )
            binder = evaluation_scenario_memory_binder
            if binder is None:
                raise _ScenarioProberMemoryError(
                    "场景记忆绑定未装配，无法回查 memory_binding 归属"
                )
            return binder.locate(str(session_id), str(alias), fact)

        _scenario_resource_prober = ScenarioResourceProber(
            cli_links_reader=_scenario_cli_session_links,
            session_reader=_scenario_session_exists,
            memory_locator=_scenario_memory_locator,
        )
        evaluation_scenario_resource_ledger = ScenarioResourceLedger(
            evaluation_scenario_resource_store,
            stopper=_scenario_active_stopper,
            file_deleter=_scenario_workspace_file_deleter,
            evidence_deleter=_scenario_evidence_deleter,
            prober=_scenario_resource_prober,
            evidence_retention_seconds=float(
                settings.evaluation_evidence_retention_days * 86400
            ),
        )
        evaluation_deletion_service.set_scenario_resource_ledger(
            evaluation_scenario_resource_ledger
        )
        # producer Gauge 快照持有者（T10）：刷新循环在 lifespan 内启动，
        # producer 字段 = store producer_state 快照 + 本地捕获计数合并。
        # Gauge 注册走 telemetry_semantics 代理 meter（OTel 禁用为 no-op）
        from app.application.evaluation_telemetry import EvaluationGauges

        evaluation_gauge_holder = EvaluationSnapshotHolder()
        EvaluationGauges(snapshot=evaluation_gauge_holder)
    knowledge_registry = SQLiteKnowledgeBaseRegistry(settings.sqlite_path)
    knowledge_factory = KnowledgeHttpRetrieverFactory(
        HttpKnowledgeRetrieverConfig(timeout_seconds=settings.kb_timeout_seconds)
    )
    knowledge_service = KnowledgeService(
        knowledge_registry,
        knowledge_factory,
        evaluation_capture=evaluation_capture,
    )
    _run_sync(_seed_legacy_knowledge_base(knowledge_service, settings))
    kb_executor = KnowledgeToolExecutor(knowledge_service)
    mcp_registry = SQLiteMcpSiteRegistry(settings.sqlite_path)
    mcp_client = McpSdkClient(
        McpClientLimits(
            connect_timeout_seconds=settings.mcp_connect_timeout_seconds,
            max_tools=settings.mcp_max_tools,
            max_schema_bytes=settings.mcp_max_schema_bytes,
            max_result_bytes=settings.mcp_max_result_bytes,
            allow_private_hosts=settings.mcp_allow_private_hosts,
        )
    )
    routes = {tool_name: builtin_executor for tool_name in BUILTIN_TOOL_NAMES}
    routes["search_knowledge"] = kb_executor
    vision_executor = VisionAnalyzeToolExecutor(
        provider=holder,
        vision_capability=lambda: bool(holder.current_config and holder.current_config.supports_vision),
        current_model=lambda: holder.current_model,
    )
    routes["vision_analyze"] = vision_executor
    knowledge_definition = _run_sync(knowledge_service.knowledge_tool_definition())
    tool_definitions = (
        builtin_tool_definitions(settings.web_fetch_enabled)
        + [knowledge_definition]
        + mcp_management_tool_definitions()
        + schedule_tool_definitions()
        + task_tool_definitions()
    )
    # Policy audit sink + service (T12 S4: wired into all Policy-bearing services)
    audit_sink = LoggingPolicyAuditSink()
    audit_service = PolicyAuditService(audit_sink)
    # Budget + InformationFlow services (created early so ToolService can enforce)
    information_flow_service = InformationFlowService.from_settings(settings, audit_service=audit_service)
    # Security-annotated startup assembly: publish the ready log sanitizer once
    # the secret catalog exists (spec-261027). Errors must not break service
    # assembly; logging stays in safe event-only mode if this fails.
    try:
        _wire_log_sanitizer(information_flow_service, settings.otel_content_max_bytes)
    except Exception:
        logger.exception("failed to wire log sanitizer; staying in safe event-only mode")
    budget_service = BudgetService(
        BudgetPolicyConfig(
            max_wall_seconds=settings.budget_max_wall_seconds,
            max_llm_calls=settings.budget_max_llm_calls,
            max_tool_calls=settings.budget_max_tool_calls,
            max_token_cost=settings.budget_max_token_cost,
            max_usd_cost=settings.budget_max_usd_cost,
            max_sandbox_seconds=settings.budget_max_sandbox_seconds,
            max_sandbox_cpu_seconds=settings.budget_max_sandbox_cpu_seconds,
            max_sandbox_memory_mb_seconds=settings.budget_max_sandbox_memory_mb_seconds,
            max_sandbox_callback_calls=settings.budget_max_sandbox_callback_calls,
        ),
        audit_service=audit_service,
        telemetry=telemetry,
    )
    tool_service = ToolService(
        CompositeToolExecutor(routes),
        tool_definitions,
        budget_service=budget_service,
        information_flow_service=information_flow_service,
        audit_service=audit_service,
        telemetry=telemetry,
        evaluation_capture=evaluation_capture,
    )
    mcp_service = McpService(mcp_registry, mcp_client, tool_service)
    mcp_management_executor = McpManagementToolExecutor(mcp_service)
    for definition in mcp_management_tool_definitions():
        routes[definition.name] = mcp_management_executor

    skill_registry = SQLiteSkillRegistry(settings.sqlite_path)
    skill_loader = SkillFileLoader(SkillFileLoaderConfig(
        root=settings.skills_root,
        current_platform=sys.platform,
        inline_shell_enabled=settings.skills_inline_shell_enabled,
        inline_shell_timeout=settings.skills_inline_shell_timeout,
        max_view_bytes=settings.skills_max_view_bytes,
        max_count=settings.skills_max_count,
    ))
    seed_default_skills(settings.skills_root)
    # Skill 自进化 stores + policy (T5/T6/T7/T2)
    skill_usage_store = SkillUsageStore(settings.sqlite_path)
    skill_pending_store = SkillPendingStore(settings.sqlite_path)
    skill_backup_store = SkillBackupStore(
        root=settings.skills_root,
        keep=settings.skills_backup_keep,
    )
    skill_policy = SkillPolicy()
    skill_service = SkillService(
        skill_registry,
        skill_loader,
        usage=skill_usage_store,
        pending=skill_pending_store,
        backup=skill_backup_store,
        policy=skill_policy,
        write_approval=settings.skills_write_approval,
        guard_agent_created=settings.skills_guard_agent_created,
        backup_enabled=settings.skills_backup_enabled,
        format_validator=SkillFormatValidator(),
        auto_refresh=True,
    )
    skill_executor = SkillToolExecutor(skill_service)
    for definition in skill_tool_definitions():
        routes[definition.name] = skill_executor
    tool_service.set_dynamic_definitions("skill", skill_tool_definitions())
    # Register skill_manage tool (T10: SkillManageToolExecutor)
    skill_manage_executor = SkillManageToolExecutor(skill_service)
    routes["skill_manage"] = skill_manage_executor

    # Restricted host-terminal assembly. Configuration/Policy failures are
    # fail-closed and only publish a stable, non-sensitive health reason.
    image_store = LocalImageStore(settings.image_store_dir, settings.dashboard_base_url)
    host_terminal_executor: HostTerminalToolExecutor | None = None
    host_terminal_health_reason = (
        "host_terminal_disabled"
        if not settings.host_terminal_enabled
        else "host_terminal_config_incomplete"
    )
    host_policy_loader = None
    if settings.host_terminal_enabled:
        required_host_config = (
            bool(settings.host_terminal_bridge_url.strip()),
            settings.host_terminal_policy_path is not None,
            settings.host_terminal_token_path is not None,
            settings.host_terminal_host_workspace_root is not None,
            settings.host_terminal_host_skills_root is not None,
            bool(str(settings.skills_root)),
        )
        if all(required_host_config):
            try:
                authority_paths = (
                    settings.host_terminal_policy_path.resolve(),  # type: ignore[union-attr]
                    settings.host_terminal_token_path.resolve(),  # type: ignore[union-attr]
                )
                writable_roots = (
                    settings.workspace_root.resolve(),
                    settings.skills_root.resolve(),
                    *(
                        (settings.sandbox_scratch_root.resolve(),)
                        if settings.sandbox_scratch_root is not None
                        else ()
                    ),
                )
                if (
                    authority_paths[0] == authority_paths[1]
                    or any(
                        authority == root
                        or authority.is_relative_to(root)
                        or root.is_relative_to(authority)
                        for authority in authority_paths
                        for root in writable_roots
                    )
                ):
                    raise ValueError("host_terminal_authority_path_unsafe")
                _validate_host_terminal_host_mapping(settings, authority_paths)
                policy_loader = HostTerminalPolicyLoader(
                    settings.host_terminal_policy_path  # type: ignore[arg-type]
                )
                host_snapshot = policy_loader.load()
                if not host_snapshot.rules:
                    raise ValueError("host_policy_empty")
                host_client = HostTerminalHttpClient(
                    HostTerminalHttpClientConfig(
                        base_url=settings.host_terminal_bridge_url,
                        token_path=settings.host_terminal_token_path,
                        connect_timeout_seconds=settings.host_terminal_connect_timeout_seconds,
                        read_timeout_seconds=(
                            settings.host_terminal_bridge_timeout_seconds
                            + settings.host_terminal_transfer_margin_seconds
                        ),
                        max_response_bytes=settings.host_terminal_max_response_bytes,
                    )
                )
                host_script_grants = HostScriptGrantService(
                    store=SQLiteHostScriptIntentStore(settings.sqlite_path),
                    client=host_client,
                    skill_service=skill_service,
                )
                host_terminal_executor = HostTerminalToolExecutor(
                    client=host_client,
                    skill_service=skill_service,
                    policy_loader=policy_loader,
                    tool_timeout_seconds=settings.host_terminal_tool_timeout_seconds,
                    bridge_timeout_seconds=settings.host_terminal_bridge_timeout_seconds,
                    max_stdout_bytes=settings.host_terminal_max_stdout_bytes,
                    max_stderr_bytes=settings.host_terminal_max_stderr_bytes,
                    max_concurrency=settings.host_terminal_max_concurrency,
                    audit_service=audit_service,
                    image_persister=image_store,
                    script_grant_service=host_script_grants,
                )
                skill_service.host_script_grants = host_script_grants
                host_definition = host_terminal_tool_definition(
                    settings.host_terminal_tool_timeout_seconds
                )
                routes[host_definition.name] = host_terminal_executor
                tool_service.set_dynamic_definitions("host", [host_definition])
                # No startup connectivity dependency: the tool surface remains
                # stable and health moves to ok only after an actual success.
                host_terminal_health_reason = "host_bridge_not_checked"
                host_policy_loader = policy_loader
            except Exception as exc:
                host_terminal_health_reason = getattr(exc, "reason_code", None)
                if host_terminal_health_reason is None:
                    host_terminal_health_reason = getattr(
                        exc, "error_code", "host_terminal_configuration_invalid"
                    )
                if (
                    host_terminal_health_reason
                    == "host_terminal_configuration_invalid"
                    and str(exc)
                    in {
                        "host_terminal_authority_path_unsafe",
                        "host_terminal_host_mapping_invalid",
                    }
                ):
                    host_terminal_health_reason = str(exc)
                if not isinstance(host_terminal_health_reason, str):
                    host_terminal_health_reason = "host_terminal_configuration_invalid"
                logger.warning(
                    "host terminal not registered reason=%s",
                    host_terminal_health_reason,
                )

    host_terminal_dashboard_service = HostTerminalDashboardService(
        host_policy_loader,
        host_terminal_executor,
        memory_store,
        host_terminal_health_reason,
        script_grant_service=skill_service.host_script_grants,
        skill_service=skill_service,
    )

    # Plugin 装配
    seed_default_plugins(settings.plugins_root)
    plugin_registry = SQLitePluginRegistry(settings.sqlite_path)
    plugin_loader = PluginFileLoader(PluginFileLoaderConfig(
        bundled_root=Path(__file__).resolve().parent / "infrastructure" / "plugin" / "seeds",
        user_root=settings.plugins_root,
        project_root=settings.workspace_root / ".hermes" / "plugins",
        enable_entrypoints=settings.enable_plugin_entrypoints,
        enable_project=settings.enable_project_plugins,
        safe_mode=settings.plugins_safe_mode,
    ))
    plugin_tool_executor_holder: dict[str, PluginToolExecutor | None] = {"executor": None}

    def _is_plugin_tool_name(name: str) -> bool:
        executor = plugin_tool_executor_holder["executor"]
        return executor is not None and routes.get(name) is executor

    def plugin_route_refresher(tool_names: set[str]) -> None:
        executor = plugin_tool_executor_holder["executor"]
        if executor is None:
            return
        for name in list(routes.keys()):
            if routes.get(name) is executor and name not in tool_names:
                del routes[name]
        for name in tool_names:
            routes[name] = executor

    plugin_service = PluginService(
        registry=plugin_registry,
        loader=plugin_loader,
        tool_service=tool_service,
        route_refresher=plugin_route_refresher,
        settings=settings,
    )
    plugin_tool_executor = PluginToolExecutor(service=plugin_service)
    plugin_tool_executor_holder["executor"] = plugin_tool_executor
    try:
        _run_sync(plugin_service.scan())
        logger.info("plugin startup scan ok")
    except Exception:
        logger.exception("plugin startup scan failed; dashboard refresh available as fallback")

    # External memory setup
    external_memory_manager = ExternalMemoryManager()
    # Keep original builtin for backward compatibility
    builtin_project_memory = BuiltinProjectMemory(
        project_root=settings.workspace_root,
        memory_path=settings.external_memory_path,
        memory_char_limit=settings.external_memory_memory_limit,
        user_char_limit=settings.external_memory_user_limit,
    )
    builtin_project_memory.initialize(session_id="", project_root=str(settings.workspace_root))
    external_memory_manager.add_provider(builtin_project_memory)
    # Multi-external-memory supports multiple independent external memory sets
    from app.infrastructure.memory.multi_project import MultiProjectMemory
    multi_project_memory = MultiProjectMemory(
        project_root=settings.workspace_root,
        memory_base_path=settings.external_memory_path,
        memory_char_limit=settings.external_memory_memory_limit,
        user_char_limit=settings.external_memory_user_limit,
    )
    multi_project_memory.initialize(session_id="")
    external_memory_manager.add_provider(multi_project_memory)

    tool_service.set_dynamic_definitions(
        "external_memory",
        external_memory_manager.get_tool_definitions(),
    )
    runtime_memory_service = RuntimeMemoryService(
        memory_store,
        audit_sink=audit_sink,
        external_memory_manager=external_memory_manager,
        cross_session_read_enabled=settings.memory_cross_session_read_enabled,
        unattended_write_enabled=settings.memory_unattended_write_enabled,
    )
    memory_executor = ExternalMemoryToolExecutor(
        external_memory_manager,
        runtime_memory_service=runtime_memory_service,
    )
    for tool_def in external_memory_manager.get_tool_definitions():
        routes[tool_def.name] = memory_executor

    # External memory global config
    external_memory_config: ExternalMemoryConfigRegistry = SQLiteExternalMemoryConfig(settings.sqlite_path)
    external_memory_config.create_tables()
    external_memory_base_dir = settings.workspace_root / settings.external_memory_path
    external_memory_service = ExternalMemoryService(
        external_memory_manager=external_memory_manager,
        config_registry=external_memory_config,
        settings_default=settings.external_memory_enabled_providers,
        base_dir=external_memory_base_dir,
    )

    # External memory provider registry (mem0/holographic/honcho) -- minimal wiring.
    # Full tool-surface callback registration and startup active-provider load happen in T12.
    from app.infrastructure.registry.sqlite_external_memory_provider_registry import (
        SQLiteExternalMemoryProviderRegistry,
    )
    from app.infrastructure.memory.external.http_client import ExternalMemoryHttpClient
    from app.infrastructure.memory.external.mem0 import Mem0Adapter
    from app.infrastructure.memory.external.holographic import HolographicAdapter
    from app.infrastructure.memory.external.honcho import HonchoAdapter

    external_provider_registry = SQLiteExternalMemoryProviderRegistry(settings.sqlite_path)
    external_provider_registry.create_tables()

    external_http_client = ExternalMemoryHttpClient()
    external_factories = {
        ExternalMemoryProviderType.MEM0: lambda cfg, secret: Mem0Adapter.factory(
            http_client=external_http_client, config=cfg, secret=secret),
        ExternalMemoryProviderType.HOLOGRAPHIC: lambda cfg, secret: HolographicAdapter.factory(
            config=cfg, secret=secret),
        ExternalMemoryProviderType.HONCHO: lambda cfg, secret: HonchoAdapter.factory(
            http_client=external_http_client, config=cfg, secret=secret),
    }
    external_memory_provider_service = ExternalMemoryProviderService(
        registry=external_provider_registry,
        manager=external_memory_manager,
        factories=external_factories,
        workspace_root=settings.workspace_root,
    )

    # 延迟绑定检索记忆 provider catalog：list_providers 据此合并 inactive 条目，
    # 供历史会话忠实展示当时选择的检索记忆 Provider（即使现已非 active）。
    external_memory_service.set_external_query_catalog(
        external_memory_provider_service.list
    )

    # 注册工具面回调：swap 后刷新 ToolService + Composite routes
    def _refresh_external_memory_tools():
        tool_defs = external_memory_manager.get_tool_definitions()
        tool_service.set_dynamic_definitions("external_memory", tool_defs)
        memory_executor_local = ExternalMemoryToolExecutor(
            external_memory_manager,
            runtime_memory_service=runtime_memory_service,
        )
        # 先移除不再存在的 external memory 工具路由（避免 stale 路由堆积）
        current_names = {d.name for d in tool_defs}
        stale = [n for n in list(routes) if n not in current_names and _is_external_memory_tool_name(n)]
        for name in stale:
            routes.pop(name, None)
        for tool_def in tool_defs:
            routes[tool_def.name] = memory_executor_local

    def _is_external_memory_tool_name(name: str) -> bool:
        """识别 external memory 域的工具名（builtin/multi-project/external-query 三类 slot）。"""
        return name in {
            "external_memory", "multi_external_memory",
            "mem0_profile", "mem0_search", "mem0_conclude",
            "fact_store", "fact_feedback",
            "honcho_profile", "honcho_search", "honcho_reasoning",
            "honcho_context", "honcho_conclude",
        }

    external_memory_manager.register_tool_surface_callback(_refresh_external_memory_tools)

    # 启动时装载 active external-query provider（至多一个）
    for cfg in external_provider_registry.list_providers():
        if cfg.enabled:
            secret = external_provider_registry.get_secret(cfg.id)
            factory = external_factories[cfg.provider_type]
            adapter = factory(dict(cfg.extra_config), secret.api_key if secret else None)
            adapter.initialize(session_id="", project_root=str(settings.workspace_root))
            external_memory_manager.swap_external_query_provider(adapter)
            break

    tool_service.executor = CompositeToolExecutor(routes, fallback=McpToolExecutor(mcp_service))
    try:
        _run_sync(mcp_service.refresh_registered_tool_surface())
        mcp_status = "ok"
        mcp_error = ""
    except Exception as exc:
        mcp_status = "error"
        mcp_error = str(exc)
    context_engine = None
    if settings.context_compression_enabled:
        context_engine = ContextCompressor(
            llm_provider=holder,
            model=lambda: holder.current_model,
            context_length=settings.context_length,
            threshold_percent=settings.context_compression_threshold,
            protect_first_n=settings.context_compression_protect_first_n,
            protect_last_n=settings.context_compression_protect_last_n,
            summary_target_ratio=settings.context_compression_target_ratio,
            tail_budget_enabled=settings.context_compression_tail_budget_enabled,
            cooldown_seconds=settings.context_compression_cooldown_seconds,
            fallback_summarizer=summarizer,
        )
    # Usage assembly (T7): recorder/pricing/breakdown -> UsageService -> runner.
    # SqliteUsageRecorder.init is async but performs synchronous sqlite3 DDL;
    # run via _run_sync so build_application_services stays callable from sync
    # contexts (CLI/tests). Sessions table already exists at this point because
    # SQLiteMemoryStore.initialize() runs in its __init__.
    usage_recorder = SqliteUsageRecorder(str(settings.sqlite_path))
    _run_sync(usage_recorder.init())
    # 版本化价格目录：启动期加载一次；未配置或失效时业务继续、成本按
    # pricing_unavailable 处理。同一实例注入 UsageService 与 estimator 闭包。
    pricing_catalog = JsonPricingCatalog.load(
        settings.pricing_catalog_path, settings.pricing_catalog_expected_sha256
    )
    usage_service = UsageService(
        usage_recorder,
        CatalogPricingProvider(pricing_catalog),
        ContextBreakdownCalculatorImpl(),
        pricing_catalog=pricing_catalog,
        billing_identity_resolver=lambda model, provider: holder.billing_identity(model),
    )
    def estimate_attempt_cost(raw_usage, model, provider, buckets, bucket_states=None,
                              billing_identity=_BILLING_IDENTITY_UNSET):
        """Price confirmed buckets from this attempt without writing the ledger.

        受信计价身份由 ChatAttempt 在请求启动时冻结并随本次尝试传入
        （billing_identity 参数）；finalization 不再读取切换后的当前配置，
        在飞请求不受 provider 运行时切换影响（并发隔离）。启动时未解析的
        身份冻结为 None，此后即使映射可匹配也不追溯解析。仅旧调用契约
        （未经 __enter__ 的直接调用，哨兵缺省）保留收口时解析。Provider
        适配器、请求 options、URL 与响应模型不能覆盖。原始 usage 已知性由
        UsageService 保留（字段缺席与存在但非法区分），判定顺序与原因归口
        Domain 纯计算器。ChatAttempt 桶状态（T4）：invalid（曾非法且未恢复）
        按 T1 顺序在计价前收口为 invalid_usage；known 桶必须与 raw 视图逐值
        一致，不一致拒绝计价（保持旧 None 契约）；unknown 桶交给 raw 视图
        裁决。Anthropic cache TTL 拆分事实经与账本路径共用的
        cache_ttl_facts 透传为条件事实。结果 dict 携带成本完整事实（向后
        兼容：老键语义不变，unknown 沿用 0.0 占位、观测侧不消费）。
        """
        if not isinstance(raw_usage, dict) or len(buckets) != len(BUCKETS):
            return None
        if bucket_states is not None and len(bucket_states) != len(BUCKETS):
            return None
        attempt_usage = usage_service.attempt_usage_from_raw(raw_usage, provider)
        if billing_identity is _BILLING_IDENTITY_UNSET:
            # 旧调用契约：身份未冻结，收口时从 holder 解析（保持原语义）
            identity = holder.billing_identity(model)
        else:
            # 请求启动时冻结的受信身份（None=启动时未解析，不追溯）
            identity = billing_identity
        if identity is None:
            return _attempt_cost_result(status="unknown", reason="identity_unresolved")
        if bucket_states is None:
            # 旧调用契约：由确认桶取值派生状态（None=未知，合法计数=known）
            bucket_states = tuple(
                "known" if type(value) is int and value >= 0
                else "invalid" if value is not None else "unknown"
                for value in buckets
            )
        invalid = False
        for bucket, confirmed, state in zip(BUCKETS, buckets, bucket_states):
            token_value = attempt_usage.buckets[bucket]
            if token_value.kind == "not_applicable":
                continue
            if state == "invalid":
                invalid = True
                continue
            if state == "known" and (token_value.kind != "known" or token_value.value != confirmed):
                return None
        if invalid:
            return _attempt_cost_result(
                status="unknown", reason="invalid_usage", identity=identity,
                pricing_version=pricing_catalog.pricing_version)
        # TTL 条件事实与计价入口与账本路径共用（usage_service.cache_ttl_facts
        # + calculate_attempt_cost），两条路径对同一响应产出同一结论；混合
        # 合法 TTL 由 cache_ttl_facts 返回 CACHE_TTL_UNSUPPORTED 哨兵并在
        # calculate_attempt_cost 内于目录价格匹配前收口 unsupported_pricing
        # （无条件条目不可达）
        facts = cache_ttl_facts(raw_usage)
        cost = usage_service.calculate_attempt_cost(attempt_usage, identity, facts)
        if cost.status != "estimated":
            # unknown 结果按旧观测契约只回 status；金额占位不再被视为已知
            # 成本（观测侧不消费该占位）。目录加载成功的 unknown 保留版本，
            # 目录失效（版本为 None）时省略。唯一命中价格项后的 unknown 保留
            # price_id（spec：未定位到价格项的 unknown 不携带）。
            return _attempt_cost_result(
                status="unknown", reason=cost.reason.value, identity=identity,
                pricing_version=cost.pricing_version or pricing_catalog.pricing_version,
                price_id=cost.price_id)
        # Decimal/string conversion belongs at the business composition boundary.
        return {
            "amount_usd": float(cost.amount_usd),
            "status": "estimated",
            "pricing_version": cost.pricing_version,
            "price_id": cost.price_id,
            "cost_decimal": _canonical_decimal_string(cost.amount_usd),
            "components": {bucket: float(value) for bucket, value in cost.components.items()},
            "currency": cost.currency,
            "reason": None,
            "billing_provider": identity[0],
            "billing_model": identity[1],
        }

    telemetry.set_cost_estimator(estimate_attempt_cost)
    # 受信计价身份解析器：ChatAttempt 在请求启动时经此冻结身份并在飞携带，
    # finalization 不重读 holder（运行时 provider 切换的并发隔离）
    telemetry.set_billing_identity_resolver(
        lambda model, provider: holder.billing_identity(model))
    # information_flow_service and budget_service are created earlier (before ToolService)
    # so they can be wired into ToolService for封口 enforcement.
    llm_policy = LLMPolicy()
    llm_config = LLMConfig(fallback_enabled=settings.llm_fallback_enabled)
    agent_run_service = AgentRunService(SQLiteAgentRunRegistry(settings.sqlite_path))
    # 评估工作台管理面服务（T8 组合根装配）：admin/annotation/analytics。
    # 在 agent_run_service 构造后装配（agent_run_lookup 闭包延迟到调用期
    # 解析真实 Run）；judge_ready 为 async callable（T4：合并判定 env 三
    # 字段就绪 OR C 类 Provider 引用供给完整，secret 经 registry 异步
    # 读取，与 worker 供给 resolver 同源）。
    evaluation_admin_service = None
    evaluation_annotation_service = None
    evaluation_analytics_service = None
    if settings.evaluation_enabled and evaluation_store is not None:
        from app.application.evaluation_admin import EvaluationAdminService
        from app.application.evaluation_analytics import (
            EvaluationAnalyticsService,
        )
        from app.application.evaluation_annotation import AnnotationService

        async def _evaluation_admin_judge_ready() -> bool:
            if await _evaluation_default_judge_supply() is not None:
                return True
            return _evaluation_judge_env_ready(settings)

        evaluation_admin_service = EvaluationAdminService(
            evaluation_store,
            judge_ready=_evaluation_admin_judge_ready,
            judge_state=_evaluation_judge_state,
            evaluation_service=evaluation_ledger_service,
        )
        evaluation_analytics_service = EvaluationAnalyticsService(evaluation_store)
        evaluation_annotation_service = AnnotationService(
            evaluation_store,
            evaluation_ledger_service,
            evidence_reader=evidence_store,
            agent_run_lookup=(
                lambda subject_id: asyncio.to_thread(
                    agent_run_service.registry.get, subject_id
                )
            ),
            # 读侧 tombstone 门禁（spec 4.4）：复用写侧同一匹配语义
            tombstone_reader=(
                lambda kind, subject_id, subject_revision: asyncio.to_thread(
                    evaluation_store.has_deletion_tombstone,
                    kind,
                    subject_id,
                    subject_revision,
                )
            ),
        )
    graph_runner = AgentGraphRunner(
        holder,
        tool_service,
        memory_store,
        summarizer,
        iteration_limit=settings.agent_iteration_limit,
        turn_timeout_seconds=settings.agent_turn_timeout_seconds,
        external_memory_manager=external_memory_manager,
        vision_capability=lambda: bool(holder.current_config and holder.current_config.supports_vision),
        context_engine=context_engine,
        usage_service=usage_service,
        skill_service=skill_service,
        information_flow_service=information_flow_service,
        runtime_memory_service=runtime_memory_service,
        budget_service=budget_service,
        llm_policy=llm_policy,
        llm_config=llm_config,
        nudge_interval=settings.skills_creation_nudge_interval,
        hook_dispatcher=plugin_service,
        browser_guidance=BROWSER_GUIDANCE if settings.browser_enabled else None,
        artifact_guidance=ARTIFACT_GUIDANCE if settings.artifacts_enabled else None,
        telemetry=telemetry,
        agent_run_service=agent_run_service,
        evaluation_capture=evaluation_capture,
        # run_context 采集（spec-261214 T9）：B 类开关 + 评估子域装配双
        # 条件；关闭时不建收集器/作用域（零开销），已冻结有槽内容不得
        # 降级外发（外发授权由 Judge 部署级来源承担）。开关开启时
        # ContextService 与 AgentGraphRunner 共享收集器与评估脱敏器。
        run_context_enabled=bool(
            settings.evaluation_run_context_enabled
            and evaluation_capture is not None
        ),
        run_context_collector=_run_context_collector,
        run_context_redactor=_evaluation_redactor,
    )
    session_service = SessionService(
        memory_store,
        title_generator=(
            LLMTitleGenerator(holder, lambda: holder.current_model)
            if settings.session_title_llm_enabled else LocalTitleGenerator()
        ),
        external_memory_manager=external_memory_manager,
        hook_dispatcher=plugin_service,
        on_session_deleted_handlers=(
            [evaluation_deletion_service.handle_session_deleted]
            if evaluation_deletion_service is not None
            else None
        ),
    )
    # Delegation subsystem (T6-T14). Gated on delegation_enabled: when False,
    # the entire subsystem is skipped (no registry/service/executor, no
    # delegate_agents tool, no capability signing). When True, the registry
    # + adapters are constructed here (before chat_service) so the realtime
    # adapter can be injected into ChatCompletionService for capability
    # signing; the service/executor layer is built after chat_service.
    delegation_config: DelegationPolicyConfig | None = None
    delegation_registry: SQLiteDelegationRegistry | None = None
    realtime_delegation_adapter: RealtimeDelegationAdapter | None = None
    task_delegation_adapter: TaskDelegationAdapter | None = None
    if settings.delegation_enabled:
        delegation_config = DelegationPolicyConfig(
            enabled=settings.delegation_enabled,
            realtime_enabled=settings.delegation_realtime_enabled,
            task_enabled=settings.delegation_task_enabled,
            max_children=settings.delegation_max_children,
            max_concurrency=settings.delegation_max_concurrency,
            max_concurrency_per_parent=settings.delegation_max_concurrency_per_parent,
            max_runtime_seconds=settings.delegation_max_runtime_seconds,
            member_max_runtime_seconds=settings.delegation_member_max_runtime_seconds,
            max_total_tokens=settings.delegation_max_total_tokens,
            max_tokens_per_child=settings.delegation_max_tokens_per_child,
            result_max_bytes=settings.delegation_result_max_bytes,
            structured_result_max_bytes=settings.delegation_structured_result_max_bytes,
            event_payload_max_bytes=settings.delegation_event_payload_max_bytes,
            member_max_retries=settings.delegation_member_max_retries,
            cancel_retry_max_attempts=settings.delegation_cancel_retry_max_attempts,
            cancel_retry_max_backoff_seconds=settings.delegation_cancel_retry_max_backoff_seconds,
        )
        # SQLiteDelegationRegistry performs shape verification in __init__;
        # failures propagate (fail-fast, NOT silent degrade).
        delegation_registry = SQLiteDelegationRegistry(str(settings.sqlite_path))
        realtime_delegation_adapter = RealtimeDelegationAdapter()
        task_delegation_adapter = TaskDelegationAdapter()
    chat_service = ChatCompletionService(
        memory_store,
        graph_runner,
        session_service,
        external_memory_reader=external_memory_provider_service,
        slot_resolver=external_memory_manager.resolve_provider_slot,
        information_flow_service=information_flow_service,
        runtime_memory_service=runtime_memory_service,
        policy_snapshot_factory=RunPolicySnapshotFactory(
            SettingsPolicyProfileProvider(settings)
        ),
        session_bootstrap_reader=SessionBootstrapReader(memory_store),
        delegation_adapter=realtime_delegation_adapter,
        delegation_config=delegation_config,
        agent_run_service=agent_run_service,
    )
    # Delegation service layer (built after chat_service because
    # ChildAgentExecutor wraps it). Registered as a tool route + dynamic
    # definition so delegate_agents is exposed to the Agent when enabled.
    delegation_service: DelegationService | None = None
    delegation_run_service: DelegationRunService | None = None
    delegation_tool_executor: DelegateAgentsToolExecutor | None = None
    child_agent_executor: ChildAgentExecutor | None = None
    if settings.delegation_enabled and delegation_registry is not None:
        child_agent_executor = ChildAgentExecutor(
            chat_service=chat_service, clock=_SystemClock(),
        )
        delegation_run_service = DelegationRunService(
            registry=delegation_registry,
            child_executor=child_agent_executor,
            clock=_SystemClock(),
            config=delegation_config,
        )
        delegation_service = DelegationService(
            registry=delegation_registry,
            run_service=delegation_run_service,
            policy=DelegationPolicy(),
            info_flow=information_flow_service,
            clock=_SystemClock(),
            config=delegation_config,
        )
        delegation_tool_executor = DelegateAgentsToolExecutor(
            delegation_service=delegation_service
        )
        routes["delegate_agents"] = delegation_tool_executor
        tool_service.set_dynamic_definitions(
            "delegation", delegate_agent_tool_definitions()
        )
    # Skill 自进化 service (T11). Built after chat_service because it calls
    # chat.complete for background review; injected back into graph_runner to
    # break the runner -> evolution -> chat -> runner cycle.
    skill_evolution_service = SkillEvolutionService(
        chat=chat_service,
        tool_service=tool_service,
        max_iterations=settings.skills_background_review_max_iterations,
        max_concurrent=settings.skills_background_review_max_concurrent,
        enabled=settings.skills_background_review_enabled,
        nudge_interval=settings.skills_creation_nudge_interval,
        model=None,
        timeout_seconds=settings.skills_background_review_timeout_seconds,
    )
    graph_runner.evolution_service = skill_evolution_service
    # Skill Curator 周期维护 service. Built after evolution_service because
    # consolidation reuses its fork path; injected into graph_runner for the
    # finalize auto-trigger (maybe_run_curator, fire-and-forget).
    curator_state_store = SqliteCuratorStateStore(settings.sqlite_path)
    curator_policy = CuratorPolicy()
    skill_curator_service = SkillCuratorService(
        skill_registry=skill_registry,
        skill_usage_store=skill_usage_store,
        skill_service=skill_service,
        file_loader=skill_loader,
        backup_store=skill_backup_store,
        evolution_service=skill_evolution_service,
        curator_state_store=curator_state_store,
        curator_policy=curator_policy,
        settings=settings,
    )
    graph_runner.curator_service = skill_curator_service
    model_service = ModelService(holder, lambda: holder.current_model)
    schedule_calculator = CroniterScheduleCalculator()
    schedule_scanner = DeterministicPromptSafetyScanner()
    feishu_client = FeishuClient(
        FeishuConfig(
            app_id=settings.feishu_app_id,
            app_secret=settings.feishu_app_secret,
            tenant_key=settings.feishu_tenant_key,
            allowed_open_ids=settings.feishu_allowed_open_ids,
            allowed_chat_ids=settings.feishu_allowed_chat_ids,
        )
    ) if settings.feishu_enabled else None
    schedule_registry = SQLiteScheduledTaskRegistry(
        settings.sqlite_path,
        schedule_calculator,
        missed_grace_seconds=settings.scheduler_missed_grace_seconds,
    )
    def schedule_platform_status(platform):
        # Called only after composition is complete; share live platform lifecycle.
        return platform_service._compose_status(
            platform_registry.get(platform), platform_registry.get_lifecycle(platform),
        )[0]

    schedule_delivery_service = ScheduleDeliveryService(
        gateway_registry, schedule_registry, schedule_platform_status,
        chat_name_resolver=feishu_client.get_chat_name if feishu_client else None,
    )
    scheduled_agent_executor = ScheduledAgentExecutor(chat_service, schedule_scanner)
    schedule_run_service = ScheduleRunService(
        schedule_registry,
        scheduled_agent_executor,
        ScheduleOutboundDelivery(feishu_client, gateway_registry.get_home_target),
        max_due_per_tick=settings.scheduler_max_due_per_tick,
        lease_seconds=settings.scheduler_lease_seconds,
        missed_grace_seconds=settings.scheduler_missed_grace_seconds,
        execution_timeout_seconds=settings.scheduler_execution_timeout_seconds,
        information_flow_service=information_flow_service,
        delivery_service=schedule_delivery_service,
    )
    schedule_service = ScheduleService(
        schedule_registry,
        schedule_calculator,
        schedule_scanner,
        session_service,
        schedule_run_service.run_now,
        delivery_service=schedule_delivery_service,
    )
    schedule_run_service.recover_missing_origin_sessions = schedule_service.recover_missing_origin_sessions
    scheduler_runner = SchedulerRunner(schedule_run_service, settings.scheduler_tick_seconds)

    schedule_management_executor = ScheduleManagementToolExecutor(schedule_service)
    routes["manage_schedule"] = schedule_management_executor
    routes["schedule_query"] = schedule_management_executor
    tool_service.executor = CompositeToolExecutor(routes, fallback=McpToolExecutor(mcp_service))

    # Task subsystem wiring (T18 + T8). Built after schedule wiring because it
    # reuses chat_service + feishu_client + memory_store + tool_service.
    # Spec (T8): task_enabled=true -> initialize subsystem; init exceptions
    # propagate (fail-fast, NOT fail-soft). task_enabled=false -> skip entire
    # subsystem (task_service/task_run_service/task_runner stay None, no
    # user_task tools registered, lifespan does not start dispatcher).
    task_policy = TaskPolicy()
    task_registry: SQLiteTaskRegistry | None = None
    task_runner: TaskRunner | None = None
    task_agent_executor: TaskAgentExecutor | None = None
    task_outbound_delivery: TaskOutboundDelivery | None = None
    task_run_service: TaskRunService | None = None
    task_service: TaskService | None = None
    # task_schema_error stays "" under fail-fast semantics: when task_enabled
    # is True, init exceptions propagate and build_application_services raises;
    # when task_enabled is False, no init is attempted. Retained as a constant
    # so health_snapshot can keep its existing schema_error field shape.
    task_schema_error: str = ""
    # Task config service is assembled unconditionally (outside task_enabled):
    # the security page and config API must work even when the task subsystem
    # is disabled, so saved overrides apply on re-enable.
    task_config_store = SqliteTaskConfigStore(str(settings.sqlite_path))
    task_config_service = TaskConfigService(
        settings, task_config_store, TaskConfigLoggingSink(),
    )
    # OTel link config service is assembled unconditionally (outside
    # otel_enabled): it is C 类运行时配置, the dashboard management API and
    # the rendered links must work even when OTel export is disabled.
    # SqliteOtelLinkConfigStore creates its table idempotently in __init__
    # (fail-fast), never inside a request. The migration read-only assembly
    # (build_config_bundle_services) deliberately does not construct it.
    otel_link_config_store = SqliteOtelLinkConfigStore(str(settings.sqlite_path))
    otel_link_config_service = OtelLinkConfigService(
        otel_link_config_store,
        OtelLinkConfigLoggingSink(),
        metric_base_url=settings.otel_grafana_metrics_base_url,
        log_base_url=settings.otel_grafana_logs_base_url,
        trace_base_url=(settings.otel_grafana_traces_base_url or settings.otel_jaeger_base_url),
        profile_base_url=settings.otel_grafana_profile_base_url,
    )
    # 配置迁移包服务. 构造点必须在 task_config_service 之后: 它是十一个协作者中
    # 最晚构造的一个. 全部经 __init__ 注入 Domain 端口 / 同层 Service.
    config_bundle_service = ConfigBundleService(
        provider_registry=registry,
        knowledge_registry=knowledge_registry,
        mcp_registry=mcp_registry,
        external_memory_provider_registry=external_provider_registry,
        external_memory_config=external_memory_config,
        plugin_registry=plugin_registry,
        skill_registry=skill_registry,
        schedule_service=schedule_service,
        gateway_registry=gateway_registry,
        task_config_store=task_config_store,
        task_config_service=task_config_service,
        schedule_delivery_service=schedule_delivery_service,
    )
    # Artifact subsystem wiring (T14). Gated on artifacts_enabled: when False,
    # the entire subsystem is skipped (no service, no callbacks, no backfill,
    # no routes). When True, registry/schema init failures propagate (fail-fast,
    # NOT silent degrade) -- matching the task_enabled fail-fast pattern.
    # Reuses the existing information_flow_service and audit_service (already
    # constructed early in build_application_services).
    artifact_service: ArtifactService | None = None
    if settings.artifacts_enabled:
        # SQLiteArtifactRegistry performs schema init in __init__; failures
        # propagate (fail-fast).
        artifact_registry = SQLiteArtifactRegistry(settings.sqlite_path)
        # Resolve artifacts_root to an absolute path under workspace_root
        # (spec: relative artifacts_root resolved via /app/locals semantics,
        # not cwd drift).
        artifacts_root = settings.artifacts_root
        if not artifacts_root.is_absolute():
            artifacts_root = settings.workspace_root / artifacts_root
        artifacts_root = artifacts_root.resolve()
        artifacts_root.mkdir(parents=True, exist_ok=True)
        # Resolve task_attachments_root for content store (read-only source
        # descriptor root; may not exist yet when task_enabled=False).
        artifact_attachments_root = settings.task_attachments_root
        if not artifact_attachments_root.is_absolute():
            artifact_attachments_root = settings.workspace_root / artifact_attachments_root
        artifact_attachments_root = artifact_attachments_root.resolve()
        artifact_content_store = LocalArtifactContentStore(
            artifacts_root,
            artifact_attachments_root,
            settings.workspace_root,
            max_bytes=settings.artifact_max_bytes,
            publish_max_bytes=settings.artifact_publish_max_bytes,
            inline_max_bytes=settings.artifact_inline_max_bytes,
        )
        artifact_policy = ArtifactPolicy()
        artifact_config = ArtifactServiceConfig(
            artifact_max_bytes=settings.artifact_max_bytes,
            artifact_publish_max_bytes=settings.artifact_publish_max_bytes,
            artifact_inline_max_bytes=settings.artifact_inline_max_bytes,
            published_base_url=settings.published_base_url,
            diff_max_bytes=settings.artifact_diff_max_bytes,
            diff_max_lines=settings.artifact_diff_max_lines,
            diff_max_output_chars=settings.artifact_diff_max_output_chars,
            artifact_read_max_bytes=settings.artifact_read_max_bytes,
        )
        # Exporter SPI (T11): OfficeArtifactExporter lives in Infrastructure
        # and adapts the Domain ArtifactExporter port. Constructed from a
        # frozen ArtifactExporterConfig snapshot (NOT Settings) so the
        # Application/Domain layers never read Settings directly.
        exporter_config = ArtifactExporterConfig(
            max_output_bytes=settings.artifact_export_max_bytes,
        )
        artifact_exporter = OfficeArtifactExporter(exporter_config)
        artifact_service = ArtifactService(
            artifact_registry,
            artifact_content_store,
            artifact_policy,
            information_flow_service,
            audit_service,
            artifact_config,
            convert_to_html,
            exporter=artifact_exporter,
        )
        # Register the 8 artifact_* tools (T11). ArtifactToolExecutor dispatches
        # to ArtifactService, session-bound. routes is the live dict backing
        # CompositeToolExecutor, so registering here surfaces the tools without
        # reconstructing the composite. read_max_bytes is bound from the same
        # frozen snapshot the service uses.
        artifact_executor = ArtifactToolExecutor(
            artifact_service,
            read_max_bytes=settings.artifact_read_max_bytes,
        )
        for _artifact_def in artifact_tool_definitions():
            routes[_artifact_def.name] = artifact_executor
        tool_service.set_dynamic_definitions("artifact", artifact_tool_definitions())
    if settings.task_enabled:
        # SQLiteTaskRegistry performs schema init in __init__; failures
        # propagate (spec: 初始化异常必须让启动失败，不得伪装成"子系统不可用"
        # 静默降级).
        task_registry = SQLiteTaskRegistry(str(settings.sqlite_path))
        task_runner = TaskRunner(
            interval_seconds=settings.task_dispatch_interval_seconds,
            shutdown_grace_seconds=settings.task_shutdown_grace_seconds,
        )
        # Resolve attachments_root to an absolute path under workspace_root
        # (spec: attachments_root 解析到允许的本地持久化根; 不以字符串前缀
        # 代替 Path.resolve()/is_relative_to()).
        attachments_root = settings.task_attachments_root
        if not attachments_root.is_absolute():
            attachments_root = settings.workspace_root / attachments_root
        attachments_root = attachments_root.resolve()
        attachments_root.mkdir(parents=True, exist_ok=True)

        task_agent_executor = TaskAgentExecutor(
            chat_service=chat_service,
            task_registry=task_registry,
            prompt_builder=functools.partial(
                build_system_prompt,
                artifact_guidance=ARTIFACT_GUIDANCE if settings.artifacts_enabled else None,
            ),
            max_runtime_seconds=settings.task_max_runtime_seconds,
            goal_max_turns=settings.task_goal_max_turns,
            task_config_provider=task_config_service,
            task_delegation_adapter=task_delegation_adapter,
            delegation_config=delegation_config,
        )
        task_outbound_delivery = TaskOutboundDelivery(feishu_client, task_registry)

        async def _task_lifecycle_writer(
            session_id: str, content: str, card: dict[str, Any] | None = None,
        ) -> None:
            """向执行会话写 ui.task_lifecycle system 消息（TaskRunService/TaskService 共用）。

            card 为可选结构化交互载荷，透传给 SessionService.append_task_lifecycle_message。
            会话已不存在（SessionNotFoundError）静默跳过、不复活；其它异常向上传播，
            由调用方 _write_lifecycle 的 broad except 记录 warning。
            """
            try:
                await session_service.append_task_lifecycle_message(
                    session_id, content, card,
                )
            except SessionNotFoundError:
                logger.debug("task lifecycle session absent: %s", session_id)

        async def _task_result_writer(session_id: str, content: str) -> None:
            """向执行会话写 ui.task_result system 消息（SUCCEEDED 最终结果，普通消息渲染）。

            会话已不存在（SessionNotFoundError）静默跳过、不复活；其它异常向上传播，
            由调用方 _write_result 的 broad except 记录 warning。
            """
            try:
                await session_service.append_task_result_message(session_id, content)
            except SessionNotFoundError:
                logger.debug("task result session absent: %s", session_id)

        async def _task_artifact_writer(session_id: str, content: str, card: dict | None = None) -> None:
            """向执行会话写 ui.task_artifact system 消息（制品产出通知，card 含 artifact_id）。

            会话已不存在（SessionNotFoundError）静默跳过、不复活；其它异常向上传播，
            由调用方 _write_artifact 的 broad except 记录 warning。
            """
            try:
                await session_service.append_task_artifact_message(session_id, content, card)
            except SessionNotFoundError:
                logger.debug("task artifact session absent: %s", session_id)

        async def _validate_workspace_ref(ref: str) -> None:
            """Pre-flight probe for task_complete ``workspace:`` storage_refs.

            Workers write artifact files via the write_file callback (which
            writes to workspace root); a worker that instead uses open() in
            execute_code writes to the ephemeral sandbox cwd, so the
            ``workspace:{path}`` ref would not resolve. Probing here surfaces
            the mismatch at task_complete time so the worker self-corrects
            instead of the artifact being silently dropped post-finalize.
            """
            await artifact_content_store.probe(ref)

        task_run_service = TaskRunService(
            registry=task_registry,
            dispatcher=task_runner,
            executor=task_agent_executor,
            policy=task_policy,
            notifier=task_outbound_delivery,
            lifecycle_writer=_task_lifecycle_writer,
            result_writer=_task_result_writer,
            artifact_writer=_task_artifact_writer,
            lease_seconds=settings.task_lease_seconds,
            heartbeat_timeout_seconds=settings.task_heartbeat_timeout_seconds,
            max_runtime_seconds=settings.task_max_runtime_seconds,
            max_concurrency=settings.task_max_concurrency,
            task_config_provider=task_config_service,
            artifact_register_callback=(
                artifact_service.register_from_task_artifact
                if artifact_service is not None
                else None
            ),
            artifact_normalizer=None,
        )
        # Late-bind to resolve circular dep:
        #   TaskRunService needs dispatcher=TaskRunner,
        #   TaskRunner.spawn needs run_service to call run_claim.
        task_runner.set_run_service(task_run_service)
        task_service = TaskService(
            registry=task_registry,
            policy=task_policy,
            memory_store=memory_store,
            attachments_root=attachments_root,
            attachment_max_bytes=settings.task_attachment_max_bytes,
            attachment_task_max_bytes=settings.task_attachment_task_max_bytes,
            lifecycle_writer=_task_lifecycle_writer,
            task_config_provider=task_config_service,
            artifact_register_callback=(
                # Adapt TaskAttachment -> ArtifactAttachmentSource. The
                # callback receives a TaskAttachment (field: id); the service
                # expects an ArtifactAttachmentSource (field: attachment_id).
                (lambda att: artifact_service.register_from_attachment(
                    ArtifactAttachmentSource(
                        attachment_id=att.id,
                        task_id=att.task_id,
                        stored_name=att.stored_name,
                        filename=att.filename,
                        content_type=att.content_type,
                        size=att.size,
                        checksum=att.checksum,
                        uploaded_by=att.uploaded_by,
                        created_at=att.created_at,
                    )
                ))
                if artifact_service is not None
                else None
            ),
            artifact_id_lookup=(
                (lambda aid: _lookup_attachment_artifact_id(artifact_service, aid))
                if artifact_service is not None
                else None
            ),
            artifact_delete_callback=(
                (lambda tid: artifact_service.delete_artifacts_by_source_task(tid))
                if artifact_service is not None
                else None
            ),
            # T9（spec 92）：任务删除传播到评估子域（关联关闭、派生作业
            # 撤销、远端分数撤销）；评估删除服务缺省（未装配）时零行为
            on_task_deleted_handlers=(
                [evaluation_deletion_service.handle_task_deleted]
                if evaluation_deletion_service is not None
                else None
            ),
            # T5/T11：task_api 直接创建路径的评估准入监听器（评估子域
            # 装配时注入；后台消费、异常隔离，绝不阻断创建）
            task_created_listener=_evaluation_task_created_listener,
            workspace_ref_validator=_validate_workspace_ref,
        )
        # TaskService.dispatch_tick delegates to TaskRunService (late-bind).
        task_service.set_run_service(task_run_service)
        # Late-bind the task_id -> session_id resolver into ArtifactService so
        # task-produced artifacts get a session-keyed queryable association at
        # registration. artifact_service is created in the artifacts_enabled
        # branch (above); task_registry here. Mirrors set_run_service late-bind.
        if artifact_service is not None:
            artifact_service.set_task_session_resolver(
                _make_task_session_resolver(task_registry)
            )
            # Orphan-backfill existence check: lets ArtifactService detect
            # task-sourced artifacts whose task has been deleted.
            artifact_service.set_task_exists_callback(
                _make_task_exists_resolver(task_registry)
            )
            # Reverse cascade: deleting a task_attachment artifact from the
            # workbench must also delete the underlying TaskAttachment (record +
            # file), otherwise the task detail page still shows the attachment
            # and backfill_attachments resurrects the artifact on next startup.
            artifact_service.set_task_attachment_delete_callback(
                lambda aid: task_service.delete_attachment(aid)
            )
        # Wire TaskManagementToolExecutor into CompositeToolExecutor routes.
        # Single authoritative source for task tool execution (no duplicate
        # dynamic registration; spec: 启动时发现重名即失败).
        task_management_executor = TaskManagementToolExecutor(task_service)
        for definition in task_tool_definitions():
            routes[definition.name] = task_management_executor
        # Wire UserTaskToolExecutor (natural-language task delegation +
        # approval) into routes. 仅在 task 子系统启用时注册（本块已在 if
        # settings.task_enabled: 内）；source_type=AGENT+SAFE+managed=false，
        # realtime 可见、SAFE_ONLY 默认隐藏，worker/judge 不得 grant 这五个
        # 名字（防递归）。spec: spec-260720-chat-natural-language-task.md,
        # spec-260721-chat-nl-approval.md
        user_task_executor = UserTaskToolExecutor(
            task_service, task_config_provider=task_config_service,
        )
        # 启动时断言五个用户侧工具名未与既有 static/dynamic 定义或 route 冲突
        # （spec）。
        _existing_tool_names = {d.name for d in tool_service.list_definitions()}
        for _user_task_name in (
            "create_task",
            "list_tasks",
            "approve_task",
            "reject_task",
            "revise_task",
        ):
            if _user_task_name in routes or _user_task_name in _existing_tool_names:
                raise RuntimeError(
                    f"duplicate tool name on startup: {_user_task_name}"
                )
        routes["create_task"] = user_task_executor
        routes["list_tasks"] = user_task_executor
        routes["approve_task"] = user_task_executor
        routes["reject_task"] = user_task_executor
        routes["revise_task"] = user_task_executor
        # 五个用户侧工具合并到唯一 source key `user_task`，不传
        # override_static_names（spec）。
        tool_service.set_dynamic_definitions(
            "user_task",
            user_task_tool_definitions() + user_task_approval_tool_definitions(),
        )
        tool_service.executor = CompositeToolExecutor(
            routes, fallback=McpToolExecutor(mcp_service)
        )

    # ------------------------------------------------------------------
    # 任务终态 reconciler 装配（plan T6/T11，spec 决策 5/9/10）：B 类
    # evaluation_task_terminal_enabled 开启且依赖子域（task/artifact/
    # evaluation）齐备才装配；任一缺失 fail-fast（闭环装配不全不启动，
    # 对齐 B 类"装配失败即拒绝启动"语义）。关闭时循环永不启动（服务
    # 保持 None，已落库关联由删除传播与 TTL 管控）。
    # ------------------------------------------------------------------
    if (
        settings.evaluation_enabled
        and settings.evaluation_task_terminal_enabled
    ):
        if (
            task_registry is None
            or task_service is None
            or artifact_service is None
        ):
            raise ValueError(
                "evaluation_task_terminal_enabled 需要 task_enabled 与 "
                "artifacts_enabled 子域（终态补查/制品核验端口缺失，装配"
                "期 fail-fast）"
            )
        from app.application.evaluation_task_terminal import (
            EvaluationTaskTerminalService,
        )

        evaluation_task_terminal_service = EvaluationTaskTerminalService(
            task_reader=task_registry,
            manifest_reader=_EvaluationTerminalManifestReader(
                task_service, task_registry
            ),
            artifact_port=artifact_service,
            store=evaluation_store,
            constraints=_evaluation_constraint_parser,
            evidence_store=evidence_store,
            evaluation_service=evaluation_ledger_service,
            service="n-agent",
            enabled=True,
            scan_seconds=settings.evaluation_task_terminal_scan_seconds,
            verify_window_seconds=(
                settings.evaluation_task_terminal_verify_window_seconds
            ),
            counters=_evaluation_capture_counters,
            # 清单 run_id（task_runs.id）-> 真实执行 agent_run 解析端口：
            # 终态样本 kind=agent_run 的运行身份绝不写任务域 ID（对齐
            # agent_run_lookup 的 to_thread 注入模式）
            execution_run_resolver=(
                lambda value: asyncio.to_thread(
                    agent_run_service.registry.resolve_execution_run, value
                )
            ),
        )
        # 终态通知接线（T11）：任务终态转移（TaskRunService notifier 端
        # 口，仅 terminal/waiting_approval 目标）按键唤醒 reconciler；
        # 无终态通知管道的路径（如 task_api 直接取消）依赖 30s 扫描循环
        # 收敛（既有语义：唤醒仅是提前扫描，不改变判定）
        if task_run_service is not None:
            task_run_service.notifier = _EvaluationTaskTerminalNotifyAdapter(
                task_run_service.notifier, evaluation_task_terminal_service
            )

    # wake_link 接线（T11，评审修复 1）：task_api 直接创建路径关联落库
    # 成功后立即按键唤醒终态 reconciler——监听器先于终态服务创建，组合
    # 根在此后填充引用；终态 B 类关闭时后填充 None（监听器跳过唤醒，
    # 行为与未接线一致）。聊天工具路径 capture 链路无唤醒缝，其关联由
    # 周期扫描收敛。
    if _evaluation_task_created_listener is not None:
        _evaluation_task_created_listener.set_terminal_service(
            evaluation_task_terminal_service
        )

    # Sandbox assembly (T24)
    sandbox_callback_registry = InMemorySandboxCallbackToolRegistry()
    sandbox_search_provider = DuckDuckGoHtmlSearchProvider()
    sandbox_web_fetcher = _BuiltinWebFetcherAdapter(
        settings.workspace_root,
        timeout_seconds=settings.web_fetch_timeout_seconds,
        max_bytes=settings.web_fetch_max_bytes,
        allow_private_urls=settings.web_fetch_allow_private_urls,
    )
    sandbox_callback_tool_instances = {
        "read_file": ReadFileTool(name="read_file"),
        "write_file": WriteFileTool(name="write_file"),
        "search_files": SearchFilesTool(name="search_files"),
        "patch": PatchTool(name="patch"),
        "web_extract": WebExtractTool(fetcher=sandbox_web_fetcher),
        "web_search": WebSearchTool(provider=sandbox_search_provider),
    }
    desired_callback_tools = set(settings.sandbox_callback_tools or [])
    for name, tool in sandbox_callback_tool_instances.items():
        if name not in desired_callback_tools:
            continue
        if name == "web_extract" and not settings.web_fetch_enabled:
            continue
        if name == "web_search" and not (
            settings.sandbox_web_search_enabled and sandbox_search_provider.is_available()
        ):
            continue
        tool.enabled = True
        sandbox_callback_registry.register(tool)

    sandbox_released_registry = SQLiteReleasedSandboxRegistry(settings.sqlite_path)
    sandbox_history_registry = SQLiteSandboxExecutionHistoryRegistry(settings.sqlite_path)
    sandbox_scratch_root = (
        settings.sandbox_scratch_root
        or (settings.workspace_root.parent / "locals" / "sandbox-scratch")
    )
    # host_scratch_root: 容器化部署时宿主可见的 scratch 路径。
    # 若用户配置了 sandbox_docker_host_locals_root，scratch 挂在其下 sandbox-scratch 子目录；
    # 否则默认与 scratch_root 相同（n-agent 直接跑宿主机时成立）。
    if settings.sandbox_docker_host_locals_root is not None:
        sandbox_host_scratch_root = settings.sandbox_docker_host_locals_root / "sandbox-scratch"
    else:
        sandbox_host_scratch_root = sandbox_scratch_root
    sandbox_manager = SandboxManager(
        sandbox_type=settings.sandbox_type,
        workspace_root=settings.workspace_root,
        idle_seconds=settings.sandbox_idle_seconds,
        settings=settings,
        callback_registry=sandbox_callback_registry,
        scratch_root=sandbox_scratch_root,
        release_wait_timeout_seconds=settings.sandbox_release_wait_timeout_seconds,
        host_workspace_root=settings.sandbox_docker_host_workspace_root or settings.workspace_root,
        host_scratch_root=sandbox_host_scratch_root,
        released_registry=sandbox_released_registry,
    )
    # Build SandboxPolicy + config (T10: grant-based authorization)
    _callback_tools_raw = settings.sandbox_callback_tools
    if isinstance(_callback_tools_raw, str):
        _allowed_callbacks = frozenset(
            t.strip() for t in _callback_tools_raw.split(",") if t.strip()
        )
    else:
        _allowed_callbacks = frozenset(_callback_tools_raw or [])
    sandbox_domain_config = SandboxDomainConfig(
        timeout_seconds=settings.sandbox_timeout_seconds,
        max_tool_calls=settings.sandbox_max_tool_calls,
        cpus=settings.sandbox_docker_cpus,
        memory_mb=settings.sandbox_docker_memory_mb,
        network_enabled=settings.sandbox_docker_network,
        idle_seconds=settings.sandbox_idle_seconds,
        workspace_readonly=True,
        max_stdout_bytes=settings.sandbox_max_stdout_bytes,
        max_stderr_bytes=settings.sandbox_max_stderr_bytes,
        pids_limit=256,
        allowed_backends=frozenset({settings.sandbox_type}),
        allowed_callbacks=_allowed_callbacks,
    )
    sandbox_policy = SandboxPolicy(sandbox_domain_config)

    sandbox_tool_executor = SandboxToolExecutor(
        sandbox_manager=sandbox_manager,
        callback_registry=sandbox_callback_registry,
        settings=settings,
        history_registry=sandbox_history_registry,
        summary_max_stdout=settings.sandbox_summary_max_stdout_bytes,
        summary_max_stderr=settings.sandbox_summary_max_stderr_bytes,
        sandbox_policy=sandbox_policy,
        sandbox_config=sandbox_domain_config,
        budget_service=budget_service,
    )
    terminal_tool_executor = TerminalToolExecutor(
        sandbox_manager=sandbox_manager,
        settings=settings,
        history_registry=sandbox_history_registry,
        sandbox_policy=sandbox_policy,
        sandbox_config=sandbox_domain_config,
        budget_service=budget_service,
    )
    sandbox_dashboard_service = SandboxDashboardService(
        sandbox_manager=sandbox_manager,
        memory_store=memory_store,
        settings=settings,
        history_registry=sandbox_history_registry,
    )

    # Register execute_code tool when sandbox enabled
    sandbox_docker_available = False
    if settings.sandbox_enabled:
        if settings.sandbox_type == "local":
            logger.warning(
                "sandbox_type=local is trusted-dev only, not a security sandbox; "
                "use docker for production"
            )
        elif settings.sandbox_type == "docker":
            docker_path = shutil.which("docker")
            if not docker_path:
                logger.warning(
                    "sandbox_type=docker but docker CLI not found on PATH; "
                    "sandbox will report docker_unavailable"
                )
            else:
                import subprocess as _sb
                try:
                    proc = _sb.run(
                        ["docker", "info"],
                        capture_output=True,
                        timeout=10,
                    )
                    if proc.returncode == 0:
                        sandbox_docker_available = True
                    else:
                        logger.warning(
                            "sandbox_type=docker but `docker info` exited %d; "
                            "sandbox will report docker_unavailable "
                            "(is docker.sock mounted?)",
                            proc.returncode,
                        )
                except Exception as exc:
                    logger.warning(
                        "sandbox_type=docker but `docker info` failed: %s; "
                        "sandbox will report docker_unavailable",
                        exc,
                    )

    if settings.sandbox_enabled:
        enabled_tool_names = sorted(
            t.name for t in sandbox_callback_registry.list_enabled()
        )
        execute_code_description = (
            "Execute Python code in a sandboxed Python 3.11 environment. "
            "Sandbox constraints: NO network access (socket/urllib/requests will fail), "
            "workspace mounted read-only, write only to cwd (scratch). "
            "To access external resources, use callback tools via bare function calls "
            f"(imported automatically): {', '.join(enabled_tool_names) or 'none'}. "
            "Example: web_extract(url='https://...') or web_search(query='...'). "
            "write_file(path, content) is the exception to cwd-only writes: it writes to "
            "the workspace ROOT (not scratch), so a file created with write_file(path='x.md', "
            "content=...) can be submitted as a workspace:x.md storage_ref artifact in "
            "task_complete. Do NOT write artifact files via open() to cwd -- those are "
            "ephemeral and cannot be referenced as workspace: artifacts."
        )
        execute_code_definition = ToolDefinition(
            name="execute_code",
            description=execute_code_description,
            input_schema={
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "enabled_tools": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": ["code"],
            },
            risk_level=RiskLevel.SAFE,
            source_type=ToolSourceType.AGENT,
            toolset="sandbox",
            managed=False,
            enabled=True,
        )
        terminal_description = (
            "Execute a shell command in the session sandbox. "
            "Docker backend: no network, workspace mounted read-only, scratch writable. "
            "Local backend: trusted-dev only, NOT a security boundary. "
            "Use workdir to run in /scratch/<session> (default) or /workspace/<path>. "
            "Non-zero exit code means the command ran but failed (still returns success)."
        )
        terminal_definition = ToolDefinition(
            name="terminal",
            description=terminal_description,
            input_schema={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "integer", "minimum": 1},
                    "workdir": {"type": "string"},
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            risk_level=RiskLevel.SAFE,
            source_type=ToolSourceType.AGENT,
            toolset="sandbox",
            managed=False,
            enabled=True,
        )
        tool_service.set_dynamic_definitions(
            "sandbox", [execute_code_definition, terminal_definition]
        )
        routes["execute_code"] = sandbox_tool_executor
        routes["terminal"] = terminal_tool_executor
        tool_service.executor = CompositeToolExecutor(routes, fallback=McpToolExecutor(mcp_service))

    # Browser subsystem wiring (T10/T11/T12/T13). Gated on browser_enabled:
    # when False, the entire subsystem is skipped (no tools, no service, no
    # routes). T13 wires both ContainerBrowserBackend and HostCdpBrowserBackend
    # based on configuration; when a backend's required config is absent, it is
    # omitted from the backends dict (degraded mode for that backend type).
    browser_service: BrowserService | None = None
    browser_dashboard_service_obj: BrowserDashboardService | None = None
    browser_confirmation_service_obj: BrowserConfirmationService | None = None
    browser_novnc_proxy_obj: BrowserNoVncProxy | None = None
    if settings.browser_enabled:
        browser_registry = SqliteBrowserSessionRegistry(settings.sqlite_path)
        browser_screenshot_store = SqliteBrowserScreenshotStore(
            settings.workspace_root / "locals" / "browser-screenshots",
            max_pixels=settings.browser_max_screenshot_pixels,
            max_per_session=settings.browser_per_session_screenshot_quota,
            ttl_seconds=settings.browser_screenshot_ttl_seconds,
        )
        browser_url_verifier = UrlVerifier()
        browser_policy = BrowserPolicy()
        browser_service_settings = BrowserServiceSettings(
            max_sessions_per_run=settings.browser_global_session_limit,
            action_timeout_seconds=float(settings.browser_action_timeout),
            screenshot_consumer_default="dashboard_internal",
            trusted_dev=settings.browser_trusted_dev,
        )
        # Build backends dict based on configuration.
        browser_backends: dict[BrowserBackendType, Any] = {}
        # Container backend: created when browser_container_endpoint is configured.
        if settings.browser_container_endpoint.strip():
            container_backend = ContainerBrowserBackend(
                endpoint=settings.browser_container_endpoint,
                url_verifier=browser_url_verifier,
                action_timeout_seconds=float(settings.browser_action_timeout),
                navigation_timeout_seconds=float(settings.browser_navigation_timeout),
                takeover_ttl_seconds=settings.browser_takeover_ttl_seconds,
                max_screenshot_bytes=settings.browser_max_screenshot_bytes,
                profile_runtime_endpoint=(
                    settings.browser_container_profile_runtime_endpoint
                ),
            )
            browser_backends[BrowserBackendType.CONTAINER] = container_backend
            browser_novnc_proxy_obj = BrowserNoVncProxy(
                settings.browser_container_novnc_endpoint
            )
        # Host CDP backend: created when host bridge URL + token path are
        # configured AND trusted_dev is True. trusted_dev gates host Chrome
        # access (production deployments must not enable host_cdp without
        # explicit trusted_dev opt-in).
        if (
            settings.browser_host_bridge_url.strip()
            and settings.browser_host_bridge_token_path is not None
            and settings.browser_trusted_dev
        ):
            if (
                settings.browser_max_screenshot_bytes
                != host_protocol.HOST_CDP_MAX_SCREENSHOT_BYTES
            ):
                raise ValueError(
                    "host_bridge_screenshot_limit_invalid"
                )
            host_cdp_config = HostCdpBackendConfig(
                base_url=settings.browser_host_bridge_url,
                token_path=settings.browser_host_bridge_token_path,
                max_screenshot_bytes=(
                    host_protocol.HOST_CDP_MAX_SCREENSHOT_BYTES
                ),
                max_response_bytes=(
                    host_protocol.max_json_response_bytes()
                ),
            )
            host_cdp_backend = HostCdpBrowserBackend(host_cdp_config)
            browser_backends[BrowserBackendType.HOST_CDP] = host_cdp_backend
        browser_service = BrowserService(
            backends=browser_backends,
            registry=browser_registry,
            screenshot_store=browser_screenshot_store,
            browser_policy=browser_policy,
            default_backend=BrowserBackendType(settings.browser_default_backend),
            settings=browser_service_settings,
            audit_service=audit_service,
        )
        browser_tool_executor = BrowserToolExecutor(browser_service)
        browser_defs = browser_tool_definitions()
        tool_service.set_dynamic_definitions("browser", browser_defs)
        for browser_def in browser_defs:
            routes[browser_def.name] = browser_tool_executor
        tool_service.executor = CompositeToolExecutor(
            routes, fallback=McpToolExecutor(mcp_service)
        )
        # Browser Dashboard services (T14/T15).
        browser_confirmation_service_obj = BrowserConfirmationService(
            ttl_seconds=settings.browser_takeover_ttl_seconds
        )
        browser_dashboard_service_obj = BrowserDashboardService(
            browser_service=browser_service,
            screenshot_store=browser_screenshot_store,
            confirmation_service=browser_confirmation_service_obj,
            settings=settings,
        )
        # Inject browser dashboard service + grant TTL into the graph runner so
        # _request_browser_host_grant_approval can call grant_host after the
        # Chat CONFIRM card is approved. graph_runner was constructed earlier
        # (before browser services existed); setattr injects the dependency.
        if settings.browser_enabled:
            graph_runner._browser_dashboard_service = browser_dashboard_service_obj
            graph_runner._browser_host_grant_ttl_seconds = (
                settings.browser_host_grant_ttl_seconds
            )
            # T9：账本 stopper 回填真实 browser 关闭端口（组合根顺序：
            # 账本先于 BrowserService 创建，同 evidence deleter 回填模式）。
            # stopper 仅在 evaluation 子域装配（evaluation_enabled 分支内
            # 赋值）：evaluation 关闭（如 CLI 子进程递归防护
            # N_AGENT_EVALUATION_ENABLED=false）时接线随之关闭，禁止
            # 引用未赋值局部变量（T11 S4 实测 UnboundLocalError）
            if settings.evaluation_enabled:
                _scenario_active_stopper.bind_browser_closer(browser_service)
        # T10：账本 stopper 回填真实 task 取消端口（cancel + 回读终态）
        if settings.task_enabled and settings.evaluation_enabled:
            _scenario_active_stopper.bind_task_closer(task_service)

    def health_snapshot() -> dict:
        memory_status = "ok"
        try:
            settings.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            settings.sqlite_path.touch(exist_ok=True)
        except Exception as exc:
            memory_status = f"error: {exc}"
        active = holder.current_config
        provider_configured = active is not None and active.api_key_present
        knowledge_bases = _run_sync(knowledge_service.list_bases())
        knowledge_enabled_count = sum(1 for base in knowledge_bases if base.enabled)
        snapshot = {
            "provider": {
                "status": "ok" if provider_configured else "warn",
                "base_url": active.base_url if active else "",
                "model": active.model if active else "",
            },
            "memory": {"status": memory_status, "path": str(settings.sqlite_path)},
            "knowledge": {
                "status": "ok" if knowledge_enabled_count else "disabled",
                "enabled_count": knowledge_enabled_count,
                "total_count": len(knowledge_bases),
            },
            "mcp": {"status": mcp_status, "error": mcp_error},
            "gateway": {"status": "ok" if settings.gateway_enabled else "disabled"},
            "scheduler": {
                "status": scheduler_runner.status
                if settings.scheduler_enabled and not settings.migration_maintenance else "disabled",
                "last_successful_tick_at": scheduler_runner.last_successful_tick_at,
                "tick_seconds": settings.scheduler_tick_seconds,
                "timezone": settings.scheduler_timezone,
            },
            "sandbox": {
                "status": (
                    "disabled" if not settings.sandbox_enabled else (
                        "ok" if settings.sandbox_type == "docker" and sandbox_docker_available else
                        "warn" if settings.sandbox_type == "local" else
                        "docker_unavailable"
                    )
                ),
                "type": settings.sandbox_type,
                "docker_available": sandbox_docker_available if settings.sandbox_type == "docker" else None,
                "enabled": settings.sandbox_enabled,
                "idle_seconds": settings.sandbox_idle_seconds,
            },
            "host_terminal": {
                "status": (
                    "disabled"
                    if not settings.host_terminal_enabled
                    else "unavailable"
                    if host_terminal_executor is None
                    else "ok"
                    if host_terminal_executor.last_health_code == "ok"
                    else "degraded"
                ),
                "reason": (
                    host_terminal_executor.last_health_code
                    if host_terminal_executor is not None
                    else host_terminal_health_reason
                ),
                "enabled": host_terminal_executor is not None,
            },
            "task": {
                "status": (
                    "disabled"
                    if not settings.task_enabled
                    else "error"
                    if task_schema_error
                    else "ok"
                    if task_run_service is not None
                    else "error"
                ),
                "enabled": settings.task_enabled,
                "schema_error": task_schema_error,
                "runner_wired": task_run_service is not None,
            },
        }
        if settings.artifacts_enabled and artifact_service is not None:
            snapshot["artifact_revision_migration"] = (
                artifact_service.migration_status()
            )
        return snapshot

    # T3: Create ONE GatewayToolApprovalService and share it between
    # GatewayService and the Dashboard router.  Do NOT let either side
    # construct its own -- the identity must be preserved so that session
    # grants issued via the Dashboard claim endpoint are visible to the
    # gateway's allowed_confirm_tools_override / trust_session checks.
    tool_approval_service = GatewayToolApprovalService(memory_store)
    gateway_service = GatewayService(
        gateway_registry,
        chat_service,
        session_service,
        tool_service,
        model_service,
        health_snapshot,
        schedule_service=schedule_service,
        require_actor_for_managed_actions=settings.gateway_require_actor_for_managed_actions,
        confirmation_ttl_seconds=settings.gateway_confirmation_ttl_seconds,
        tool_approval_service=tool_approval_service,
        feishu_session_llm=FeishuSessionLLM(registry, holder),
    )
    feishu_im_adapter = (
        FeishuImAdapter(gateway_service, feishu_client) if feishu_client is not None else None
    )
    descriptors = []
    lifecycles = {}
    if settings.feishu_enabled:
        descriptors.append(
            PlatformDescriptor(
                Platform.FEISHU,
                "飞书",
                PlatformKind.IM,
                {
                    "app_id_suffix": _mask_app_id(settings.feishu_app_id),
                    "tenant_key": settings.feishu_tenant_key,
                    "allowed_open_id_count": len(settings.feishu_allowed_open_ids),
                    "allowed_chat_id_count": len(settings.feishu_allowed_chat_ids),
                },
            )
        )
        if feishu_im_adapter is not None:
            lifecycles[Platform.FEISHU] = feishu_im_adapter
    platform_registry = InMemoryPlatformRegistry(descriptors, lifecycles)
    platform_service = PlatformService(platform_registry, gateway_registry, schedule_delivery_service)
    if task_service is not None:
        async def _delete_session_tasks(session_id: str) -> None:
            # Run before MemoryStore deletes the session: SQLite's task FK uses
            # ON DELETE SET NULL, which would otherwise erase the association
            # needed to cascade task attachments and artifacts.
            await task_service.delete_tasks_by_session(session_id)
        session_service.add_session_deleting_handler(_delete_session_tasks)
    session_service.add_session_deleted_handler(schedule_service.handle_session_deleted)
    if delegation_registry is not None:
        async def _delete_delegation_sessions_on_session_deleted(session_id: str) -> None:
            # 父会话删除时级联删除其全部 delegation 子会话（delegation- 前缀隔离
            # session）及对应 delegation registry 记录（7 表 FK 级联），避免遗留野
            # delegation 会话/记录。子会话不存在时静默跳过。
            child_ids = await delegation_registry.list_execution_session_ids_for_parent(
                session_id
            )
            for child_id in child_ids:
                try:
                    await session_service.delete_session(child_id)
                except SessionNotFoundError:
                    continue
            await delegation_registry.delete_by_parent_session(session_id)
        session_service.add_session_deleted_handler(
            _delete_delegation_sessions_on_session_deleted
        )
    if settings.sandbox_enabled:
        async def _release_sandbox_on_session_deleted(session_id: str) -> None:
            await sandbox_manager.release(session_id, reason="session")
        session_service.add_session_deleted_handler(_release_sandbox_on_session_deleted)
    evaluation_execution_service = None
    evaluation_scenario_memory_binder = None
    if evaluation_store is not None and evaluation_worker is not None:
        # T7 场景记忆隔离：binder + 会话绑定 overlay（不替换全局 Provider）
        from app.infrastructure.evaluation.scenario_memory import (
            ScenarioMemoryBinder,
            ScenarioMemoryError,
        )

        mem0_config = None
        mem0_secret = None
        if external_memory_manager is not None:
            for cfg in external_provider_registry.list_providers():
                if not cfg.enabled or cfg.provider_type != ExternalMemoryProviderType.MEM0:
                    continue
                secret = external_provider_registry.get_secret(cfg.id)
                mem0_config = dict(cfg.extra_config)
                mem0_secret = secret.api_key if secret else None
                break
        mem0_factory = None
        if mem0_config is not None:
            from app.infrastructure.memory.external.mem0 import Mem0Adapter

            def mem0_factory(config):
                return Mem0Adapter.factory(
                    http_client=external_http_client, config=config,
                    secret=mem0_secret,
                )
        evaluation_scenario_memory_binder = ScenarioMemoryBinder(
            file_root=Path(settings.workspace_root) / "locals/evaluation-scenario-memory",
            mem0_factory=mem0_factory,
            mem0_base_config=mem0_config or {},
        )
        _scenario_evidence_deleter._memory_binder = evaluation_scenario_memory_binder
        if external_memory_manager is not None:
            external_memory_manager.set_binding_resolver(
                evaluation_scenario_memory_binder.resolve
            )
        async def _scenario_session_prepare(
            session_id: str, alias: str, context: Any = None,
        ) -> Any:
            fact = _SCENARIO_MEMORY_FACTS.get(alias)
            if fact is None:
                raise ScenarioMemoryError(f"未知场景记忆别名: {alias!r}")
            return await _scenario_prepare_memory(
                evaluation_scenario_memory_binder, evaluation_scenario_resource_ledger,
                session_id, alias, fact, context,
            )

        # T9：浏览器证据读取（正式端口 list_sessions，只透传 id/status/
        # closed_at）与账目观察（owned 回填登记）。浏览器服务未启用时
        # 读取抛错——适配层按 unknown 记录上报，closed 断言不借此通过
        async def _scenario_browser_state_reader(session_id: str) -> Any:
            if browser_dashboard_service_obj is None:
                raise RuntimeError("browser dashboard service 未启用")
            sessions = await browser_dashboard_service_obj.list_sessions(
                str(session_id)
            )
            return [
                {
                    "id": item.get("id"),
                    "status": item.get("status"),
                    "closed_at": item.get("closed_at"),
                }
                for item in sessions if isinstance(item, dict)
            ]

        async def _scenario_browser_observer(
            session_id: str, records: Any, context: Any = None,
        ) -> None:
            if not isinstance(records, list):
                return
            context = context if isinstance(context, dict) else {}
            execution_id = str(context.get("execution_id") or "")
            case_id = str(context.get("case_id") or "")
            if not execution_id:
                return
            for record in records:
                if not isinstance(record, dict):
                    continue
                await evaluation_scenario_resource_ledger.observe_browser_session(
                    execution_id=execution_id,
                    case_id=case_id,
                    browser_session_id=record.get("browser_session_id"),
                )

        # T10：Task/制品/文件端口（组合根）。task intent 纪律：副作用前
        # 登记（business_key={execution}:{case}:task:{step}，固定幂等键
        # 由 create_task 幂等回查兜底）、成功回填 owned、断网标记 unknown
        # （等待幂等键回查收敛，不重跑目标）
        async def _scenario_task_intent_before(payload: Any, context: Any) -> str:
            from app.domain.evaluation.scenario_resources import ResourceIntent

            context = context if isinstance(context, dict) else {}
            execution_id = str(context.get("execution_id") or "")
            case_id = str(context.get("case_id") or "")
            step_id = str(context.get("step_id") or "")
            if not (execution_id and case_id and step_id):
                raise RuntimeError(
                    "task_create 缺少执行上下文（execution_id/case_id/step_id），"
                    "拒绝无归属副作用"
                )
            business_key = f"{execution_id}:{case_id}:task:{step_id}"
            await evaluation_scenario_resource_ledger.register_intent(
                ResourceIntent(
                    business_key=business_key,
                    execution_id=execution_id,
                    case_id=case_id,
                    resource_kind="task",
                    release_rule="release_active_resources",
                    retention_rule="retain_evidence_default",
                    external_id=None,
                    ref=None,
                    expected_sha256=None,
                    process_identity=None,
                )
            )
            return business_key

        async def _scenario_task_intent_confirmed(
            business_key: str, task_id: str,
        ) -> None:
            await evaluation_scenario_resource_ledger.confirm_owned(
                business_key, external_id=str(task_id),
            )

        async def _scenario_task_intent_unknown(
            business_key: str, reason: str,
        ) -> None:
            await evaluation_scenario_resource_ledger.mark_unknown(
                business_key, reason=reason,
            )

        async def _scenario_task_creator(
            payload: Mapping[str, Any], session_id: str, context: Any = None,
        ) -> dict[str, Any]:
            from app.domain.task import TaskWorkspaceKind

            context = context if isinstance(context, dict) else {}
            task = await task_service.create_task(
                title=str(payload.get("title") or "评估场景任务"),
                body=str(payload.get("body") or ""),
                goal_mode=bool(payload.get("goal_mode")),
                priority=int(payload.get("priority") or 0),
                created_by="evaluation-experiment",
                # 固定幂等键：重复任务不重建（重试经幂等回查命中既有任务）
                idempotency_key=(
                    f"eval:{context.get('execution_id')}:"
                    f"{context.get('case_id')}:{context.get('step_id')}"
                ),
                workspace_kind=TaskWorkspaceKind.SCRATCH,
                origin_session_id=str(session_id) or None,
            )
            return {
                "task_id": task.id,
                "title": task.title,
                "status": task.status.value,
            }

        async def _scenario_task_reader(task_id: str) -> dict[str, Any]:
            task = await task_service.get_task(str(task_id))
            return {
                "task_id": task.id,
                "title": task.title,
                "status": task.status.value,
                "created_at": (
                    task.created_at.isoformat() if task.created_at else None
                ),
                "updated_at": (
                    task.updated_at.isoformat() if task.updated_at else None
                ),
            }

        async def _scenario_task_runs_reader(task_id: str) -> list[dict[str, Any]]:
            runs = await task_service.list_runs(str(task_id))
            from app.application.task_session import task_execution_session_id
            task = await task_service.get_task(str(task_id))
            agent_refs = await _scenario_task_agent_runs(
                agent_run_service, task_execution_session_id(task), {run.id for run in runs},
            )
            return [
                {
                    "run_id": run.id,
                    "agent_runs": agent_refs.get(run.id, []),
                    "status": (
                        run.status.value
                        if hasattr(run.status, "value") else str(run.status)
                    ),
                    "outcome": (
                        run.outcome.value
                        if run.outcome is not None
                        and hasattr(run.outcome, "value") else None
                    ),
                    "started_at": (
                        run.started_at.isoformat() if run.started_at else None
                    ),
                    "ended_at": (
                        run.ended_at.isoformat() if run.ended_at else None
                    ),
                    # worker run 内工具记录（如 web_fetch）随 metadata 透传
                    "tools": list((run.metadata or {}).get("tools") or []),
                    # TaskRun 无 artifacts 字段（finish_run 不持久化提交
                    # 制品）；原始 storage_ref 由注册侧 origin_ref 标签
                    # 承载，经制品列表端口透出
                }
                for run in runs
            ]

        async def _scenario_artifact_lister(
            source_context_ref: str, *, cursor: Mapping[str, Any] | None = None,
        ) -> dict[str, Any]:
            from app.domain.artifact import ArtifactListCursor
            domain_cursor = None if cursor is None else ArtifactListCursor(
                updated_at=datetime.fromisoformat(cursor["updated_at"]) if cursor.get("updated_at") else None,
                artifact_id=str(cursor["artifact_id"]),
            )
            page = await artifact_service.list_artifacts(
                source_kind=ArtifactSource.TASK_ARTIFACT,
                source_context_ref=str(source_context_ref),
                limit=50,
                cursor=domain_cursor,
            )
            next_cursor = page.next_cursor
            if next_cursor is not None and not isinstance(next_cursor, dict):
                next_cursor = {
                    "updated_at": (
                        next_cursor.updated_at.isoformat()
                        if getattr(next_cursor, "updated_at", None) else None
                    ),
                    "artifact_id": str(
                        getattr(next_cursor, "artifact_id", "") or ""
                    ),
                }
            return {
                "items": [
                    await _scenario_artifact_record(artifact_service, art)
                    for art in page.items
                ],
                "next_cursor": next_cursor,
            }

        async def _scenario_workspace_file_reader(rel_path: str) -> Any:
            from app.infrastructure.evaluation.workspace_file_reader import (
                read_workspace_file,
            )

            return read_workspace_file(settings.workspace_root, str(rel_path))

        async def _scenario_workspace_resource_observer(
            evidence: Any, context: Any = None,
        ) -> None:
            """文件（实际 hash）与制品（注册 id）进入资源账目（T10）。

            workspace_file 在 settle 时经删除端口 hash 复核删除（清理时
            worker 仍写入 -> 拒删）；artifact 走保留期（到期正常删除
            传播）。读取失败/缺失的记录（无 sha256/id）不登记——无归属
            可释放。"""
            context = context if isinstance(context, dict) else {}
            execution_id = str(context.get("execution_id") or "")
            case_id = str(context.get("case_id") or "")
            if not (execution_id and case_id):
                raise RuntimeError("资源登记缺少执行上下文")
            for record in (evidence or {}).get("files") or []:
                if not isinstance(record, dict) or not record.get("sha256"):
                    continue
                await evaluation_scenario_resource_ledger.observe_owned(
                    execution_id=execution_id,
                    case_id=case_id,
                    resource_kind="workspace_file",
                    external_id=str(record.get("filename")),
                    ref=str(record.get("filename")),
                    expected_sha256=str(record.get("sha256")),
                )
            for record in (evidence or {}).get("artifacts") or []:
                if not isinstance(record, dict) or not record.get("id"):
                    continue
                await evaluation_scenario_resource_ledger.observe_owned(
                    execution_id=execution_id,
                    case_id=case_id,
                    resource_kind="artifact",
                    external_id=str(record.get("id")),
                    ref=str(record.get("name") or ""),
                )

        # T11：CLI 通道资源账目钩子（会话经真实 Gateway 建，副作用前
        # 登记 cli_conversation intent；解析失败标 unknown，不重跑）
        async def _scenario_cli_intent_before(
            conversation_id: str, context: Any,
        ) -> str:
            from app.domain.evaluation.scenario_resources import ResourceIntent

            context = context if isinstance(context, dict) else {}
            execution_id = str(context.get("execution_id") or "")
            case_id = str(context.get("case_id") or "")
            if not (execution_id and case_id):
                raise RuntimeError(
                    "CLI 会话缺少执行上下文（execution_id/case_id），"
                    "拒绝无归属副作用"
                )
            business_key = (
                f"{execution_id}:{case_id}:cli_conversation:{conversation_id}"
            )
            await evaluation_scenario_resource_ledger.register_intent(
                ResourceIntent(
                    business_key=business_key,
                    execution_id=execution_id,
                    case_id=case_id,
                    resource_kind="cli_conversation",
                    release_rule="release_active_resources",
                    retention_rule="retain_evidence_default",
                    external_id=None,
                    ref=str(conversation_id)[:512],
                    expected_sha256=None,
                    process_identity=None,
                )
            )
            return business_key

        async def _scenario_cli_intent_confirmed(
            business_key: str, session_id: str, conversation_id: str,
        ) -> None:
            await evaluation_scenario_resource_ledger.confirm_owned(
                business_key,
                external_id=str(session_id),
                ref=str(conversation_id)[:512],
            )

        async def _scenario_cli_intent_unknown(
            business_key: str, reason: str,
        ) -> None:
            await evaluation_scenario_resource_ledger.mark_unknown(
                business_key, reason=reason,
            )

        # CLI 会话工具证据经正式 HTTP 端口（与 dashboard 通道同端口）；
        # 读取失败抛出由适配器按 incomplete 如实记录
        async def _scenario_cli_tool_reader(session_id: str) -> list:
            import httpx as _httpx

            async with _httpx.AsyncClient(
                base_url=settings.dashboard_base_url, timeout=30.0,
            ) as client:
                response = await client.get(
                    f"/chat/sessions/{session_id}/tool-calls",
                )
            if response.status_code != 200:
                raise RuntimeError(
                    f"tool-calls port HTTP {response.status_code}"
                )
            return list(response.json() or [])

        from app.infrastructure.evaluation.scenario_adapters import (
            ScenarioCliRunner,
        )

        _scenario_cli_runner = ScenarioCliRunner(
            tool_reader=_scenario_cli_tool_reader,
            cli_intent_before=_scenario_cli_intent_before,
            cli_intent_confirmed=_scenario_cli_intent_confirmed,
            cli_intent_unknown=_scenario_cli_intent_unknown,
            redactor=LogSanitizer().sanitize,
        )

        # T12：真实 ACP 通道接线（复用 T11 进程/环境所有权与脱敏器）。
        # spawn 每项独立 n-agent acp 子进程；intent 钩子与 CLI 同纪律。
        async def _scenario_acp_intent_before(
            process_identity: str, context: Any,
        ) -> str:
            from app.domain.evaluation.scenario_resources import ResourceIntent

            context = context if isinstance(context, dict) else {}
            execution_id = str(context.get("execution_id") or "")
            case_id = str(context.get("case_id") or "")
            conversation_id = str(context.get("session_ref") or "")
            if not (execution_id and case_id):
                raise RuntimeError(
                    "ACP 进程缺少执行上下文（execution_id/case_id），"
                    "拒绝无归属副作用"
                )
            business_key = (
                f"{execution_id}:{case_id}:acp_process:{conversation_id}"
            )
            await evaluation_scenario_resource_ledger.register_intent(
                ResourceIntent(
                    business_key=business_key,
                    execution_id=execution_id,
                    case_id=case_id,
                    resource_kind="acp_process",
                    release_rule="release_active_resources",
                    retention_rule="retain_evidence_default",
                    external_id=None,
                    ref=conversation_id[:512] or None,
                    expected_sha256=None,
                    process_identity=str(process_identity),
                )
            )
            return business_key

        async def _scenario_acp_intent_confirmed(
            business_key: str, session_id: str, conversation_id: str,
        ) -> None:
            from app.domain.evaluation.scenario_resources import ResourceIntent

            await evaluation_scenario_resource_ledger.confirm_owned(
                business_key,
                external_id=str(session_id),
                ref=str(conversation_id)[:512],
            )
            # ACP 会话是服务端持久证据：登记 session 保留意图
            execution_id, case_id = business_key.split(":")[:2]
            await evaluation_scenario_resource_ledger.register_intent(
                ResourceIntent(
                    business_key=(
                        f"{execution_id}:{case_id}:session:{session_id}"
                    ),
                    execution_id=execution_id,
                    case_id=case_id,
                    resource_kind="session",
                    release_rule="release_active_resources",
                    retention_rule="retain_evidence_default",
                    external_id=str(session_id),
                    ref=str(conversation_id)[:512],
                    expected_sha256=None,
                    process_identity=None,
                )
            )

        async def _scenario_acp_intent_unknown(
            business_key: str, reason: str,
        ) -> None:
            await evaluation_scenario_resource_ledger.mark_unknown(
                business_key, reason=reason,
            )

        from app.infrastructure.evaluation.scenario_adapters import (
            ScenarioAcpRunner,
            SdkAcpDriver,
        )
        from app.infrastructure.evaluation.scenario_process import (
            spawn_process as _scenario_spawn_process,
        )

        def _scenario_acp_spawn():
            return _scenario_spawn_process(
                ["n-agent", "acp"],
                stderr_sink=_scenario_acp_stderr_sink,
            )

        def _scenario_acp_stderr_sink(text: str) -> None:
            # stderr 走应用日志（不污染协议通道）；证据侧另行脱敏有界
            logger.debug("acp agent stderr: %s", text.rstrip())

        _scenario_acp_runner = ScenarioAcpRunner(
            spawn=_scenario_acp_spawn,
            # session/new 的 cwd 必须可映射（map_cwd）：runner 以自身
            # _cwd 调 driver.new_session(cwd)，故 cwd 须传给 runner
            # 本体；ACP 容器根优先（/workspace-code），未配置时退回
            # 工作区根
            driver_factory=SdkAcpDriver,
            cwd=str(
                settings.acp_container_workspace_root or settings.workspace_root
            ),
            tool_reader=_scenario_cli_tool_reader,
            acp_intent_before=_scenario_acp_intent_before,
            acp_intent_confirmed=_scenario_acp_intent_confirmed,
            acp_intent_unknown=_scenario_acp_intent_unknown,
            redactor=LogSanitizer().sanitize,
        )

        from app.infrastructure.evaluation.execution_runtime import build_execution_service
        evaluation_execution_service = build_execution_service(
            settings=settings, holder=holder, registry=registry, chat=chat_service,
            service=evaluation_ledger_service, ledger=evaluation_store,
            review=evaluation_review_service, evidence=evidence_store,
            worker=evaluation_worker, config_service=evaluation_config_service,
            session_prepare=_scenario_session_prepare,
            scenario_memory_facts=_SCENARIO_MEMORY_FACTS,
            browser_state_reader=_scenario_browser_state_reader,
            browser_observer=_scenario_browser_observer,
            resource_ledger=evaluation_scenario_resource_ledger,
            cli_runner=_scenario_cli_runner,
            task_creator=_scenario_task_creator,
            task_reader=_scenario_task_reader,
            task_runs_reader=_scenario_task_runs_reader,
            artifact_lister=_scenario_artifact_lister,
            workspace_file_reader=_scenario_workspace_file_reader,
            task_intent_before=_scenario_task_intent_before,
            task_intent_confirmed=_scenario_task_intent_confirmed,
            task_intent_unknown=_scenario_task_intent_unknown,
            workspace_resource_observer=_scenario_workspace_resource_observer,
            acp_runner=_scenario_acp_runner,
            # T4：Judge 状态合并判定（供给快照就绪 OR env 基线），readiness
            # 每次 await 当前有效供给，不再以 env-only judge_ready 阻断
            judge_state=_evaluation_judge_state,
        )
    memory_store.migrate_session_id_prefixes()
    return ApplicationServices(
        settings=settings,
        memory_store=memory_store,
        provider_registry=registry,
        provider_holder=holder,
        provider_service=provider_service,
        tool_service=tool_service,
        mcp_service=mcp_service,
        chat_service=chat_service,
        session_service=session_service,
        agent_run_service=agent_run_service,
        model_service=model_service,
        gateway_registry=gateway_registry,
        gateway_service=gateway_service,
        schedule_service=schedule_service,
        schedule_delivery_service=schedule_delivery_service,
        scheduler_runner=scheduler_runner,
        skill_service=skill_service,
        skill_usage_store=skill_usage_store,
        skill_pending_store=skill_pending_store,
        skill_backup_store=skill_backup_store,
        skill_evolution_service=skill_evolution_service,
        skill_curator_service=skill_curator_service,
        curator_state_store=curator_state_store,
        plugin_service=plugin_service,
        knowledge_service=knowledge_service,
        external_memory_service=external_memory_service,
        external_memory_provider_service=external_memory_provider_service,
        feishu_im_adapter=feishu_im_adapter,
        platform_registry=platform_registry,
        platform_service=platform_service,
        health_snapshot=health_snapshot,
        policy_dashboard_service=PolicyDashboardService(SettingsPolicyProfileProvider(settings)),
        task_security_dashboard_service=TaskSecurityDashboardService(settings, task_config_service),
        task_config_service=task_config_service,
        config_bundle_service=config_bundle_service,
        tool_approval_service=tool_approval_service,
        image_store=image_store,
        usage_service=usage_service,
        sandbox_dashboard_service=sandbox_dashboard_service if settings.sandbox_enabled else None,
        sandbox_manager=sandbox_manager if settings.sandbox_enabled else None,
        host_terminal_dashboard_service=host_terminal_dashboard_service,
        task_service=task_service,
        task_run_service=task_run_service,
        task_runner=task_runner,
        browser_service=browser_service,
        browser_dashboard_service=browser_dashboard_service_obj,
        browser_confirmation_service=browser_confirmation_service_obj,
        browser_novnc_proxy=browser_novnc_proxy_obj,
        artifact_service=artifact_service,
        delegation_registry=delegation_registry,
        delegation_service=delegation_service,
        delegation_run_service=delegation_run_service,
        delegation_tool_executor=delegation_tool_executor,
        child_agent_executor=child_agent_executor,
        observability_handle=observability_handle,
        telemetry=telemetry,
        otel_link_config_service=otel_link_config_service,
        evaluation_config_service=evaluation_config_service,
        evaluation_store=evaluation_store,
        evaluation_ledger_service=evaluation_ledger_service,
        evaluation_evidence_store=(
            evidence_store if settings.evaluation_enabled else None
        ),
        evaluation_worker=evaluation_worker,
        evaluation_delivery_worker=evaluation_delivery_worker,
        evaluation_capture=evaluation_capture,
        evaluation_deletion_service=evaluation_deletion_service,
        evaluation_review_service=evaluation_review_service,
        evaluation_gauge_holder=evaluation_gauge_holder,
        evaluation_langfuse_sink=evaluation_langfuse_sink,
        evaluation_admin_service=evaluation_admin_service,
        evaluation_annotation_service=evaluation_annotation_service,
        evaluation_analytics_service=evaluation_analytics_service,
        evaluation_execution_service=evaluation_execution_service,
        evaluation_image_store=evaluation_image_store,
        evaluation_task_terminal_service=evaluation_task_terminal_service,
    )


@dataclass(frozen=True)
class EvaluationServices:
    """评估子域 CLI 服务装配（T14/T22；组合根权威装配属 T20）。

    store/service/gate 为 evaluate CLI 的 show/retry-delivery/compare 与
    门禁计算提供依赖；experiment_runner 自 T22 起接线（T20 延期项收口）：
    retrieval 目标经 KBDirectTargetRunner 直调 N-KB（settings.kb_enabled
    且 base_url 就绪时），agent_run 目标未接线（ChatCompletionService 组合
    属应用全图，CLI 运行时按 target_unwired 逐项诚实上报）。
    """

    store: Any
    service: Any
    gate: Any
    experiment_runner: Any | None = None


def _evaluation_kb_retrieve(settings: Settings):
    """KB 直调检索闭包（T22 AC09 组合根）：NkbKnowledgeRetriever 驱动，
    返回 KBDirectTargetRunner 契约的响应映射（retrieval_id / trace 身份 /
    corpus_revision / 稳定 chunk 身份结果）。evaluation_context 缺失时
    retrieval_id 为空串（编排层过滤空检索，不伪造身份）。"""
    from datetime import datetime as _Datetime

    from app.domain.knowledge import (
        KnowledgeBackendSearchRequest,
        KnowledgeBase,
        KnowledgeBaseType,
        KnowledgeProbeStatus,
    )
    from app.infrastructure.knowledge.http_adapters import (
        HttpKnowledgeRetrieverConfig,
        NkbKnowledgeRetriever,
    )

    retriever = NkbKnowledgeRetriever(
        HttpKnowledgeRetrieverConfig(
            base_url=settings.kb_base_url,
            timeout_seconds=settings.kb_timeout_seconds,
        )
    )
    now = _Datetime.now()
    base = KnowledgeBase(
        id="evaluation-cli",
        name="evaluation-cli",
        description="evaluate CLI 直调检索（组合根装配）",
        base_type=KnowledgeBaseType.N_KB,
        base_url=settings.kb_base_url,
        dataset_id="",
        api_key_present=False,
        enabled=True,
        default_top_k=settings.kb_default_top_k,
        default_min_score=settings.kb_default_min_score,
        last_probe_status=KnowledgeProbeStatus.UNKNOWN,
        last_probe_error=None,
        last_probed_at=None,
        created_at=now,
        updated_at=now,
    )

    async def retrieve(request: dict) -> dict:
        result = await retriever.search(
            base,
            KnowledgeBackendSearchRequest(
                query=str(request.get("query") or ""),
                top_k=int(request.get("top_k") or settings.kb_default_top_k),
                min_score=settings.kb_default_min_score,
            ),
        )
        context = result.evaluation_context
        trace_ref = (context.trace_ref or {}) if context else {}
        return {
            "retrieval_id": context.retrieval_id if context else "",
            "trace_id": trace_ref.get("trace_id"),
            "span_id": trace_ref.get("span_id"),
            "corpus_revision": context.corpus_revision if context else None,
            "results": [
                {
                    "document_id": snippet.document_id or "",
                    "document_revision": snippet.document_revision or "",
                    "chunk_id": snippet.chunk_id or "",
                    "rank": index + 1,
                    "snippet": snippet.content,
                }
                for index, snippet in enumerate(result.results)
            ],
        }

    return retrieve


def build_evaluation_services(
    settings: Settings | None = None,
    *,
    read_only: bool = False,
) -> EvaluationServices:
    """组装评估子域 CLI 依赖（独立账本 locals/evaluations.db，plan 架构节）。

    T22 起接线 experiment_runner（T20 延期项收口）：retrieval 目标经 KB
    直调适配执行 execute/replay（KB 未启用时逐项 target_unwired 上报）；
    agent_run 目标经 AgentHTTPTargetRunner 调运行中的 N-Agent 服务
    （evaluation_agent_base_url 非空时接线，#3 收口），未配置时保持
    target_unwired 诚实上报。证据目录与快照保留沿用 B 类 settings；
    enabled=True 仅覆盖 CLI 显式发起的实验/查询用例。

    read_only=True 用于只读诊断子命令（CLI evaluate show/compare）：与
    HTTP 组合根共用同一 store 判版入口，但账本只读打开——不建目录、
    不初始化 schema、不触发旧账本重置、不创建缺失库；实验 runner 不
    装配（诊断无执行语义）。"""
    from pathlib import Path as _Path

    from app.application.evaluation_experiment import EvaluationExperimentRunner
    from app.application.evaluation_gate import EvaluationGate
    from app.application.evaluation_service import EvaluationService
    from app.infrastructure.evaluation.evidence_store import LocalEvidenceStore
    from app.infrastructure.evaluation.store import SQLiteEvaluationStore
    from app.infrastructure.evaluation.target_runner import (
        AgentHTTPTargetRunner,
        CompositeTargetRunner,
        KBDirectTargetRunner,
        build_frozen_environment,
        experiment_item_root_scope,
    )

    settings = settings or Settings()
    db_path = _Path(settings.evaluation_ledger_path)
    if read_only:
        store = SQLiteEvaluationStore(str(db_path), read_only=True)
        service = EvaluationService(store, enabled=True)
        return EvaluationServices(
            store=store,
            service=service,
            gate=EvaluationGate(),
            experiment_runner=None,
        )
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = SQLiteEvaluationStore(str(db_path))
    service = EvaluationService(store, enabled=True)
    runners: dict[str, Any] = {}
    if settings.kb_enabled and settings.kb_base_url:
        runners["retrieval"] = KBDirectTargetRunner(
            retrieve=_evaluation_kb_retrieve(settings)
        )
    if settings.evaluation_agent_base_url:
        runners["agent_run"] = AgentHTTPTargetRunner(
            base_url=settings.evaluation_agent_base_url,
            model=settings.provider_model,
        )
    snapshots_root = _Path(settings.evaluation_snapshots_root)
    snapshots_root.mkdir(parents=True, exist_ok=True)
    # 实验快照与线上 capture 同一 LogSanitizer redactor（24 项三方审阅
    # #6）：运行时目标输出未经脱敏不得落盘并进入外部 Judge
    from app.infrastructure.observability.logging import LogSanitizer

    runner = EvaluationExperimentRunner(
        service=service,
        ledger=store,
        target_runner=CompositeTargetRunner(runners=runners),
        evidence=LocalEvidenceStore(snapshots_root, store),
        experiment_root_scope=experiment_item_root_scope,
        environment_fingerprint=build_frozen_environment,
        redactor=LogSanitizer().sanitize,
    )
    return EvaluationServices(
        store=store,
        service=service,
        gate=EvaluationGate(),
        experiment_runner=runner,
    )


def build_config_bundle_services(
    settings: Settings | None = None, *, read_only: bool
) -> ConfigBundleService:
    """Assemble ConfigBundleService alone, without the application bootstrap.

    ``build_application_services`` creates schemas, seeds the default provider /
    knowledge base / skills / plugins and runs the plugin scan. The migration
    surface must not do any of that: ``config export`` and ``config import
    --dry-run`` are read-only previews, and a real import writes into a schema
    that the running service already owns.

    read_only=True opens every table with the SQLite URI ``mode=ro``: a missing
    database raises instead of being created, no directory or DDL is produced,
    and any write attempt raises. read_only=False reuses the existing schema
    through the normal adapters, still without a single seeder or scanner.
    """
    settings = settings or Settings()
    registries = build_config_bundle_registries(settings.sqlite_path, read_only=read_only)
    # SessionService is only reachable from ScheduleService.import_create, which
    # a read-only assembly never calls; it is wired the same way in both modes so
    # the two paths stay one code path.
    session_service = SessionService(registries.memory_store)
    schedule_delivery_service = ScheduleDeliveryService(
        registries.gateway_registry, registries.schedule_registry, lambda platform: "unavailable",
    )
    schedule_service = ScheduleService(
        registries.schedule_registry,
        registries.schedule_calculator,
        DeterministicPromptSafetyScanner(),
        session_service,
        None,
        delivery_service=schedule_delivery_service,
    )
    task_config_service = TaskConfigService(
        settings, registries.task_config_store, TaskConfigLoggingSink(),
    )
    return ConfigBundleService(
        provider_registry=registries.provider_registry,
        knowledge_registry=registries.knowledge_registry,
        mcp_registry=registries.mcp_registry,
        external_memory_provider_registry=registries.external_memory_provider_registry,
        external_memory_config=registries.external_memory_config,
        plugin_registry=registries.plugin_registry,
        skill_registry=registries.skill_registry,
        schedule_service=schedule_service,
        gateway_registry=registries.gateway_registry,
        task_config_store=registries.task_config_store,
        task_config_service=task_config_service,
        schedule_delivery_service=schedule_delivery_service,
    )


class _NoOpToolService:
    """Minimal no-op tool service for lightweight CLI command discovery.

    Provides just the interface ``PluginService.scan()`` needs (``definitions``
    + ``replace_dynamic_definitions``) without publishing tools to any live
    tool surface. Used by ``collect_plugin_cli_commands`` so plugin CLI
    command discovery does NOT construct the full ``ToolService`` or publish
    tools/hooks/routes.
    """

    def __init__(self) -> None:
        self.definitions: dict[str, Any] = {}

    def replace_dynamic_definitions(
        self,
        source_key: str,
        definitions: list[Any],
        override_static_names: set[str] | None = None,
    ) -> None:
        pass

    def list_definitions(self) -> list[Any]:
        return list(self.definitions.values())


def collect_plugin_cli_commands() -> list[PluginCliCommand]:
    """Lightweight composition helper for plugin CLI command discovery.

    Constructs ONLY the minimal objects needed to collect plugin CLI commands:
    ``Settings``, ``SQLitePluginRegistry``, ``PluginFileLoader``, and a
    ``PluginService`` wired with a no-op ``tool_service`` + no-op
    ``route_refresher``. Calls ``plugin_service.scan()`` to populate
    ``_cli_commands`` (this runs enabled plugins' ``register(ctx)`` to collect
    ``cli_command_registrations``; candidate Contexts are discarded after
    scan).

    MUST NOT call ``build_application_services()``; MUST NOT construct
    Provider/MCP/Feishu/Scheduler/AgentGraphRunner; MUST NOT publish
    tools/hooks/routes to any live ``tool_service``.

    On any global failure (exception): log warning, return empty list (so the
    CLI never crashes due to plugin discovery).
    """
    try:
        settings = Settings()
        plugin_registry = SQLitePluginRegistry(settings.sqlite_path)
        plugin_loader = PluginFileLoader(PluginFileLoaderConfig(
            bundled_root=Path(__file__).resolve().parent / "infrastructure" / "plugin" / "seeds",
            user_root=settings.plugins_root,
            project_root=settings.workspace_root / ".hermes" / "plugins",
            enable_entrypoints=settings.enable_plugin_entrypoints,
            enable_project=settings.enable_project_plugins,
            safe_mode=settings.plugins_safe_mode,
        ))
        plugin_service = PluginService(
            registry=plugin_registry,
            loader=plugin_loader,
            tool_service=_NoOpToolService(),
            route_refresher=lambda names: None,
            settings=settings,
        )
        _run_sync(plugin_service.scan())
        return plugin_service.list_cli_commands()
    except Exception:
        logger.warning("plugin CLI command discovery failed", exc_info=True)
        return []


def _default_browser_actor_resolver(request: Any) -> str | None:
    """Default actor resolver for Browser Dashboard routes.

    Derives the actor from a trusted server-side header (X-Dashboard-Actor)
    set by the Dashboard frontend. In production deployments this should be
    replaced with a resolver that reads from an authenticated session cookie
    or mTLS identity. The actor is NEVER read from HTTP body/query/metadata.
    """
    actor = request.headers.get("x-dashboard-actor", "") if hasattr(request, "headers") else ""
    if actor and isinstance(actor, str) and actor.strip():
        return actor.strip()
    # Fallback: dashboard operator (trusted same-origin context).
    return "dashboard-operator"


@contextmanager
def application_runtime(settings: Settings | None = None):
    """Shared entry lifecycle for non-HTTP entries (CLI chat, ACP server).

    Configures observability once, assembles the application services
    against that handle, and guarantees the handle is shut down exactly
    once -- including on the exception path.
    """
    from app.infrastructure.observability.setup import configure_observability

    _configure_execution_logging()
    settings = settings or Settings()
    handle = configure_observability(settings)
    # Log bridge only when a root handler already exists: ACP installs its
    # own stderr handler before entering, so its INFO events reach OTel;
    # bare CLI chat keeps the logging.lastResort behavior (attaching a
    # handler unconditionally would suppress lastResort and make WARNING+
    # tracebacks vanish from stderr). Disabled/local-only handles attach
    # nothing (gated inside attach_observability_log_bridge).
    from app.infrastructure.observability.logging import attach_observability_log_bridge
    temporary_loggers = []
    if logging.getLogger().handlers:
        attach_observability_log_bridge()
    elif handle.mode == "otlp":
        # Export execution summaries without installing a root handler, so
        # unrelated CLI warnings still reach logging.lastResort.
        from app.application import telemetry_semantics
        for name in (telemetry_semantics.__name__, "app.infrastructure.observability.logging"):
            execution_logger = logging.getLogger(name)
            temporary_loggers.append((execution_logger, execution_logger.handlers[:], execution_logger.level))
            attach_observability_log_bridge(logger=execution_logger)
            execution_logger.setLevel(logging.INFO)
    try:
        services = build_application_services(settings, observability_handle=handle)
        yield services
    finally:
        run_service = getattr(locals().get("services"), "agent_run_service", None)
        if run_service is not None:
            try:
                run_service.close_nowait()
            except Exception:
                logger.exception("AgentRun service shutdown failed")
        for execution_logger, original_handlers, original_level in temporary_loggers:
            for handler in execution_logger.handlers[:]:
                if handler not in original_handlers:
                    execution_logger.removeHandler(handler)
            execution_logger.setLevel(original_level)
        try:
            handle.shutdown()
        except Exception:
            logger.exception("observability shutdown failed")


@asynccontextmanager
async def evaluation_capture_runtime(services: ApplicationServices):
    """Run and drain capture in the CLI or ACP entry's event loop."""
    capture = getattr(services, "evaluation_capture", None)
    if capture is None:
        yield
        return
    await capture.start()
    try:
        yield
    finally:
        try:
            await capture.drain()
        finally:
            await capture.stop()


def create_app(settings: Settings | None = None) -> FastAPI:
    from app.infrastructure.observability.setup import SERVICE_NAME

    _configure_logging()
    services = build_application_services(settings)
    # Observability is configured during service assembly (above); now that
    # a LoggerProvider may exist, attach the OTel log bridge (no-op when
    # disabled or local-only, and idempotent).
    from app.infrastructure.observability.logging import (
        attach_observability_log_bridge,
    )

    attach_observability_log_bridge()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if services.agent_run_service is not None:
            await services.agent_run_service.start()
        feishu_task: asyncio.Task | None = None
        scheduler_task: asyncio.Task | None = None
        delegation_task: asyncio.Task | None = None
        skill_refresh_task: asyncio.Task | None = None
        # Migration maintenance window: the config bundle importer rewrites the
        # config tables underneath a running service, so every consumer that
        # could act on half-imported state stays parked until it is over.
        _maintenance = services.settings.migration_maintenance
        if _maintenance:
            logger.warning(
                "migration maintenance mode: scheduler, task dispatcher and "
                "external inbound consumers stay stopped for this boot"
            )
        try:
            report = await services.skill_service.scan_now()
            logger.info(
                _SKILL_SCAN_OK_LOG_TEMPLATE,
                report.skills_count,
                len(report.warnings),
            )
        except Exception:
            logger.exception("skill startup scan failed; dashboard refresh available as fallback")
        try:
            await services.plugin_service.scan()
            logger.info(_PLUGIN_SCAN_OK_LOG_TEMPLATE)
        except Exception:
            logger.exception("plugin lifespan scan failed; dashboard refresh available as fallback")
        if not _maintenance:
            skill_refresh_task = asyncio.create_task(services.skill_service.run_auto_refresh())
        if services.settings.scheduler_enabled and not _maintenance:
            scheduler_task = asyncio.create_task(services.scheduler_runner.run())
        # Task dispatcher (T18). Only start when task_enabled AND schema
        # migration succeeded (task_run_service is bound). Migration failure
        # -> health unhealthy and dispatcher not started (spec).
        if (
            services.settings.task_enabled
            and not _maintenance
            and services.task_run_service is not None
            and services.task_runner is not None
        ):
            try:
                await services.task_runner.start()
            except Exception:
                logger.exception("TaskRunner start failed")
        # Evaluation 子域生命周期（T20）：捕获队列 / 投递 worker / 评估
        # worker / 删除重试循环 / Gauge 刷新循环。worker 初始化失败仅
        # 记录不阻断其它子系统（对齐 TaskRunner start 失败语义）；启动
        # 顺序（T8 修正，spec 4.3 回填时序）：投递 worker -> 评估 worker
        # -> 删除 runner -> 注册预设 -> usage 一次性回填 -> 捕获队列 ->
        # Gauge 刷新 -> 证据 sweep。注册与回填先于 capture.start 完成，
        # 捕获队列启动后产生的样本才能按已启用定义展开线上作业。
        evaluation_refresh_task: asyncio.Task | None = None
        evaluation_sweep_task: asyncio.Task | None = None
        evaluation_ledger_maintenance_task: asyncio.Task | None = None
        if (
            services.settings.evaluation_enabled
            and not _maintenance
            and services.evaluation_worker is not None
        ):
            if services.evaluation_delivery_worker is not None:
                try:
                    await services.evaluation_delivery_worker.start()
                except Exception:
                    logger.exception("evaluation delivery worker start failed")
            try:
                await services.evaluation_worker.start()
            except Exception:
                logger.exception("evaluation worker start failed")
            if services.evaluation_deletion_service is not None:
                try:
                    await services.evaluation_deletion_service.start()
                except Exception:
                    logger.exception("evaluation deletion runner start failed")
            # 任务终态 reconciler 周期循环（plan T6/T11）：启动即扫一次，
            # 随后按 B 类 scan_seconds 周期或终态通知唤醒；B 类关闭时
            # 服务未装配，循环永不启动
            if services.evaluation_task_terminal_service is not None:
                try:
                    await services.evaluation_task_terminal_service.start()
                except Exception:
                    logger.exception("evaluation task terminal start failed")
            # C1（质量修复轮）+ #1 + T8：启动期幂等注册定义——
            # feedback.helpful（chat.js Run 详情反馈引用）与 spec 8 正式
            # 指标预设（自动 evaluator 的生产注册入口：线上样本作业展开
            # 与离线实验都以已注册定义为准，此前生产从未注册自动定义，
            # 评估闭环死点）。save_definition 同版本同内容幂等重放，每次
            # 启动重复注册安全。注册完成后执行一次性 usage 回填（T8，
            # spec 4.3）：migrations 账本独立数据回填版本标记，检查标记、
            # 回填与记录标记同事务提交，重启跳过；仅自动定义启用，
            # human 永不启用。注册失败时跳过本次回填（下次启动重试注册
            # 成功后回填链路才成立——否则空库回填会先行提交 version=1001
            # 标记，注册重试成功后回填被跳过，预设自动定义永久停用）；
            # 回填自身失败仅记录不阻断启动。
            if services.evaluation_ledger_service is not None:
                ledger_service = services.evaluation_ledger_service
                # 预设版本名迁移（hash 后缀 -> 顺序整数 v{n}；独立数据
                # 迁移段 1004）：必须在预设注册之前执行——顺序版本分配
                # 只认整数后缀，hash 行残留会使新注册 v{n} 与重命名目标
                # 碰撞。迁移失败仅记录不阻断启动（下次启动重试；残留时
                # 注册按冲突重试兜底并记录）。
                try:
                    await services.evaluation_store.rename_hash_preset_versions_once()
                except Exception:
                    logger.exception(
                        "evaluation preset version rename migration failed"
                    )
                try:
                    await ledger_service.register_feedback_helpful_definition()
                    await (
                        ledger_service.register_session_feedback_helpful_definition()
                    )
                    # 模型由每次评估解析，启动时只注册评分规则。
                    await ledger_service.register_preset_definitions(None)
                except Exception:
                    logger.exception(
                        "evaluation preset definitions register failed"
                    )
                else:
                    # usage 一次性回填（T8，spec 4.3）仅在注册成功后执行：
                    # 注册失败（瞬态故障）跳过本次回填，下次启动注册重试
                    # 成功后再回填；回填自身失败仅记录，不阻断后续启动
                    # 步骤（capture.start 继续）。
                    if services.evaluation_admin_service is not None:
                        admin_service = services.evaluation_admin_service
                        try:
                            await admin_service.backfill_definition_usage(
                                actor="startup-migration"
                            )
                        except Exception:
                            logger.exception(
                                "evaluation definition usage backfill failed"
                            )
            if services.evaluation_execution_service is not None and services.evaluation_worker.is_running:
                await services.evaluation_execution_service.start()
            if services.evaluation_capture is not None:
                try:
                    await services.evaluation_capture.start()
                except Exception:
                    logger.exception("evaluation capture queue start failed")
            if services.evaluation_gauge_holder is not None:
                evaluation_refresh_task = asyncio.create_task(
                    _evaluation_gauge_refresh_loop(
                        services.evaluation_gauge_holder,
                        services.evaluation_store,
                        capture_counters=(
                            services.evaluation_capture.counters
                            if services.evaluation_capture is not None
                            else None
                        ),
                    )
                )
            # 证据 TTL 回收生产调度（#18）：小时级周期 sweep（单轮有界）
            if services.evaluation_evidence_store is not None:
                evaluation_sweep_task = asyncio.create_task(
                    _evaluation_evidence_sweep_loop(
                        services.evaluation_evidence_store,
                    )
                )
            # 场景资源账本生产调度（D110/D111）：保留期 TTL + 停滞恢复；
            # 非场景组合（resource_ledger 未注入）不启动
            if (
                services.evaluation_execution_service is not None
                and services.evaluation_execution_service.resource_ledger
                is not None
            ):
                evaluation_ledger_maintenance_task = asyncio.create_task(
                    _evaluation_ledger_maintenance_loop(
                        services.evaluation_execution_service.resource_ledger,
                    )
                )
        if services.feishu_im_adapter is not None and not _maintenance:
            feishu_task = asyncio.create_task(services.feishu_im_adapter.start())
        if services.sandbox_manager is not None:
            try:
                await services.sandbox_manager.cleanup_orphan_containers()
            except Exception:
                logger.exception("sandbox orphan cleanup failed at startup")
            services.sandbox_manager.start_reaper()
        # Artifact backfill (T14). Runs when artifact_service is wired.
        # Single-item failure continues (backfill handles per-item try/except);
        # schema/global init already fail-fast in build_application_services.
        if services.artifact_service is not None:
            try:
                stats = await services.artifact_service.backfill_attachments(
                    batch_size=100
                )
                logger.info(
                    _ARTIFACT_BACKFILL_LOG_TEMPLATE,
                    stats.get("processed", 0),
                    stats.get("created", 0),
                    stats.get("skipped", 0),
                    stats.get("failed", 0),
                )
            except Exception:
                logger.exception("artifact backfill failed")
            # Backfill source_session_id for pre-existing task artifacts
            # (registered before the session association existed). No-op when
            # the task subsystem is disabled (no resolver wired).
            try:
                sstats = await services.artifact_service.backfill_session_ids(
                    batch_size=200
                )
                if sstats.get("processed", 0):
                    logger.info(
                        _ARTIFACT_SESSION_BACKFILL_LOG_TEMPLATE,
                        sstats.get("processed", 0),
                        sstats.get("updated", 0),
                        sstats.get("skipped", 0),
                        sstats.get("failed", 0),
                    )
            except Exception:
                logger.exception("artifact session backfill failed")
            # Kind/mime backfill: re-infer kind from filename extension for
            # artifacts registered with empty mime (task_complete submits no
            # content_type), so historical .md/.txt/.csv artifacts render
            # instead of being stuck as unrenderable OTHER.
            try:
                kstats = await services.artifact_service.backfill_kinds(
                    batch_size=200
                )
                if kstats.get("processed", 0):
                    logger.info(
                        _ARTIFACT_KIND_BACKFILL_LOG_TEMPLATE,
                        kstats.get("processed", 0),
                        kstats.get("updated", 0),
                        kstats.get("skipped", 0),
                        kstats.get("failed", 0),
                    )
            except Exception:
                logger.exception("artifact kind backfill failed")
            # Orphan backfill: delete task-sourced artifacts whose source task
            # no longer exists (deleted before the delete-task cascade existed,
            # or whose deletion predates this build). No-op when the task
            # subsystem is disabled (no task_exists callback wired).
            try:
                ostats = await services.artifact_service.backfill_orphaned_task_artifacts(
                    batch_size=100
                )
                if ostats.get("processed", 0):
                    logger.info(
                        _ARTIFACT_ORPHAN_BACKFILL_LOG_TEMPLATE,
                        ostats.get("processed", 0),
                        ostats.get("deleted", 0),
                        ostats.get("skipped", 0),
                        ostats.get("failed", 0),
                    )
            except Exception:
                logger.exception("artifact orphan backfill failed")
            # Revision migration backfill (T7): backfill initial revisions
            # for unmigrated artifacts (current_revision_id is NULL).
            # Idempotent; failure does not block unrelated subsystems.
            try:
                mstats = await services.artifact_service.migrate_revisions(
                    batch_size=100
                )
                logger.info(
                    _ARTIFACT_REVISION_LOG_TEMPLATE,
                    mstats.get("processed", 0),
                    mstats.get("migrated", 0),
                    mstats.get("skipped", 0),
                    mstats.get("failed", 0),
                )
            except Exception:
                logger.exception("artifact revision migration failed")
        # Delegation scheduler tick loop (T14). Drives the persistence-driven
        # DelegationRunService: expires stale delegations, claims/executes
        # pending members, advances joins, delivers cancel outbox. One tick
        # per second is sufficient -- members execute concurrently within a
        # tick and the registry is the state authority between ticks.
        if services.delegation_run_service is not None:
            async def _delegation_tick_loop() -> None:
                while True:
                    try:
                        await services.delegation_run_service.tick()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("delegation tick failed")
                    await asyncio.sleep(1.0)

            delegation_task = asyncio.create_task(_delegation_tick_loop())
        try:
            yield
        finally:
            if skill_refresh_task is not None:
                skill_refresh_task.cancel()
                try:
                    await skill_refresh_task
                except asyncio.CancelledError:
                    pass
            if scheduler_task is not None:
                services.scheduler_runner.stop()
                scheduler_task.cancel()
                try:
                    await scheduler_task
                except asyncio.CancelledError:
                    pass
            if services.agent_run_service is not None:
                try:
                    await services.agent_run_service.close()
                except Exception:
                    logger.exception("AgentRun service shutdown failed")
            if (
                services.task_runner is not None
                and services.task_runner._started
            ):
                try:
                    await services.task_runner.stop()
                except Exception:
                    logger.exception("TaskRunner stop failed")
            # Evaluation 子域关停（T20）：有界等待（各 worker 内建
            # shutdown grace）。停止顺序（m1 修正）：gauge 刷新 ->
            # capture -> worker -> delivery worker -> deletion runner
            # -> Judge/HTTP 客户端释放——先停生产侧及其消费者（捕获
            # 停止后不再产生新样本，worker/delivery 排空在途），再停
            # 删除侧（deletion runner 需在 delivery 之后停止以复用其
            # 出口闸语义），最后释放客户端连接池；非严格逆序是有意
            # 选择，理由如上。
            if evaluation_refresh_task is not None:
                evaluation_refresh_task.cancel()
                try:
                    await evaluation_refresh_task
                except asyncio.CancelledError:
                    pass
            if evaluation_sweep_task is not None:
                evaluation_sweep_task.cancel()
                try:
                    await evaluation_sweep_task
                except asyncio.CancelledError:
                    pass
            if evaluation_ledger_maintenance_task is not None:
                evaluation_ledger_maintenance_task.cancel()
                try:
                    await evaluation_ledger_maintenance_task
                except asyncio.CancelledError:
                    pass
            if services.evaluation_execution_service is not None:
                await services.evaluation_execution_service.stop()
            if services.evaluation_capture is not None:
                try:
                    await services.evaluation_capture.stop()
                except Exception:
                    logger.exception("evaluation capture queue stop failed")
            if services.evaluation_worker is not None:
                try:
                    await services.evaluation_worker.stop()
                except Exception:
                    logger.exception("evaluation worker stop failed")
            if services.evaluation_delivery_worker is not None:
                try:
                    await services.evaluation_delivery_worker.stop()
                except Exception:
                    logger.exception("evaluation delivery worker stop failed")
            if services.evaluation_deletion_service is not None:
                try:
                    await services.evaluation_deletion_service.stop()
                except Exception:
                    logger.exception("evaluation deletion runner stop failed")
            if services.evaluation_task_terminal_service is not None:
                try:
                    await services.evaluation_task_terminal_service.stop()
                except Exception:
                    logger.exception("evaluation task terminal stop failed")
            if services.evaluation_worker is not None:
                # m2：经公共方法收口 Judge HTTP 客户端生命周期（不穿透
                # 私有属性）
                try:
                    await services.evaluation_worker.close_evaluator()
                except Exception:
                    logger.exception("evaluation judge client close failed")
            # M1：Langfuse sink HTTP 客户端（连接池）由组合根持有引用并
            # 在关停区释放；未发生投递/禁用时 aclose 幂等无害
            if services.evaluation_langfuse_sink is not None:
                try:
                    await services.evaluation_langfuse_sink.aclose()
                except Exception:
                    logger.exception("evaluation langfuse sink close failed")
            if feishu_task is not None:
                feishu_task.cancel()
                try:
                    await feishu_task
                except asyncio.CancelledError:
                    pass
            if delegation_task is not None:
                delegation_task.cancel()
                try:
                    await delegation_task
                except asyncio.CancelledError:
                    pass
            if services.sandbox_manager is not None:
                try:
                    await services.sandbox_manager.stop_reaper()
                except Exception:
                    logger.exception("sandbox reaper stop failed")
            if services.external_memory_service is not None:
                try:
                    services.external_memory_service.shutdown()
                except Exception:
                    logger.exception("external memory shutdown failed")
            # Browser subsystem best-effort shutdown (T10). Close non-closed
            # sessions; failures are logged but do not block shutdown or fake
            # closed status. T10: backends dict is empty (no backends wired),
            # so close_session only releases registry/lease resources.
            if services.browser_service is not None:
                try:
                    import sqlite3 as _sqlite3
                    _registry = services.browser_service._registry
                    _db_path = getattr(_registry, "path", None)
                    if _db_path is not None:
                        _conn = _sqlite3.connect(str(_db_path))
                        _conn.row_factory = _sqlite3.Row
                        _rows = _conn.execute(
                            "SELECT id, n_agent_session_id FROM browser_sessions "
                            "WHERE status != 'closed'"
                        ).fetchall()
                        _conn.close()
                        for _row in _rows:
                            try:
                                await services.browser_service.close_session(
                                    _row["n_agent_session_id"]
                                )
                            except Exception:
                                logger.warning(
                                    "browser session close failed: %s",
                                    _row["id"],
                                    exc_info=True,
                                )
                except Exception:
                    logger.exception("browser shutdown failed")
        # Observability handle shutdown (T5): bounded flush of all signals;
        # failures are logged, never block the rest of the lifespan teardown.
        if services.observability_handle is not None:
            try:
                services.observability_handle.shutdown()
            except Exception:
                logger.exception("observability shutdown failed")

    app = FastAPI(title="N-Agent", lifespan=lifespan)
    from app.domain.agent_run import RunAdmissionConflict, RunCancelledError

    @app.exception_handler(RunAdmissionConflict)
    async def run_admission_conflict(request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=409, content={"error": {"code": "agent_run_foreground_busy", "message": "Session already has an active foreground execution"}})

    @app.exception_handler(RunCancelledError)
    async def run_cancelled(request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=409, content={"error": {"code": "agent_run_cancelled", "message": "Execution cancelled by request"}})

    if services.agent_run_service is not None:
        from app.interfaces.http.agent_run_routes import create_agent_run_router
        app.include_router(create_agent_run_router(services.agent_run_service))
    # Evaluation producer 接收端（T17/T20）：仅 evaluation_enabled 时注册
    # （禁用 404，与子域 gating 语义一致）；B 类凭据经认证器注入，
    # max_message_bytes 锁定 settings.evaluation_producer_max_bytes。
    if services.evaluation_store is not None:
        from app.interfaces.http.evaluation_routes import (
            BearerTokenProducerAuthenticator,
            register_evaluation_producer_routes,
        )

        register_evaluation_producer_routes(
            app,
            authenticator=BearerTokenProducerAuthenticator(
                services.settings.evaluation_producer_token, service="n-kb"
            ),
            evaluation_service=services.evaluation_ledger_service,
            deletion_service=services.evaluation_deletion_service,
            evidence_store=services.evaluation_evidence_store,
            max_message_bytes=services.settings.evaluation_producer_max_bytes,
        )
    # Availability is readable even when the B-class switch leaves the subsystem unassembled.
    @app.get("/chat/evaluations/status")
    async def evaluation_status():
        from fastapi.responses import JSONResponse

        return JSONResponse(
            content={"enabled": services.evaluation_config_service is not None},
            headers={"Cache-Control": "no-store"},
        )

    # 评估管理面路由（T21）：/chat/evaluations/*（Dashboard 同源调用，
    # 无认证头，错误契约统一 _err）。evaluation_config_service 就绪时
    # 注册（与 producer 同一 gating 语义：B 类总闸关闭即 404）。
    if services.evaluation_config_service is not None:
        from app.interfaces.http.evaluation_routes import (
            register_evaluation_management_routes,
        )

        # T5：judge-model 供给投影注入（async callable 接收路由端点单次
        # 严格读的 resolved 快照；异常向上传播，端点按既有系统错误映射）
        async def _evaluation_judge_supply_projection(
            resolved: Any,
        ) -> dict[str, Any]:
            return await _judge_supply_projection(
                resolved,
                services.settings,
                provider_service=services.provider_service,
                registry=services.provider_registry,
            )

        from app.application.evaluation_scores import EvaluationScoreService

        run_registry = services.agent_run_service.registry if services.agent_run_service else None
        snapshot_store = services.evaluation_evidence_store
        score_service = EvaluationScoreService(
            services.evaluation_store,
            services.evaluation_ledger_service,
            load_snapshot=snapshot_store.load_snapshot if snapshot_store else None,
            lookup_run=(
                (lambda run_id: asyncio.to_thread(run_registry.get, run_id))
                if run_registry else None
            ),
            list_session_runs=(
                (lambda session_id: asyncio.to_thread(run_registry.list_for_session, session_id))
                if run_registry else None
            ),
        )
        register_evaluation_management_routes(
            app,
            evaluation_service=services.evaluation_ledger_service,
            config_service=services.evaluation_config_service,
            review_service=services.evaluation_review_service,
            retention_days=services.settings.evaluation_evidence_retention_days,
            score_service=score_service,
            # #15：人评 agent_run 目标服务端核验（真实 Run 才接受反馈）
            agent_run_lookup=(
                (
                    lambda subject_id: asyncio.to_thread(
                        services.agent_run_service.registry.get, subject_id
                    )
                )
                if services.agent_run_service is not None
                else None
            ),
            # 会话人评目标服务端核验（真实会话才接受 session_feedback
            # 反馈；命中后服务端派生 session_id——P097）
            session_lookup=services.memory_store.get_session,
            # Task 9：评估工作台管理面（评估器/人工标注/分析）——只读
            # 投影（标注队列列表、结果快照分页）同样经 Application 用例
            # 编排（AnnotationService.list_queue /
            # EvaluationService.list_results_snapshot），不直调账本端口
            evaluation_admin_service=services.evaluation_admin_service,
            evaluation_annotation_service=(
                services.evaluation_annotation_service
            ),
            evaluation_analytics_service=(
                services.evaluation_analytics_service
            ),
            # T5：judge-model 供给投影（resolved 快照 -> 脱敏白名单字
            # 段；路由层不读 env、不触碰凭据、不依赖 infrastructure 类
            # 型。Provider 命中/missing/有效供给 host 均在组合根判定，
            # registry 读取异常向上传播由端点按既有系统错误映射）
            judge_supply=_evaluation_judge_supply_projection,
            # 执行任务列（实验汇总 execute 模式）：experiment_id 反查执行
            # 行 {execution_id, name}；执行服务未装配时保持 None，列表行
            # execution 字段为 None
            execution_lookup=(
                services.evaluation_execution_service.map_by_experiment_ids
                if services.evaluation_execution_service is not None
                else None
            ),
        )
    if services.evaluation_execution_service is not None:
        from app.interfaces.http.evaluation_execution_routes import register_evaluation_execution_routes
        register_evaluation_execution_routes(
            app,
            service=services.evaluation_execution_service,
            preflight=(
                services.evaluation_execution_service.preflight
                if services.evaluation_execution_service is not None
                else None
            ),
        )
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(create_openai_compatible_router(
        services.chat_service,
        services.model_service,
        services.memory_store,
        scheduler_status=lambda: services.scheduler_runner.status
        if services.settings.scheduler_enabled and not services.settings.migration_maintenance else "disabled",
    ))
    app.include_router(create_platforms_router(services.platform_service))
    # T3: One DashboardToolApprovalBridge shared with the same
    # GatewayToolApprovalService instance that GatewayService holds.
    dashboard_tool_approval_bridge = DashboardToolApprovalBridge()
    dashboard_router = create_dashboard_router(
        services.session_service,
        services.tool_service,
        services.model_service,
        services.health_snapshot,
        provider_service=services.provider_service,
        mcp_service=services.mcp_service,
        schedule_service=services.schedule_service,
        schedule_delivery_service=services.schedule_delivery_service,
        skill_service=services.skill_service,
        plugin_service=services.plugin_service,
        knowledge_service=services.knowledge_service,
        external_memory_service=services.external_memory_service,
        external_memory_provider_service=services.external_memory_provider_service,
        sandbox_dashboard_service=services.sandbox_dashboard_service,
        host_terminal_dashboard_service=services.host_terminal_dashboard_service,
        usage_service=services.usage_service,
        memory_store=services.memory_store,
        chat_service=services.chat_service,
        policy_dashboard_service=services.policy_dashboard_service,
        skill_pending_store=services.skill_pending_store,
        skill_usage_store=services.skill_usage_store,
        image_store=services.image_store,
        task_security_dashboard_service=services.task_security_dashboard_service,
        task_config_service=services.task_config_service,
        task_service=services.task_service,
        task_run_service=services.task_run_service,
        browser_dashboard_service=services.browser_dashboard_service,
        browser_confirmation_service=services.browser_confirmation_service,
        browser_novnc_proxy=services.browser_novnc_proxy,
        browser_actor_resolver=_default_browser_actor_resolver,
        dashboard_tool_approval_bridge=dashboard_tool_approval_bridge,
        tool_approval_service=services.tool_approval_service,
        artifact_service=services.artifact_service,
        settings=services.settings,
        # Observability self-check (T8): the Dashboard consumes only the
        # injected snapshot callable + browser link base_urls; it never
        # touches the OTel SDK itself.
        observability_snapshot=(
            services.observability_handle.snapshot
            if services.observability_handle is not None
            else None
        ),
        otel_grafana_metrics_base_url=services.settings.otel_grafana_metrics_base_url,
        otel_grafana_logs_base_url=services.settings.otel_grafana_logs_base_url,
        otel_grafana_profile_base_url=services.settings.otel_grafana_profile_base_url,
        otel_jaeger_base_url=(services.settings.otel_grafana_traces_base_url or services.settings.otel_jaeger_base_url),
        # Single source for the browser-link service label (setup.py).
        otel_service_name=SERVICE_NAME,
        # Same instance held by ApplicationServices: the dashboard renders
        # resolved links and the management API below mutates it.
        otel_link_config_service=services.otel_link_config_service,
    )
    # OTel link config management API (GET/PATCH /chat/observations/otel/links).
    # Optional injection: when no service is wired the route stays absent and
    # the frontend disables the config entry on 404. Registered before
    # include_router so inclusion semantics cannot drop it.
    if services.otel_link_config_service is not None:
        register_otel_link_config_routes(dashboard_router, services.otel_link_config_service)
    app.include_router(dashboard_router)
    # Published artifact routes at app root (GET /p/{publish_id} and
    # /p/{publish_id}/content). Registered only when artifact_service is
    # wired (artifacts_enabled=True).
    if services.artifact_service is not None:
        register_published_artifact_routes(app, services.artifact_service)
    # Delegation HTTP routes (T13). Registered when delegation_enabled=True.
    # The registry is the persistence authority; delegation_service is not
    # needed over HTTP (delegation is invoked via the tool executor).
    if services.delegation_registry is not None:
        register_delegation_routes(
            app,
            delegation_service=services.delegation_service,
            registry=services.delegation_registry,
        )
    # Instrument the FastAPI app (T5) before it is handed to the server.
    # Only when OTel is enabled: instrument_app registers the global
    # httpx/sqlite3 instrumentors, which a disabled deployment must not
    # carry. Lazy import so tests can patch the instrumentors module.
    if services.settings.otel_enabled:
        from app.infrastructure.observability.instrumentors import instrument_app

        instrument_app(app)
    return app

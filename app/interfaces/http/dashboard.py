from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urlparse
from uuid import uuid4

from fastapi import APIRouter, Body, Header, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse

from app.application.chat_service import ChatCompletionInput, ChatCompletionResult, ChatCompletionService
from app.application.events import ChatEvent, ChatEventType
from app.application.knowledge_service import (
    KnowledgeBaseCreateInput,
    KnowledgeBaseUpdateInput,
    KnowledgeProbeInput,
    KnowledgeService,
)
from app.application.mcp_service import McpService, McpSiteInput
from app.application.model_service import ModelService
from app.application.policy_snapshot import IngressFacts
from app.application.provider_service import (
    ProviderCreateInput,
    ProviderService,
    ProviderUpdateInput,
)
from app.application.schedule_delivery_service import ScheduleDeliveryError, ScheduleDeliveryService
from app.application.schedule_service import (
    ScheduledTaskCreateInput,
    ScheduledTaskNotFoundError,
    ScheduledTaskNotRunnableError,
    ScheduledTaskUpdateInput,
    ScheduleDeliveryContextError,
    ScheduleService,
    ScheduleServiceError,
    ScheduleValidationError,
)
from app.application.session_bootstrap import SessionBootstrapReader
from app.application.session_service import SessionBusyError, SessionService
from app.application.skill_service import SkillInput, SkillScanReport, SkillScanWarning, SkillService
from app.application.tool_service import ToolService
from app.domain.otel_link_config import OtelLinkConfigProvider
from app.domain.knowledge import (
    DuplicateKnowledgeBaseError,
    KnowledgeBase,
    KnowledgeBaseNotFoundError,
    KnowledgeBaseType,
    KnowledgeBaseValidationError,
    KnowledgeProbeError,
)
from app.domain.memory import MemoryStore
from app.domain.mcp import McpProbeError, McpSite, McpSiteNotFoundError, McpSiteValidationError, McpTool, McpTransportType
from app.domain.provider import (
    DuplicateProviderError,
    ModelInfo,
    ProviderConfig,
    ProviderInUseError,
    ProviderNotFoundError,
    ProviderValidationError,
)
from app.domain.policy import ExecutionMode
from app.domain.session import (
    ConversationMessage,
    ConversationSession,
    SessionNotFoundError,
    SessionValidationError,
    Summary,
    TaskState,
    ToolCall,
)
from app.domain.skill import SkillNotFoundError, SkillReadiness, SkillValidationError
from app.domain.task import TaskStateError
from app.domain.tool import ToolDefinition


logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

DependencySnapshot = dict
HealthProvider = Callable[[], DependencySnapshot]

# Server-side Dashboard actor constant.  NEVER derived from header, body,
# metadata, session, or any client-supplied value.
_DASHBOARD_ACTOR = "dashboard"

# ---------------------------------------------------------------------------
# Observability self-check (T8). The diagnostic API only consumes the
# injected snapshot callable -- no OTel SDK import in interfaces. Snapshot
# keys are whitelisted and every string is capped, so unknown/unsafe snapshot
# content (credentials, raw exceptions, full config) never reaches the client.
# ---------------------------------------------------------------------------

_OTEL_API_PATH = "/chat/observations/otel"
_OTEL_SNAPSHOT_FIELD_CAP = 256
_OTEL_SNAPSHOT_KEYS = (
    "status",
    "mode",
    "instance_id",
    "sample_ratio",
    "semconv_version",
    "instruments",
    "signals",
    "spans",
    "dropped_after_deadline",
)
# The browser-link service label has no local default: the composition
# root injects setup.SERVICE_NAME (single source); when not injected the
# service param is simply omitted from the links.
_OTEL_API_NOTES = {
    "delivery_counts": (
        "per-signal delivery/failure_count reflect exporter/upload call "
        "results (public export return values), not SDK internals"
    ),
    "queue_drops": (
        "queue-drop counters are not exposed by the SDK batch span/log "
        "processors; failures are counted from exporter results only"
    ),
}


def _sanitize_observability_value(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return value[:_OTEL_SNAPSHOT_FIELD_CAP]
    if isinstance(value, float):
        # Non-finite floats would break strict JSON encoding downstream.
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (bool, int)):
        return value
    if depth >= 8:
        return None
    if isinstance(value, dict):
        return {
            str(key)[:64]: _sanitize_observability_value(val, depth + 1)
            for key, val in list(value.items())[:64]
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_observability_value(item, depth + 1) for item in list(value)[:128]]
    return None


def _sanitized_endpoint_host_port(endpoint: str) -> str | None:
    """Reduce the OTLP endpoint to host[:port]; never scheme/path/creds."""
    if not endpoint:
        return None
    try:
        parsed = urlparse(endpoint)
        port = parsed.port
    except ValueError:
        port = None
    except Exception:
        return None
    host = parsed.hostname
    if not host:
        return None
    if not port:
        return host
    # IPv6 hosts need brackets to stay unambiguous (e.g. [::1]:4318).
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _external_otel_link(base_url: str, time_iso: str, service_name: str, *, is_trace: bool = False) -> str | None:
    """Build a browser link from a configured base_url only.

    http/https with a hostname and no userinfo; the configured subpath (and
    existing query) is preserved, service/time params are appended
    URL-encoded, fragments are dropped. Unconfigured/invalid -> hidden."""
    if not base_url:
        return None
    try:
        parsed = urlparse(base_url)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    clean = base_url.split("#", 1)[0]
    params: dict[str, str] = {}
    if service_name:
        params["service"] = service_name
    params["time"] = time_iso
    # Grafana Explore needs its pane schema, not generic service/time params.
    # Preserve configured reverse-proxy subpaths and legacy dashboard links.
    if is_trace and parsed.path.rstrip("/").endswith("/explore"):
        query = "{" + ("resource.service.name=" + json.dumps(service_name, ensure_ascii=False) if service_name else "") + "}"
        params = {
            "schemaVersion": "1",
            "panes": json.dumps({"trace": {
                "datasource": "nagent-tempo",
                "queries": [{"refId": "A", "queryType": "traceql", "query": query,
                             "datasource": {"type": "tempo", "uid": "nagent-tempo"}}],
                "range": {"from": "now-1h", "to": "now"},
            }}, ensure_ascii=False),
        }
    separator = "&" if "?" in clean else "?"
    return clean + separator + urlencode(params)


from app.application.external_memory_provider_service import ExternalMemoryProviderService
from app.application.external_memory_service import ExternalMemoryService
from app.domain.external_memory_provider import (
    DuplicateExternalMemoryProviderError,
    ExternalMemoryProviderConfig,
    ExternalMemoryProviderNotFoundError,
    ExternalMemoryProviderType,
    ExternalMemoryProviderValidationError,
)


def create_dashboard_router(
    session_service: SessionService,
    tool_service: ToolService,
    model_service: ModelService,
    health_provider: HealthProvider,
    provider_service: ProviderService | None = None,
    mcp_service: McpService | None = None,
    schedule_service: ScheduleService | None = None,
    skill_service: SkillService | None = None,
    knowledge_service: KnowledgeService | None = None,
    external_memory_service: ExternalMemoryService | None = None,
    external_memory_provider_service: ExternalMemoryProviderService | None = None,
    sandbox_dashboard_service=None,
    host_terminal_dashboard_service=None,
    plugin_service=None,
    usage_service=None,
    memory_store=None,
    chat_service: ChatCompletionService | None = None,
    policy_dashboard_service=None,
    skill_pending_store=None,
    skill_usage_store=None,
    image_store=None,
    task_security_dashboard_service=None,
    task_config_service=None,
    task_service=None,
    task_run_service=None,
    browser_dashboard_service=None,
    browser_confirmation_service=None,
    browser_novnc_proxy=None,
    browser_actor_resolver=None,
    dashboard_tool_approval_bridge=None,
    tool_approval_service=None,
    artifact_service=None,
    settings=None,
    observability_snapshot: Callable[[], dict] | None = None,
    otel_grafana_metrics_base_url: str = "",
    otel_grafana_logs_base_url: str = "",
    otel_grafana_profile_base_url: str = "",
    otel_jaeger_base_url: str = "",
    otel_service_name: str = "",
    otel_link_config_service: OtelLinkConfigProvider | None = None,
    schedule_delivery_service: ScheduleDeliveryService | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.get("/", response_class=HTMLResponse)
    @router.get("/summary", response_class=HTMLResponse)
    @router.get("/chat", response_class=HTMLResponse)
    @router.get("/sessions/observations", response_class=HTMLResponse)
    @router.get("/observations/sessions", response_class=HTMLResponse)
    @router.get("/observations/sessions/{session_id}", response_class=HTMLResponse)
    @router.get("/observations/modules", response_class=HTMLResponse)
    @router.get("/observations/otel", response_class=HTMLResponse)
    @router.get("/evaluations", response_class=HTMLResponse)
    @router.get("/evaluations/datasets", response_class=HTMLResponse)
    @router.get("/evaluations/evaluators", response_class=HTMLResponse)
    @router.get("/evaluations/capabilities", response_class=HTMLResponse)
    @router.get("/evaluations/judge-model", response_class=HTMLResponse)
    @router.get("/evaluations/executions", response_class=HTMLResponse)
    @router.get("/evaluations/executions/{execution_id}", response_class=HTMLResponse)
    @router.get("/evaluations/experiments", response_class=HTMLResponse)
    @router.get("/evaluations/experiments/{experiment_id}", response_class=HTMLResponse)
    @router.get("/evaluations/experiment-results", response_class=HTMLResponse)
    @router.get("/evaluations/results", response_class=HTMLResponse)
    @router.get("/evaluations/session-scores", response_class=HTMLResponse)
    @router.get("/evaluations/run-scores", response_class=HTMLResponse)
    @router.get("/evaluations/annotations", response_class=HTMLResponse)
    @router.get("/evaluations/review", response_class=HTMLResponse)
    @router.get("/sessions", response_class=HTMLResponse)
    @router.get("/memory", response_class=HTMLResponse)
    @router.get("/tools", response_class=HTMLResponse)
    @router.get("/tools/builtin", response_class=HTMLResponse)
    @router.get("/tools/knowledge", response_class=HTMLResponse)
    @router.get("/tools/mcp", response_class=HTMLResponse)
    @router.get("/tools/skill", response_class=HTMLResponse)
    @router.get("/tools/plugin", response_class=HTMLResponse)
    @router.get("/tools/external-memory", response_class=HTMLResponse)
    @router.get("/tools/sandbox", response_class=HTMLResponse)
    @router.get("/sandbox", response_class=HTMLResponse)
    @router.get("/executors", response_class=HTMLResponse)
    @router.get("/executors/host", response_class=HTMLResponse)
    @router.get("/models", response_class=HTMLResponse)
    @router.get("/scheduled-tasks", response_class=HTMLResponse)
    @router.get("/scheduled-tasks/{task_id}", response_class=HTMLResponse)
    @router.get("/tasks", response_class=HTMLResponse)
    @router.get("/tasks/{task_id}", response_class=HTMLResponse)
    # 堆叠装饰器自下而上注册：字面路由须在 catch-all 之下，方能先于其命中
    @router.get("/tasks/observations", response_class=HTMLResponse)
    @router.get("/tasks/security", response_class=HTMLResponse)
    @router.get("/observations/tasks", response_class=HTMLResponse)
    @router.get("/platforms", response_class=HTMLResponse)
    @router.get("/security", response_class=HTMLResponse)
    @router.get("/security/sessions", response_class=HTMLResponse)
    @router.get("/security/memory", response_class=HTMLResponse)
    @router.get("/security/sandbox", response_class=HTMLResponse)
    @router.get("/sessions/security", response_class=HTMLResponse)
    @router.get("/browser/session", response_class=HTMLResponse)
    @router.get("/browser", response_class=HTMLResponse)
    async def shell():
        return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    # /artifacts shell route: registered early (before any catch-all) and
    # only when artifact_service is wired. The literal path must precede
    # any parametric catch-all so it is not captured.
    if artifact_service is not None:
        @router.get("/artifacts", response_class=HTMLResponse)
        async def artifacts_shell():
            return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

        @router.get("/artifacts/{artifact_id}", response_class=HTMLResponse)
        async def artifacts_detail_shell(artifact_id: str):
            return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    if image_store is not None:
        @router.get("/chat/images/{image_id}")
        async def serve_image(image_id: str):
            path = image_store.resolve(image_id)
            if path is None:
                return JSONResponse(
                    {"error": {"code": "image_not_found", "message": "image not found"}},
                    status_code=404,
                )
            return FileResponse(path, media_type=image_store.media_type(image_id))

    if usage_service is not None:
        from app.interfaces.http.usage_routes import register_usage_routes
        register_usage_routes(router, usage_service, memory_store=memory_store, tool_service=tool_service, skill_service=skill_service)

    if sandbox_dashboard_service is not None:
        from app.interfaces.http.sandbox_routes import register_sandbox_routes
        register_sandbox_routes(router, sandbox_dashboard_service)

    if host_terminal_dashboard_service is not None:
        from app.interfaces.http.host_terminal_routes import register_host_terminal_routes
        register_host_terminal_routes(router, host_terminal_dashboard_service)

    if (
        browser_dashboard_service is not None
        and browser_confirmation_service is not None
        and browser_actor_resolver is not None
        and settings is not None
    ):
        from app.interfaces.http.browser_routes import register_browser_routes
        register_browser_routes(
            router,
            browser_dashboard_service,
            browser_confirmation_service,
            browser_actor_resolver,
            settings,
            no_vnc_proxy=browser_novnc_proxy,
        )

    # ------------------------------------------------------------------
    # Observability self-check (T8): read-only diagnostic API. Excluded
    # from automatic spans (instrumentors.EXCLUDED_HTTP_PATHS); never
    # probes backends and never opens new network connections.
    @router.get(_OTEL_API_PATH)
    async def observations_otel():
        payload: dict = {
            "status": "disabled",
            "mode": "disabled",
            "instance_id": None,
            "sample_ratio": None,
            "semconv_version": None,
            "instruments": [],
            "signals": {},
            "spans": [],
            "dropped_after_deadline": 0,
            "exporter_endpoint": _sanitized_endpoint_host_port(
                getattr(settings, "otel_exporter_otlp_endpoint", "")
                if settings is not None
                else ""
            ),
            "links": {},
            "notes": dict(_OTEL_API_NOTES),
        }
        if observability_snapshot is not None:
            try:
                raw = observability_snapshot() or {}
            except Exception:
                # Read failure keeps the payload readable and reports
                # degraded with a safe code; never a fake healthy and
                # never the raw exception.
                payload["status"] = "degraded"
                payload["notes"]["read_error"] = "snapshot_unavailable"
            else:
                for key in _OTEL_SNAPSHOT_KEYS:
                    if key in raw:
                        payload[key] = _sanitize_observability_value(raw[key])
        time_iso = datetime.now(timezone.utc).isoformat()
        base_urls = {
            "Metric": otel_grafana_metrics_base_url,
            "Log": otel_grafana_logs_base_url,
            "Trace": otel_jaeger_base_url,
            "Profile": otel_grafana_profile_base_url,
        }
        if otel_link_config_service is not None:
            # current() returns the already-merged env+DB config (hot-reload);
            # the dashboard consumes it verbatim, no re-merge. Any failure
            # degrades to the env base so the page stays usable.
            try:
                resolved = await otel_link_config_service.current()
            except Exception:
                logger.warning("otel link config current() failed; using env base urls")
            else:
                base_urls = {
                    "Metric": resolved.metric_base_url,
                    "Log": resolved.log_base_url,
                    "Trace": resolved.trace_base_url,
                    "Profile": resolved.profile_base_url,
                }
        for name, base_url in base_urls.items():
            link = _external_otel_link(base_url, time_iso, otel_service_name, is_trace=name == "Trace")
            if link:
                payload["links"][name] = link
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/chat/sessions")
    async def sessions():
        return [_session_to_dict(session) for session in await session_service.list_sessions()]

    @router.post("/chat/sessions")
    async def create_session(session_id: str):
        session = await session_service.create_session(session_id)
        return _session_to_dict(session)

    @router.get("/chat/sessions/{session_id}")
    async def session_detail(session_id: str):
        detail = await session_service.get_session_detail(session_id)
        return {
            "session": _session_to_dict(detail["session"]) if detail["session"] else None,
            "messages": [_message_to_dict(message) for message in detail["messages"]],
            "summary": _summary_to_dict(detail["summary"]) if detail["summary"] else None,
            "task_state": _task_state_to_dict(detail["task_state"]) if detail["task_state"] else None,
        }

    @router.get("/chat/sessions/{session_id}/tool-calls")
    async def tool_calls(session_id: str):
        return [_tool_call_to_dict(tool_call) for tool_call in await session_service.list_tool_calls(session_id)]

    @router.patch("/chat/sessions/{session_id}")
    async def rename_session(session_id: str, payload: dict = Body(...)):
        try:
            session = await session_service.rename_session(session_id, payload.get("title", ""))
        except (SessionNotFoundError, SessionValidationError) as exc:
            return _session_error_response(exc)
        return _session_to_dict(session)

    @router.delete("/chat/sessions/{session_id}")
    async def delete_session(session_id: str):
        try:
            await session_service.delete_session(session_id)
        except (SessionNotFoundError, SessionBusyError) as exc:
            return _session_error_response(exc)
        except TaskStateError as exc:
            # Pre-delete cascade refuses to remove a session while a related
            # task is still RUNNING; surface a JSON conflict instead of a
            # plain-text 500 so the caller can terminate the task and retry.
            return JSONResponse(
                status_code=409,
                content={"error": {"code": "session_delete_conflict", "message": str(exc)}},
            )
        return Response(status_code=204)

    @router.post("/chat/sessions/{session_id}/messages")
    async def append_session_message(session_id: str, request: Request):
        """持久化 /task 命令记录与结果通知（ui.task_command）。

        客户端只能提交正文 content；服务端固定 role=system、name=ui.task_command。
        会话不存在 -> 404 session_not_found（不复活）；非法 body/Content-Type/超长 -> 422
        session_message_invalid（不写消息）。错误形状统一 {"error":{"code","message"}}。
        """
        content_type = request.headers.get("content-type", "")
        if not content_type.lower().startswith("application/json"):
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "session_message_invalid", "message": "content-type must be application/json"}},
            )
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "session_message_invalid", "message": "invalid json body"}},
            )
        if not isinstance(payload, dict) or set(payload.keys()) != {"content"}:
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "session_message_invalid", "message": "body must be {content: string}"}},
            )
        try:
            message = await session_service.append_task_command_message(session_id, payload.get("content"))
        except SessionNotFoundError as exc:
            return JSONResponse(
                status_code=404,
                content={"error": {"code": "session_not_found", "message": str(exc)}},
            )
        except SessionValidationError as exc:
            return JSONResponse(
                status_code=422,
                content={"error": {"code": "session_message_invalid", "message": str(exc)}},
            )
        return JSONResponse(status_code=201, content=_message_to_dict(message))

    @router.get("/chat/tools")
    async def list_tools():
        return [_tool_definition_to_dict(definition) for definition in tool_service.list_definitions()]

    if chat_service is not None and memory_store is not None:
        _dashboard_bootstrap = SessionBootstrapReader(memory_store)
        _approval_enabled = (
            dashboard_tool_approval_bridge is not None
            and tool_approval_service is not None
        )

        @router.post("/chat/completions")
        async def dashboard_chat_completions(
            payload: dict = Body(...),
            x_session_id: str | None = Header(default=None),
        ):
            # Dashboard is a cross-source operator/debug UI: the session list shows every
            # session regardless of origin, so the operator may continue any existing
            # session (dashboard/api/cli/feishu/dingtalk/wecom/acp/schedule). The session's
            # persisted source is preserved -- describe_unchecked does not rewrite it and
            # raises no scope error; only the ingress source is "dashboard" because the
            # request entered via the Dashboard. (pre-8649dc4 the Dashboard posted to
            # /v1/chat/completions with no source check; this restores that capability.)
            # No implicit create -- new sessions must be created via /chat/sessions first.

            # -- Strict stream validation (approval-enabled mode only, BEFORE session
            # lookup / Agent start).  Dashboard requires streaming when the approval
            # bridge is wired; non-bool stream values never select the streaming path.
            if _approval_enabled:
                raw_stream = payload.get("stream", True)
                if raw_stream is not True:
                    return JSONResponse(
                        status_code=422,
                        content={"error": {"code": "dashboard_stream_required", "message": "Dashboard chat requires stream=true when tool approval is enabled"}},
                    )

            if not x_session_id:
                return JSONResponse(
                    status_code=409,
                    content={"error": {"code": "dashboard_session_scope_mismatch", "message": "X-Session-ID required for dashboard chat"}},
                )
            descriptor = await _dashboard_bootstrap.describe_unchecked(
                x_session_id, provisional_source="dashboard"
            )
            if not descriptor.exists:
                return JSONResponse(
                    status_code=409,
                    content={"error": {"code": "dashboard_session_scope_mismatch", "message": "session does not exist; create via /chat/sessions first"}},
                )

            # Build IngressFacts (verified entry facts; body metadata is NOT promoted)
            # T12: IngressFacts will be passed to RunPolicySnapshotFactory
            # actor_id is the server-side Dashboard constant (never from body);
            # host-grant attribution and browser policy require a non-empty actor.
            ingress = IngressFacts(
                run_id=str(uuid4()),
                session_id=x_session_id,
                source="dashboard",
                actor_id=_DASHBOARD_ACTOR,
                execution_mode=ExecutionMode.REALTIME,
                trusted_claims={"actor_id": _DASHBOARD_ACTOR},
            )

            resolved_model = payload.get("model") or model_service.default_model
            messages = payload.get("messages", [])
            if isinstance(messages, list) and any(
                isinstance(message, dict)
                and message.get("role") == "user"
                and _is_internal_system_prompt_echo(message.get("content"))
                for message in messages
            ):
                return JSONResponse(
                    status_code=422,
                    content={"error": {"code": "dashboard_prompt_echo", "message": "internal system prompt cannot be sent as a user message"}},
                )
            metadata = payload.get("metadata", {})
            # Copy client options and strip the internal queue key -- it is
            # server-only and must never be supplied or overridden by the client.
            options = dict(payload.get("options", {}))
            options.pop("dashboard_approval_event_queue", None)

            if _approval_enabled:
                # Hydrate durable Dashboard trust before evaluating a confirm
                # tool.  The in-memory cache alone is lost on reload/restart.
                await tool_approval_service.restore_session_grants(
                    x_session_id, _DASHBOARD_ACTOR
                )
                # Per-request private queue for approval events from the bridge.
                approval_queue: asyncio.Queue[ChatEvent] = asyncio.Queue()

                async def _send_approval(approval_metadata: dict) -> None:
                    await session_service.append_tool_approval_message(
                        x_session_id, approval_metadata
                    )
                    await approval_queue.put(
                        ChatEvent(
                            ChatEventType.TOOL_APPROVAL_REQUIRED,
                            metadata=approval_metadata,
                        )
                    )

                decider = dashboard_tool_approval_bridge.create_decider(
                    session_id=x_session_id,
                    actor_id=_DASHBOARD_ACTOR,
                    sender=_send_approval,
                    session_grant_updater=tool_approval_service.grant_session,
                    session_grant_checker=tool_approval_service.is_granted,
                    session_grant_revoker=tool_approval_service.revoke_session,
                )
                allowed_override = tool_approval_service.grants_for(
                    x_session_id, _DASHBOARD_ACTOR
                )
                options["dashboard_approval_event_queue"] = approval_queue

                app_input = ChatCompletionInput(
                    model=resolved_model,
                    messages=messages,
                    stream=True,
                    metadata=metadata,
                    options=options,
                    session_id=x_session_id,
                    ingress_facts=ingress,
                    session_descriptor=descriptor,
                    approval_decider=decider,
                    allowed_confirm_tools_override=allowed_override,
                )
                result = await chat_service.complete(app_input)
                return StreamingResponse(
                    _dashboard_sse_with_approval(result),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache"},
                )

            stream = payload.get("stream", True)
            app_input = ChatCompletionInput(
                model=resolved_model,
                messages=messages,
                stream=stream,
                metadata=metadata,
                options=options,
                session_id=x_session_id,
                ingress_facts=ingress,
                session_descriptor=descriptor,
            )
            result = await chat_service.complete(app_input)
            if stream:
                return StreamingResponse(
                    _dashboard_sse(result),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache"},
                )
            assert isinstance(result, ChatCompletionResult)
            if result.finish_reason == "error":
                return JSONResponse(
                    status_code=500,
                    content={"error": {"message": result.message.get("content", "provider failure"), "type": "server_error"}},
                )
            return _dashboard_completion_response(result)

        # -- POST /chat/tool-approvals/{confirmation_id} --
        # Registered ONLY when bridge + tool_approval_service + chat_service +
        # memory_store are all present.
        if _approval_enabled:

            @router.post("/chat/tool-approvals/{confirmation_id}")
            async def claim_tool_approval(confirmation_id: str, request: Request):
                # X-Session-ID is a server-side matching key for pending records,
                # NOT a new auth/authz mechanism.
                raw_session = request.headers.get("x-session-id")
                session_id = raw_session.strip() if isinstance(raw_session, str) else ""
                if not session_id:
                    return JSONResponse(
                        status_code=422,
                        content={"error": {"code": "tool_approval_invalid", "message": "X-Session-ID required"}},
                    )
                # Content-Type must be application/json
                content_type = request.headers.get("content-type", "")
                if not content_type.lower().startswith("application/json"):
                    return JSONResponse(
                        status_code=422,
                        content={"error": {"code": "tool_approval_invalid", "message": "content-type must be application/json"}},
                    )
                # Parse body manually (avoid Pydantic 422 shape leakage)
                try:
                    payload = await request.json()
                except Exception:
                    return JSONResponse(
                        status_code=422,
                        content={"error": {"code": "tool_approval_invalid", "message": "invalid json body"}},
                    )
                if not isinstance(payload, dict) or set(payload.keys()) != {"choice"}:
                    return JSONResponse(
                        status_code=422,
                        content={"error": {"code": "tool_approval_invalid", "message": "body must be {choice: once|trust_session|cancel}"}},
                    )
                choice = payload["choice"]
                if choice not in ("once", "trust_session", "cancel"):
                    return JSONResponse(
                        status_code=422,
                        content={"error": {"code": "tool_approval_invalid", "message": "choice must be once, trust_session, or cancel"}},
                    )
                try:
                    claim_result = dashboard_tool_approval_bridge.claim(
                        confirmation_id, session_id, choice
                    )
                except ValueError:
                    return JSONResponse(
                        status_code=422,
                        content={"error": {"code": "tool_approval_invalid", "message": "choice must be once, trust_session, or cancel"}},
                    )
                if claim_result.status == "ok":
                    decision = claim_result.decision
                    await session_service.append_tool_approval_resolution_message(
                        session_id,
                        confirmation_id,
                        "approved" if decision is not None and decision.allowed else "rejected",
                        scope=decision.scope if decision is not None else None,
                    )
                    if (
                        decision is not None
                        and decision.scope == "session"
                    ):
                        await tool_approval_service.persist_session_grants(
                            session_id, _DASHBOARD_ACTOR
                        )
                    return Response(status_code=204)
                if claim_result.status == "not_found":
                    return JSONResponse(
                        status_code=404,
                        content={"error": {"code": "tool_approval_not_found", "message": "approval not found"}},
                    )
                return JSONResponse(
                    status_code=409,
                    content={"error": {"code": "tool_approval_conflict", "message": "approval already claimed or expired"}},
                )

    @router.get("/chat/models")
    async def list_admin_models():
        infos = await model_service.list_models()
        default_model = model_service.default_model
        return {
            "object": "list",
            "default_model": default_model,
            "data": [_model_info_to_dict(info, default_model) for info in infos],
        }

    @router.get("/chat/health/dependencies")
    async def health_dependencies():
        try:
            return health_provider()
        except Exception:  # pragma: no cover - defensive
            logger.exception("health dependencies check failed")
            return JSONResponse(
                status_code=503,
                content={"error": {"code": "health_check_failed", "message": "health check failed"}},
            )

    if provider_service is not None:
        _register_provider_routes(router, provider_service)
    if mcp_service is not None:
        _register_mcp_routes(router, mcp_service)
    if schedule_service is not None:
        _register_schedule_routes(router, schedule_service, schedule_delivery_service)
    if skill_service is not None:
        _register_skill_routes(router, skill_service, skill_pending_store, skill_usage_store)
    if plugin_service is not None:
        from app.interfaces.http.plugin_routes import register_plugin_routes
        register_plugin_routes(router, plugin_service)
    if task_security_dashboard_service is not None:
        from app.interfaces.http.task_security_routes import register_task_security_routes
        # MUST register before register_task_routes so /chat/tasks/security is
        # not captured by the /chat/tasks/{task_id} catch-all.
        register_task_security_routes(router, task_security_dashboard_service)
    if task_config_service is not None:
        from app.interfaces.http.task_config_routes import register_task_config_routes
        # Config routes also before /chat/tasks/{task_id} catch-all.
        register_task_config_routes(router, task_config_service)
    if task_service is not None:
        from app.interfaces.http.task_routes import register_task_routes
        register_task_routes(router, task_service, task_run_service)
    if artifact_service is not None:
        from app.interfaces.http.artifact_routes import register_artifact_routes
        register_artifact_routes(router, artifact_service)
    if knowledge_service is not None:
        _register_knowledge_routes(router, knowledge_service, tool_service)

    if external_memory_service is not None:
        @router.get("/chat/external-memory/memory-providers")
        async def list_memory_providers():
            return {"providers": external_memory_service.list_providers()}

        # Only register the legacy /chat/external-memory/providers list route
        # when the new ExternalMemoryProviderService is not wired; otherwise the
        # new provider CRUD routes own this path.
        if external_memory_provider_service is None:
            @router.get("/chat/external-memory/providers")
            async def list_providers():
                return {"providers": external_memory_service.list_providers()}

        @router.post("/chat/external-memory/set-enabled")
        async def set_enabled(payload: dict = Body(...)):
            enabled = payload.get("enabled", [])
            if not isinstance(enabled, list):
                return JSONResponse(
                    status_code=422,
                    content={"error": {"code": "invalid_input", "message": "enabled must be a list"}},
                )
            external_memory_service.save_global_enabled([str(n) for n in enabled])
            return {"status": "ok"}

        @router.post("/chat/external-memory/projects/create")
        async def create_project(payload: dict = Body(...)):
            name = payload.get("name", "")
            if not isinstance(name, str) or not name:
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "name is required"},
                )
            # Validate name pattern
            import re
            if not re.match(r'^[A-Za-z0-9_-]+$', name):
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "name can only contain letters, numbers, hyphens and underscores"},
                )
            ok = external_memory_service.create_project(name)
            if ok:
                return {"success": True}
            else:
                return JSONResponse(
                    status_code=409,
                    content={"success": False, "error": "project already exists or cannot create directory"},
                )

        @router.post("/chat/external-memory/projects/delete")
        async def delete_project(payload: dict = Body(...)):
            name = payload.get("name", "")
            if not isinstance(name, str) or not name:
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "name is required"},
                )
            ok = external_memory_service.delete_project(name)
            if ok:
                return {"success": True}
            else:
                return JSONResponse(
                    status_code=404,
                    content={"success": False, "error": "project does not exist or cannot delete"},
                )

        @router.get("/chat/external-memory/projects/{project_name}/memory")
        async def get_external_memory(project_name: str, target: str = "memory"):
            if target not in ["memory", "user"]:
                return JSONResponse(
                    status_code=422,
                    content={"error": {"code": "invalid_target", "message": "target must be memory or user"}},
                )
            content = external_memory_service.get_external_memory(project_name, target)
            return {"project": project_name, "target": target, "content": content}

        @router.get("/chat/external-memory/projects/{project_name}/entries")
        async def list_project_entries(project_name: str, target: str = "memory"):
            if target not in ["memory", "user"]:
                return JSONResponse(
                    status_code=422,
                    content={"error": {"code": "invalid_target", "message": "target must be memory or user"}},
                )
            entries = external_memory_service.list_project_entries(project_name, target)
            return {"project": project_name, "target": target, "entries": entries}

        @router.put("/chat/external-memory/projects/{project_name}/memory")
        async def save_external_memory(project_name: str, payload: dict = Body(...)):
            content = payload.get("content", "")
            target = payload.get("target", "memory")
            if target not in ["memory", "user"]:
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "target must be memory or user"},
                )
            if not isinstance(content, str):
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "content must be a string"},
                )
            ok = external_memory_service.save_external_memory(project_name, content, target)
            if ok:
                return {"success": True}
            else:
                return JSONResponse(
                    status_code=400,
                    content={"success": False, "error": "failed to save external memory"},
                )

        @router.post("/chat/external-memory/projects/{project_name}/entries")
        async def add_project_entry(project_name: str, payload: dict = Body(...)):
            content = payload.get("content", "")
            target = payload.get("target", "memory")
            if target not in ["memory", "user"]:
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "target must be memory or user"},
                )
            if not isinstance(content, str) or not content.strip():
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "content is required"},
                )
            ok = external_memory_service.add_project_entry(project_name, content.strip(), target)
            if ok:
                return {"success": True}
            else:
                return JSONResponse(
                    status_code=400,
                    content={"success": False, "error": "failed to add entry"},
                )

        @router.patch("/chat/external-memory/projects/{project_name}/entries/{entry_index}")
        async def update_project_entry(project_name: str, entry_index: int, payload: dict = Body(...)):
            content = payload.get("content", "")
            target = payload.get("target", "memory")
            if target not in ["memory", "user"]:
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "target must be memory or user"},
                )
            if not isinstance(content, str) or not content.strip():
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "content is required"},
                )
            ok = external_memory_service.update_project_entry(project_name, entry_index, content.strip(), target)
            if ok:
                return {"success": True}
            else:
                return JSONResponse(
                    status_code=404,
                    content={"success": False, "error": "entry not found or failed to update"},
                )

        @router.delete("/chat/external-memory/projects/{project_name}/entries/{entry_index}")
        async def delete_project_entry(project_name: str, entry_index: int, target: str = "memory"):
            if target not in ["memory", "user"]:
                return JSONResponse(
                    status_code=422,
                    content={"success": False, "error": "target must be memory or user"},
                )
            ok = external_memory_service.delete_project_entry(project_name, entry_index, target)
            if ok:
                return {"success": True}
            else:
                return JSONResponse(
                    status_code=404,
                    content={"success": False, "error": "entry not found or failed to delete"},
                )

    if external_memory_provider_service is not None:
        _register_external_memory_provider_routes(router, external_memory_provider_service)

    if policy_dashboard_service is not None:
        from app.interfaces.http.policy_routes import register_policy_routes
        register_policy_routes(router, policy_dashboard_service)

    return router


def _session_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, SessionBusyError):
        return JSONResponse(
            status_code=409,
            content={"error": {"code": "session_busy", "message": str(exc)}},
        )
    if isinstance(exc, SessionNotFoundError):
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "session_not_found", "message": str(exc)}},
        )
    if isinstance(exc, SessionValidationError):
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "session_title_invalid", "message": str(exc)}},
        )
    logger.exception("session request failed")
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "session_error", "message": "session operation failed"}},
    )


def _mcp_error_response(exc: Exception, refresh: bool = False) -> JSONResponse:
    if isinstance(exc, McpSiteNotFoundError):
        return JSONResponse(status_code=404, content={"error": {"code": "mcp_site_not_found", "message": str(exc)}})
    if isinstance(exc, McpSiteValidationError):
        return JSONResponse(status_code=422, content={"error": {"code": "mcp_site_invalid", "message": str(exc)}})
    if isinstance(exc, McpProbeError):
        code = "mcp_refresh_failed" if refresh else "mcp_probe_failed"
        return JSONResponse(status_code=502, content={"error": {"code": code, "message": str(exc)}})
    logger.exception("mcp request failed")
    return JSONResponse(status_code=500, content={"error": {"code": "mcp_error", "message": "mcp operation failed"}})


def _provider_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, ProviderNotFoundError):
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "provider_not_found", "message": str(exc)}},
        )
    if isinstance(exc, ProviderInUseError):
        return JSONResponse(
            status_code=409,
            content={"error": {"code": "provider_in_use", "message": str(exc)}},
        )
    if isinstance(exc, DuplicateProviderError):
        return JSONResponse(
            status_code=409,
            content={"error": {"code": "provider_duplicate", "message": str(exc)}},
        )
    if isinstance(exc, ProviderValidationError):
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "provider_invalid", "message": str(exc)}},
        )
    logger.exception("provider request failed")
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "provider_error", "message": "provider operation failed"}},
    )


def _provider_to_dict(cfg: ProviderConfig) -> dict:
    return {
        "id": cfg.id,
        "name": cfg.name,
        "provider_type": cfg.provider_type,
        "base_url": cfg.base_url,
        "model": cfg.model,
        "api_key_present": cfg.api_key_present,
        "is_active": cfg.is_active,
        "extra_headers": cfg.extra_headers,
        "created_at": cfg.created_at.isoformat(),
        "updated_at": cfg.updated_at.isoformat(),
        "supports_vision": cfg.supports_vision,
    }


def _external_provider_to_dict(cfg: ExternalMemoryProviderConfig) -> dict:
    """Serialize an ExternalMemoryProviderConfig. Never expose api_key plaintext."""
    return {
        "id": cfg.id,
        "name": cfg.name,
        "provider_type": cfg.provider_type.value,
        "base_url": cfg.base_url,
        "api_key_present": cfg.api_key_present,
        "enabled": cfg.enabled,
        "extra_config": cfg.extra_config,
        "probe_status": cfg.probe_status.value if cfg.probe_status else None,
        "last_probe_error": cfg.last_probe_error,
        "last_probed_at": cfg.last_probed_at.isoformat() if cfg.last_probed_at else None,
        "created_at": cfg.created_at,
        "updated_at": cfg.updated_at,
    }


def _external_provider_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, ExternalMemoryProviderNotFoundError):
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "provider_not_found", "message": str(exc)}},
        )
    if isinstance(exc, DuplicateExternalMemoryProviderError):
        return JSONResponse(
            status_code=409,
            content={"error": {"code": "provider_duplicate", "message": str(exc)}},
        )
    if isinstance(exc, ExternalMemoryProviderValidationError):
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "provider_invalid", "message": str(exc)}},
        )
    return JSONResponse(
        status_code=422,
        content={"error": {"code": "provider_invalid", "message": str(exc)}},
    )


def _register_external_memory_provider_routes(
    router: APIRouter, service: ExternalMemoryProviderService,
) -> None:
    @router.get("/chat/external-memory/providers")
    async def list_external_providers():
        return {"providers": [_external_provider_to_dict(cfg) for cfg in service.list()]}

    @router.get("/chat/external-memory/providers/{provider_id}")
    async def get_external_provider(provider_id: str):
        try:
            cfg = service.get(provider_id)
        except ExternalMemoryProviderNotFoundError as exc:
            return _external_provider_error_response(exc)
        return _external_provider_to_dict(cfg)

    @router.post("/chat/external-memory/providers")
    async def create_external_provider(payload: dict = Body(...)):
        try:
            provider_type = ExternalMemoryProviderType(payload["provider_type"])
            cfg = service.create(
                name=payload["name"],
                provider_type=provider_type,
                base_url=payload.get("base_url", ""),
                api_key=payload.get("api_key"),
                extra_config=payload.get("extra_config", {}),
            )
        except (DuplicateExternalMemoryProviderError, ExternalMemoryProviderValidationError) as exc:
            return _external_provider_error_response(exc)
        except (KeyError, ValueError, TypeError) as exc:
            return _external_provider_error_response(exc)
        return JSONResponse(content=_external_provider_to_dict(cfg), status_code=201)

    @router.patch("/chat/external-memory/providers/{provider_id}")
    async def update_external_provider(provider_id: str, payload: dict = Body(...)):
        # api_key 三态：null 不变 / "" 清空 / 非空覆盖
        api_key = payload.get("api_key", None)
        clear_api_key = api_key == ""
        api_key_value = api_key if (api_key is not None and api_key != "") else None
        try:
            cfg, refresh_failed = service.update(
                provider_id,
                name=payload.get("name"),
                base_url=payload.get("base_url"),
                api_key=api_key_value,
                clear_api_key=clear_api_key,
                extra_config=payload.get("extra_config"),
            )
        except (ExternalMemoryProviderNotFoundError, DuplicateExternalMemoryProviderError, ExternalMemoryProviderValidationError) as exc:
            return _external_provider_error_response(exc)
        except (KeyError, ValueError, TypeError) as exc:
            return _external_provider_error_response(exc)
        data = _external_provider_to_dict(cfg)
        data["tool_surface_refresh_failed"] = refresh_failed
        return data

    @router.delete("/chat/external-memory/providers/{provider_id}")
    async def delete_external_provider(provider_id: str):
        try:
            service.delete(provider_id)
        except ExternalMemoryProviderNotFoundError as exc:
            return _external_provider_error_response(exc)
        return {"deleted": True}

    @router.post("/chat/external-memory/providers/{provider_id}/activate")
    async def activate_external_provider(provider_id: str):
        try:
            result = service.activate(provider_id)
        except ExternalMemoryProviderNotFoundError as exc:
            return _external_provider_error_response(exc)
        data = _external_provider_to_dict(result.config)
        data["tool_surface_refresh_failed"] = result.tool_surface_refresh_failed
        return data

    @router.post("/chat/external-memory/providers/{provider_id}/probe")
    async def probe_external_provider(provider_id: str):
        try:
            status = service.probe(provider_id)
            cfg = service.get(provider_id)
        except ExternalMemoryProviderNotFoundError as exc:
            return _external_provider_error_response(exc)
        return {"probe_status": status.value, "last_probe_error": cfg.last_probe_error}


def _knowledge_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, KnowledgeBaseNotFoundError):
        return JSONResponse(status_code=404, content={"error": {"code": "knowledge_base_not_found", "message": str(exc)}})
    if isinstance(exc, KnowledgeBaseValidationError):
        return JSONResponse(status_code=422, content={"error": {"code": "knowledge_base_invalid", "message": str(exc)}})
    if isinstance(exc, DuplicateKnowledgeBaseError):
        return JSONResponse(status_code=409, content={"error": {"code": "knowledge_base_duplicate", "message": str(exc)}})
    if isinstance(exc, KnowledgeProbeError):
        return JSONResponse(status_code=502, content={"error": {"code": "knowledge_probe_failed", "message": str(exc)}})
    logger.exception("knowledge base request failed")
    return JSONResponse(status_code=500, content={"error": {"code": "knowledge_base_error", "message": "knowledge base operation failed"}})


def _knowledge_base_to_dict(base: KnowledgeBase) -> dict:
    return {
        "id": base.id,
        "name": base.name,
        "description": base.description,
        "base_type": base.base_type.value,
        "base_url": base.base_url,
        "dataset_id": base.dataset_id,
        "api_key_present": base.api_key_present,
        "enabled": base.enabled,
        "default_top_k": base.default_top_k,
        "default_min_score": base.default_min_score,
        "last_probe_status": base.last_probe_status.value,
        "last_probe_error": base.last_probe_error,
        "last_probed_at": base.last_probed_at.isoformat() if base.last_probed_at else None,
        "created_at": base.created_at.isoformat(),
        "updated_at": base.updated_at.isoformat(),
    }


def _knowledge_create_input(payload: dict) -> KnowledgeBaseCreateInput:
    return KnowledgeBaseCreateInput(
        id=payload.get("id", ""),
        name=payload.get("name", ""),
        description=payload.get("description", ""),
        base_type=KnowledgeBaseType(payload.get("base_type", "n_kb")),
        base_url=payload.get("base_url", ""),
        dataset_id=payload.get("dataset_id", ""),
        api_key=payload.get("api_key"),
        enabled=bool(payload.get("enabled", True)),
        default_top_k=payload.get("default_top_k"),
        default_min_score=payload.get("default_min_score"),
    )


def _knowledge_update_input(payload: dict) -> KnowledgeBaseUpdateInput:
    base_type = payload.get("base_type")
    return KnowledgeBaseUpdateInput(
        name=payload.get("name"),
        description=payload.get("description"),
        base_type=KnowledgeBaseType(base_type) if base_type is not None else None,
        base_url=payload.get("base_url"),
        dataset_id=payload.get("dataset_id"),
        api_key=payload.get("api_key"),
        enabled=payload.get("enabled"),
        default_top_k=payload.get("default_top_k"),
        default_min_score=payload.get("default_min_score"),
        clear_default_top_k=bool(payload.get("clear_default_top_k", False)),
        clear_default_min_score=bool(payload.get("clear_default_min_score", False)),
    )


def _knowledge_probe_input(payload: dict) -> KnowledgeProbeInput:
    return KnowledgeProbeInput(
        name=payload.get("name", ""),
        description=payload.get("description", ""),
        base_type=KnowledgeBaseType(payload.get("base_type", "n_kb")),
        base_url=payload.get("base_url", ""),
        dataset_id=payload.get("dataset_id", ""),
        api_key=payload.get("api_key"),
        default_top_k=payload.get("default_top_k"),
        default_min_score=payload.get("default_min_score"),
    )


async def _refresh_knowledge_tool_definition(knowledge_service: KnowledgeService, tool_service: ToolService) -> ToolDefinition:
    definition = await knowledge_service.knowledge_tool_definition()
    tool_service.definitions[definition.name] = definition
    return definition


def _register_knowledge_routes(router: APIRouter, knowledge_service: KnowledgeService, tool_service: ToolService) -> None:
    @router.get("/chat/knowledge/bases")
    async def list_knowledge_bases():
        return [_knowledge_base_to_dict(base) for base in await knowledge_service.list_bases()]

    @router.get("/chat/knowledge/bases/{kb_id}")
    async def get_knowledge_base(kb_id: str):
        try:
            base = await knowledge_service.get_base(kb_id)
        except KnowledgeBaseNotFoundError as exc:
            return _knowledge_error_response(exc)
        return _knowledge_base_to_dict(base)

    @router.post("/chat/knowledge/tools/refresh")
    async def refresh_knowledge_tool():
        definition = await _refresh_knowledge_tool_definition(knowledge_service, tool_service)
        return _tool_definition_to_dict(definition)

    @router.post("/chat/knowledge/bases")
    async def create_knowledge_base(payload: dict = Body(...)):
        try:
            base = await knowledge_service.create_base(_knowledge_create_input(payload))
            await _refresh_knowledge_tool_definition(knowledge_service, tool_service)
        except (KnowledgeBaseNotFoundError, KnowledgeBaseValidationError, DuplicateKnowledgeBaseError, KnowledgeProbeError) as exc:
            return _knowledge_error_response(exc)
        return _knowledge_base_to_dict(base)

    @router.patch("/chat/knowledge/bases/{kb_id}")
    async def update_knowledge_base(kb_id: str, payload: dict = Body(...)):
        try:
            base = await knowledge_service.update_base(kb_id, _knowledge_update_input(payload))
            await _refresh_knowledge_tool_definition(knowledge_service, tool_service)
        except (KnowledgeBaseNotFoundError, KnowledgeBaseValidationError, DuplicateKnowledgeBaseError) as exc:
            return _knowledge_error_response(exc)
        return _knowledge_base_to_dict(base)

    @router.delete("/chat/knowledge/bases/{kb_id}")
    async def delete_knowledge_base(kb_id: str):
        try:
            await knowledge_service.delete_base(kb_id)
            await _refresh_knowledge_tool_definition(knowledge_service, tool_service)
        except KnowledgeBaseNotFoundError as exc:
            return _knowledge_error_response(exc)
        return Response(status_code=204)

    @router.post("/chat/knowledge/bases/probe")
    async def probe_unsaved_knowledge_base(payload: dict = Body(...)):
        try:
            await knowledge_service.probe_unsaved(_knowledge_probe_input(payload))
        except (KnowledgeBaseValidationError, KnowledgeProbeError) as exc:
            return _knowledge_error_response(exc)
        return {"status": "success"}

    @router.post("/chat/knowledge/bases/{kb_id}/probe")
    async def probe_saved_knowledge_base(kb_id: str):
        try:
            await knowledge_service.probe_base(kb_id)
        except (KnowledgeBaseNotFoundError, KnowledgeProbeError) as exc:
            return _knowledge_error_response(exc)
        return {"status": "success"}


def _register_mcp_routes(router: APIRouter, mcp_service: McpService) -> None:
    @router.get("/chat/mcp/sites")
    async def list_mcp_sites():
        return [_mcp_site_to_dict(site) for site in await mcp_service.list_sites()]

    @router.post("/chat/mcp/sites/probe")
    async def probe_mcp_site(payload: dict = Body(...)):
        try:
            result = await mcp_service.probe_site(_mcp_input(payload))
        except (McpSiteValidationError, McpProbeError) as exc:
            return _mcp_error_response(exc)
        return {"tools": [{"name": tool.name, "description": tool.description, "input_schema": tool.input_schema} for tool in result.tools]}

    @router.post("/chat/mcp/sites")
    async def create_mcp_site(payload: dict = Body(...)):
        try:
            site = await mcp_service.create_site_with_probe(_mcp_input(payload), payload.get("tool_include"))
        except (McpSiteValidationError, McpProbeError) as exc:
            return _mcp_error_response(exc)
        return _mcp_site_to_dict(site)

    @router.patch("/chat/mcp/sites/{site_id}")
    async def update_mcp_site(site_id: str, payload: dict = Body(...)):
        try:
            site = await mcp_service.update_site(site_id, _mcp_input(payload))
        except (McpSiteNotFoundError, McpSiteValidationError) as exc:
            return _mcp_error_response(exc)
        return _mcp_site_to_dict(site)

    @router.delete("/chat/mcp/sites/{site_id}")
    async def delete_mcp_site(site_id: str):
        try:
            await mcp_service.delete_site(site_id)
        except McpSiteNotFoundError as exc:
            return _mcp_error_response(exc)
        return Response(status_code=204)

    @router.post("/chat/mcp/sites/{site_id}/refresh")
    async def refresh_mcp_site(site_id: str):
        try:
            tools = await mcp_service.refresh_site_tools(site_id)
        except (McpSiteNotFoundError, McpSiteValidationError, McpProbeError) as exc:
            return _mcp_error_response(exc, refresh=True)
        return [_mcp_tool_to_dict(tool) for tool in tools]

    @router.get("/chat/mcp/sites/{site_id}/tools")
    async def list_mcp_site_tools(site_id: str):
        try:
            tools = await mcp_service.list_site_tools(site_id)
        except McpSiteNotFoundError as exc:
            return _mcp_error_response(exc)
        return [_mcp_tool_to_dict(tool) for tool in tools]

    @router.patch("/chat/mcp/sites/{site_id}/tools/{tool_id}")
    async def toggle_mcp_tool(site_id: str, tool_id: str, payload: dict = Body(...)):
        try:
            tool = await mcp_service.set_tool_enabled(site_id, tool_id, bool(payload.get("enabled")))
        except (McpSiteNotFoundError, McpSiteValidationError) as exc:
            return _mcp_error_response(exc)
        return _mcp_tool_to_dict(tool)


def _register_provider_routes(router: APIRouter, provider_service: ProviderService) -> None:
    @router.get("/chat/providers")
    async def list_providers():
        items = await provider_service.list_providers()
        return [_provider_to_dict(item) for item in items]

    @router.get("/chat/providers/{provider_id}")
    async def get_provider(provider_id: str):
        cfg = await provider_service.get_provider(provider_id)
        if cfg is None:
            return _provider_error_response(ProviderNotFoundError(provider_id))
        return _provider_to_dict(cfg)

    @router.post("/chat/providers")
    async def create_provider(payload: dict = Body(...)):
        supports_vision_raw = payload.get("supports_vision")
        if supports_vision_raw is not None and not isinstance(supports_vision_raw, bool):
            return _provider_error_response(ProviderValidationError("supports_vision must be a boolean"))
        try:
            cfg = await provider_service.create_provider(
                ProviderCreateInput(
                    name=payload.get("name", ""),
                    base_url=payload.get("base_url", ""),
                    model=payload.get("model", ""),
                    api_key=payload.get("api_key", ""),
                    provider_type=payload.get("provider_type", "openai-compatible"),
                    extra_headers=payload.get("extra_headers"),
                    supports_vision=supports_vision_raw,
                )
            )
        except (ProviderValidationError, DuplicateProviderError) as exc:
            return _provider_error_response(exc)
        return _provider_to_dict(cfg)

    @router.patch("/chat/providers/{provider_id}")
    async def update_provider(provider_id: str, payload: dict = Body(...)):
        supports_vision_raw = payload.get("supports_vision")
        if supports_vision_raw is not None and not isinstance(supports_vision_raw, bool):
            return _provider_error_response(ProviderValidationError("supports_vision must be a boolean"))
        try:
            cfg = await provider_service.update_provider(
                provider_id,
                ProviderUpdateInput(
                    name=payload.get("name"),
                    base_url=payload.get("base_url"),
                    model=payload.get("model"),
                    provider_type=payload.get("provider_type"),
                    api_key=payload.get("api_key"),
                    extra_headers=payload.get("extra_headers"),
                    supports_vision=supports_vision_raw,
                ),
            )
        except (
            ProviderNotFoundError,
            ProviderValidationError,
            DuplicateProviderError,
        ) as exc:
            return _provider_error_response(exc)
        return _provider_to_dict(cfg)

    @router.delete("/chat/providers/{provider_id}")
    async def delete_provider(provider_id: str):
        try:
            await provider_service.delete_provider(provider_id)
        except (ProviderNotFoundError, ProviderInUseError) as exc:
            return _provider_error_response(exc)
        return Response(status_code=204)

    @router.post("/chat/providers/{provider_id}/activate")
    async def activate_provider(provider_id: str):
        try:
            cfg = await provider_service.activate_provider(provider_id)
        except (ProviderNotFoundError, ProviderValidationError) as exc:
            return _provider_error_response(exc)
        return _provider_to_dict(cfg)


def _register_schedule_routes(
    router: APIRouter, schedule_service: ScheduleService,
    delivery_service: ScheduleDeliveryService | None = None,
) -> None:
    async def task_response(task):
        result = _scheduled_task_to_dict(task)
        if delivery_service is not None:
            result["delivery"] = await delivery_service.project_task(task)
        return result

    @router.get("/chat/scheduled-tasks")
    async def list_scheduled_tasks():
        try:
            return [await task_response(task) for task in await schedule_service.list()]
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)

    @router.post("/chat/scheduled-tasks")
    async def create_scheduled_task(payload: dict = Body(...)):
        try:
            _validate_schedule_delivery_payload(payload, creating=True)
            task = await schedule_service.create(
                ScheduledTaskCreateInput(
                    name=payload.get("name", ""),
                    prompt=payload.get("prompt", ""),
                    cron_expression=payload.get("cron_expression", ""),
                    timezone=payload.get("timezone", "Asia/Shanghai"),
                    delivery_target=payload.get("delivery_target", "dashboard"),
                    delivery_conversation_id=payload.get("delivery_conversation_id"),
                    origin={},
                    session_id=payload.get("session_id"),
                    allowed_tools=_normalize_allowed_tools(payload.get("allowed_tools")),
                )
            )
            return await task_response(task)
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)

    @router.get("/chat/scheduled-tasks/executions")
    async def list_all_scheduled_task_executions(task_id: str | None = None, limit: int = 50):
        try:
            executions = await schedule_service.list_all_executions(limit=limit, task_id=task_id)
            return [_scheduled_execution_to_dict(item) for item in executions]
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)
        except Exception:
            logger.exception("list all scheduled task executions failed")
            return JSONResponse(
                status_code=500,
                content={"error": {"code": "scheduled_task_error", "message": "scheduled task operation failed"}},
            )

    @router.get("/chat/scheduled-tasks/{task_id}")
    async def get_scheduled_task(task_id: str):
        try:
            task = await schedule_service.get(task_id)
            return await task_response(task)
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)

    @router.patch("/chat/scheduled-tasks/{task_id}")
    async def update_scheduled_task(task_id: str, payload: dict = Body(...)):
        try:
            task = await schedule_service.get(task_id)
            request = _scheduled_task_update_input(payload, task)
            return await task_response(await schedule_service.update(task_id, request))
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)

    @router.get("/chat/scheduled-tasks/{task_id}/executions")
    async def list_scheduled_task_executions(task_id: str, limit: int = 10):
        try:
            return [_scheduled_execution_to_dict(item) for item in await schedule_service.list_executions(task_id, limit)]
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)

    @router.post("/chat/scheduled-tasks/{task_id}/pause")
    async def pause_scheduled_task(task_id: str):
        try:
            return await task_response(await schedule_service.pause(task_id))
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)

    @router.post("/chat/scheduled-tasks/{task_id}/resume")
    async def resume_scheduled_task(task_id: str):
        try:
            return await task_response(await schedule_service.resume(task_id))
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)

    @router.post("/chat/scheduled-tasks/{task_id}/run")
    async def run_scheduled_task(task_id: str):
        try:
            return await schedule_service.run_now(task_id)
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)

    @router.delete("/chat/scheduled-tasks/{task_id}")
    async def delete_scheduled_task(task_id: str):
        try:
            await schedule_service.delete(task_id)
        except (ScheduleServiceError, ScheduleDeliveryError) as exc:
            return _schedule_error_response(exc)
        return Response(status_code=204)


def _skill_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, SkillNotFoundError):
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "skill_not_found", "message": str(exc)}},
        )
    if isinstance(exc, SkillValidationError):
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "skill_invalid", "message": str(exc)}},
        )
    logger.exception("skill request failed")
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "skill_write_failed", "message": "skill operation failed"}},
    )


def _skill_to_dict(skill) -> dict:
    last_scan_error = skill.last_scan_error
    format_status = (
        "warning"
        if last_scan_error in {"format_warning", "injection_warning"}
        else "valid"
    )
    # No DB column persists full scan warning detail; surface the error
    # category so the UI can show something actionable. Future work may
    # store SkillScanWarning detail on the Skill.
    format_messages = [last_scan_error] if last_scan_error else []
    return {
        "id": skill.id,
        "name": skill.name,
        "description": skill.description,
        "relative_path": skill.relative_path,
        "platforms": skill.platforms,
        "enabled": skill.enabled,
        "readiness": skill.readiness.value,
        "source": skill.source.value,
        "chat_selectable": skill.chat_selectable,
        "last_scan_status": skill.last_scan_status,
        "last_scan_error": skill.last_scan_error,
        "format_status": format_status,
        "format_messages": format_messages,
        "frontmatter": skill.frontmatter.raw,
    }


def _skill_input_from_payload(payload: dict, current=None) -> SkillInput:
    readiness_value = payload.get(
        "readiness",
        getattr(current.readiness, "value", "available") if current else "available",
    )
    try:
        readiness = SkillReadiness(readiness_value)
    except ValueError as exc:
        raise SkillValidationError("invalid readiness") from exc
    raw_frontmatter = payload.get("frontmatter")
    if raw_frontmatter is None and current is not None:
        raw_frontmatter = dict(current.frontmatter.raw)
    elif raw_frontmatter is None:
        raw_frontmatter = {}
    enabled = payload.get("enabled", current.enabled if current else True)
    if not isinstance(enabled, bool):
        raise SkillValidationError("enabled must be boolean")
    return SkillInput(
        name=str(payload.get("name", current.name if current else "") or ""),
        relative_path=str(payload.get("relative_path", current.relative_path if current else "") or ""),
        description=str(payload.get("description", current.description if current else "") or ""),
        platforms=_skill_platforms_from_payload(payload.get("platforms", current.platforms if current else [])),
        enabled=enabled,
        readiness=readiness,
        frontmatter=raw_frontmatter,
    )


def _skill_platforms_from_payload(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    raise SkillValidationError("platforms must be a string list")


def _skill_pending_to_dict(pw) -> dict:
    return {
        "pending_id": pw.pending_id,
        "action": pw.action.value if hasattr(pw.action, "value") else str(pw.action),
        "skill_name": pw.skill_name,
        "origin": pw.origin.value if hasattr(pw.origin, "value") else str(pw.origin),
        "summary": pw.summary,
        "state": pw.state,
        "created_at": pw.created_at.isoformat() if pw.created_at else None,
    }


def _skill_usage_to_dict(name: str, usage) -> dict:
    return {
        "name": name,
        "created_by": usage.created_by,
        "use_count": usage.use_count,
        "view_count": usage.view_count,
        "patch_count": usage.patch_count,
        "state": usage.state,
        "pinned": usage.pinned,
        "created_at": usage.created_at.isoformat() if usage.created_at else None,
        "last_used_at": usage.last_used_at.isoformat() if usage.last_used_at else None,
        "last_viewed": usage.last_viewed.isoformat() if usage.last_viewed else None,
        "last_patched_at": usage.last_patched_at.isoformat() if usage.last_patched_at else None,
    }


def _skill_manage_result_to_dict(result) -> dict:
    return {
        "success": result.success,
        "staged": result.staged,
        "pending_id": result.pending_id,
        "skill_name": result.skill_name,
        "action": result.action.value if hasattr(result.action, "value") else str(result.action),
        "summary": result.summary,
        "diff": result.diff,
        "error": result.error,
    }


def _register_skill_routes(
    router: APIRouter,
    skill_service: SkillService,
    skill_pending_store=None,
    skill_usage_store=None,
) -> None:
    @router.get("/chat/skills")
    async def list_skills():
        items = await skill_service.list_skills(include_disabled=True)
        return {"skills": [_skill_to_dict(s) for s in items]}

    @router.post("/chat/skills")
    async def create_skill(payload: dict = Body(...)):
        try:
            skill = await skill_service.create_skill(_skill_input_from_payload(payload))
        except Exception as exc:
            return _skill_error_response(exc)
        return _skill_to_dict(skill)

    # ---- literal routes: must be registered BEFORE {name} catch-all ----

    if skill_pending_store is not None:
        @router.get("/chat/skills/pending")
        async def list_pending():
            items = await skill_pending_store.list()
            return {"pending": [_skill_pending_to_dict(pw) for pw in items]}

        @router.get("/chat/skills/pending/{pending_id}/diff")
        async def get_pending_diff(pending_id: str):
            pw = await skill_pending_store.get(pending_id)
            if pw is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": {"code": "skill_pending_not_found", "message": f"pending write {pending_id} not found"}},
                )
            return {"diff": pw.diff, "summary": pw.summary}

        @router.post("/chat/skills/pending/{pending_id}/approve")
        async def approve_pending(pending_id: str):
            result = await skill_service.approve_pending(pending_id)
            if not result.success and result.error == "pending_not_found_or_taken":
                return JSONResponse(
                    status_code=404,
                    content={"error": {"code": "skill_pending_not_found", "message": f"pending write {pending_id} not found or already taken"}},
                )
            return _skill_manage_result_to_dict(result)

        @router.post("/chat/skills/pending/{pending_id}/reject")
        async def reject_pending(pending_id: str):
            ok = await skill_pending_store.reject(pending_id)
            return {"rejected": ok}

        @router.post("/chat/skills/pending/approve-all")
        async def approve_all_pending():
            items = await skill_pending_store.list()
            approved = 0
            for pw in items:
                result = await skill_service.approve_pending(pw.pending_id)
                if result.success:
                    approved += 1
            return {"approved": approved}

        @router.post("/chat/skills/pending/reject-all")
        async def reject_all_pending():
            items = await skill_pending_store.list()
            rejected = 0
            for pw in items:
                ok = await skill_pending_store.reject(pw.pending_id)
                if ok:
                    rejected += 1
            return {"rejected": rejected}

    if skill_usage_store is not None:
        @router.get("/chat/skills/usage")
        async def list_skill_usage():
            skills = await skill_service.list_skills(include_disabled=True)
            usage_list = []
            for s in skills:
                usage = await skill_usage_store.get(s.name)
                if usage is not None:
                    usage_list.append(_skill_usage_to_dict(s.name, usage))
            return {"usage": usage_list}

    @router.post("/chat/skills/refresh")
    async def refresh_skills():
        try:
            report = await skill_service.scan_now()
        except (SkillNotFoundError, SkillValidationError) as exc:
            return _skill_error_response(exc)
        except Exception:
            logger.exception("skill refresh scan failed")
            return JSONResponse(
                status_code=500,
                content={"error": {"code": "skill_scan_failed", "message": "skill scan failed"}},
            )
        return {
            "skills_count": report.skills_count,
            "warnings": [
                {
                    "relative_path": w.relative_path,
                    "reason": w.reason,
                    "detail": w.detail,
                    "first_path": w.first_path,
                }
                for w in report.warnings
            ],
        }

    if skill_usage_store is not None:
        @router.patch("/chat/skills/{name}/pin")
        async def pin_skill(name: str, payload: dict = Body(...)):
            try:
                await skill_service.get(name)
            except SkillNotFoundError as exc:
                return _skill_error_response(exc)
            pinned = bool(payload.get("pinned", False))
            await skill_usage_store.set_pinned(name, pinned)
            return {"pinned": pinned}

    # ---- catch-all {name} routes: registered AFTER literal routes ----

    @router.get("/chat/skills/{name}")
    async def get_skill(name: str):
        try:
            skill = await skill_service.get(name)
        except SkillNotFoundError as exc:
            return _skill_error_response(exc)
        view = await skill_service.render_view(name)
        return {
            "skill": _skill_to_dict(skill),
            "content": view.get("content", ""),
            "linked_files": view.get("linked_files", {}),
        }

    @router.patch("/chat/skills/{name}")
    async def patch_skill(name: str, payload: dict = Body(...)):
        try:
            if set(payload.keys()) == {"chat_selectable"}:
                value = payload.get("chat_selectable")
                if not isinstance(value, bool):
                    raise SkillValidationError("chat_selectable must be boolean")
                skill = await skill_service.set_chat_selectable(name, value)
            elif set(payload.keys()) <= {"enabled"}:
                enabled = payload.get("enabled")
                if not isinstance(enabled, bool):
                    raise SkillValidationError("enabled must be boolean")
                skill = await skill_service.set_enabled(name, enabled)
            else:
                current = await skill_service.get(name)
                skill = await skill_service.update_skill(name, _skill_input_from_payload(payload, current))
        except Exception as exc:
            return _skill_error_response(exc)
        return _skill_to_dict(skill)

    @router.delete("/chat/skills/{name}")
    async def delete_skill(name: str):
        try:
            await skill_service.delete_skill(name)
        except Exception as exc:
            return _skill_error_response(exc)
        return Response(status_code=204)



def _scheduled_task_to_dict(task) -> dict:
    return {
        "id": task.id,
        "name": task.name,
        "prompt": task.prompt,
        "cron_expression": task.schedule.value,
        "timezone": task.timezone.value,
        "enabled": task.enabled,
        "status": task.status.value,
        "session_id": task.session_id,
        "delivery_target": task.delivery_target.target_type.value,
        "delivery_context": task.delivery_target.context,
        "origin": task.origin,
        "next_run_at": task.next_run_at.isoformat(),
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
        "last_run_at": task.last_run_at.isoformat() if task.last_run_at else None,
        "last_status": task.last_status.value if task.last_status else None,
        "last_error": task.last_error,
        "last_delivery_error": task.last_delivery_error,
        "unread_count": task.unread_count,
        "allowed_tools": list(task.execution_policy.allowed_tools),
    }


def _scheduled_execution_to_dict(execution) -> dict:
    return {
        "id": execution.id,
        "task_id": execution.task_id,
        "session_id": execution.session_id,
        "status": execution.status.value,
        "claimed_next_run_at": execution.claimed_next_run_at.isoformat() if execution.claimed_next_run_at else None,
        "started_at": execution.started_at.isoformat() if execution.started_at else None,
        "completed_at": execution.completed_at.isoformat() if execution.completed_at else None,
        "output": execution.output,
        "error": execution.error,
        "delivery_status": execution.delivery_status,
        "delivery_error": execution.delivery_error,
        "created_at": execution.created_at.isoformat() if execution.created_at else None,
    }


def _validate_schedule_delivery_payload(payload: dict, *, creating: bool = False) -> None:
    # Presence matters: null/empty raw facts are still attempts to supply authority.
    if any(key in payload for key in ("origin", "delivery_context", "receive_id", "receive_id_type")):
        raise ScheduleDeliveryContextError("client_delivery_context_forbidden")
    if "delivery_target" in payload:
        target = payload["delivery_target"]
        if not isinstance(target, str) or target not in {"dashboard", "silent", "feishu", "origin"}:
            raise ScheduleDeliveryContextError("unsupported_delivery_target")
        if creating and target == "origin":
            raise ScheduleDeliveryContextError("origin_delivery_unavailable")
    if "delivery_conversation_id" in payload:
        conversation_id = payload["delivery_conversation_id"]
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise ScheduleDeliveryContextError("delivery_conversation_required")
        if payload.get("delivery_target") != "feishu":
            raise ScheduleDeliveryContextError("delivery_conversation_requires_feishu")


def _scheduled_task_update_input(payload: dict, task) -> ScheduledTaskUpdateInput:
    _validate_schedule_delivery_payload(payload)
    target = payload.get("delivery_target")
    if target == "origin":
        origin = task.origin
        if origin.get("platform") != "feishu" or not (
            origin.get("target") == "home" or (origin.get("receive_id") and origin.get("receive_id_type"))
        ):
            raise ScheduleDeliveryContextError("origin_delivery_unavailable")
    return ScheduledTaskUpdateInput(
        name=payload.get("name"), prompt=payload.get("prompt"),
        cron_expression=payload.get("cron_expression"), timezone=payload.get("timezone"),
        delivery_target=target,
        delivery_conversation_id=payload.get("delivery_conversation_id"),
        session_id=None if task.origin or task.delivery_target.target_type.value == "origin" else payload.get("session_id"),
        allowed_tools=_payload_allowed_tools(payload),
    )


def _normalize_allowed_tools(value) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [name.strip() for name in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(name).strip() for name in value]
    else:
        return ()
    return tuple(name for name in items if name)


def _payload_allowed_tools(payload: dict) -> tuple[str, ...] | None:
    if "allowed_tools" not in payload:
        return None
    return _normalize_allowed_tools(payload.get("allowed_tools"))


def _schedule_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, ScheduledTaskNotFoundError):
        return JSONResponse(status_code=404, content={"error": {"code": "scheduled_task_not_found", "message": str(exc)}})
    if isinstance(exc, ScheduledTaskNotRunnableError):
        return JSONResponse(status_code=409, content={"error": {"code": exc.code, "message": str(exc)}})
    if isinstance(exc, (ScheduleDeliveryContextError, ScheduleDeliveryError)):
        return JSONResponse(status_code=422, content={"error": {"code": "scheduled_task_delivery_context_invalid", "message": str(exc)}})
    if isinstance(exc, ScheduleValidationError):
        return JSONResponse(status_code=422, content={"error": {"code": "scheduled_task_invalid", "message": str(exc)}})
    logger.exception("scheduled task request failed")
    return JSONResponse(status_code=500, content={"error": {"code": "scheduled_task_error", "message": "scheduled task operation failed"}})



def _session_to_dict(session: ConversationSession) -> dict:
    return {
        "id": session.id,
        "title": session.title,
        "source": session.source,
        "external_memory_enabled": session.external_memory_enabled,
        "external_memory_slots": session.external_memory_slots,
    }


def _normalize_tool_call_arguments(args):
    """Normalize tool_call arguments JSON string to readable UTF-8 (no \\uXXXX escapes).

    部分 LLM provider 返回的 arguments JSON 字符串含 \\uXXXX 转义（如中文被转义），
    Dashboard 原样展示人看不懂。parse + 以 ensure_ascii=False 重序列化为可读中文。
    best-effort：非字符串或不可解析时原样返回。
    """
    if not isinstance(args, str):
        return args
    try:
        return json.dumps(json.loads(args), ensure_ascii=False)
    except (ValueError, TypeError):
        return args


def _normalize_tool_call_args(tool_call):
    """Normalize a single tool_call dict's function.arguments (readable UTF-8)."""
    if not isinstance(tool_call, dict):
        return tool_call
    function = tool_call.get("function")
    if not isinstance(function, dict):
        return tool_call
    normalized = dict(tool_call)
    normalized_function = dict(function)
    normalized_function["arguments"] = _normalize_tool_call_arguments(function.get("arguments"))
    normalized["function"] = normalized_function
    return normalized


def _message_to_dict(message: ConversationMessage) -> dict:
    content = message.content
    tool_calls = None
    if message.role == "assistant" and isinstance(content, dict) and "tool_calls" in content:
        tool_calls = content.get("tool_calls") or []
        content = content.get("content", "")
    data = {
        "id": message.id,
        "run_id": message.run_id,
        "origin_kind": message.origin_kind,
        "role": message.role,
        "content": content,
        "tool_call_id": message.tool_call_id,
        "name": message.name,
        "is_summary": message.is_summary,
        "source": message.source,
        "card": message.card,
        # 消息时间戳（UTC ISO），供 Dashboard Chat Hover 展示消息时间（飞书风格）
        "created_at": message.created_at.isoformat() if message.created_at else None,
    }
    if tool_calls:
        data["tool_calls"] = [_normalize_tool_call_args(tc) for tc in tool_calls]
    return data


def _summary_to_dict(summary: Summary) -> dict:
    return {"session_id": summary.session_id, "summary": summary.summary, "source_message_id": summary.source_message_id}


def _task_state_to_dict(task_state: TaskState) -> dict:
    return {
        "session_id": task_state.session_id,
        "status": task_state.status,
        "iteration_count": task_state.iteration_count,
        "last_error": task_state.last_error,
    }


def _tool_call_to_dict(tool_call: ToolCall) -> dict:
    return {
        "id": tool_call.id,
        "run_id": tool_call.run_id,
        "session_id": tool_call.session_id,
        "tool_name": tool_call.tool_name,
        "arguments": _normalize_tool_call_arguments(tool_call.arguments),
        "result": tool_call.result,
        "status": tool_call.status,
        "duration_ms": tool_call.duration_ms,
    }


def _tool_definition_to_dict(definition: ToolDefinition) -> dict:
    return {
        "name": definition.name,
        "source_type": definition.source_type.value,
        "toolset": definition.toolset,
        "description": definition.description,
        "risk_level": definition.risk_level.value,
        "enabled": definition.enabled,
        "input_schema": definition.input_schema,
    }


def _mcp_input(payload: dict) -> McpSiteInput:
    return McpSiteInput(
        name=payload.get("name", ""),
        url=payload.get("url", ""),
        transport_type=McpTransportType(payload.get("transport_type", "streamable_http")),
        enabled=bool(payload.get("enabled", True)),
        command=payload.get("command"),
        args=payload.get("args"),
        env=payload.get("env"),
    )


def _mcp_site_to_dict(site: McpSite) -> dict:
    return {
        "id": site.id,
        "name": site.name,
        "transport_type": site.transport_type.value,
        "url": site.url,
        "command": site.command,
        "args": site.args,
        "env": site.env,
        "enabled": site.enabled,
        "last_probe_status": site.last_probe_status.value,
        "last_probe_error": site.last_probe_error,
        "last_probed_at": site.last_probed_at.isoformat() if site.last_probed_at else None,
        "created_at": site.created_at.isoformat(),
        "updated_at": site.updated_at.isoformat(),
    }


def _mcp_tool_to_dict(tool: McpTool) -> dict:
    return {
        "id": tool.id,
        "site_id": tool.site_id,
        "remote_name": tool.remote_name,
        "local_name": tool.local_name,
        "description": tool.description,
        "input_schema": tool.input_schema,
        "enabled": tool.enabled,
        "last_seen_at": tool.last_seen_at.isoformat(),
    }


def _model_info_to_dict(info: ModelInfo, default_model: str) -> dict:
    return {
        "id": info.id,
        "display_name": info.display_name,
        "provider": info.provider,
        "supports_tools": info.supports_tools,
        "supports_streaming": info.supports_streaming,
        "is_default": info.id == default_model,
    }


async def _dashboard_sse(events: AsyncIterator[ChatEvent]) -> AsyncIterator[str]:
    async for event in events:
        if event.type is ChatEventType.DONE:
            yield "data: [DONE]\n\n"
            continue
        chunk = _dashboard_chunk_for_event(event)
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


async def _dashboard_sse_with_approval(
    events: AsyncIterator[ChatEvent],
) -> AsyncIterator[str]:
    """SSE generator for approval-enabled Dashboard chat.

    Approval events (TOOL_APPROVAL_REQUIRED) are emitted as a SEPARATE
    ``data:`` line with a dedicated ``n-agent.tool_approval`` envelope --
    they never pass through the generic OpenAI chunk encoder.

    On ASGI client disconnect / response cancellation the underlying
    Chat-event async iterator is closed (cancellation reaches it as
    CancelledError through the ``__anext__`` await chain; the finally
    ``aclose()`` covers the GeneratorExit path). Inside
    ``AgentGraphRunner.stream_events`` both detach (rather than cancel)
    the run: the run finishes server-side and persists the final message,
    so a page reload no longer loses an in-flight answer. Pending tool
    approvals survive the disconnect (cards are persisted messages) and
    remain claimable after reload, bounded by the bridge TTL.
    """
    try:
        async for event in events:
            if event.type is ChatEventType.TOOL_APPROVAL_REQUIRED:
                envelope = {
                    "object": "n-agent.tool_approval",
                    "approval": event.metadata,
                }
                yield f"data: {json.dumps(envelope, ensure_ascii=False)}\n\n"
                continue
            if event.type is ChatEventType.DONE:
                yield "data: [DONE]\n\n"
                continue
            chunk = _dashboard_chunk_for_event(event)
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
    finally:
        # Close the underlying iterator on disconnect / cancellation.
        # stream_events treats both this GeneratorExit and a consumer-side
        # CancelledError as client disconnect and detaches the run (it keeps
        # running server-side) instead of cancelling it.
        aclose = getattr(events, "aclose", None)
        if aclose is not None:
            with suppress(Exception):
                await aclose()


def _is_internal_system_prompt_echo(content: Any) -> bool:
    """Recognize a leaked full runtime prompt without blocking normal questions."""
    if not isinstance(content, str):
        return False
    return content.startswith("## Identity\n\nYou are N-Agent(") and "\n\n## Reasoning & Tools\n\n" in content


def _dashboard_chunk_for_event(event: ChatEvent) -> dict[str, Any]:
    delta: dict[str, Any] = {}
    finish_reason = None
    if event.type is ChatEventType.MESSAGE_START:
        delta["role"] = "assistant"
    elif event.type is ChatEventType.CONTENT_DELTA:
        delta["content"] = event.content
    elif event.type is ChatEventType.TOOL_CALL_DELTA:
        delta["tool_calls"] = [event.tool_call]
    elif event.type is ChatEventType.ERROR:
        delta["content"] = event.error or "error"
        finish_reason = "error"
    elif event.type is ChatEventType.MESSAGE_DONE:
        finish_reason = event.finish_reason or "stop"
    chunk = {
        "id": f"chatcmpl-{uuid4()}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "N-Agent",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    # Run 轻量入口：仅结束事件（MESSAGE_DONE/ERROR）透出 chat_service 打点的
    # 持久化 run_id；中途事件 metadata 即使被人为注入 run_id 也不输出，
    # 审批 envelope 与 [DONE] 不经过本编码器，形态不受影响。
    if event.type in (ChatEventType.MESSAGE_DONE, ChatEventType.ERROR):
        run_id = event.metadata.get("run_id")
        if isinstance(run_id, str) and run_id:
            chunk["run_id"] = run_id
    return chunk


def _dashboard_completion_response(result: ChatCompletionResult) -> dict[str, Any]:
    payload = {
        "id": f"chatcmpl-{uuid4()}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "N-Agent",
        "choices": [
            {
                "index": 0,
                "message": result.message,
                "finish_reason": result.finish_reason,
            }
        ],
        "usage": result.usage,
    }
    # Run 轻量入口：无账本/无身份时 result.run_id 为 None，键整体缺省。
    if result.run_id:
        payload["run_id"] = result.run_id
    return payload

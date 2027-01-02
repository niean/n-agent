from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from app.application.model_service import ModelService
from app.application.session_service import SessionService
from app.application.tool_service import ToolService, builtin_tool_definitions
from app.domain.provider import ModelInfo
from app.domain.tool import ToolCallRequest, ToolExecutor, ToolResult, ToolResultStatus
from app.infrastructure.memory.sqlite_store import SQLiteMemoryStore
from app.interfaces.http.dashboard import STATIC_DIR, create_dashboard_router


class _StubExecutor(ToolExecutor):
    async def execute(self, request: ToolCallRequest) -> ToolResult:
        return ToolResult(request.id, request.name, ToolResultStatus.SUCCESS, {})


class _StubProvider:
    async def list_models(self):
        return [ModelInfo("real-1", "Real 1", "openai-compatible", True, True)]

    async def supports_tools(self, model: str):
        return True

    async def chat(self, *args, **kwargs):
        raise NotImplementedError


from _css_utils import _css_rule_bodies, _css_media_blocks  # noqa: E402

CHAT_JS = STATIC_DIR / 'chat.js'


def _js_function_body(source, name):
    """按函数名提取完整函数体（花括号配对），从声明行到闭合花括号。"""
    pattern = re.compile(r'function\s+' + re.escape(name) + r'\s*\(')
    match = pattern.search(source)
    if match is None:
        return None
    open_brace = source.find('{', match.end())
    depth, k = 1, open_brace + 1
    while k < len(source) and depth > 0:
        if source[k] == '{':
            depth += 1
        elif source[k] == '}':
            depth -= 1
        k += 1
    return source[open_brace + 1:k - 1]


def _client(tmp_path):
    store = SQLiteMemoryStore(tmp_path / "sessions.db")
    tool_service = ToolService(_StubExecutor(), builtin_tool_definitions())
    model_service = ModelService(_StubProvider(), "real-1")
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(create_dashboard_router(
        SessionService(store),
        tool_service,
        model_service,
        lambda: {
            "provider": {"status": "ok"},
            "memory": {"status": "ok"},
            "knowledge": {"status": "disabled", "enabled": False},
        },
    ))
    return TestClient(app)


def test_chat_returns_index_html(tmp_path):
    response = _client(tmp_path).get("/chat")
    assert response.status_code == 200
    assert "<aside" in response.text
    assert 'id="app-sidebar"' in response.text


def test_all_tab_paths_return_shell(tmp_path):
    client = _client(tmp_path)
    paths = (
        "/", "/summary", "/chat", "/sessions", "/sessions/observations", "/sessions/security",
        "/memory", "/sandbox",
        "/tools", "/tools/builtin", "/tools/knowledge", "/tools/mcp", "/tools/skill", "/tools/plugin",
        "/tools/external-memory", "/tools/sandbox",
        "/models", "/observations/sessions", "/observations/modules", "/scheduled-tasks",
        "/scheduled-tasks/observations", "/scheduled-tasks/security", "/platforms", "/security",
        "/tasks/observations", "/observations/tasks", "/browser", "/browser/session",
    )
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, f"missing shell at {path}"
        assert 'id="app-sidebar"' in response.text, f"shell incomplete at {path}"


def test_scoped_task_observations_routes_registered_before_catchall(tmp_path):
    """T1: /tasks/observations 与 /observations/tasks 是显式字面 deep-link 合同，
    必须注册在 /tasks/{task_id} 之前；未知深链保持 404，防止引入通配 shell。"""
    store = SQLiteMemoryStore(tmp_path / "sessions.db")
    router = create_dashboard_router(
        SessionService(store),
        ToolService(_StubExecutor(), builtin_tool_definitions()),
        ModelService(_StubProvider(), "real-1"),
        lambda: {
            "provider": {"status": "ok"},
            "memory": {"status": "ok"},
            "knowledge": {"status": "disabled", "enabled": False},
        },
    )
    paths = [route.path for route in router.routes]
    assert "/tasks/observations" in paths
    assert "/observations/tasks" in paths
    assert paths.index("/tasks/observations") < paths.index("/tasks/{task_id}")

    client = _client(tmp_path)
    for path in ("/observations/foo", "/unknown-deep"):
        response = client.get(path)
        assert response.status_code == 404, f"{path} should not match shell"


def test_sessions_security_route_registered(tmp_path):
    """T1: /sessions/security 是显式字面 deep-link 合同，
    必须注册在 router 上；防御性位置：堆叠装饰器组底部（与 /sessions/{id} 未来 catch-all 兼容）。"""
    store = SQLiteMemoryStore(tmp_path / "sessions.db")
    router = create_dashboard_router(
        SessionService(store),
        ToolService(_StubExecutor(), builtin_tool_definitions()),
        ModelService(_StubProvider(), "real-1"),
        lambda: {
            "provider": {"status": "ok"},
            "memory": {"status": "ok"},
            "knowledge": {"status": "disabled", "enabled": False},
        },
    )
    paths = [route.path for route in router.routes]
    assert "/sessions/security" in paths, "/sessions/security must be registered as a literal route"


def test_tools_submenu_url_routing(tmp_path):
    client = _client(tmp_path)
    for sub in ("builtin", "knowledge", "mcp", "skill", "plugin"):
        res = client.get(f"/tools/{sub}")
        assert res.status_code == 200, f"missing /tools/{sub}"
        assert 'id="app-sidebar"' in res.text
    for path in ("/memory", "/sandbox", "/tools/external-memory", "/tools/sandbox"):
        res = client.get(path)
        assert res.status_code == 200
        assert 'id="app-sidebar"' in res.text


def test_old_skills_path_removed(tmp_path):
    client = _client(tmp_path)
    res = client.get("/skills")
    assert res.status_code == 404


def test_static_assets_served(tmp_path):
    client = _client(tmp_path)
    paths = (
        "/static/styles.css",
        "/static/app.js",
        "/static/management-api.js",
        "/static/management-ui.js",
        "/static/management-navigation.js",
        "/static/summary.js",
        "/static/chat.js",
        "/static/sessions.js",
        "/static/tools.js",
        "/static/models.js",
        "/static/health.js",
        "/static/scheduled-tasks.js",
        "/static/scheduled-tasks-observations.js",
        "/static/platforms.js",
        "/static/skills.js",
        "/static/knowledge.js",
        "/static/plugin.js",
        "/static/external-memory.js",
        "/static/topnav.js",
        "/static/tasks-observations.js",
        "/static/tasks-security.js",
        "/static/browser.js",
        "/static/favicon.svg",
    )
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, f"missing {path}"


def test_skills_js_renders_format_status(tmp_path):
    client = _client(tmp_path)
    skills_js = client.get("/static/skills.js").text
    # T10: skills.js renders the format_status column badge using safe DOM
    # text (textContent), never innerHTML. (Detail modal does not show
    # format_messages.)
    assert "format_status" in skills_js
    assert "textContent" in skills_js
    assert "innerHTML" not in skills_js



def test_external_memory_static_asset_is_plain_javascript(tmp_path):
    client = _client(tmp_path)
    body = client.get('/static/external-memory.js').text
    assert 'namespace.externalMemory' in body
    assert '/chat/external-memory/memory-providers' in body
    assert 'api.fetchJson' in body
    assert ': string' not in body
    assert '| null' not in body
    node = shutil.which('node')
    if node is not None:
        result = subprocess.run(
            [node, '--check', str(STATIC_DIR / 'external-memory.js')],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr


def test_static_assets_contain_expected_logic(tmp_path):
    client = _client(tmp_path)
    styles_css = client.get('/static/styles.css').text
    tasks_js = client.get('/static/tasks.js').text
    assert '#tab-tasks.active' in styles_css
    assert '#tasks-board-view > .status-panel' in styles_css
    assert '.kanban-board' in styles_css
    assert 'width: calc(100vw - var(--sidebar-width-collapsed))' in styles_css
    assert 'width: calc(100vw - var(--sidebar-width-expanded))' in styles_css
    assert 'height: calc(100vh - 90px)' in styles_css
    kanban_board_rule = styles_css[styles_css.index('.kanban-board {'):styles_css.index('.kanban-column {')]
    assert '--kanban-column-count: 5' in kanban_board_rule
    assert '--kanban-column-gap: 12px' in kanban_board_rule
    assert 'container-type: inline-size' in kanban_board_rule
    assert 'repeat(var(--kanban-column-count), minmax(0, 1fr))' in kanban_board_rule
    assert 'width: 100%' in kanban_board_rule
    assert 'min-width: 0' in kanban_board_rule
    assert 'overflow-x: hidden' in kanban_board_rule
    assert 'overflow-x: auto' not in kanban_board_rule
    assert 'overflow-y: auto' not in kanban_board_rule
    kanban_column_rule = styles_css[styles_css.index('.kanban-column {'):styles_css.index('.kanban-column__header {')]
    assert 'width: 100%' in kanban_column_rule
    assert 'min-width: 0' in kanban_column_rule
    assert 'max-width' not in kanban_column_rule
    assert 'repeat(4, minmax(180px, 1fr))' not in styles_css
    assert '.tasks-detail-drawer' not in styles_css
    assert "function pendingTaskIdFromPath" in tasks_js
    assert "goToDetail" in tasks_js
    assert "backToList" in tasks_js
    assert "renderDetailPage" in tasks_js
    assert "tasks-detail-view" in tasks_js
    assert "el('div', 'modal-backdrop')" in tasks_js
    assert "el('section', 'modal-dialog tasks-modal')" in tasks_js
    assert 'function formatTaskTime' in tasks_js
    assert '8 * 3600 * 1000' in tasks_js
    chat_js = client.get('/static/chat.js').text
    assert '/chat/external-memory/memory-providers' in chat_js
    assert 'event.shiftKey' in chat_js
    assert 'X-Session-ID' in chat_js
    assert "'[DONE]'" in chat_js or 'data: [DONE]' in chat_js
    assert 'if (!text && !pendingImages.length) return' in chat_js
    assert 'renameSession' in chat_js
    assert 'deleteSession' in chat_js
    assert 'modal.confirm(' in chat_js
    assert "p.active === true" in chat_js
    assert 'phantom' in chat_js
    assert 'enabledProviders.includes(p.name)' in chat_js
    assert "'removed'" in chat_js
    api_js = client.get('/static/management-api.js').text
    assert '/chat/tools' in api_js
    assert '/chat/health/dependencies' in api_js
    assert '/v1/models' in api_js
    assert '/chat/models' in api_js
    assert '/chat/providers' in api_js
    assert 'activateProvider' in api_js
    assert 'deleteProvider' in api_js
    assert 'renameSession' in api_js
    assert 'deleteSession' in api_js
    for fn in ('listKnowledgeBases', 'createKnowledgeBase', 'updateKnowledgeBase', 'deleteKnowledgeBase', 'probeKnowledgeBase', 'refreshKnowledgeTool'):
        assert fn in api_js
    for fn in ('listPlatforms', 'getPlatform', 'listPlatformSessions'):
        assert fn in api_js
    tools_js = client.get('/static/tools.js').text
    assert "'类型'" in tools_js
    assert "'分组'" in tools_js
    assert 'tool.source_type' in tools_js
    assert 'tool.toolset' in tools_js
    assert "'builtin', 'agent'" in tools_js
    assert "tool.source_type === 'builtin'" not in tools_js
    assert "'stdio'" in tools_js
    assert 'Command' in tools_js
    assert 'Args' in tools_js
    assert 'Env' in tools_js
    assert 'Endpoint' in tools_js
    models_js = client.get('/static/models.js').text
    assert '/chat/models' in models_js or 'getAdminModels' in models_js
    assert '/v1/models' not in models_js
    assert 'Display Name' in models_js
    assert 'Default' in models_js
    assert 'listProviders' in models_js
    assert 'activateProvider' in models_js
    assert 'api_key_present' in models_js
    assert "document.createElement('span')" in models_js
    assert "badge badge--${p.is_active ? 'success' : 'warning'}" in models_js
    assert "p.is_active ? '启用' : '停用'" in models_js
    assert 'td6.appendChild(activeBadge)' in models_js
    assert "model.is_default === true ? '✓' : '-'" in models_js
    nav_js = client.get('/static/management-navigation.js').text
    assert 'pushState' in nav_js
    assert "'/summary'" in nav_js
    assert "'/observations/sessions'" in nav_js
    assert "'/observations/modules'" in nav_js
    assert "'/scheduled-tasks'" in nav_js
    assert "'/platforms'" in nav_js
    assert "'scheduled-tasks'" in nav_js
    assert "'platforms'" in nav_js
    assert 'pathByTab' in nav_js
    assert 'closeTopModal' in nav_js
    assert "event.key !== 'Escape'" in nav_js
    assert "querySelectorAll('.modal-backdrop')" in nav_js
    assert "modal.querySelector('.modal-close')" in nav_js
    keydown_handler = nav_js[nav_js.index("event.key !== 'Escape'"):]
    assert keydown_handler.index('closeTopModal()') < keydown_handler.index('closeAllPopouts()')
    assert nav_js.index("tab: 'models'") < nav_js.index("tab: 'platforms'") < nav_js.index("tab: 'observations'")
    summary_js = client.get('/static/summary.js').text
    assert "'scheduled-tasks'" in summary_js
    assert 'listScheduledTasks' in summary_js
    assert '任务数' in summary_js
    # 概览页"任务数"卡片：前端必须拉取任务 API 且 safeCount 必须支持
    # {items, next_cursor} 形态（GET /chat/tasks 当前返回的格式），否则
    # counts.tasks 兜底为 0，详见 fix-bug: 概览任务数显示 0。
    assert 'api.task.list' in summary_js, "summary.js must call api.task.list() to populate 任务数"
    safe_count_block = summary_js[summary_js.index('async function safeCount'):summary_js.index('\n  }\n', summary_js.index('async function safeCount')) + len('\n  }\n')]
    assert 'value.items' in safe_count_block, "safeCount must recognise {items, next_cursor} responses"
    assert summary_js.index("tab: 'chat'") < summary_js.index("tab: 'scheduled-tasks'") < summary_js.index("tab: 'sessions'")
    assert (
        summary_js.index("tab: 'tools-knowledge'")
        < summary_js.index("tab: 'tools-mcp'")
        < summary_js.index("tab: 'tools-skill'")
        < summary_js.index("tab: 'tools-plugin'")
        < summary_js.index("tab: 'tools-builtin'")
    )
    # 概览功能入口顺序对齐左导菜单上下顺序
    assert "tab: 'artifacts'" in summary_js
    assert "tab: 'browser'" in summary_js
    summary_entry_tabs = re.findall(r"tab: '([^']+)'", summary_js)
    assert summary_entry_tabs == [
        'chat', 'scheduled-tasks', 'sessions', 'tasks', 'memory',
        'tools-knowledge', 'tools-mcp', 'tools-skill', 'tools-plugin', 'tools-builtin',
        'sandbox', 'executors-host', 'browser', 'models', 'artifacts', 'platforms',
        'observations-sessions', 'observations-modules', 'security-overview',
    ], f"summary ENTRIES order mismatch: {summary_entry_tabs}"
    # T6: 定时任务观测页前端接线（容器唯一 + 脚本顺序 + app.js 模块映射）
    html = client.get('/chat').text
    assert html.count('id="tab-scheduled-tasks-observations"') == 1, \
        "index.html must contain exactly one tab-scheduled-tasks-observations container"
    assert html.index('id="tab-scheduled-tasks"') < html.index('id="tab-scheduled-tasks-observations"'), \
        "observations container must follow the scheduled-tasks container"
    assert html.count('/static/scheduled-tasks-observations.js') == 1, \
        "index.html must load scheduled-tasks-observations.js exactly once"
    assert html.index('/static/scheduled-tasks.js') < html.index('/static/scheduled-tasks-observations.js'), \
        "scheduled-tasks-observations.js must load after scheduled-tasks.js"
    assert html.index('/static/management-ui.js') < html.index('/static/scheduled-tasks-observations.js'), \
        "scheduled-tasks-observations.js must load after management-ui.js"
    assert html.index('/static/management-api.js') < html.index('/static/scheduled-tasks-observations.js'), \
        "scheduled-tasks-observations.js must load after management-api.js"
    assert html.index('/static/scheduled-tasks-observations.js') < html.index('/static/app.js'), \
        "scheduled-tasks-observations.js must load before app.js"
    app_js = client.get('/static/app.js').text
    assert 'scheduledTasksObservations' in app_js, \
        "app.js resolveModule must map scheduled-tasks-observations to namespace.scheduledTasksObservations"
    assert "'scheduled-tasks-observations': false" in app_js, \
        "app.js initialized must include the scheduled-tasks-observations key"
    # 安全页仍只有一个 tab-security 容器和 security 初始化键
    assert html.count('id="tab-security"') == 1, "exactly one tab-security container"
    assert app_js.count("security: false") == 1, "exactly one security initialized key"


def test_platforms_static_assets_contain_readonly_ui(tmp_path):
    client = _client(tmp_path)
    html = client.get('/platforms').text
    assert 'data-tab="platforms"' in html
    assert 'id="platforms-list"' in html

    platforms_js = client.get('/static/platforms.js').text
    for expected in (
        'listPlatforms',
        'getPlatform',
        'listPlatformSessions',
        'platform_session_id',
        'document.createElement',
        '.textContent',
    ):
        assert expected in platforms_js
    assert 'innerHTML =' not in platforms_js
    assert 'insertAdjacentHTML' not in platforms_js


def test_scheduled_tasks_static_assets_contain_management_ui(tmp_path):
    client = _client(tmp_path)
    api_js = client.get('/static/management-api.js').text
    for expected in (
        'getScheduledTask',
        'createScheduledTask',
        'updateScheduledTask',
        'listScheduledTaskExecutions',
    ):
        assert expected in api_js

    scheduled_js = client.get('/static/scheduled-tasks.js').text
    for expected in (
        'scheduled-modal-grid',
        'openTaskForm',
        'openTaskDetail',
        'listScheduledTaskExecutions',
        'confirmDeleteTask',
        'document.createElement',
        '.textContent',
    ):
        assert expected in scheduled_js
    # 确认执行后不再弹出结果弹框（prd: 确认后弹框消失）
    assert 'function renderRunResult' not in scheduled_js
    assert "type: 'run_result'" not in scheduled_js
    row_start = scheduled_js.index('function renderTaskRow(task)')
    row_end = scheduled_js.index('function openTaskForm(task)', row_start)
    row_body = scheduled_js[row_start:row_end]
    assert "badge(text(task.last_status), statusKind(task.last_status))" in row_body
    assert 'task.last_completed_at' not in row_body
    # 详情入口使用本 Tab 导航，不再新建标签页（prd: 详情页面使用本Tab）
    assert "linkButton" not in row_body
    assert "target = '_blank'" not in row_body
    assert "goToDetail(task.id)" in row_body
    # 执行按钮二次确认：点击后先弹确认框，确认后再触发执行（prd: 执行按钮，弹框确认后再触发执行）
    assert "confirmRunTask(task)" in row_body
    assert "function renderRunConfirm" in scheduled_js
    assert "type: 'run_confirm'" in scheduled_js
    assert 'innerHTML =' not in scheduled_js
    assert 'insertAdjacentHTML' not in scheduled_js


def test_models_page_renders_provider_admin_controls(tmp_path):
    client = _client(tmp_path)
    html = client.get('/models').text
    assert 'id="providers-list"' in html
    assert 'id="providers-modal"' in html
    assert 'role="dialog"' in html
    assert 'aria-modal="true"' in html
    assert 'id="providers-form"' in html
    assert 'id="providers-form-close"' in html
    assert 'id="provider-name"' in html
    assert 'id="provider-base-url"' in html
    assert 'id="provider-model"' in html
    assert 'id="provider-api-key"' in html
    assert 'id="providers-new"' in html
    assert 'value="anthropic"' in html


def test_chat_side_panel_has_tab_structure(tmp_path):
    """T3: 右侧栏从单一"调试信息"重构为单面板多 Tab 结构
    (工具调用 | 制品信息)，复用 grid-push 折叠机制，旧 debug 标识清理。"""
    import re as _re
    client = _client(tmp_path)
    html = client.get('/chat').text
    css = client.get('/static/styles.css').text

    # 1. chat-shell uses side-collapsed, not debug-collapsed
    assert 'chat-shell--side-collapsed' in html
    assert 'chat-shell--debug-collapsed' not in html
    assert 'chat-debug-panel' not in html
    assert 'id="chat-debug-toggle"' not in html
    assert 'id="chat-debug-body"' not in html

    # 2. Single side panel (static header label, not collapsible button); toggle button in chat-stack header
    assert html.count('id="chat-side-panel"') == 1
    assert 'status-panel chat-side-panel' in html
    assert 'status-panel--collapsible chat-side-panel' not in html
    assert html.count('id="chat-side-toggle-btn"') == 1
    assert 'id="chat-side-toggle"' not in html
    assert 'aria-label="展开/收起更多信息"' in html
    assert 'side-toggle__panel' in html
    assert '更多信息' in html

    # 3. tablist has exactly three tabs (tool/artifact/run) with consistent attributes
    tablist_match = _re.search(r'role="tablist"[^>]*>(.*?)</div>\s*<div[^>]*chat-tab-panels', html, _re.DOTALL)
    assert tablist_match, "tablist not found"
    tablist_inner = tablist_match.group(1)
    tabs = _re.findall(r'<button[^>]*role="tab"[^>]*>', tablist_inner)
    assert len(tabs) == 3, f"expected 3 tabs, got {len(tabs)}"
    # tool tab: active, aria-selected=true, tabindex=0
    assert 'data-tab="tool"' in tablist_inner
    assert 'aria-selected="true"' in tablist_inner
    assert 'tabindex="0"' in tablist_inner
    assert 'chat-tab--active' in tablist_inner
    # artifact tab: not active, aria-selected=false, tabindex=-1
    assert 'data-tab="artifact"' in tablist_inner
    assert 'aria-selected="false"' in tablist_inner
    assert 'tabindex="-1"' in tablist_inner
    # run tab (T6): not active, aria-selected=false, tabindex=-1
    assert 'data-tab="run"' in tablist_inner
    # aria-controls references panel ids
    assert 'aria-controls="chat-tab-tool"' in tablist_inner
    assert 'aria-controls="chat-tab-artifact"' in tablist_inner
    assert 'aria-controls="chat-tab-run"' in tablist_inner

    # 4. Three tabpanels with correct aria-labelledby; artifact/run panels hidden
    tabpanels = _re.findall(r'<div[^>]*role="tabpanel"[^>]*>', html)
    assert len(tabpanels) == 3, f"expected 3 tabpanels, got {len(tabpanels)}"
    assert 'aria-labelledby="chat-tab-tool-button"' in html
    assert 'aria-labelledby="chat-tab-artifact-button"' in html
    assert 'aria-labelledby="chat-tab-run-button"' in html
    artifact_panel_match = _re.search(r'<div[^>]*id="chat-tab-artifact"[^>]*>', html)
    assert artifact_panel_match, "artifact tabpanel not found"
    assert 'hidden' in artifact_panel_match.group(0), "artifact panel must be hidden by default"
    tool_panel_match = _re.search(r'<div[^>]*id="chat-tab-tool"[^>]*>', html)
    assert tool_panel_match, "tool tabpanel not found"
    assert 'hidden' not in tool_panel_match.group(0), "tool panel must not be hidden"
    run_panel_match = _re.search(r'<div[^>]*id="chat-tab-run"[^>]*>', html)
    assert run_panel_match, "run tabpanel not found"
    assert 'hidden' in run_panel_match.group(0), "run panel must be hidden by default"

    # 5. Original debug-sections preserved once each, inside tool panel
    assert html.count('id="chat-summary"') == 1
    assert html.count('id="chat-task-state"') == 1
    assert html.count('id="chat-tool-calls"') == 1
    tool_panel_start = html.index('id="chat-tab-tool"')
    artifact_panel_start = html.index('id="chat-tab-artifact"')
    for elem_id in ('chat-summary', 'chat-task-state', 'chat-tool-calls'):
        pos = html.index(f'id="{elem_id}"')
        assert tool_panel_start < pos < artifact_panel_start, f"{elem_id} must be inside tool panel"

    # 6. Artifact panel only contains chat-artifact-list; no filter/detail/load-more
    artifact_section = html[artifact_panel_start:]
    assert 'id="chat-artifact-list"' in artifact_section
    assert 'artifacts-list__items' in artifact_section
    assert 'aria-live="polite"' in artifact_section
    assert '暂未选择会话' in artifact_section
    panel_window = artifact_section[:300]
    assert 'artifacts-filter' not in panel_window
    assert 'artifacts-detail' not in panel_window
    assert 'artifacts-list__more' not in panel_window

    # 7. CSS: side-collapsed hides sidebar (2-col + display:none), toggle button styling, old debug classes removed
    assert '.chat-shell.chat-shell--side-collapsed' in css
    assert 'grid-template-columns: 280px minmax(0, 1fr)' in _css_rule_bodies(css, '.chat-shell.chat-shell--side-collapsed')[0]
    assert '.chat-shell.chat-shell--side-collapsed #chat-side-panel' in css
    assert '.chat-side-toggle-btn' in css
    assert '.chat-side-panel.collapsed' not in css
    assert '.chat-debug-panel' not in css
    assert '.chat-shell--debug-collapsed' not in css
    # 左侧会话面板折叠：display:none + 展开按钮 hidden 规则
    session_rules = _css_rule_bodies(css, '.chat-shell.chat-shell--sessions-collapsed')
    assert session_rules, "missing sessions-collapsed grid rule"
    assert 'grid-template-columns: minmax(0, 1fr) 280px' in session_rules[0]
    session_hide = _css_rule_bodies(css, '.chat-shell.chat-shell--sessions-collapsed #chat-session-panel')
    assert session_hide and 'display: none' in session_hide[0]
    expand_hidden = _css_rule_bodies(css, '#chat-session-expand-btn[hidden]')
    assert expand_hidden and 'display: none' in expand_hidden[0]

    # 8. .chat-tab-panels is the scrollable container; height chain; min-width:0
    assert '.chat-tab-panels' in css
    tabpanels_idx = css.index('.chat-tab-panels')
    tabpanels_rule = css[tabpanels_idx:tabpanels_idx + 200]
    assert 'overflow-y: auto' in tabpanels_rule, "chat-tab-panels must scroll"
    assert '.chat-tab-content[hidden]' in css
    assert 'display: none' in css
    # min-height: 0 and min-width: 0 present for height/width chain
    assert 'min-height: 0' in css
    assert 'min-width: 0' in css

    # 9. @media (max-width: 1100px) 覆盖 .chat-shell 全部折叠组合（含左侧新类）
    media_blocks = _css_media_blocks(css, '@media (max-width: 1100px)')
    media_block = next((b for b in media_blocks if '.chat-shell' in b), '')
    assert media_block, "missing 1100px media block covering chat-shell"
    assert '.chat-shell.chat-shell--side-collapsed' in media_block
    assert '.chat-shell.chat-shell--sessions-collapsed' in media_block
    assert 'grid-template-columns: 1fr' in media_block
    assert '.chat-side-panel' in media_block


def test_tool_messages_are_collapsed_by_default(tmp_path):
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    assert "message.role === 'tool'" in chat_js
    assert "document.createElement('details')" in chat_js
    assert "document.createElement('summary')" in chat_js
    assert "工具调用" in chat_js


def test_tool_debug_json_strings_are_formatted(tmp_path):
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    assert 'function formatDebugJson(value)' in chat_js
    assert 'JSON.parse(value)' in chat_js
    assert 'JSON.stringify(parsed, null, 2)' in chat_js
    assert 'function formatToolDebugContent(content)' in chat_js
    assert "if (!Array.isArray(content)) return formatDebugJson(content)" in chat_js
    assert "content.map((item, index) => `#${index + 1}\\n${formatDebugJson(item)}`).join('\\n\\n')" in chat_js
    assert "appendToolDebugContent(content, message.content || '')" in chat_js
    assert 'function hasVisibleContent(value)' in chat_js
    assert "if (hasVisibleContent(content)) renderMessageText(el, content)" in chat_js


def test_assistant_tool_calls_are_not_rendered_as_chat_messages(tmp_path):
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    assert 'function shouldRenderMessage(message)' in chat_js
    assert "if (message.role === 'tool') return true" in chat_js
    assert 'function groupToolMessages(messages)' in chat_js
    assert "if (message.role === 'tool' && previous && previous.role === 'tool')" in chat_js
    assert "previous.content.push(message.content || '')" in chat_js
    assert "grouped.push({ ...message, content: [message.content || ''] })" in chat_js
    assert 'const allMessages = detail.messages || []' in chat_js
    assert 'let visibleMessages = groupToolMessages(allMessages.filter(shouldRenderMessage))' in chat_js
    assert 'groupTaskMessages(visibleMessages)' in chat_js
    assert 'appendDebugJson(content, message.tool_calls)' not in chat_js
    assert "if (Array.isArray(value)) return value.length > 0" in chat_js
    assert "if (typeof value === 'object') return Object.keys(value).length > 0" in chat_js


def test_observations_cache_metrics_split_read_and_write(tmp_path):
    client = _client(tmp_path)
    observations_js = client.get('/static/observations.js').text
    assert 'function formatCacheHitRate(item)' in observations_js
    assert 'return formatPercent(read, input + read + write)' in observations_js
    assert "{ label: '缓存读', value: formatNumber(stats.cache_read_tokens) },\n      { label: '缓存写', value: formatNumber(stats.cache_write_tokens) }" in observations_js
    assert "['时间', '模型', '调起类型', '输入', '输出', '缓存读', '缓存写', '命中率', '归一化', '费用', '延迟(ms)', '操作']" in observations_js
    assert "formatNumber(r.cache_read_tokens),\n          formatNumber(r.cache_write_tokens),\n          formatCacheHitRate(r)" in observations_js
    assert '缓存 Token' not in observations_js


def test_fe_list_numeric_columns_are_right_aligned_and_grouped(tmp_path):
    client = _client(tmp_path)
    guidelines = Path('.harness/framework/guides/10-guidelines-fe.md').read_text(encoding='utf-8')
    css_body = client.get('/static/styles.css').text
    observations_js = client.get('/static/observations.js').text
    sandbox_js = client.get('/static/sandbox.js').text

    assert '数字列的列头名称与数据取值均右对齐，数据取值采用千分位法展示' in guidelines
    assert '.document-table th.document-table__numeric, .document-table td.document-table__numeric { text-align: right; white-space: nowrap; }' in css_body
    assert "return n.toLocaleString()" in observations_js
    assert "function appendNumericHeaderCell(row, label)" in observations_js
    assert "function appendNumericCell(row, value)" in observations_js
    assert "const th = (h === '对话轮数' || h === 'API 调用' || h === '归一化 Token' || h === '费用')" in observations_js
    assert "['输入', '输出', '缓存读', '缓存写', '命中率', '归一化', '费用', '延迟(ms)'].includes(h)" in observations_js
    assert "['压缩前', '压缩后', '节省', '压缩比'].includes(h)" in observations_js
    assert "function openCompressionModal" in observations_js
    assert "openCompressionModal(c)" in observations_js
    assert "压缩前 (Before · 被压缩的原始消息)" in observations_js
    assert "压缩后 (After · 压缩后的摘要消息)" in observations_js
    assert "formatNumber(r.normalized_tokens)" in observations_js
    assert "return n.toLocaleString()" in sandbox_js
    assert "if (['超时(秒)', '最大工具调用', '空闲回收(秒)'].includes(label)) th.className = 'document-table__numeric';" in sandbox_js
    assert "appendNumericCell(tr, r.timeout_seconds == null ? '-' : formatNumber(r.timeout_seconds));" in sandbox_js
    assert "appendNumericCell(tr, r.max_tool_calls == null ? '-' : formatNumber(r.max_tool_calls));" in sandbox_js
    assert "appendNumericCell(tr, isDocker && r.idle_seconds != null ? formatNumber(r.idle_seconds) : '-');" in sandbox_js
    assert "if (label === '耗时(ms)') th.className = 'document-table__numeric';" in sandbox_js
    assert "appendNumericCell(tr, it.duration_ms == null ? '-' : formatNumber(it.duration_ms));" in sandbox_js


def test_platform_list_session_count_is_numeric_column(tmp_path):
    client = _client(tmp_path)
    platforms_js = client.get('/static/platforms.js').text

    assert "function formatNumber(value)" in platforms_js
    assert "return n.toLocaleString()" in platforms_js
    assert "function appendNumericText(parent, tag, content)" in platforms_js
    assert "if (label === '会话数') appendNumericText(header, 'th', label);" in platforms_js
    assert "appendNumericText(row, 'td', formatNumber(platform.session_count));" in platforms_js


def test_chat_task_card_interaction_present(tmp_path):
    """T6/T7: chat.js exposes task card validation, action handler allowlist,
    and task-card CSS classes for the inline interactive lifecycle card."""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    css = client.get('/static/styles.css').text

    # validateTaskCard + groupTaskMessages exposed in namespace
    assert 'function validateTaskCard' in chat_js
    assert 'function groupTaskMessages' in chat_js
    assert 'validateTaskCard' in chat_js[chat_js.index('global.NAGENT.chat = '):]
    assert 'groupTaskMessages' in chat_js[chat_js.index('global.NAGENT.chat = '):]

    # constants
    assert 'TASK_CARD_SCHEMA_VERSION' in chat_js
    assert "TASK_CARD_KIND = 'task_lifecycle'" in chat_js or 'TASK_CARD_KIND = "task_lifecycle"' in chat_js
    assert 'TASK_CARD_STATUSES' in chat_js
    assert 'TASK_ACTION_LABELS' in chat_js
    # explicit handler allowlist (not dynamic api[action] indexing)
    assert 'TASK_CARD_ACTION_HANDLERS' in chat_js
    assert 'function resolveTaskCardStates' in chat_js
    assert 'function buildTaskCardElement' in chat_js
    assert 'function handleTaskCardAction' in chat_js

    # CSS classes for task card
    for cls in ('.task-card', '.task-card__body', '.task-card__meta', '.task-card__summary',
                '.task-card__actions', '.task-card__label', '.task-card__textarea',
                '.task-card__btn', '.task-card__feedback', '.task-card__stale', '.task-card__unavailable'):
        assert cls in css, f"styles.css missing {cls}"

    # management-api.js exposes task.revise
    api_js = client.get('/static/management-api.js').text
    assert 'revise' in api_js
    assert 'task.get' not in api_js or '.get(' in api_js  # api.task.get exists


def test_current_session_refresh_renders_persisted_messages(tmp_path):
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    refresh_start = chat_js.index('async function refreshCurrentSession()')
    refresh_end = chat_js.index('async function send()', refresh_start)
    refresh_body = chat_js[refresh_start:refresh_end]
    # refreshCurrentSession delegates rendering to applySessionDetail
    assert 'applySessionDetail(detail' in refresh_body
    apply_start = chat_js.index('async function applySessionDetail(detail, options)')
    apply_end = chat_js.index('async function loadToolCalls()', apply_start)
    apply_body = chat_js[apply_start:apply_end]
    assert 'renderSessionMessages(detail, { partial: options.partialMessages === true })' in apply_body


def test_chat_auto_refresh_controller_present(tmp_path):
    """Chat 激活态自动刷新：控制器存在、复合版本检测、无 WebSocket、无 __local__ 哨兵、
    session_not_found 按 error.message 识别（fetchJson 不保留 HTTP status）。"""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    assert 'AUTO_REFRESH_INTERVAL_MS = 4000' in chat_js
    assert 'function startAutoRefresh' in chat_js
    assert 'function stopAutoRefresh' in chat_js
    assert 'function autoRefreshTick' in chat_js
    assert 'function messageVersionOf' in chat_js
    assert 'async function applySessionDetail' in chat_js
    assert 'function advanceVersionAfterPersistedAppend' in chat_js
    # 轮询而非 WebSocket
    assert 'WebSocket' not in chat_js
    # 禁用本地哨兵冒充服务端版本
    assert '__local__' not in chat_js
    # session_not_found 必须用 error.message（fetchJson 抛 new Error(code)，无 status）
    assert 'error.status' not in chat_js
    assert "e.message === 'session_not_found'" in chat_js


def test_chat_builtin_memory_is_disabled_by_default(tmp_path):
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    render_start = chat_js.index('function renderExternalMemoryUI()')
    render_end = chat_js.index('function getExternalMemoryEnabled()', render_start)
    render_body = chat_js[render_start:render_end]
    getter_start = chat_js.index('function getExternalMemoryEnabled()')
    getter_end = chat_js.index('function init()', getter_start)
    getter_body = chat_js[getter_start:getter_end]

    # 描述文案：未锁定提示默认关闭+互斥+锁定语义；锁定后提示已锁定
    assert '文件记忆最多选择 1 个' in render_body
    assert '首轮发送后锁定' in render_body
    assert '此会话的记忆已锁定' in render_body
    # 药丸默认不激活：active 状态由 useSessionConfig && enabledProviders.includes 决定，
    # 未操作时 useSessionConfig=false，药丸不带 active class
    assert 'const isActive = useSessionConfig && enabledProviders.includes(p.name)' in render_body
    assert 'if (isActive) pill.classList.add(\'active\')' in render_body
    # 锁定时药丸禁用
    assert 'pill.disabled = locked' in render_body
    assert "pill.dataset.slot = p.slot" in render_body
    assert 'draftExternalMemoryConfig' in chat_js
    assert 'if (!currentSessionId) return' not in render_body
    # multi-project slot 互斥：激活时取消其他同 slot 药丸
    assert "nextActive && pill.dataset.slot === 'multi-project'" in render_body
    assert "other !== pill && other.classList.contains('active') && other.dataset.slot === 'multi-project'" in render_body
    # active 状态不直接取 p.enabled_global（仅用于可见性过滤）
    assert 'pill.classList.add(\'active\')' in render_body
    assert "const config = currentSessionId ? sessionExternalMemoryConfig[currentSessionId] : draftExternalMemoryConfig" in getter_body
    assert "if (!config?.modified) return []" in getter_body
    assert 'function applySessionExternalMemoryState(detail)' in chat_js


def test_chat_external_memory_draft_selection_is_carried_into_new_session(tmp_path):
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    ensure_start = chat_js.index('async function ensureSession()')
    # ensureSession 之后紧跟 sessionHasBrowserTool（原 newSession 已作为死代码移除）
    ensure_end = chat_js.index('function sessionHasBrowserTool(', ensure_start)
    ensure_body = chat_js[ensure_start:ensure_end]
    render_start = chat_js.index('function renderExternalMemoryUI()')
    render_end = chat_js.index('function getExternalMemoryEnabled()', render_start)
    render_body = chat_js[render_start:render_end]

    assert 'draftExternalMemoryConfig?.modified === true' in ensure_body
    assert 'sessionExternalMemoryConfig[id]' in ensure_body
    assert 'externalMemoryTouched = true' in ensure_body
    assert 'draftExternalMemoryConfig = nextConfig' in render_body


def test_chat_disabled_external_memory_is_not_shown_as_pills(tmp_path):
    """停用状态的外部记忆不会在记忆药丸行展示。"""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    render_start = chat_js.index('function renderExternalMemoryUI()')
    render_end = chat_js.index('function getExternalMemoryEnabled()', render_start)
    render_body = chat_js[render_start:render_end]

    # 验证过滤逻辑存在：builtin 始终显示，项目记忆仅在全局启用或会话已选中时显示
    assert "p.name !== 'builtin' && !p.enabled_global && !enabledProviders.includes(p.name)" in render_body
    # 验证过滤在创建药丸之前执行
    filter_idx = render_body.index('p.name !== ' + "'builtin'")
    create_pill_idx = render_body.index("const pill = document.createElement('button')")
    assert filter_idx < create_pill_idx


def test_chat_deleted_external_memory_uses_legacy_slot_inference(tmp_path):
    """旧会话无 slot 快照时，已删除 provider 仍按历史类型分组展示。"""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    infer_start = chat_js.index('function inferPhantomExternalMemorySlot')
    infer_end = chat_js.index('function renderExternalMemoryUI()', infer_start)
    infer_body = chat_js[infer_start:infer_end]
    render_start = chat_js.index('function renderExternalMemoryUI()')
    render_end = chat_js.index('function getExternalMemoryEnabled()', render_start)
    render_body = chat_js[render_start:render_end]

    assert 'sessionSlots && sessionSlots[name]' in infer_body
    assert "/^external_memory_\\d+$/.test(name)" in infer_body
    assert "/^project_memory_\\d+$/.test(name)" in infer_body
    assert "return 'multi-project'" in infer_body
    assert "const externalQueryPrefixes = ['mem0', 'holographic', 'honcho']" in infer_body
    assert "name === prefix || name.startsWith(prefix + '-') || name.startsWith(prefix + '_')" in infer_body
    assert "return 'external-query'" in infer_body
    assert "return 'removed'" in infer_body
    assert 'slot: inferPhantomExternalMemorySlot(name, sessionSlots)' in render_body


def test_chat_memory_uses_toolbar_popover_grouped_picker(tmp_path):
    """记忆入口位于 composer 工具栏；点击"记忆"按钮弹出 Popover，
    Popover 内按系统/文件/检索/已移除分组选择。"""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    css = client.get('/static/styles.css').text

    # 折叠/展开机制已移除
    assert 'externalMemoryExpanded' not in chat_js
    assert 'function toggleExternalMemory()' not in chat_js
    assert "chat-external-memory__header" not in chat_js
    assert "chat-external-memory__content--collapsed" not in chat_js
    assert "externalMemoryExpanded ? '▼' : '▲'" not in chat_js

    # 触发按钮保留图标样式，使用 DOM API 创建 SVG，避免 innerHTML
    assert "function createMemoryTriggerIcon()" in chat_js
    assert "document.createElementNS('http://www.w3.org/2000/svg'" in chat_js
    assert "class: 'chat-memory-trigger__icon'" in chat_js
    assert "triggerLabel.className = 'chat-memory-trigger__label'" in chat_js
    assert "triggerLabel.textContent = '记忆'" in chat_js
    assert "trigger.append(createMemoryTriggerIcon(), triggerLabel)" in chat_js
    assert "trigger.textContent = '记忆'" not in chat_js
    assert "title.textContent = '外部记忆'" not in chat_js

    # 工具栏按钮 + Popover 结构
    assert "const composerBar = document.querySelector('.chat-composer__bar')" in chat_js
    assert 'composerBar.insertBefore(emContainer, sendBtn)' in chat_js
    assert "bar.className = 'chat-memory-bar'" in chat_js
    assert "trigger.className = 'chat-memory-trigger'" in chat_js
    assert "popover.className = 'chat-memory-popover'" in chat_js
    assert "pill.className = 'chat-memory-option'" in chat_js
    assert "memoryPopoverOpen = !memoryPopoverOpen" in chat_js
    assert "document.addEventListener('click', handleMemoryDocumentClick)" in chat_js

    # Popover 分组恢复：系统 / 文件 / 检索 / 已移除
    assert "const GROUP_ORDER = ['builtin', 'multi-project', 'external-query', 'removed']" in chat_js
    assert "'builtin': '系统'" in chat_js
    assert "'multi-project': '文件'" in chat_js
    assert "'external-query': '检索'" in chat_js
    assert "'removed': '已移除'" in chat_js
    assert "group.className = 'chat-memory-popover__group'" in chat_js
    assert "groupTitle.className = 'chat-memory-popover__group-title'" in chat_js

    # CSS：trigger + popover + option active 主色
    assert '.chat-memory-bar' in css
    assert '.chat-memory-trigger' in css
    assert '.chat-memory-trigger__icon' in css
    assert '.chat-memory-trigger__label' in css
    assert '.chat-memory-popover' in css
    assert '.chat-memory-popover__group' in css
    assert '.chat-memory-popover__group-title' in css
    assert '.chat-memory-option' in css
    assert 'border-radius: 999px' in css
    assert '.chat-memory-option.active' in css
    assert 'var(--color-primary)' in css
    assert 'var(--color-on-primary)' in css

    # 旧折叠 CSS 已移除
    assert '.chat-external-memory__header' not in css
    assert '.chat-external-memory__content--collapsed' not in css
    assert '.chat-external-memory__checkboxes' not in css


def test_chat_settings_debug_popover_present(tmp_path):
    """PRD 03-prd-specs: 输入框下边缘新增设置按钮(齿轮)，弹出与记忆一致的 popover，
    含工具调试/任务状态两个 pill，默认任务状态选中、工具调试未选中并隐藏工具调用卡片。"""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    css = client.get('/static/styles.css').text

    # 设置弹框状态 + 渲染/显隐函数
    assert 'settingsPopoverOpen' in chat_js
    assert 'function renderSettingsUI' in chat_js
    assert 'function createSettingsTriggerIcon' in chat_js
    assert 'function handleSettingsDocumentClick' in chat_js
    assert 'function applyDebugVisibility' in chat_js
    assert 'function loadDebugSettings' in chat_js
    # 默认值：任务状态选中、对话压缩选中、工具调试未选中
    assert 'task: true, compression: true, tool: false' in chat_js
    # pill 标签 + 分组标题
    assert "'任务状态'" in chat_js
    assert "'工具调试'" in chat_js
    assert "'调试'" in chat_js
    # 持久化 localStorage（按会话分桶，每会话独立；spec: 设置只针对一个会话生效）
    assert "'nagent.chat.debug'" in chat_js
    assert 'localStorage' in chat_js
    # 按会话模型：会话映射 + 空态 draft + 上下文读写函数
    assert 'sessionDebugSettings' in chat_js
    assert 'draftDebugSettings' in chat_js
    assert 'function getDebugSettings' in chat_js
    assert 'function setDebugSettings' in chat_js
    # 复用记忆 class（不另立 trigger/popover 样式，与记忆弹框一致）
    assert "trigger.className = 'chat-memory-trigger'" in chat_js
    assert "popover.className = 'chat-memory-popover'" in chat_js
    # 设置容器注入 composer bar：紧随记忆之后、发送按钮之前
    assert "settingsContainer.id = 'chat-settings'" in chat_js
    assert "settingsContainer.className = 'chat-settings'" in chat_js
    assert 'composerBar.insertBefore(settingsContainer, sendBtn)' in chat_js
    # 显隐联动：data-debug-kind 标记 + 容器 hide class
    assert 'debugKind' in chat_js
    assert 'chat-debug--hide-tool' in chat_js
    assert 'chat-debug--hide-task' in chat_js
    # CSS：定位容器 + hide 规则（按 data-debug-kind）
    assert '.chat-settings {' in css
    assert 'chat-debug--hide-tool' in css
    assert 'chat-debug--hide-task' in css
    assert '[data-debug-kind="tool"]' in css
    assert '[data-debug-kind="task"]' in css
    # 互斥：记忆与设置弹框同一时刻只能开一个（capture 阶段拦截，不改动记忆弹框代码）
    assert 'closeMemoryPopover' in chat_js
    assert 'closeSettingsPopover' in chat_js
    assert 'handlePopoverMutualExclusion' in chat_js
    assert "target.closest('#chat-settings')" in chat_js
    assert "target.closest('#chat-external-memory')" in chat_js
    assert "addEventListener('click', handlePopoverMutualExclusion, true)" in chat_js
    # 安全渲染
    assert 'innerHTML =' not in chat_js


def test_chat_session_column_width_stays_fixed_when_debug_toggles(tmp_path):
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    assert 'grid-template-columns: 280px minmax(0, 2fr) 280px' in css
    assert 'grid-template-columns: 280px minmax(0, 1fr)' in css


def test_chat_messages_have_visible_top_gap(tmp_path):
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    rules = _css_rule_bodies(css, '.chat-stack__messages')
    assert rules and 'padding: 20px 16px 10px' in rules[0]


def test_chat_side_panel_empty_hints_use_auxiliary_font_size(tmp_path):
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    for selector in ('#chat-artifact-list', '#chat-run-detail'):
        rules = _css_rule_bodies(css, selector)
        assert rules and 'font-size: var(--font-size-sm)' in rules[0]


def test_shared_state_classes_use_auxiliary_font_size(tmp_path):
    """空态/加载/错误为辅助文字，共享类必须显式声明辅助字号 token，
    禁止依赖 body 继承（浏览器默认 16px，相对 12-13px 面板正文偏大）。"""
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    for selector in ('.empty-state', '.loading-state', '.error-state'):
        rules = _css_rule_bodies(css, selector)
        assert rules, f'缺少共享状态类 {selector} 规则'
        assert 'font-size: var(--font-size-sm)' in rules[0], (
            f'{selector} 必须显式使用辅助字号 token，不得依赖 body 继承'
        )
        assert '16px' not in rules[0]


def test_run_detail_feedback_auxiliary_text_uses_font_size_token(tmp_path):
    """Run 详情评估反馈的分组标签与状态文字为辅助文字，字号必须在类上
    显式声明 token，禁止依赖 body 继承（P094 同类问题防回归）。"""
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    for selector in ('.run-detail__feedback-label', '.run-detail__feedback-status'):
        rules = _css_rule_bodies(css, selector)
        assert rules, f'缺少辅助文字类 {selector} 规则'
        assert 'font-size: var(--font-size-sm)' in rules[0], (
            f'{selector} 必须显式使用辅助字号 token，不得依赖 body 继承'
        )


def test_static_assets_use_safe_text_rendering(tmp_path):
    client = _client(tmp_path)
    for path in ('/static/chat.js', '/static/sessions.js', '/static/tools.js',
                 '/static/models.js', '/static/health.js', '/static/summary.js', '/static/scheduled-tasks.js',
                 '/static/scheduled-tasks-observations.js',
                 '/static/skills.js', '/static/knowledge.js', '/static/plugin.js', '/static/external-memory.js',
                 '/static/topnav.js', '/static/tasks-observations.js'):
        body = client.get(path).text
        assert 'innerHTML =' not in body, f"{path} contains innerHTML assignment"
        assert 'insertAdjacentHTML' not in body, f"{path} uses insertAdjacentHTML"
        assert '.textContent' in body, f"{path} lacks textContent rendering"


def test_dashboard_uses_shared_modal_instead_of_native_alert():
    """Dashboard feedback must use NAGENT.modal.alert for consistent styling."""
    for path in STATIC_DIR.glob('*.js'):
        if path.name == 'management-ui.js':
            continue  # This module owns the shared modal.alert implementation.
        body = path.read_text()
        assert not re.search(r'(?<![.\w])alert\s*\(', body), f"{path.name} uses native alert"
        assert 'window.alert' not in body, f"{path.name} uses window.alert"
        assert 'globalThis.alert' not in body, f"{path.name} uses globalThis.alert"


def test_static_pages_use_shared_modal_instead_of_native_confirm():
    """tasks.js / artifacts.js 的确认交互必须走 NAGENT.modal.confirm，禁止回退原生 confirm
    （原生 confirm 样式不一致且在部分宿主中被拦截）。"""
    for name in ('tasks.js', 'artifacts.js'):
        body = (STATIC_DIR / name).read_text()
        assert not re.search(r'(?<![.\w])confirm\s*\(', body), f"{name} uses native confirm"
        assert 'window.confirm' not in body, f"{name} uses window.confirm"
        assert 'global.confirm' not in body, f"{name} uses global.confirm"
        if name == 'tasks.js':
            assert 'modal.confirm(' in body, "tasks.js must use NAGENT.modal.confirm"
        else:
            assert 'getModal().confirm(' in body, "artifacts.js must use NAGENT.modal.confirm via getModal"


def test_detail_modals_do_not_close_on_backdrop_click():
    """详情 Modal 不做 backdrop click 关闭（项目约定，evaluation.js mountDetailModal
    注释书面化），仅保留 .modal-close（头部 ×）路径；表单类 Modal（providers-form /
    来源筛选）按约定保留 backdrop click 关闭，故各文件剩余监听数即表单 Modal 数。"""
    expected_backdrop_close_counts = {
        'observations.js': 0,
        'sandbox.js': 0,
        'knowledge.js': 1,                  # knowledge-kb-modal 编辑表单
        'platforms.js': 0,
        'tools.js': 0,
        'artifacts.js': 1,                  # artifacts-export-modal 导出表单
        'skills.js': 1,                     # skill-form-modal 编辑表单
        'external-memory.js': 0,
        'external-memory-providers.js': 1,  # provider 编辑表单
        'sessions.js': 1,                   # sessions-source-filter-modal 筛选表单
        'plugin.js': 0,
    }
    for name, expected in expected_backdrop_close_counts.items():
        body = (STATIC_DIR / name).read_text()
        count = body.count("backdrop.addEventListener('click'")
        assert count == expected, (
            f"{name} backdrop click 关闭监听数应为 {expected}（详情 Modal 禁止 backdrop "
            f"click 关闭，仅表单 Modal 保留），实际 {count}"
        )


def test_modal_bottom_close_button_forbidden():
    """Modal 底部禁用「关闭」按钮（项目 FE 规范）：右上角 .modal-close（×）与全局
    ESC（management-navigation.js closeTopModal）已覆盖全部关闭路径，底部「关闭」
    与之重复。底部动作区只保留业务动作；表单取消语义用「取消」标签。
    静态扫描：禁止以按钮文案（非 aria-label）形式创建「关闭」。"""
    forbidden_patterns = (
        "actionButton('关闭'",      # evaluation.js
        "button('关闭'",            # sandbox/knowledge/external-memory*/scheduled-tasks-observations
        "textContent = '关闭'",     # artifacts/platforms/plugin/sessions/host
        "formActions(form, '关闭'", # evaluation.js 详情类 formActions 调用
        "actionsFor(own, '关闭'",   # evaluation-executions.js
    )
    offenders = []
    for path in sorted(STATIC_DIR.glob('*.js')):
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if 'aria-label' in line:
                continue  # 头部 × 的 aria-label「关闭」是合法无障碍标注
            if any(pattern in line for pattern in forbidden_patterns):
                offenders.append(f'{path.name}:{lineno}')
    assert not offenders, (
        'Modal 底部「关闭」按钮违反 FE 规范（关闭统一走头部 × 与全局 ESC），'
        f'违规位置: {", ".join(offenders)}'
    )


def test_row_actions_columns_use_cell_wrapper_not_direct_td():
    """表格操作列必须使用 td.row-actions-cell 内嵌 div.row-actions 结构
    （对齐 external-memory-providers.js:253-257 既有示范），
    禁止 td 直挂 .row-actions。"""
    files = (
        'host.js', 'sessions.js', 'models.js', 'sandbox.js', 'knowledge.js',
        'browser.js', 'scheduled-tasks.js', 'tools.js',
    )
    td_direct = re.compile(
        r"createElement\('td'\)[;\s]+\w+\.className\s*=\s*'row-actions'\s*;",
        re.DOTALL,
    )
    for name in files:
        body = (STATIC_DIR / name).read_text()
        assert not td_direct.search(body), f"{name} 存在 td 直挂 row-actions 的操作列"
        assert "className = 'row-actions-cell'" in body, f"{name} 缺少 row-actions-cell 包装"


def test_dashboard_shared_state_and_time_format_contracts():
    """状态展示复用共享 empty-state / loading-state / error-state；时间展示统一
    UTC+8 格式化（chat.js:263-264 约定：服务端 UTC 存储、展示一律 UTC+8）。"""
    # app.js 模块加载错误复用共享 error-state，module-error 类全仓清理
    app_js = (STATIC_DIR / 'app.js').read_text()
    assert "'module-error'" not in app_js
    assert "'error-state'" in app_js
    # tasks.js 加载失败复用共享 error-state，tasks-error 一次性 CSS 规则删除
    tasks_js = (STATIC_DIR / 'tasks.js').read_text()
    assert "'tasks-error'" not in tasks_js
    css = (STATIC_DIR / 'styles.css').read_text()
    assert '.tasks-error' not in css
    assert '.module-error' not in css
    # sessions.js / browser.js 空态复用共享 empty-state
    sessions_js = (STATIC_DIR / 'sessions.js').read_text()
    assert "empty.className = 'empty-state'" in sessions_js
    browser_js = (STATIC_DIR / 'browser.js').read_text()
    assert "el('div', 'empty-state')" in browser_js
    # platforms.js 详情 Modal 加载/失败态复用共享 loading-state / error-state
    platforms_js = (STATIC_DIR / 'platforms.js').read_text()
    assert "loading.className = 'loading-state'" in platforms_js
    assert "error.className = 'error-state'" in platforms_js
    # external-memory.js 查看 Modal 加载/失败态复用共享 loading-state / error-state
    external_memory_js = (STATIC_DIR / 'external-memory.js').read_text()
    assert "ui.el('div', 'loading-state')" in external_memory_js
    assert "ui.el('div', 'error-state')" in external_memory_js
    # evaluation.js 待复核兼容页：导出入口与人工标注导航挂页头动作区，
    # 队列空时导出按钮渲染为 disabled 占位
    evaluation_js = (STATIC_DIR / 'evaluation.js').read_text()
    review_body = evaluation_js[evaluation_js.index('async function renderReviewQueue'):]
    assert 'evaluationsHeaderActions.appendChild(annotationEntryLink())' in review_body
    assert 'exportPlaceholder.disabled = true' in review_body
    # tools.js / plugin.js 时间展示走 UTC+8 格式化（host.js 同款 East-8 模式）
    tools_js = (STATIC_DIR / 'tools.js').read_text()
    assert 'function formatTime' in tools_js
    assert '8 * 3600 * 1000' in tools_js
    assert 'formatTime(site.last_probed_at)' in tools_js
    assert tools_js.count('modalCloseButton(closeSchemaModal)') == 2
    plugin_js = (STATIC_DIR / 'plugin.js').read_text()
    assert 'function formatTime' in plugin_js
    assert 'formatTime(plugin.last_scanned_at)' in plugin_js


def test_index_html_links_assets(tmp_path):
    client = _client(tmp_path)
    html = client.get('/chat').text
    assets = (
        '/static/styles.css',
        '/static/app.js',
        '/static/management-api.js',
        '/static/management-ui.js',
        '/static/management-navigation.js',
        '/static/summary.js',
        '/static/chat.js',
        '/static/sessions.js',
        '/static/tools.js',
        '/static/models.js',
        '/static/health.js',
        '/static/scheduled-tasks.js',
        '/static/scheduled-tasks-observations.js',
        '/static/skills.js',
        '/static/knowledge.js',
        '/static/plugin.js',
        '/static/external-memory.js',
        '/static/topnav.js',
        '/static/tasks-observations.js',
        '/static/tasks-security.js',
        '/static/favicon.svg',
    )
    for asset in assets:
        assert asset in html, f"index.html missing reference to {asset}"
    for tab in ('对话', '会话', '记忆', '工具', '沙盒', '模型', '其它', '观测', '任务', '平台', '知识', 'MCP', 'Skill', 'Plugin', 'Builtin', '组件'):
        assert tab in html, f"index.html missing menu label {tab}"
    for path in ('/chat', '/sessions', '/memory', '/tools/knowledge', '/tools/mcp', '/tools/skill', '/tools/plugin', '/tools/builtin', '/sandbox', '/models', '/observations/sessions', '/observations/modules', '/platforms', '/scheduled-tasks'):
        assert f'href="{path}"' in html, f"index.html missing nav href {path}"
    assert (
        html.index('href="/sessions"')
        < html.index('href="/memory"')
        < html.index('data-tab-group="tools"')
        < html.index('href="/sandbox"')
        < html.index('href="/models"')
        < html.index('data-tab-group="other"')
        < html.index('href="/platforms"')
        < html.index('data-tab-group="observations"')
    )
    assert (
        html.index('href="/tools/knowledge"')
        < html.index('href="/tools/mcp"')
        < html.index('href="/tools/skill"')
        < html.index('href="/tools/plugin"')
        < html.index('href="/tools/builtin"')
    )
    assert (
        html.index('id="tab-sessions"')
        < html.index('id="tab-memory"')
        < html.index('id="tab-tools-knowledge"')
        < html.index('id="tab-tools-mcp"')
        < html.index('id="tab-tools-skill"')
        < html.index('id="tab-tools-plugin"')
        < html.index('id="tab-tools-builtin"')
        < html.index('id="tab-sandbox"')
    )
    assert html.index('id="tab-chat"') < html.index('id="tab-scheduled-tasks"') < html.index('id="tab-sessions"')


def test_topbar_refactor_introduces_topnav_mount_and_scoped_tab(tmp_path):
    """T4: topbar 重构为三段（标题挂载点 + 顶导挂载点 + 右侧预留区），
    移除 last-update 与品牌占位；新增 #tab-tasks-observations 容器；
    引入 topnav.js / tasks-observations.js（在 app.js 之前）。
    #app-sidebar 链接集合精确回归（概览菜单已移除，/summary 路由保留）。"""
    import re as _re
    client = _client(tmp_path)
    html = client.get('/chat').text
    css = client.get('/static/styles.css').text

    # 1) topbar 含标题挂载点 #topbar-title 与非 nav 的顶导挂载点 div#topnav-mount
    topbar_match = _re.search(r'<header class="topbar">(.*?)</header>', html, _re.DOTALL)
    assert topbar_match, "topbar header not found"
    topbar_html = topbar_match.group(1)
    assert 'id="topbar-title-wrap"' in topbar_html, "topbar missing #topbar-title-wrap"
    assert 'id="topbar-title"' in topbar_html, "topbar missing #topbar-title mount"
    assert '<div id="topnav-mount"' in topbar_html, "topbar missing div#topnav-mount (must be a div, not nav)"
    assert 'class="topbar__reserved"' in topbar_html, "topbar missing .topbar__reserved"
    # 静态 HTML 内不预嵌 <nav class="topnav">；nav 由 topnav.js 运行时挂载
    assert 'class="topnav"' not in topbar_html, "topbar must not pre-embed topnav nav in static HTML"

    # 2) topbar 内无品牌、#last-update、项目/租户占位文字
    assert 'last-update' not in topbar_html, "topbar must not contain last-update"
    assert 'sidebar__brand' not in topbar_html, "topbar must not contain brand"
    for placeholder in ('租户', '项目', 'workspace', 'tenant'):
        assert placeholder not in topbar_html, f"topbar must not contain placeholder text {placeholder}"

    # 3) 新增 <div class="tab-content" id="tab-tasks-observations">
    assert '<div class="tab-content" id="tab-tasks-observations">' in html, \
        "missing #tab-tasks-observations scoped tab container"

    # 4) 引入 topnav.js / tasks-observations.js，均在 app.js 之前；管理基础脚本在它们之前
    assert '/static/topnav.js' in html, "index.html missing topnav.js script"
    assert '/static/tasks-observations.js' in html, "index.html missing tasks-observations.js script"
    assert html.index('/static/topnav.js') < html.index('/static/app.js'), \
        "topnav.js must load before app.js"
    assert html.index('/static/tasks-observations.js') < html.index('/static/app.js'), \
        "tasks-observations.js must load before app.js"
    # 基础 API/UI/navigation 在依赖模块前
    assert html.index('/static/management-ui.js') < html.index('/static/topnav.js'), \
        "management-ui.js must load before topnav.js"
    assert html.index('/static/management-api.js') < html.index('/static/topnav.js'), \
        "management-api.js must load before topnav.js"
    assert html.index('/static/management-navigation.js') < html.index('/static/topnav.js'), \
        "management-navigation.js must load before topnav.js"
    assert html.index('/static/management-ui.js') < html.index('/static/tasks-observations.js'), \
        "management-ui.js must load before tasks-observations.js"
    assert html.index('/static/management-api.js') < html.index('/static/tasks-observations.js'), \
        "management-api.js must load before tasks-observations.js"
    assert html.index('/static/management-navigation.js') < html.index('/static/tasks-observations.js'), \
        "management-navigation.js must load before tasks-observations.js"

    # 5) #app-sidebar 链接集合精确回归（概览菜单已从左导移除，域名默认页与 /summary 路由保留）
    sidebar_match = _re.search(r'<aside[^>]*id="app-sidebar"[^>]*>(.*?)</aside>', html, _re.DOTALL)
    assert sidebar_match, "sidebar not found"
    sidebar_html = sidebar_match.group(1)
    expected_data_tabs = [
        'chat', 'sessions', 'scheduled-tasks', 'tasks', 'memory',
        'tools', 'tools-knowledge', 'tools-mcp', 'tools-skill', 'tools-plugin', 'tools-builtin',
        'executors', 'sandbox', 'executors-host', 'browser', 'models', 'other', 'artifacts', 'platforms',
        'observations', 'observations-sessions', 'observations-modules', 'observations-otel', 'evaluations', 'evaluations-overview', 'evaluations-evaluators', 'evaluations-datasets', 'evaluations-experiments', 'evaluations-results', 'evaluations-annotations',
        'security',
        'security-overview', 'security-sessions', 'security-memory', 'security-sandbox',
    ]
    expected_hrefs = [
        '/chat', '/sessions', '/scheduled-tasks', '/tasks', '/memory',
        '/tools/knowledge', '/tools/mcp', '/tools/skill', '/tools/plugin', '/tools/builtin',
        '/sandbox', '/executors/host', '/browser', '/models', '/artifacts', '/platforms',
        '/observations/sessions', '/observations/modules', '/observations/otel', '/evaluations', '/evaluations/capabilities', '/evaluations/datasets', '/evaluations/executions', '/evaluations/session-scores', '/evaluations/annotations',
        '/security',
        '/security/sessions', '/security/memory', '/security/sandbox',
    ]
    sidebar_data_tabs = _re.findall(r'data-tab="([^"]*)"', sidebar_html)
    assert sidebar_data_tabs == expected_data_tabs, f"sidebar data-tab set changed: {sidebar_data_tabs}"
    sidebar_hrefs = _re.findall(r'href="([^"]*)"', sidebar_html)
    assert sidebar_hrefs == expected_hrefs, f"sidebar href set changed: {sidebar_hrefs}"

    # 左导分隔符契约：对话|会话、任务|记忆、其它|观测 共三处 .sidebar__divider，
    # 分别落在对应菜单项之间。
    divider_positions = [m.start() for m in _re.finditer(r'class="sidebar__divider"', sidebar_html)]
    assert len(divider_positions) == 3, \
        f"sidebar must have exactly 3 dividers (got {len(divider_positions)})"
    assert sidebar_html.index('href="/chat"') < divider_positions[0] < sidebar_html.index('href="/sessions"'), \
        "first divider must sit between 对话 and 会话"
    assert sidebar_html.index('href="/tasks"') < divider_positions[1] < sidebar_html.index('href="/memory"'), \
        "second divider must sit between 任务 and 记忆"
    assert sidebar_html.index('href="/platforms"') < divider_positions[2] < sidebar_html.index('data-tab-group="observations"'), \
        "third divider must sit between 其它 and 观测"
    # 其它 父项收纳制品/平台：制品保持 probe-gated hidden 默认态
    other_group_match = _re.search(r'<div class="sidebar__group" data-tab-group="other">(.*?)</div>\s*</div>', sidebar_html, _re.DOTALL)
    assert other_group_match, "其它 sidebar group not found"
    other_group_html = other_group_match.group(1)
    assert 'data-submenu-of="other"' in other_group_html, "其它 submenu missing"
    artifacts_child = _re.search(r'<a class="sidebar__item sidebar__item--child"[^>]*data-tab="artifacts"[^>]*>', other_group_html)
    assert artifacts_child, "artifacts must be a child item under 其它"
    assert 'hidden' in artifacts_child.group(0), "artifacts child nav must stay hidden by default"
    assert _re.search(r'<a class="sidebar__item sidebar__item--child"[^>]*data-tab="platforms"', other_group_html), \
        "platforms must be a child item under 其它"

    # 6) styles.css 含 .topnav__item--active（无 border-bottom/底边条）、.topnav__scroll、.topbar__reserved
    assert '.topnav__item--active' in css, "styles.css missing .topnav__item--active"
    active_rule_match = _re.search(r'\.topnav__item--active\s*\{([^}]*)\}', css)
    assert active_rule_match, "styles.css missing .topnav__item--active rule block"
    active_rule = active_rule_match.group(1)
    assert 'border-bottom' not in active_rule, ".topnav__item--active must not have border-bottom"
    assert 'color: var(--color-primary-strong)' in active_rule, \
        ".topnav__item--active must use --color-primary-strong"
    assert 'font-weight: 600' in active_rule, \
        ".topnav__item--active must have font-weight: 600"
    assert '.topnav__scroll' in css, "styles.css missing .topnav__scroll"
    assert '.topbar__reserved' in css, "styles.css missing .topbar__reserved"
    assert '#topbar-title-wrap { display: flex; align-items: center; min-width: 0; padding-left: 10px; }' in css, \
        "topbar title must align with topnav item text"

    # 7) topnav.js / tasks-observations.js 静态资源可访问（不 404）
    for asset in ('/static/topnav.js', '/static/tasks-observations.js'):
        res = client.get(asset)
        assert res.status_code == 200, f"{asset} not served"
    # tasks-observations.js stub 暴露 NAGENT.tasksObservations 占位（init/refresh）
    to_body = client.get('/static/tasks-observations.js').text
    assert 'tasksObservations' in to_body, "tasks-observations.js must expose tasksObservations namespace"
    assert 'init' in to_body and 'refresh' in to_body
    assert 'innerHTML' not in to_body


def test_tasks_security_static_assets_and_wiring(tmp_path):
    """T7: tasks-security.js 资产可达、容器唯一、脚本顺序、源码安全。"""
    client = _client(tmp_path)
    # Asset served.
    res = client.get('/static/tasks-security.js')
    assert res.status_code == 200, "tasks-security.js not served"
    ts_body = res.text
    sec_body = client.get('/static/security.js').text
    html = client.get('/chat').text

    # Container present exactly once.
    assert html.count('id="tab-tasks-security"') == 1, "tab-tasks-security must appear once"

    # Script order: security.js -> tasks-security.js -> app.js (renderers ready
    # before the page module, page module before app boot).
    assert html.index('/static/security.js') < html.index('/static/tasks-security.js'), \
        "security.js must load before tasks-security.js"
    assert html.index('/static/tasks-security.js') < html.index('/static/app.js'), \
        "tasks-security.js must load before app.js"

    # Module exposes the lifecycle surface.
    assert 'tasksSecurity' in ts_body, "tasks-security.js must expose tasksSecurity namespace"
    assert 'init' in ts_body and 'refresh' in ts_body and 'deactivate' in ts_body

    # Source safety: no unsafe DOM sinks (assignment/call), textContent present.
    for body in (ts_body, sec_body):
        assert 'innerHTML =' not in body, "innerHTML assignment forbidden"
        assert '.insertAdjacentHTML(' not in body, "insertAdjacentHTML forbidden"
        assert 'textContent' in body, "textContent must be used for safe rendering"
    node = shutil.which('node')
    if node is not None:
        for js_file in ('tasks-security.js', 'security.js'):
            result = subprocess.run(
                [node, '--check', str(STATIC_DIR / js_file)],
                capture_output=True, text=True, check=False,
            )
            assert result.returncode == 0, f"{js_file} node --check failed: {result.stderr}"


def test_management_ui_exports_el_helper(tmp_path):
    client = _client(tmp_path)
    body = client.get('/static/management-ui.js').text
    assert 'el,' in body or 'el }' in body or 'el:' in body
    assert 'createElement' in body


def test_modal_locks_background_scroll_and_traps_focus(tmp_path):
    """Modal open must lock body scroll (overflow:hidden via body.modal-open)
    and trap Tab focus within the topmost modal."""
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    assert 'body.modal-open' in css
    assert 'overflow: hidden' in css

    js = client.get('/static/management-ui.js').text
    # body class synced via MutationObserver on document.body
    assert 'MutationObserver' in js
    assert 'modal-open' in js
    assert 'openModalBackdrops' in js or "querySelectorAll('.modal-backdrop')" in js
    # Tab key focus trap
    assert "event.key !== 'Tab'" in js
    assert 'focusableElements' in js
    assert 'focusTopModal' in js


def test_skills_js_present_and_safe(tmp_path):
    client = _client(tmp_path)
    res = client.get('/static/skills.js')
    assert res.status_code == 200
    body = res.text
    assert '/chat/skills' in body or 'listSkills' in body
    assert 'innerHTML =' not in body
    assert '.textContent' in body


def test_skills_js_only_uses_documented_ui_helpers(tmp_path):
    client = _client(tmp_path)
    ui_body = client.get('/static/management-ui.js').text
    skills_body = client.get('/static/skills.js').text
    import re
    used = set(re.findall(r"\bui\.([A-Za-z_][A-Za-z0-9_]*)", skills_body))
    documented = {
        'byId', 'clear', 'appendText', 'appendBadge', 'renderJson',
        'renderEmpty', 'renderLoading', 'renderError', 'el',
    }
    missing = used - documented
    assert not missing, f"skills.js uses undocumented ui helpers: {missing}"
    for name in used:
        assert name in ui_body, f"ui.{name} referenced but not defined in management-ui.js"


def test_index_links_skills_module(tmp_path):
    client = _client(tmp_path)
    html = client.get('/chat').text
    assert 'skills.js' in html
    assert 'tab-tools-skill' in html
    assert 'href="/tools/skill"' in html


def test_skills_static_served(tmp_path):
    client = _client(tmp_path)
    api_js = client.get('/static/management-api.js').text
    for fn in ('listSkills', 'getSkill', 'setSkillEnabled', 'refreshSkills'):
        assert fn in api_js
    nav_js = client.get('/static/management-navigation.js').text
    assert "tab: 'tools-skill'" in nav_js
    assert "'/tools/skill'" in nav_js


def test_tools_submenu_nav(tmp_path):
    client = _client(tmp_path)
    nav_js = client.get('/static/management-navigation.js').text
    css = client.get('/static/styles.css').text
    assert "tab: 'tools'" in nav_js
    assert "parent: true" in nav_js
    assert "children:" in nav_js
    order_keys = ["'tools-knowledge'", "'tools-mcp'", "'tools-skill'", "'tools-plugin'", "'tools-builtin'"]
    last = -1
    for key in order_keys:
        idx = nav_js.index(key)
        assert idx > last, f"order broken at {key}"
        last = idx
    for path in ("'/tools/knowledge'", "'/tools/mcp'", "'/tools/skill'", "'/tools/plugin'", "'/tools/builtin'"):
        assert path in nav_js, f"missing {path}"
    assert "tab: 'tools', path: '/tools'" not in nav_js
    assert "sidebar__item--parent-selected" not in nav_js
    assert "sidebar__item--parent-selected" not in css
    child_active_rule = css[
        css.index(".sidebar__item--child.sidebar__item--active"):
        css.index("/* 收起态：二级菜单浮层弹出，不展开左导 */")
    ]
    assert "border-left-color" not in child_active_rule


def test_collapsed_sidebar_tooltips_cover_every_top_level_item(tmp_path):
    client = _client(tmp_path)
    html = client.get('/chat').text
    nav_js = client.get('/static/management-navigation.js').text
    sidebar_html = re.search(
        r'<aside[^>]*id="app-sidebar"[^>]*>(.*?)</aside>', html, re.DOTALL,
    ).group(1)
    items = re.findall(
        r'<(?:a|button) class="sidebar__item(?: sidebar__item--parent)?"[^>]*>'
        r'.*?<span class="sidebar__item-label">([^<]+)</span>',
        sidebar_html,
        re.DOTALL,
    )
    assert items == [
        '对话', '会话', '定时任务', '任务', '记忆', '工具', '执行器',
        '模型', '其它', '观测', '评估', '安全',
    ]

    tooltip_body = _js_function_body(nav_js, 'applySidebarTooltips')
    assert "'.sidebar__nav > .sidebar__item, .sidebar__nav > .sidebar__group > .sidebar__item--parent'" in tooltip_body
    assert "item.querySelector(':scope > .sidebar__item-label')" in tooltip_body
    assert "item.setAttribute('aria-label', name)" in tooltip_body
    assert "if (expanded) item.removeAttribute('title')" in tooltip_body
    assert "else item.setAttribute('title', name)" in tooltip_body
    expanded_body = _js_function_body(nav_js, 'applySidebarExpanded')
    assert 'applySidebarTooltips(expanded)' in expanded_body


def test_sidebar_dividers_keep_their_height_when_submenus_expand(tmp_path):
    """左导纵向空间不足时，分割线不能被 Flex 布局压缩为零。"""
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    divider_rule = css[
        css.index('.sidebar__divider {'):
        css.index('}', css.index('.sidebar__divider {'))
    ]
    assert 'flex: 0 0 1px' in divider_rule


def test_knowledge_js_present_and_safe(tmp_path):
    client = _client(tmp_path)
    res = client.get('/static/knowledge.js')
    assert res.status_code == 200
    body = res.text
    assert 'NAGENT.knowledge' in body or 'namespace.knowledge' in body
    assert 'listTools' in body
    assert 'listKnowledgeBases' in body
    assert "source_type === 'knowledge'" in body
    assert 'document-table' in body
    assert '知识工具' in body
    assert '知识库管理' in body
    assert '新增' in body
    assert '刷新描述' not in body
    assert "step: '0.01'" in body
    assert 'max: 1' in body
    for field in ('kb_id', 'name', 'description', 'base_type', 'base_url', 'dataset_id', 'api_key', 'default_top_k', 'default_min_score', 'enabled'):
        assert field in body
    assert 'getDependencyHealth' not in body
    assert '/chat/health/dependencies' not in body
    assert 'innerHTML =' not in body
    assert 'insertAdjacentHTML' not in body
    assert '.textContent' in body


def test_knowledge_js_only_uses_documented_ui_helpers(tmp_path):
    client = _client(tmp_path)
    ui_body = client.get('/static/management-ui.js').text
    body = client.get('/static/knowledge.js').text
    import re
    used = set(re.findall(r"\bui\.([A-Za-z_][A-Za-z0-9_]*)", body))
    documented = {'byId', 'clear', 'appendText', 'appendBadge', 'renderJson', 'renderEmpty', 'renderLoading', 'renderError', 'el'}
    assert not (used - documented), f"undocumented: {used - documented}"
    for name in used:
        assert name in ui_body


def test_plugin_js_present_and_safe(tmp_path):
    client = _client(tmp_path)
    res = client.get('/static/plugin.js')
    assert res.status_code == 200
    body = res.text
    assert 'NAGENT.plugin' in body or 'namespace.plugin' in body
    assert 'Plugin' in body
    assert 'innerHTML =' not in body
    assert 'insertAdjacentHTML' not in body
    assert '.textContent' in body


def test_plugin_js_open_detail_calls_api_get_plugin(tmp_path):
    """T13 S1/S2: openDetail(key) must call api.getPlugin(key) to fetch detail,
    not use the cached list row. Must be async and handle fetch failure."""
    client = _client(tmp_path)
    body = client.get('/static/plugin.js').text

    # locate openDetail function body (may be 'async function openDetail(' or 'function openDetail(')
    start = body.index('function openDetail(')
    # back up to include 'async ' prefix if present
    if start >= 6 and body[start - 6:start] == 'async ':
        start = start - 6
    # the function body ends at the next top-level "function " declaration
    end = body.index('function openConfig(', start)
    detail_body = body[start:end]

    # MUST be async so it can await api.getPlugin
    assert detail_body.startswith('async function openDetail(')
    # MUST call api.getPlugin(key) -- not plugins.find
    assert 'api.getPlugin(' in detail_body
    # MUST NOT use list row as detail source (the old behavior)
    assert 'plugins.find' not in detail_body


def test_plugin_js_open_detail_handles_fetch_failure_without_stale_data(tmp_path):
    """T13 S4: when api.getPlugin fails, modal must show safe error and not
    open with stale list-row data."""
    client = _client(tmp_path)
    body = client.get('/static/plugin.js').text

    start = body.index('function openDetail(')
    end = body.index('function openConfig(', start)
    detail_body = body[start:end]

    # try/catch around the fetch
    assert 'try' in detail_body
    assert 'catch' in detail_body
    # On failure: alert via modal.alert (safe error message), then return without
    # opening a modal with stale data
    assert 'modal.alert' in detail_body
    # Must NOT proceed to build the modal from list row on failure: the modal
    # build (ui.el('div', 'modal-backdrop')) should only appear AFTER the
    # successful fetch, inside the try block.
    try_idx = detail_body.index('try')
    backdrop_idx = detail_body.index("ui.el('div', 'modal-backdrop')")
    assert backdrop_idx > try_idx, "modal backdrop must be built after try (only on fetch success)"


def test_plugin_js_detail_modal_renders_four_dependency_sections(tmp_path):
    """T13 S2: modal adds Pip, External, Required Plugins, Warnings four
    read-only sections from dependency_status. Empty category shows None."""
    client = _client(tmp_path)
    body = client.get('/static/plugin.js').text

    # 4 read-only section titles present in plugin.js source
    # (labels rendered via textContent)
    for label in ('Pip', 'External', 'Required Plugins', 'Warnings'):
        assert label in body, f"plugin.js missing detail section label: {label}"

    # Empty category displays 'None'
    assert "'None'" in body or '"None"' in body or '`None`' in body

    # Reads dependency_status fields: pip / external / requires_plugins / warnings
    assert 'dependency_status' in body
    assert 'pip' in body
    assert 'external' in body
    assert 'requires_plugins' in body
    assert 'warnings' in body


def test_plugin_js_detail_renders_install_strings_as_text_only(tmp_path):
    """T13 S2: install/check/diagnostic/name rendered via textContent / ui.appendText.
    No clickable install action, no command execution, no innerHTML."""
    client = _client(tmp_path)
    body = client.get('/static/plugin.js').text

    # No command execution primitives
    for forbidden in (
        'eval(',
        'new Function(',
        'window.open(',
        'location.href =',
        'document.createElement(\'a\')',
        "document.createElement(\"a\")",
    ):
        assert forbidden not in body, f"plugin.js uses forbidden primitive: {forbidden}"

    # No install-related clickable action label (would indicate install button)
    assert "'安装'" not in body
    assert '"安装"' not in body
    assert "'执行'" not in body
    assert '"执行"' not in body

    # install/check/diagnostic must be rendered via ui.appendText (the project's
    # safe text helper) or direct textContent assignment -- never innerHTML.
    # We already assert no innerHTML above; ensure ui.appendText is used for
    # the detail rendering.
    assert 'ui.appendText' in body


def test_plugin_js_only_uses_documented_ui_helpers(tmp_path):
    """T13 S2: plugin.js must only use ui helpers documented in management-ui.js
    (appendText/el/renderEmpty/renderError etc.), no undocumented helpers."""
    client = _client(tmp_path)
    ui_body = client.get('/static/management-ui.js').text
    body = client.get('/static/plugin.js').text
    import re
    used = set(re.findall(r"\bui\.([A-Za-z_][A-Za-z0-9_]*)", body))
    documented = {
        'byId', 'clear', 'appendText', 'appendBadge', 'renderJson',
        'renderEmpty', 'renderLoading', 'renderError', 'el',
    }
    missing = used - documented
    assert not missing, f"plugin.js uses undocumented ui helpers: {missing}"
    for name in used:
        assert name in ui_body, f"ui.{name} referenced but not defined in management-ui.js"


def test_external_memory_provider_actions_keep_table_cell_layout(tmp_path):
    client = _client(tmp_path)
    memory_js = client.get('/static/external-memory.js').text
    providers_js = client.get('/static/external-memory-providers.js').text
    css_body = client.get('/static/styles.css').text

    assert memory_js.count("actions.className = 'row-actions-cell'") >= 2
    assert memory_js.count("actionGroup.className = 'row-actions row-actions--memory'") >= 2
    assert "actions.className = 'row-actions-cell'" in providers_js
    assert "actionGroup.className = 'row-actions row-actions--memory'" in providers_js
    assert '.row-actions--memory' in css_body
    assert 'min-width: 150px' in css_body


def test_honcho_form_includes_workspace_id(tmp_path):
    client = _client(tmp_path)
    body = client.get('/static/external-memory-providers.js').text
    # honcho 表单应含 workspace_id 字段（v3 API 必需）
    assert "workspace_id" in body
    # honcho 应有独立的 recall_mode select
    assert "recall_mode" in body
    assert "hybrid" in body and "context" in body and "tools" in body
    # honcho 应有 session_strategy select
    assert "session_strategy" in body
    assert "per-session" in body and "persistent" in body
    # honcho 应有 ai_peer_id 字段
    assert "ai_peer_id" in body


def test_retrieval_table_has_recall_mode_column_with_tip(tmp_path):
    client = _client(tmp_path)
    body = client.get('/static/external-memory-providers.js').text
    # 检索记忆列表应有"召回模式"列
    assert '召回模式' in body
    # 列名带 tooltip（复用 panel-title-group / panel-tips 统一样式）
    assert 'panel-tips' in body
    assert 'hybrid' in body and 'context' in body and 'tools' in body
    # 行渲染应调用 recallModeOf
    assert 'recallModeOf' in body


def test_chat_supports_image_upload_paste_and_rendering(tmp_path):
    """S1-S4: Dashboard chat supports image upload, paste, preview, image-only sends,
    list content rendering with img elements, and fetch error handling."""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    html = client.get('/chat').text

    # S1: image upload/paste infrastructure
    assert 'pendingImages' in chat_js
    assert 'FileReader' in chat_js
    assert 'readAsDataURL' in chat_js
    assert "addEventListener('paste'" in chat_js
    assert 'chat-image-input' in chat_js
    assert 'image_url' in chat_js

    # S2: image-only not blocked (old `if (!text) return` replaced)
    assert 'if (!text && !pendingImages.length) return' in chat_js
    assert 'buildChatRequestBody(text, sentImages)' in chat_js
    assert 'const outgoingImages = images || pendingImages' in chat_js

    # S3: list content rendering uses img element, no innerHTML
    assert "document.createElement('img')" in chat_js
    assert 'innerHTML =' not in chat_js

    # S4: fetch checks res.ok and handles non-2xx errors
    assert 'res.ok' in chat_js

    # HTML: composer has image button, hidden file input, preview container
    assert 'id="chat-image-button"' in html
    assert 'id="chat-image-input"' in html
    assert 'id="chat-image-previews"' in html


def test_provider_form_includes_supports_vision_checkbox(tmp_path):
    """S5: Provider form includes supports_vision checkbox."""
    client = _client(tmp_path)
    html = client.get('/models').text
    assert 'id="provider-supports-vision"' in html


def test_models_js_reads_writes_supports_vision(tmp_path):
    """S9: models.js reads/writes supports_vision and shows Vision column."""
    client = _client(tmp_path)
    models_js = client.get('/static/models.js').text
    assert 'provider-supports-vision' in models_js
    assert 'supports_vision' in models_js
    assert 'Vision' in models_js


def test_chat_composer_uses_doubao_style_rounded_container(tmp_path):
    """Chat composer redesigned to Doubao style: rounded container holding
    previews + textarea + icon button bar. Memory mode switcher lives in the toolbar."""
    client = _client(tmp_path)
    html = client.get('/chat').text
    css = client.get('/static/styles.css').text
    chat_js = client.get('/static/chat.js').text

    # HTML: composer wrapped in .chat-composer rounded container
    assert 'class="chat-composer"' in html or 'class="chat-composer ' in html
    assert 'id="chat-composer"' in html
    # Image previews live inside the composer container, above textarea
    composer_start = html.index('id="chat-composer"')
    previews_idx = html.index('id="chat-image-previews"', composer_start)
    textarea_idx = html.index('id="chat-input"', composer_start)
    bar_idx = html.index('chat-composer__bar', composer_start)
    assert previews_idx < textarea_idx < bar_idx

    # HTML: image button is icon button (no text label), send button is icon (no "Send" text)
    assert 'chat-composer__icon-btn' in html
    assert 'chat-composer__send' in html
    assert '<svg' in html
    # Old text labels gone
    assert '>图片<' not in html
    assert '>Send<' not in html

    # CSS: composer has rounded border, focus state
    assert '.chat-composer {' in css or '.chat-composer{' in css
    assert 'border-radius: 18px' in css
    assert '.chat-composer:focus-within' in css
    # CSS: icon buttons are circular
    assert '.chat-composer__icon-btn' in css
    assert '.chat-composer__send' in css
    assert 'border-radius: 50%' in css
    assert '.chat-composer__bar' in css
    assert 'gap: 8px' in css
    # CSS: send button uses primary color (standalone rule, not the combined selector)
    # Find the standalone `.chat-composer__send {` rule (preceded by `}` or start of line)
    import re as _re
    send_matches = list(_re.finditer(r'\.chat-composer__send\s*\{[^}]*\}', css))
    send_rules = [m.group(0) for m in send_matches]
    standalone = [r for r in send_rules if 'var(--color-primary)' in r]
    assert standalone, f"no .chat-composer__send rule with var(--color-primary): {send_rules}"
    assert any('var(--color-on-primary)' in r for r in standalone)
    # CSS: image previews styled as thumbnails with remove button
    assert '.chat-image-preview {' in css or '.chat-image-preview{' in css
    assert '.chat-image-preview__remove' in css
    # CSS: messages have Doubao-style rounded bubbles, images constrained
    assert '.msg img {' in css or '.msg img{' in css
    assert 'max-width' in css
    assert 'border-bottom-right-radius: 4px' in css  # user bubble tail
    assert 'border-bottom-left-radius: 4px' in css   # assistant bubble tail

    # JS: setSending no longer swaps textContent (icon button keeps SVG)
    setSending_start = chat_js.index('function setSending(next)')
    setSending_end = chat_js.index('function setStatusMessage', setSending_start)
    setSending_body = chat_js[setSending_start:setSending_end]
    assert 'textContent' not in setSending_body
    assert 'btn.disabled = next' in setSending_body


def test_chat_message_images_render_after_refresh(tmp_path):
    """Bug fix (PRD 03-prd-specs line 295): user-sent images must remain visible
    after AI replies. renderSessionMessages re-renders all messages from server
    data, including user messages whose content is a list with image_url parts."""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text

    # createMessageElement handles array content with image_url parts
    create_start = chat_js.index('function createMessageElement(message, cardStates, taskDecisions, approvalDecisions)')
    create_end = chat_js.index('function shouldRenderMessage(message)', create_start)
    create_body = chat_js[create_start:create_end]
    assert "Array.isArray(content)" in create_body
    assert "part.type === 'image_url'" in create_body
    assert "part.image_url.url" in create_body
    assert "document.createElement('img')" in create_body
    assert "imgEl.src = part.image_url.url" in create_body

    # 初次加载全量渲染；轮询刷新则按消息 key 局部协调，保留旧节点的展开状态。
    render_start = chat_js.index('function renderSessionMessages(detail, options)')
    render_end = chat_js.index('async function loadSessions()', render_start)
    render_body = chat_js[render_start:render_end]
    assert 'function messageRenderKey(message, index)' in chat_js
    assert 'renderedMessageNodes = new Map()' in chat_js
    assert 'stack.replaceChild(el, existing)' in render_body
    assert 'preserveDetailsState(existing, el)' in render_body
    assert 'detail.messages' in render_body
    assert 'createMessageElement(message, cardStates, taskDecisions, approvalDecisions)' in render_body

    # refreshCurrentSession delegates to applySessionDetail (which calls renderSessionMessages)
    refresh_start = chat_js.index('async function refreshCurrentSession()')
    refresh_end = chat_js.index('async function send()', refresh_start)
    refresh_body = chat_js[refresh_start:refresh_end]
    assert 'applySessionDetail(detail' in refresh_body
    apply_start = chat_js.index('async function applySessionDetail(detail, options)')
    apply_end = chat_js.index('async function loadToolCalls()', apply_start)
    apply_body = chat_js[apply_start:apply_end]
    assert 'renderSessionMessages(detail, { partial: options.partialMessages === true })' in apply_body


def test_chat_js_renders_summary_messages_specially(tmp_path):
    """is_summary 消息渲染为折叠的 details 卡片，标题"对话摘要"，剥离 [CONTEXT SUMMARY]: 前缀后展示正文。"""
    from app.domain.context import CONTEXT_SUMMARY_PREFIX

    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text

    create_start = chat_js.index('function createMessageElement(message, cardStates, taskDecisions, approvalDecisions)')
    create_end = chat_js.index('function shouldRenderMessage(message)', create_start)
    create_body = chat_js[create_start:create_end]
    assert 'message.is_summary' in create_body
    assert 'msg--summary' in create_body
    assert "createElement('details')" in create_body
    assert "createElement('summary')" in create_body
    assert "createElement('pre')" in create_body
    assert '对话压缩' in create_body
    assert CONTEXT_SUMMARY_PREFIX in create_body
    assert 'startsWith(prefix)' in create_body
    assert 'slice(prefix.length)' in create_body


def test_chat_js_keeps_summary_messages_renderable(tmp_path):
    """shouldRenderMessage 对 is_summary 消息直接返回 true，不被普通过滤逻辑排除。"""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text

    should_start = chat_js.index('function shouldRenderMessage(message)')
    should_end = chat_js.index('function groupToolMessages', should_start)
    should_body = chat_js[should_start:should_end]
    assert 'message.is_summary' in should_body
    assert 'return true' in should_body


def test_styles_css_contains_summary_message_styles(tmp_path):
    """styles.css 包含摘要卡片的折叠样式（msg--summary + details/summary/pre，黄底色）。"""
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    assert '.msg--summary' in css
    assert '.msg--summary summary' in css
    assert '.msg--summary pre' in css
    assert '--color-warning-bg' in css


def test_chat_message_hover_reveals_timestamp_feishu_style(tmp_path):
    """消息时间从 created_at 格式化后渲染到气泡下方 footer 右侧，随消息容器 hover 显示。"""
    client = _client(tmp_path)
    chat_js = client.get('/static/chat.js').text
    css = client.get('/static/styles.css').text

    # JS: 时间格式化函数，消费服务端 created_at，分级输出（今天 HH:mm / 昨天 / 月日 / 年月日）
    assert 'function formatMessageTime' in chat_js
    assert 'formatMessageTime(message && message.created_at)' in chat_js
    assert "buildMessageFooter(formatMessageTime(message && message.created_at))" in chat_js
    assert "time.textContent = timeLabel || ''" in chat_js
    assert "el.dataset.time = timeLabel" not in chat_js
    assert "'昨天 '" in chat_js
    assert '86400000' in chat_js
    # 发送用户消息时携带客户端时间戳，Hover 即刻可见（流式结束后由 refresh 用服务端时间覆盖）
    assert "appendMessage('user', userContent, new Date().toISOString())" in chat_js

    # 时间渲染统一 UTC+8（Asia/Shanghai），不依赖浏览器本地时区：
    # - formatMessageTime 与 formatTime 均用 8*3600*1000 偏移 + getUTC* 分量
    # - 工具操作确认卡片 expires_at（服务端 UTC RFC 3339）经 formatTime 转换后展示
    assert '8 * 3600 * 1000' in chat_js
    assert 'function formatTime' in chat_js
    assert 'formatTime(approval.expires_at)' in chat_js

    # CSS: 左侧气泡 footer 时间居左，右侧气泡保持居右；旧气泡顶部伪元素已移除
    assert '.chat-run-footer__time' in css
    time_rules = _css_rule_bodies(css, '.chat-run-footer__time')
    assert time_rules and any('margin-left: 0' in body for body in time_rules)
    right_time_rules = _css_rule_bodies(css, '.chat-turn--right .chat-run-footer__time')
    assert right_time_rules and any('margin-left: auto' in body for body in right_time_rules)
    assert '.chat-turn:hover > .chat-run-footer' in css
    assert 'content: attr(data-time)' not in css
    assert '.msg[data-time]::before' not in css
    assert 'pointer-events: none' in css

    # footer 始终保留最小高度，显隐不改变消息布局
    footer_rules = _css_rule_bodies(css, '.chat-run-footer')
    assert footer_rules and any('min-height: 28px' in body for body in footer_rules)


def test_browser_static_assets_and_wiring(tmp_path):
    """T16: browser.js asset served, container present once, script order, source safety."""
    client = _client(tmp_path)
    # Asset served
    res = client.get('/static/browser.js')
    assert res.status_code == 200, "browser.js not served"
    body = res.text
    html = client.get('/browser').text

    # /browser returns the shell
    assert 'id="app-sidebar"' in html, "/browser must return the shell"

    # Container present exactly once
    assert html.count('id="tab-browser"') == 1, "tab-browser must appear once"

    # Script tag present once, before app.js
    assert html.count('/static/browser.js') == 1, "browser.js script must appear once"
    assert html.index('/static/browser.js') < html.index('/static/app.js'), \
        "browser.js must load before app.js"
    # management base modules before browser.js
    assert html.index('/static/management-ui.js') < html.index('/static/browser.js'), \
        "management-ui.js must load before browser.js"
    assert html.index('/static/management-api.js') < html.index('/static/browser.js'), \
        "management-api.js must load before browser.js"
    assert html.index('/static/management-navigation.js') < html.index('/static/browser.js'), \
        "management-navigation.js must load before browser.js"

    # Module exposes the lifecycle surface
    assert 'NAGENT.browser' in body, "browser.js must expose NAGENT.browser namespace"
    assert 'init' in body and 'refresh' in body and 'deactivate' in body

    # Source safety: no unsafe DOM sinks
    for forbidden in ('innerHTML =', 'innerHTML=', '.insertAdjacentHTML(', 'document.write(', '.outerHTML', 'onclick='):
        assert forbidden not in body, f"browser.js contains {forbidden}"
    assert 'textContent' in body, "textContent must be used for safe rendering"

    # node --check
    node = shutil.which('node')
    if node is not None:
        result = subprocess.run(
            [node, '--check', str(STATIC_DIR / 'browser.js')],
            capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, f"browser.js node --check failed: {result.stderr}"


def test_browser_tab_in_navigation(tmp_path):
    """T16: browser tab config in management-navigation.js."""
    client = _client(tmp_path)
    nav_js = client.get('/static/management-navigation.js').text
    assert "tab: 'browser'" in nav_js, "browser tab not in tabConfig"
    assert "path: '/browser'" in nav_js, "browser path not in tabConfig"
    assert "label: '浏览器'" in nav_js, "browser label not in tabConfig"


def test_browser_api_in_management_api(tmp_path):
    """T16: browser API namespace in management-api.js."""
    client = _client(tmp_path)
    api_js = client.get('/static/management-api.js').text
    assert 'browser' in api_js, "browser namespace missing from management-api.js"
    assert 'listBrowserSessions' in api_js
    assert 'getBrowserSession' in api_js
    assert 'listBrowserActions' in api_js
    assert 'getBrowserTakeoverView' in api_js
    assert 'browserWrite' in api_js
    assert 'X-Browser-Challenge' in api_js, "X-Browser-Challenge header not configured"


def test_browser_lifecycle_in_app_js(tmp_path):
    """T16: browser tab lifecycle in app.js."""
    client = _client(tmp_path)
    app_js = client.get('/static/app.js').text
    assert 'browser: false' in app_js, "browser not in initialized map"
    assert "namespace.browser" in app_js, "browser not in resolveModule"


def test_browser_styles_namespaced(tmp_path):
    """T16: browser styles in styles.css."""
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    for selector in (
        ".browser-shell",
        ".browser-main",
        ".browser-side",
        ".browser-screenshot",
        ".browser-screenshot-stale",
        ".browser-takeover",
        ".browser-controls",
        ".browser-actions",
    ):
        assert selector in css, f"styles.css missing {selector}"


def test_browser_shell_served_at_browser_path(tmp_path):
    """T16: browser list and detail paths return the HTML shell."""
    client = _client(tmp_path)
    for path in ('/browser', '/browser/session'):
        res = client.get(path)
        assert res.status_code == 200
        assert 'id="app-sidebar"' in res.text
        assert 'id="tab-browser"' in res.text


def test_artifacts_static_assets_and_wiring(tmp_path):
    """T15: artifacts.js asset reachable, container unique + default hidden,
    script order (artifacts.js before app.js), source safety, nav order
    (executors -> sandbox -> executors-host -> browser -> artifacts -> models), nav hidden-by-default."""
    client = _client(tmp_path)
    res = client.get('/static/artifacts.js')
    assert res.status_code == 200, "artifacts.js not served"
    body = res.text
    html = client.get('/chat').text
    nav_js = client.get('/static/management-navigation.js').text
    app_js = client.get('/static/app.js').text

    # Container present exactly once and hidden by default.
    assert html.count('id="tab-artifacts"') == 1, "tab-artifacts must appear once"
    import re as _re
    tab_open = _re.search(r'<div class="tab-content"[^>]*id="tab-artifacts"[^>]*>', html)
    assert tab_open is not None, "tab-artifacts opening tag not found"
    assert 'hidden' in tab_open.group(0), "tab-artifacts must be hidden by default"

    # Script order: artifacts.js loaded before app.js (module ready before boot).
    assert '/static/artifacts.js' in html, "missing artifacts.js script tag"
    assert html.index('/static/artifacts.js') < html.index('/static/app.js'), \
        "artifacts.js must load before app.js"

    # Nav order in tabConfig source: executors group -> models -> other(制品/平台).
    assert nav_js.index("tab: 'executors'") < nav_js.index("tab: 'sandbox'") \
        < nav_js.index("tab: 'executors-host'") < nav_js.index("tab: 'browser'") \
        < nav_js.index("tab: 'models'") < nav_js.index("tab: 'other'") \
        < nav_js.index("tab: 'artifacts'") < nav_js.index("tab: 'platforms'"), \
        "tabConfig order must be executors -> sandbox -> executors-host -> browser -> models -> other -> artifacts -> platforms"
    assert '制品' in nav_js, "artifacts label '制品' missing from tabConfig"
    # 制品/平台页同工具子页面范式：无共享顶导（topnavConfig 无 other 子域条目），
    # 页头仅显示标题；左导高亮由 parentTab: 'other' 驱动子菜单展开。
    assert "topnavParent: 'other'" not in nav_js, "other subdomain must not have a topnav"
    assert "parentTab: 'other'" in nav_js, "artifacts/platforms must stay 其它 children"
    assert nav_js.index("tab: 'other', label: '其它', parent: true") < nav_js.index("parentTab: 'other'"), \
        "other parent entry must precede its children"

    # Nav item hidden by default in sidebar (probe-gated reveal, child item under 其它).
    nav_item = _re.search(r'<a class="sidebar__item[^"]*"[^>]*data-tab="artifacts"[^>]*>', html)
    assert nav_item is not None, "artifacts sidebar nav item not found"
    assert 'hidden' in nav_item.group(0), "artifacts nav must be hidden by default"
    assert 'sidebar__item--child' in nav_item.group(0), "artifacts nav must be a child item under 其它"

    # app.js lifecycle wiring.
    assert 'artifacts: false' in app_js, "artifacts not in initialized map"
    assert 'namespace.artifacts' in app_js, "artifacts not in resolveModule"

    # Source safety: no unsafe DOM sinks, no iframe allow-* tokens.
    assert 'innerHTML' not in body, "innerHTML forbidden in artifacts.js"
    assert '.insertAdjacentHTML(' not in body, "insertAdjacentHTML forbidden"
    assert 'document.write(' not in body, "document.write forbidden"
    assert _re.search(r'\bonclick\s*=', body) is None, "inline onclick forbidden"
    allow_tokens = _re.findall(
        r'allow-(scripts|same-origin|forms|popups|top-navigation|popup|presentation)', body,
    )
    assert not allow_tokens, "iframe allow-* tokens forbidden: " + str(allow_tokens)
    assert 'textContent' in body, "textContent must be used for safe rendering"

    # node --check passes when node is available.
    node = shutil.which('node')
    if node is not None:
        result = subprocess.run(
            [node, '--check', str(STATIC_DIR / 'artifacts.js')],
            capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, f"artifacts.js node --check failed: {result.stderr}"


def test_artifacts_shell_served_at_artifacts_path(tmp_path):
    """T15: /artifacts path returns the HTML shell (route registered in T12)."""
    client = _client(tmp_path)
    res = client.get('/artifacts')
    # When artifact_service is None (not wired), the route is not registered
    # and this returns 404. That is acceptable; the static wiring still holds.
    if res.status_code == 404:
        pytest.skip("artifact_service not wired in stub client; /artifacts route absent")
    assert res.status_code == 200
    assert 'id="app-sidebar"' in res.text
    assert 'id="tab-artifacts"' in res.text


def test_chat_skill_popover_present():
    """T5: 技能选择器核心 -- 静态资源锚点 + class 切片安全扫描。

    锚点字符串仅约束结构与安全，不能代替行为测试。
    """
    chat_js = CHAT_JS.read_text(encoding='utf-8')
    styles = (STATIC_DIR / 'styles.css').read_text(encoding='utf-8')

    # 模块状态常量与持久化键
    assert 'const ACTIVATED_SKILLS_KEY' in chat_js
    assert "'nagent.chat.activated-skills'" in chat_js
    assert 'const MAX_ACTIVATED_SKILLS = 10' in chat_js
    assert "const SKILL_GROUP_ORDER = ['user', 'seed', 'agent']" in chat_js
    assert "'user': '用户'" in chat_js
    assert "'seed': '系统'" in chat_js
    assert "'agent': '自建'" in chat_js
    # 函数名（chat.js 顶层声明）
    assert 'function loadAvailableSkills' in chat_js
    assert 'function renderSkillUI' in chat_js
    assert 'function getActivatedSkills' in chat_js
    assert 'function closeSkillPopover' in chat_js
    assert 'function handleSkillDocumentClick' in chat_js
    assert 'function groupAvailableSkills' in chat_js
    # 模块状态变量名
    assert 'skillPopoverOpen' in chat_js
    assert 'sessionActivatedSkills' in chat_js
    assert 'draftActivatedSkills' in chat_js
    assert 'skillsLoadSeq' in chat_js
    assert 'availableSkillsLoaded' in chat_js
    # 容器与药丸属性
    assert "getElementById('chat-skill')" in chat_js
    assert 'pill.dataset.skillName' in chat_js
    # 数据源必须是 NAGENT.chat.send 内的 api.listSkills（不是 NAGENT.management）
    assert "api.listSkills()" in chat_js
    assert 'NAGENT.management.listSkills' not in chat_js
    # trigger 计数与 .active 主色（整行唯一）
    assert 'const skillCount = activeNames.length' in chat_js
    assert "if (skillCount > 0) trigger.classList.add('active')" in chat_js
    # aria-label 与文案
    assert "'选择技能'" in chat_js
    assert "'选择要激活的技能，可多选'" in chat_js
    assert "'暂无可用技能'" in chat_js
    # CSS 容器规则
    assert '.chat-skill {' in styles

    # class 切片安全扫描：renderSkillUI 内部不应出现 innerHTML
    start = chat_js.index('function renderSkillUI')
    end = chat_js.index('function handleSkillDocumentClick')
    assert start != -1 and end != -1 and start < end
    sk = chat_js[start:end]
    assert "trigger.className = 'chat-memory-trigger'" in sk
    assert "popover.className = 'chat-memory-popover'" in sk
    assert "pill.className = 'chat-memory-option'" in sk
    assert 'innerHTML' not in sk


def test_chat_skill_composer_wiring():
    """T6: 容器装配、三方互斥与会话生命周期挂钩 -- 静态锚点。

    request/export (T7) 断言并入此用例，确保 T7 RED 也复用同一基线。
    """
    chat_js = CHAT_JS.read_text(encoding='utf-8')
    styles = (STATIC_DIR / 'styles.css').read_text(encoding='utf-8')

    # 容器装配：三个容器一致以 sendBtn 为参照
    assert "skillContainer.id = 'chat-skill'" in chat_js
    assert "skillContainer.className = 'chat-skill'" in chat_js
    assert 'composerBar.insertBefore(skillContainer, sendBtn)' in chat_js
    assert 'composerBar.insertBefore(settingsContainer, sendBtn)' in chat_js
    assert 'composerBar.appendChild(skillContainer)' in chat_js

    # 顺序断言：em -> skill -> settings（三方互斥参照）
    em_idx = chat_js.index('insertBefore(emContainer')
    sk_idx = chat_js.index('insertBefore(skillContainer')
    st_idx = chat_js.index('insertBefore(settingsContainer')
    assert 0 <= em_idx < sk_idx < st_idx, (
        'order: em -> skill -> settings required (em=' + str(em_idx)
        + ', sk=' + str(sk_idx) + ', st=' + str(st_idx) + ')'
    )

    # 三方互斥：handlePopoverMutualExclusion 必须含 #chat-skill 分支
    assert "target.closest('#chat-skill')" in chat_js
    assert "document.addEventListener('click', handleSkillDocumentClick)" in chat_js
    assert "document.addEventListener('click', handlePopoverMutualExclusion, true)" in chat_js

    # 会话生命周期挂钩
    assert 'sessionActivatedSkills = loadActivatedSkills()' in chat_js
    assert 'delete sessionActivatedSkills[session.id]' in chat_js
    # selectSession 体内必须含 draftActivatedSkills = null + renderSkillUI()
    sel_start = chat_js.index('async function selectSession')
    sel_end = chat_js.index('async function ensureSession')
    assert 0 <= sel_start < sel_end, 'selectSession must precede ensureSession in chat.js'
    sel_body = chat_js[sel_start:sel_end]
    assert 'draftActivatedSkills = null' in sel_body
    assert 'renderSkillUI()' in sel_body

    # ensureSession 体内必须含 draft 提升逻辑
    ens_start = chat_js.index('async function ensureSession')
    ens_end = chat_js.index('function sessionHasBrowserTool')
    assert 0 <= ens_start < ens_end
    ens_body = chat_js[ens_start:ens_end]
    assert 'draftActivatedSkills' in ens_body
    assert 'sessionActivatedSkills[id] = [...draftActivatedSkills]' in ens_body

    # handleDelete 体内必须清目标键
    del_start = chat_js.index('async function handleDelete')
    del_end = chat_js.index('async function selectSession')
    assert 0 <= del_start < del_end
    del_body = chat_js[del_start:del_end]
    assert 'delete sessionActivatedSkills[session.id]' in del_body

    # T7: 请求组装（getActivatedSkills 必须出现在 buildChatRequestBody 内）
    build_body = _js_function_body(chat_js, 'buildChatRequestBody')
    assert build_body is not None
    assert 'getActivatedSkills()' in build_body
    assert build_body.count('getActivatedSkills()') == 1, (
        'buildChatRequestBody must call getActivatedSkills() exactly once (got '
        + str(build_body.count('getActivatedSkills()')) + ')'
    )
    # body.options 字段：按需创建、独立判定、不覆盖
    assert 'body.options.activated_skills = activated' in chat_js
    assert 'body.options = body.options || {}' in chat_js
    assert "body.options = { external_memory_enabled: getExternalMemoryEnabled() }" not in chat_js
    # 导出面：setDebugSettings, getActivatedSkills 必须带尾随逗号
    assert 'setDebugSettings, getActivatedSkills' in chat_js
    # 样式：与 .chat-settings 保持一致
    assert '.chat-skill {' in styles
    sk_block = styles[styles.index('.chat-skill {'):styles.index('.chat-skill {') + 200]
    assert 'position: relative' in sk_block


def test_evaluation_config_modal_parses_numeric_fields():
    """M4（质量复审）：评估配置弹窗的数值字段必须经数值解析后提交——
    输入框取值恒为字符串，直接入 patch 会被 domain 数值类型校验拒绝
    （422），Dashboard 无法保存 4 个数值配置字段。静态合同锁定解析
    路径存在且覆盖全部数值键。"""
    body = (STATIC_DIR / 'evaluation.js').read_text()
    assert 'NUMERIC_CONFIG_FIELDS' in body, (
        "evaluation.js lacks NUMERIC_CONFIG_FIELDS numeric field map"
    )
    for key in (
        'evaluation_sampling_rate',
        'evaluation_failure_sampling_rate',
        'evaluation_worker_concurrency',
        'evaluation_daily_call_ceiling',
    ):
        assert key in body, f"evaluation.js config modal missing {key}"
    # 数值解析必须走 Number 解析而非字符串直传
    assert re.search(r'Number\.(parseFloat|parseInt)', body), (
        "evaluation.js config modal does not parse numeric fields with Number"
    )


def test_evaluation_table_action_cells_use_row_actions():
    """表格操作列按钮组必须复用共享 .row-actions（flex + gap:10px），
    裸 div 无 class 时 display:block、gap:normal，按钮实测零间距贴合。
    覆盖数据集主表、数据集历史 Modal、评估器列表三处操作列。"""
    body = (STATIC_DIR / 'evaluation.js').read_text()
    assert body.count("el('div', 'row-actions')") >= 3, (
        "evaluation.js 表格操作列必须使用 el('div', 'row-actions')"
    )
    assert "const actions = document.createElement('div')" not in body, (
        "evaluation.js 操作列禁止裸 div，统一 .row-actions 共享类"
    )
    styles = (STATIC_DIR / 'styles.css').read_text()
    assert '.row-actions { display: flex; gap: 10px' in styles, (
        "styles.css .row-actions 间距合同缺失"
    )


def test_evaluation_pagination_and_annotation_filter_static_contract():
    """plan-261115：统一分页与人工标注筛选的静态合同。
    共享 LIST_PAGE_SIZE/pagerBar 双模式；annotations 状态/原因筛选统一为
    可搜索 combobox 下拉（20261220 规范：评估域筛选下拉必须允许输入文字
    搜索选项，严禁仅选择；原生 select 仅保留表单类提交值输入）同一筛选
    行，低分阈值固定 0.5 不暴露配置，header 不再展示导出范围备注；review
    保留 focusableChoiceGroup/aria-pressed；每页数量禁止回退 50 字面量。"""
    body = (STATIC_DIR / 'evaluation.js').read_text()
    assert 'const LIST_PAGE_SIZE = 20;' in body, '统一每页数量常量缺失'
    assert 'function pagerBar(' in body, '共享分页组件 pagerBar 缺失'
    assert 'function slicePage(' in body, 'slice 模式分页 helper 缺失'
    # 评估域全部筛选下拉统一走 searchSelectControl 可搜索 combobox，
    # 严禁筛选用途回退仅选择的原生 select
    for filter_name in (
        'results_target_kind', 'results_provenance', 'results_status',
        'results_experiment_id', 'results_score_filter',
        'evaluator_target_kind_filter', 'evaluator_method_filter',
        'annotation_state', 'annotation_reason',
    ):
        assert f"searchSelectControl('{filter_name}'" in body, (
            f'{filter_name} 筛选须为可搜索 combobox（searchSelectControl）'
        )
    assert "function checkboxGroup(" not in body, 'checkbox 单选组 helper 已移除，不得残留'
    assert 'annotation_threshold' not in body, '低分阈值输入已移除，固定 0.5'
    assert '导出当前页' not in body, 'header 不得再渲染导出范围备注'
    # review 视图保留按钮选择组，下拉改造不得收编 review
    assert 'function focusableChoiceGroup(' in body
    assert "aria-pressed" in body
    assert 'REVIEW_WINDOW_LIMIT' in body, 'review 窗口常量须独立命名'
    # 生产代码零原始 limit: 50；50 仅允许以 REVIEW_WINDOW_LIMIT 出现
    for code_file in ('evaluation.js', 'evaluation-executions.js'):
        source = (STATIC_DIR / code_file).read_text()
        assert 'limit: 50' not in source, f'{code_file} 禁止回退 limit: 50 字面量'


def test_select_control_shared_dropdown_contract():
    """下拉列表统一共享 .select-control 外观：隐藏原生箭头（贴右边框且位置
    随浏览器），自定义 chevron 右距 10px、右内边距 32px。评估子域全部
    select 必须接入，禁止裸用原生下拉。"""
    styles = (STATIC_DIR / 'styles.css').read_text()
    assert 'select.select-control' in styles, 'styles.css 缺少 .select-control 共享下拉规则'
    assert '.providers-form select.select-control' in styles, (
        '.providers-form 内 select 的 background 简写会清掉 chevron，必须有同组高优先级规则'
    )
    for fragment in (
        'appearance: none',
        "url(\"data:image/svg+xml;charset=utf-8,%3Csvg",
        'background-position: right var(--space-5) center',
        'padding: 8px 32px 8px 10px',
    ):
        assert fragment in styles, f'styles.css .select-control 缺少合同片段: {fragment}'

    evaluation = (STATIC_DIR / 'evaluation.js').read_text()
    select_count = evaluation.count("document.createElement('select')")
    # 4 -> 3（评估器多值化 T7）：目标选择由下拉改为 checkbox 多选控件，
    # 其余三处（selectControl helper + 指标/输出动态区）仍走共享下拉
    assert select_count == 3, (
        f'evaluation.js 现有 {select_count} 处 select 创建（selectControl helper + 指标/输出 2 处动态区），'
        '新增下拉必须走 selectControl 或同步接入 .select-control'
    )
    assert evaluation.count("className = 'select-control'") == select_count, (
        'evaluation.js 每个 select 创建点必须显式接入 .select-control'
    )

    executions = (STATIC_DIR / 'evaluation-executions.js').read_text()
    assert executions.count("document.createElement('select')") == 1, (
        'evaluation-executions.js 仅发起实验弹窗一个数据集下拉，变化时更新合同'
    )
    assert "dataset.className = 'select-control'" in executions, (
        'evaluation-executions.js 数据集下拉必须接入 .select-control'
    )

    # 评估子域之外的表单/筛选下拉同样必须接入共享 .select-control（逐文件计数）。
    # 每个条目为 (select 创建点模式, 预期创建处数)；新增下拉必须接入
    # .select-control 并同步更新此处计数。
    contracts = {
        'tools.js': ("document.createElement('select')", 1),
        'artifacts.js': ("el('select', ", 3),
        'skills.js': ("ui.el('select'", 1),
        'external-memory.js': ("document.createElement('select')", 1),
        'external-memory-providers.js': ("document.createElement('select')", 2),
        'knowledge.js': ("document.createElement('select')", 1),
        'scheduled-tasks.js': ("document.createElement('select')", 1),
    }
    for name, (pattern, expected) in contracts.items():
        source = (STATIC_DIR / name).read_text()
        count = source.count(pattern)
        assert count == expected, (
            f'{name} 现有 {count} 处 "{pattern}" select 创建（预期 {expected}），'
            '新增下拉必须接入 .select-control 并同步更新合同计数'
        )
        assert source.count('select-control') >= count, (
            f'{name} 每个 select 创建点必须显式接入 .select-control'
        )

    index_html = (STATIC_DIR / 'index.html').read_text()
    assert index_html.count('<select') == 1, (
        'index.html 仅 provider 表单类型下拉一个 select，变化时更新合同'
    )
    assert '<select id="provider-type" class="select-control">' in index_html, (
        'index.html provider 类型下拉必须接入 .select-control'
    )


def test_providers_form_checkbox_label_contract():
    """providers-form 复选框选项 label 统一挂 .providers-form__checkbox：
    该规则以行内居中布局压过全局 label 与 .providers-form label 的
    flex-direction:column，checkbox 恢复自身宽度；JS/HTML 中出现该类名时
    styles.css 必须存在对应规则。.mcp-tool-row 内的工具启用 checkbox 不在
    providers-form 容器内，必须由同组选择器保证规则实际生效。"""
    styles = (STATIC_DIR / 'styles.css').read_text()
    for selector in (
        '.providers-form label.providers-form__checkbox',
        '.mcp-tool-row label.providers-form__checkbox',
    ):
        assert selector in styles, f'styles.css 缺少复选框选项 label 规则: {selector}'
    rule_start = styles.index('.providers-form label.providers-form__checkbox')
    for fragment in ('flex-direction: row', 'align-items: center', 'gap: 6px', 'width: auto'):
        assert fragment in styles[rule_start:], (
            f'styles.css .providers-form__checkbox 规则缺少合同片段: {fragment}'
        )

    # 各文件 providers-form__checkbox 挂载处计数（复选框选项 label 必须挂类）。
    # 新增复选框选项 label 时同步更新计数。
    expected_counts = {
        'index.html': 1,
        'tasks.js': 1,
        'knowledge.js': 1,
        'external-memory.js': 1,
        'external-memory-providers.js': 1,
        'skills.js': 1,
        'tools.js': 2,
        'evaluation.js': 2,
    }
    for name, expected in expected_counts.items():
        body = (STATIC_DIR / name).read_text()
        count = body.count('providers-form__checkbox')
        assert count == expected, (
            f'{name} 现有 {count} 处 providers-form__checkbox（预期 {expected}），'
            '复选框选项 label 必须挂该类并同步更新合同计数'
        )

    # 配对断言：任何 JS/HTML 使用该类名时，styles.css 必须存在对应规则。
    js_html = list(STATIC_DIR.glob('*.js'))
    js_html.append(STATIC_DIR / 'index.html')
    users = [path.name for path in js_html if 'providers-form__checkbox' in path.read_text()]
    assert users, '至少一个 JS/HTML 使用 providers-form__checkbox，合同失去意义'
    for name in users:
        assert '.providers-form label.providers-form__checkbox' in styles, (
            f'{name} 使用 providers-form__checkbox，但 styles.css 缺少对应规则'
        )


def test_modal_header_sticky_close_button_contract():
    """Modal 关闭按钮（modal-close ×）固定在弹窗右上角，不随弹窗纵向滚动移动。
    滚动容器是 .modal-dialog（max-height + overflow-y: auto），.modal-header
    必须 sticky 置顶，并以负外边距抵消父容器（.providers-form /
    .tools-schema-content）的 20px 内边距实现通栏白色背景，滚过内容不得从
    头部两侧露出。内边距不同的容器（移动端 session-search 表单 16px）须
    同步抵消。所有 modal 一律复用共享 .modal-header/.modal-close 结构。"""
    styles = (STATIC_DIR / 'styles.css').read_text()
    header_rule = next(
        line for line in styles.splitlines() if line.startswith('.modal-header {')
    )
    for fragment in (
        'position: sticky',
        'top: 0',
        'z-index: 1',
        'margin: -20px -20px 0',
        'padding: 20px 20px 4px',
        'background: var(--color-bg-white)',
    ):
        assert fragment in header_rule, f'.modal-header 缺少 sticky 头部合同片段: {fragment}'
    assert '.session-search-modal__form .modal-header' in styles, (
        'session-search 移动端 16px 内边距必须同步抵消 sticky 头部负外边距'
    )


def test_langfuse_session_link_single_source_and_otel_link_font_contract():
    """Langfuse 会话入口合同：
    1. 详情直达 helper 定义在 management-ui.js 单源处，encodeURIComponent
       编码且空 id 返回空串；evaluation.js 只允许引用单源，禁止复制字面量。
    2. 评分详情 modal 用 helper 拼具体 session 详情，无 id 时不渲染入口。
    3. .otel-link 显式声明普通正文字号 token，禁止继承 body 16px。
    """
    management_ui = (STATIC_DIR / 'management-ui.js').read_text()
    assert 'langfuseSessionUrl' in management_ui, 'management-ui.js 必须提供 langfuseSessionUrl 单源 helper'
    assert 'LANGFUSE_SESSIONS_URL' in management_ui, 'Langfuse 会话 List 常量保持单源'
    assert re.search(r'langfuseSessionUrl\s*=\s*function', management_ui), (
        'langfuseSessionUrl 必须为函数定义'
    )
    assert 'encodeURIComponent(id)' in management_ui, 'session_id 必须经 encodeURIComponent 编码'
    assert "LANGFUSE_SESSIONS_URL + '/' + encodeURIComponent(id)" in management_ui, (
        '详情 URL 必须拼接在 List 单源常量之后'
    )
    assert ": ''" in management_ui, '空白 id 必须回落空串，由调用方不渲染入口'

    evaluation = (STATIC_DIR / 'evaluation.js').read_text()
    assert 'http://langfuse.localhost' not in evaluation, 'evaluation.js 禁止复制 Langfuse 字面量，只引用单源'
    assert 'langfuseSessionUrl(target.session_id)' in evaluation, (
        '评分详情 modal 必须以 target.session_id 构造 Langfuse 会话详情直达'
    )

    # 对话-执行详情的 Langfuse 入口同样走单源 helper 直达具体会话
    chat = (STATIC_DIR / 'chat.js').read_text()
    assert 'http://langfuse.localhost' not in chat, 'chat.js 禁止复制 Langfuse 字面量，只引用单源'
    assert 'global.NAGENT.ui.langfuseSessionUrl' in chat, (
        '执行详情必须经 management-ui.js 单源 helper 构造 Langfuse 会话详情直达'
    )
    assert 'buildLangfuseSessionUrl(sessionId)' in chat, (
        '执行详情必须以当前 sessionId 构造 Langfuse 会话详情直达'
    )
    assert 'LANGFUSE_SESSIONS_URL' not in chat, (
        'chat.js 禁止再直接引用 List 常量构造会话入口'
    )

    styles = (STATIC_DIR / 'styles.css').read_text()
    otel_link_rule = re.search(r'\.otel-link\s*\{[^}]*\}', styles)
    assert otel_link_rule, 'styles.css 必须定义 .otel-link 规则'
    assert 'font-size: var(--font-size-md)' in otel_link_rule.group(0), (
        '.otel-link 必须显式声明普通正文字号 token，禁止继承 body 16px'
    )


def test_evaluation_filter_controls_use_normal_font_size(tmp_path):
    """评估筛选区 input/select（含 placeholder）与会话搜索下拉 combobox 必须
    显式声明普通正文字号 token：全局 button,input,textarea,select { font:
    inherit } 使控件继承 body 16px，实测比 13px 面板正文大一圈（P094 同根
    因，第三次复发模式）。会话搜索下拉选项/占位提示同样显式声明字号。"""
    client = _client(tmp_path)
    css = client.get('/static/styles.css').text
    for selector in ('.evaluations-filter__item > input', '.evaluations-filter__item > select',
                     '.evaluations-combobox > input'):
        rules = _css_rule_bodies(css, selector)
        assert rules, f'缺少筛选控件规则 {selector}'
        assert 'font-size: var(--font-size-md)' in rules[0], (
            f'{selector} 必须显式声明普通正文字号 token，禁止继承 body 16px'
        )
        assert '16px' not in rules[0]
    option_rules = _css_rule_bodies(css, '.evaluations-combobox__option')
    assert option_rules and 'font-size: var(--font-size-md)' in option_rules[0], (
        '.evaluations-combobox__option 必须显式声明普通正文字号 token（P094）'
    )
    empty_rules = _css_rule_bodies(css, '.evaluations-combobox__empty')
    assert empty_rules and 'font-size: var(--font-size-sm)' in empty_rules[0], (
        '.evaluations-combobox__empty 必须显式声明辅助字号 token（P094）'
    )


def test_evaluation_score_revision_detail_contract():
    """评分修订 online-evidence-v1.1 展示合同（plan-261222 T5）：
    1. 运行详情显示评分修订与原因（receipt_only 等状态原因码中文标签），
       混合修订会话的分组详情在详情路径渲染（revision_groups）；
    2. 列表保持精简：列表行不渲染原因与分组（分组渲染仅出现在
       compositeRevisionDetail helper 内，由详情/showNotices 路径调用）；
    3. HTTP/UI 不重新计分：前端不出现修订判断逻辑（只读展示 revision）。
    """
    body = (STATIC_DIR / 'evaluation.js').read_text()
    assert "kvRow('评分修订'" in body, (
        '运行详情必须展示评分修订行'
    )
    assert 'function compositeRevisionDetail(' in body, (
        '评分修订详情渲染必须收敛在 compositeRevisionDetail helper'
    )
    assert 'revision_groups' in body, (
        '混合修订会话必须渲染分组详情'
    )
    for code in ('receipt_only', 'revision_conflict', 'revision_unknown',
                 'image_evidence_missing', 'image_dispatch_unauthorized'):
        assert f"'{code}'" in body, f'缺少状态原因码 {code} 的中文标签映射'
    # 列表精简：列表行单元格构造处不传 showNotices（仅详情弹窗传入），
    # 原因与分组仅经 showNotices 详情路径渲染
    assert "compositeScoreCell(item.composite, { showNotices: true })" in body
    assert "compositeScoreCell(item.composite)," in body, (
        '列表综合分单元格必须保持精简（无 showNotices 详情载荷）'
    )
    # 会话评分列表修复（20261227）：isSession 分支不得渲染修订分组备注行
    # （"修订 v1.1：未评分…"等），compositeRevisionDetail 在 compositeScoreCell
    # 函数体内仅允许经 showNotices 详情路径调用一次
    fn_start = body.index('function compositeScoreCell(')
    fn_end = body.index('async function renderOnlineScores', fn_start)
    cell_body = body[fn_start:fn_end]
    assert cell_body.count('compositeRevisionDetail') == 1, (
        '综合分列表单元格不得渲染修订分组备注（compositeRevisionDetail '
        '仅允许经 showNotices 详情路径调用一次）'
    )
    # HTTP/UI 不重新计分：前端不判定修订默认值或改写 revision
    assert "SCORE_REVISION_DEFAULT" not in body, (
        '前端禁止携带修订默认值（计分仅发生在 domain/application）'
    )
    # 校准中 Judge 的旧口径数值标记为诊断值（spec 第 4 节展示口径）
    assert "m.provenance === 'calibration' ? '校准（诊断值）' : m.provenance" in body, (
        '运行详情评分来源须把 calibration 标记为诊断值'
    )


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_dependency_health_failure_reaches_retry_view():
    script = """
    const assert = require('node:assert/strict');
    const root = {appendChild(child) { this.child = child; }};
    global.document = {
      getElementById: () => root,
      createElement: () => ({children: [], append(...nodes) { this.children.push(...nodes); }, appendChild(n) { this.children.push(n); },
                             addEventListener() {}}),
    };
    global.window = {NAGENT: {api: {
      getHealth: async () => ({status: 'ok'}),
      getDependencyHealth: async () => { throw Error('503'); },
    }}};
    require('./health.js');
    window.NAGENT.status.refresh().then(() => {
      assert.equal(root.child.className, 'error-state');
      assert.equal(root.child.children[1].textContent, '重试');
    }).catch(error => { console.error(error); process.exitCode = 1; });
    """
    subprocess.run(["node", "-e", script], cwd=STATIC_DIR, check=True)

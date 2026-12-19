from pathlib import Path
from urllib.parse import urlparse

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_settings_normalizes_workspace_and_sqlite_path(tmp_path: Path):
    settings = Settings(
        provider_base_url="https://example.test/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        agent_iteration_limit=3,
    )

    assert settings.sqlite_path == tmp_path / "sessions.db"
    assert settings.workspace_root == tmp_path.resolve()
    assert settings.agent_iteration_limit == 3


def test_settings_has_kb_defaults(tmp_path: Path):
    settings = Settings(
        provider_base_url="https://example.test/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
    )

    assert settings.agent_iteration_limit == 10
    assert settings.kb_enabled is False
    assert settings.kb_base_url == ""
    assert settings.kb_default_top_k == 5
    assert settings.kb_default_min_score == 0.5
    assert settings.kb_timeout_seconds == 10


def test_settings_has_web_fetch_defaults(tmp_path: Path):
    settings = Settings(
        provider_base_url="https://example.test/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )

    assert settings.web_fetch_enabled is True
    assert settings.web_fetch_timeout_seconds == 10
    assert settings.web_fetch_max_bytes == 131072
    assert settings.web_fetch_allow_private_urls is False


def test_settings_web_fetch_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("N_AGENT_WEB_FETCH_ENABLED", "false")
    monkeypatch.setenv("N_AGENT_WEB_FETCH_TIMEOUT_SECONDS", "3")
    monkeypatch.setenv("N_AGENT_WEB_FETCH_MAX_BYTES", "4096")
    monkeypatch.setenv("N_AGENT_WEB_FETCH_ALLOW_PRIVATE_URLS", "true")

    settings = Settings(
        provider_base_url="https://example.test/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )

    assert settings.web_fetch_enabled is False
    assert settings.web_fetch_timeout_seconds == 3
    assert settings.web_fetch_max_bytes == 4096
    assert settings.web_fetch_allow_private_urls is True


def test_settings_has_scheduler_defaults(tmp_path: Path):
    settings = Settings(
        provider_base_url="https://example.test/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )

    assert settings.scheduler_enabled is True
    assert settings.scheduler_tick_seconds == 30
    assert settings.scheduler_max_due_per_tick == 5
    assert settings.scheduler_missed_grace_seconds == 300
    assert settings.scheduler_lease_seconds == 900
    assert settings.scheduler_timezone == "Asia/Shanghai"


@pytest.mark.parametrize("timezone", ["Not/AZone", ""])
def test_settings_validates_scheduler_timezone(tmp_path: Path, timezone: str):
    with pytest.raises(ValidationError):
        Settings(
            provider_base_url="https://example.test/v1",
            provider_api_key="test-key",
            provider_model="test-model",
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            scheduler_timezone=timezone,
            _env_file=None,
        )


@pytest.mark.parametrize("kwargs", [
    {"scheduler_tick_seconds": 0},
    {"scheduler_max_due_per_tick": 0},
    {"scheduler_missed_grace_seconds": -1},
    {"scheduler_lease_seconds": 10},
])
def test_settings_validates_scheduler_bounds(tmp_path: Path, kwargs: dict):
    with pytest.raises(ValidationError):
        Settings(
            provider_base_url="https://example.test/v1",
            provider_api_key="test-key",
            provider_model="test-model",
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            **kwargs,
        )



def test_settings_has_gateway_and_feishu_defaults(tmp_path: Path):
    settings = Settings(
        provider_base_url="https://example.test/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )

    assert settings.gateway_enabled is True
    assert settings.feishu_enabled is False
    assert settings.feishu_app_id == ""
    assert settings.feishu_app_secret == ""
    assert settings.feishu_tenant_key == ""
    assert settings.feishu_allowed_open_ids == []
    assert settings.feishu_allowed_chat_ids == []


def test_settings_parses_feishu_allowlists(tmp_path: Path):
    settings = Settings(
        provider_base_url="https://example.test/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        feishu_allowed_open_ids="ou_1, ou_2",
        feishu_allowed_chat_ids="oc_1,oc_2",
    )

    assert settings.feishu_allowed_open_ids == ["ou_1", "ou_2"]
    assert settings.feishu_allowed_chat_ids == ["oc_1", "oc_2"]


@pytest.mark.parametrize("top_k", [0, 51])
def test_settings_validates_kb_default_top_k_range(tmp_path: Path, top_k: int):
    with pytest.raises(ValidationError):
        Settings(
            provider_base_url="https://example.test/v1",
            provider_api_key="test-key",
            provider_model="test-model",
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            kb_default_top_k=top_k,
        )


@pytest.mark.parametrize("min_score", [-0.1, 1.1])
def test_settings_validates_kb_default_min_score_range(tmp_path: Path, min_score: float):
    with pytest.raises(ValidationError):
        Settings(
            provider_base_url="https://example.test/v1",
            provider_api_key="test-key",
            provider_model="test-model",
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            kb_default_min_score=min_score,
        )


@pytest.mark.parametrize("timeout_seconds", [0, -1])
def test_settings_validates_kb_timeout_positive(tmp_path: Path, timeout_seconds: float):
    with pytest.raises(ValidationError):
        Settings(
            provider_base_url="https://example.test/v1",
            provider_api_key="test-key",
            provider_model="test-model",
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            kb_timeout_seconds=timeout_seconds,
        )


def test_create_app_with_enabled_kb_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("N_AGENT_SQLITE_PATH", str(tmp_path / "default.db"))
    monkeypatch.setenv("N_AGENT_WORKSPACE_ROOT", str(tmp_path))
    from app.main import create_app

    app = create_app(
        Settings(
            provider_base_url="https://example.test/v1",
            provider_api_key="test-key",
            provider_model="test-model",
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            artifacts_root=str(tmp_path / "artifacts"),
            kb_enabled=True,
            kb_base_url="http://kb.test",
        )
    )

    assert app.title == "N-Agent"


def test_skill_subsystem_defaults(monkeypatch: pytest.MonkeyPatch):
    for key in (
        "N_AGENT_SKILLS_ROOT",
        "N_AGENT_SKILLS_INLINE_SHELL_ENABLED",
        "N_AGENT_SKILLS_INLINE_SHELL_TIMEOUT",
        "N_AGENT_SKILLS_MAX_VIEW_BYTES",
        "N_AGENT_SKILLS_MAX_COUNT",
    ):
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)
    assert str(s.skills_root) == "/workspace/skills"
    assert s.skills_inline_shell_enabled is False
    assert s.skills_inline_shell_timeout == 10
    assert s.skills_max_view_bytes == 131072
    assert s.skills_max_count == 200


def test_skill_subsystem_env_override(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("N_AGENT_SKILLS_ROOT", "/tmp/skills")
    monkeypatch.setenv("N_AGENT_SKILLS_INLINE_SHELL_ENABLED", "true")
    monkeypatch.setenv("N_AGENT_SKILLS_INLINE_SHELL_TIMEOUT", "30")
    s = Settings(_env_file=None)
    assert str(s.skills_root) == "/tmp/skills"
    assert s.skills_inline_shell_enabled is True
    assert s.skills_inline_shell_timeout == 30


def test_acp_workspace_settings(tmp_path: Path):
    settings = Settings(
        provider_base_url="https://example.test/v1",
        provider_api_key="test-key",
        provider_model="test-model",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        acp_host_workspace_root=str(tmp_path / "host"),
        acp_container_workspace_root="/workspace",
        _env_file=None,
    )

    assert settings.acp_host_workspace_root == tmp_path / "host"
    assert settings.acp_container_workspace_root == Path("/workspace")


def test_context_compression_defaults():
    settings = Settings(_env_file=None)
    assert settings.context_compression_enabled is True
    assert settings.context_length == 32000
    assert settings.context_compression_threshold == 0.50
    assert settings.context_compression_target_ratio == 0.20
    assert settings.context_compression_tail_budget_enabled is False
    assert settings.context_compression_protect_first_n == 3
    assert settings.context_compression_protect_last_n == 10
    assert settings.context_compression_cooldown_seconds == 300


def test_context_compression_env_mapping(monkeypatch):
    monkeypatch.setenv("N_AGENT_CONTEXT_LENGTH", "64000")
    monkeypatch.setenv("N_AGENT_CONTEXT_COMPRESSION_THRESHOLD", "0.6")
    monkeypatch.setenv("N_AGENT_CONTEXT_COMPRESSION_TARGET_RATIO", "0.15")
    monkeypatch.setenv("N_AGENT_CONTEXT_COMPRESSION_TAIL_BUDGET_ENABLED", "true")
    monkeypatch.setenv("N_AGENT_CONTEXT_COMPRESSION_PROTECT_FIRST_N", "5")
    monkeypatch.setenv("N_AGENT_CONTEXT_COMPRESSION_PROTECT_LAST_N", "30")
    monkeypatch.setenv("N_AGENT_CONTEXT_COMPRESSION_COOLDOWN_SECONDS", "600")
    monkeypatch.setenv("N_AGENT_CONTEXT_COMPRESSION_ENABLED", "false")
    settings = Settings(_env_file=None)
    assert settings.context_length == 64000
    assert settings.context_compression_threshold == 0.6
    assert settings.context_compression_target_ratio == 0.15
    assert settings.context_compression_tail_budget_enabled is True
    assert settings.context_compression_protect_first_n == 5
    assert settings.context_compression_protect_last_n == 30
    assert settings.context_compression_cooldown_seconds == 600
    assert settings.context_compression_enabled is False


def test_context_compression_target_ratio_must_be_less_than_threshold():
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            context_compression_threshold=0.3,
            context_compression_target_ratio=0.3,
        )


def test_context_compression_target_ratio_equal_threshold_rejected():
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            context_compression_threshold=0.5,
            context_compression_target_ratio=0.5,
        )


def test_context_length_min_value():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, context_length=100)  # < 1024


def test_skill_evolution_settings_defaults(monkeypatch):
    from app.config import Settings
    s = Settings(_env_file=None)
    assert s.skills_creation_nudge_interval == 10
    assert s.skills_background_review_max_iterations == 16
    assert s.skills_background_review_timeout_seconds == 120
    assert s.skills_write_approval is False
    assert s.skills_guard_agent_created is True
    assert s.skills_backup_enabled is True
    assert s.skills_backup_keep == 10
    assert s.skills_archive_not_delete is True
    assert s.skills_background_review_enabled is True
    assert s.skills_background_review_max_concurrent == 1


def test_plugin_override_and_hook_defaults():
    s = Settings(_env_file=None)
    assert s.plugins_override_allowlist == []
    assert s.plugin_hook_timeout_seconds == 5.0


def test_plugin_override_allowlist_parses_csv(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("N_AGENT_PLUGINS_OVERRIDE_ALLOWLIST", " a, b,a,, ")
    s = Settings(_env_file=None)
    # trim + drop-empty + stable dedupe (preserve first-occurrence order)
    assert s.plugins_override_allowlist == ["a", "b"]


def test_plugin_override_allowlist_stores_exact_strings_no_glob():
    # exact match only: '*' and 'foo/*' are stored verbatim, no prefix/glob expansion
    s = Settings(
        _env_file=None,
        plugins_override_allowlist="*,foo/*,bar",
    )
    assert s.plugins_override_allowlist == ["*", "foo/*", "bar"]


def test_plugin_override_allowlist_preserves_first_occurrence_order():
    s = Settings(
        _env_file=None,
        plugins_override_allowlist="b,a,b,c,a",
    )
    assert s.plugins_override_allowlist == ["b", "a", "c"]


@pytest.mark.parametrize("timeout_seconds", [0, -1, -0.1, 60.1, 61])
def test_plugin_hook_timeout_seconds_rejects_invalid(timeout_seconds: float):
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            plugin_hook_timeout_seconds=timeout_seconds,
        )


@pytest.mark.parametrize("timeout_seconds", [0.1, 1.0, 5.0, 30.0, 60.0])
def test_plugin_hook_timeout_seconds_accepts_boundary(timeout_seconds: float):
    s = Settings(_env_file=None, plugin_hook_timeout_seconds=timeout_seconds)
    assert s.plugin_hook_timeout_seconds == timeout_seconds


def test_plugin_hook_timeout_seconds_env_override(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("N_AGENT_PLUGIN_HOOK_TIMEOUT_SECONDS", "12.5")
    s = Settings(_env_file=None)
    assert s.plugin_hook_timeout_seconds == 12.5


# ---------------------------------------------------------------------------
# Task subsystem (T18 S1)
# ---------------------------------------------------------------------------


def test_settings_task_defaults(tmp_path: Path):
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )
    assert s.task_enabled is True
    assert s.task_dispatch_interval_seconds == 30
    assert s.task_lease_seconds == 900
    assert s.task_heartbeat_timeout_seconds == 300
    assert s.task_max_runtime_seconds == 3600
    assert s.task_failure_limit == 3
    assert s.task_max_concurrency == 4
    assert s.task_shutdown_grace_seconds == 30
    assert s.task_planning_max_children == 20
    assert s.task_goal_max_turns == 10
    assert s.task_attachment_max_bytes == 20 * 1024 * 1024
    assert s.task_attachment_task_max_bytes == 100 * 1024 * 1024
    # attachments_root default
    assert s.task_attachments_root == Path("locals/task-attachments")


def test_settings_task_max_runtime_can_exceed_lease(tmp_path: Path):
    """lease 由 heartbeat 续租，max_runtime 可大于初始 lease，禁止加入 max_runtime < lease 的错误约束。"""
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        task_max_runtime_seconds=3600,
        task_lease_seconds=900,
        task_heartbeat_timeout_seconds=300,
        task_dispatch_interval_seconds=30,
    )
    assert s.task_max_runtime_seconds > s.task_lease_seconds


def test_settings_task_cross_field_heartbeat_lt_lease(tmp_path: Path):
    # heartbeat_timeout_seconds < lease_seconds 必须满足
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            task_heartbeat_timeout_seconds=1000,
            task_lease_seconds=900,
        )


def test_settings_task_cross_field_dispatch_lt_lease(tmp_path: Path):
    # dispatch_interval_seconds < lease_seconds 必须满足
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            task_dispatch_interval_seconds=1000,
            task_lease_seconds=900,
        )


def test_settings_task_attachment_total_ge_single(tmp_path: Path):
    # attachment_task_max_bytes >= attachment_max_bytes
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            task_attachment_max_bytes=100,
            task_attachment_task_max_bytes=50,
        )


@pytest.mark.parametrize("kwargs", [
    {"task_lease_seconds": 0},
    {"task_heartbeat_timeout_seconds": 0},
    {"task_dispatch_interval_seconds": 0},
    {"task_max_runtime_seconds": 0},
    {"task_failure_limit": 0},
    {"task_max_concurrency": 0},
    {"task_planning_max_children": 0},
    {"task_goal_max_turns": 0},
    {"task_attachment_max_bytes": 0},
    {"task_shutdown_grace_seconds": 0},
])
def test_settings_task_validates_positive_bounds(tmp_path: Path, kwargs: dict):
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            **kwargs,
        )


def test_settings_task_env_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("N_AGENT_TASK_ENABLED", "false")
    monkeypatch.setenv("N_AGENT_TASK_DISPATCH_INTERVAL_SECONDS", "5")
    monkeypatch.setenv("N_AGENT_TASK_MAX_CONCURRENCY", "2")
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )
    assert s.task_enabled is False
    assert s.task_dispatch_interval_seconds == 5
    assert s.task_max_concurrency == 2


def test_settings_task_attachments_root_rejects_parent_traversal(tmp_path: Path):
    # 附件根路径不得包含 ".." 穿越
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            task_attachments_root="../../etc",
        )


# ---------------------------------------------------------------------------
# Browser subsystem (T10)
# ---------------------------------------------------------------------------


def test_settings_browser_defaults(tmp_path: Path):
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )
    assert s.browser_enabled is False
    assert s.browser_default_backend == "container"
    assert s.browser_container_endpoint == ""
    assert s.browser_container_novnc_endpoint == "http://browser:6080"
    assert s.browser_action_timeout == 30
    assert s.browser_navigation_timeout == 30
    assert s.browser_max_observe_chars == 4000
    assert s.browser_max_observe_elements == 80
    assert s.browser_max_screenshot_bytes == 1048576
    assert s.browser_max_screenshot_pixels == 10_000_000
    assert s.browser_screenshot_ttl_seconds == 86400
    assert s.browser_per_session_screenshot_quota == 20
    assert s.browser_poll_interval_seconds == 2
    assert s.browser_global_session_limit == 4
    assert s.browser_host_bridge_url == ""
    assert s.browser_host_bridge_token_path is None
    assert s.browser_host_grant_ttl_seconds == 300
    assert s.browser_takeover_ttl_seconds == 60
    assert s.browser_trusted_dev is False


@pytest.mark.parametrize("value", [1024, 16 * 1024 * 1024])
def test_settings_browser_screenshot_bytes_accepts_finite_bounds(
    tmp_path: Path, value: int
) -> None:
    settings = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        browser_max_screenshot_bytes=value,
    )
    assert settings.browser_max_screenshot_bytes == value


def test_settings_browser_screenshot_bytes_rejects_above_finite_max(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            browser_max_screenshot_bytes=16 * 1024 * 1024 + 1,
        )


def test_settings_browser_env_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("N_AGENT_BROWSER_ENABLED", "true")
    monkeypatch.setenv("N_AGENT_BROWSER_DEFAULT_BACKEND", "host_cdp")
    monkeypatch.setenv("N_AGENT_BROWSER_ACTION_TIMEOUT", "60")
    monkeypatch.setenv("N_AGENT_BROWSER_POLL_INTERVAL_SECONDS", "5")
    monkeypatch.setenv("N_AGENT_BROWSER_GLOBAL_SESSION_LIMIT", "8")
    monkeypatch.setenv("N_AGENT_BROWSER_TRUSTED_DEV", "true")
    monkeypatch.setenv("N_AGENT_BROWSER_HOST_BRIDGE_URL", "http://127.0.0.1:8766")
    token_path = tmp_path / "browser_token"
    token_path.write_bytes(b"a" * 32 + b"\n")
    token_path.chmod(0o600)
    monkeypatch.setenv("N_AGENT_BROWSER_HOST_BRIDGE_TOKEN_PATH", str(token_path))
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )
    assert s.browser_enabled is True
    assert s.browser_default_backend == "host_cdp"
    assert s.browser_action_timeout == 60
    assert s.browser_poll_interval_seconds == 5
    assert s.browser_global_session_limit == 8
    assert s.browser_trusted_dev is True
    assert s.browser_host_bridge_url == "http://127.0.0.1:8766"
    assert s.browser_host_bridge_token_path == token_path


@pytest.mark.parametrize("backend", ["host_cdp", "container"])
def test_settings_browser_default_backend_accepts_valid(tmp_path: Path, backend: str):
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        browser_default_backend=backend,
    )
    assert s.browser_default_backend == backend


@pytest.mark.parametrize("backend", ["local", "docker", "", "invalid"])
def test_settings_browser_default_backend_rejects_invalid(tmp_path: Path, backend: str):
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            browser_default_backend=backend,
        )


@pytest.mark.parametrize("poll", [0, 6, 10, -1])
def test_settings_browser_poll_interval_rejects_out_of_bounds(tmp_path: Path, poll: int):
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            browser_poll_interval_seconds=poll,
        )


@pytest.mark.parametrize("poll", [1, 2, 3, 4, 5])
def test_settings_browser_poll_interval_accepts_bounds(tmp_path: Path, poll: int):
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        browser_poll_interval_seconds=poll,
    )
    assert s.browser_poll_interval_seconds == poll


@pytest.mark.parametrize("kwargs", [
    {"browser_action_timeout": 0},
    {"browser_navigation_timeout": 0},
    {"browser_max_observe_chars": 0},
    {"browser_max_observe_elements": 0},
    {"browser_max_screenshot_bytes": 100},
    {"browser_max_screenshot_pixels": 0},
    {"browser_screenshot_ttl_seconds": 0},
    {"browser_per_session_screenshot_quota": 0},
    {"browser_global_session_limit": 0},
    {"browser_host_grant_ttl_seconds": 0},
    {"browser_takeover_ttl_seconds": 0},
])
def test_settings_browser_validates_positive_bounds(tmp_path: Path, kwargs: dict):
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            **kwargs,
        )


def test_settings_browser_host_bridge_token_path_expands(tmp_path: Path):
    token_path = tmp_path / "token"
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        browser_host_bridge_token_path=str(token_path),
    )
    assert s.browser_host_bridge_token_path == token_path


# ---------------------------------------------------------------------------
# T13: Browser cross-field validation
# ---------------------------------------------------------------------------


def test_browser_host_cdp_requires_bridge_url(tmp_path: Path):
    """When browser_enabled + default_backend=host_cdp, bridge URL is required."""
    token_path = tmp_path / "token"
    token_path.write_bytes(b"a" * 32 + b"\n")
    token_path.chmod(0o600)
    with pytest.raises(ValidationError, match="browser_host_bridge_url is required"):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            browser_enabled=True,
            browser_default_backend="host_cdp",
            browser_host_bridge_token_path=str(token_path),
            browser_trusted_dev=True,
        )


def test_browser_host_cdp_requires_token_path(tmp_path: Path):
    """When browser_enabled + default_backend=host_cdp, token path is required."""
    with pytest.raises(ValidationError, match="browser_host_bridge_token_path is required"):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            browser_enabled=True,
            browser_default_backend="host_cdp",
            browser_host_bridge_url="http://127.0.0.1:8766",
            browser_trusted_dev=True,
        )


def test_browser_host_cdp_requires_trusted_dev(tmp_path: Path):
    """When browser_enabled + default_backend=host_cdp, trusted_dev must be True."""
    token_path = tmp_path / "token"
    token_path.write_bytes(b"a" * 32 + b"\n")
    token_path.chmod(0o600)
    with pytest.raises(ValidationError, match="browser_trusted_dev must be True"):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            browser_enabled=True,
            browser_default_backend="host_cdp",
            browser_host_bridge_url="http://127.0.0.1:8766",
            browser_host_bridge_token_path=str(token_path),
            browser_trusted_dev=False,
        )


def test_browser_container_requires_endpoint(tmp_path: Path):
    """When browser_enabled + default_backend=container, container endpoint is required."""
    with pytest.raises(ValidationError, match="browser_container_endpoint is required"):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            browser_enabled=True,
            browser_default_backend="container",
            browser_container_endpoint="",
        )


def test_browser_host_cdp_valid_when_all_config_present(tmp_path: Path):
    """When browser_enabled + default_backend=host_cdp and all required config
    is present, Settings construction succeeds."""
    token_path = tmp_path / "token"
    token_path.write_bytes(b"a" * 32 + b"\n")
    token_path.chmod(0o600)
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        browser_enabled=True,
        browser_default_backend="host_cdp",
        browser_host_bridge_url="http://127.0.0.1:8766",
        browser_host_bridge_token_path=str(token_path),
        browser_trusted_dev=True,
    )
    assert s.browser_default_backend == "host_cdp"
    assert s.browser_host_bridge_url == "http://127.0.0.1:8766"


def test_browser_validation_skipped_when_disabled(tmp_path: Path):
    """When browser_enabled=False, no cross-field validation is applied
    (allows constructing Settings without backend config)."""
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        browser_enabled=False,
        browser_default_backend="container",
        browser_container_endpoint="",
    )
    assert s.browser_enabled is False
    assert s.browser_container_endpoint == ""


# ---------------------------------------------------------------------------
# Artifact workbench (Task 1: config & runtime deps)
# ---------------------------------------------------------------------------

_ARTIFACT_ENV_KEYS = (
    "N_AGENT_ARTIFACTS_ENABLED",
    "N_AGENT_ARTIFACTS_ROOT",
    "N_AGENT_ARTIFACT_MAX_BYTES",
    "N_AGENT_ARTIFACT_PUBLISH_MAX_BYTES",
    "N_AGENT_ARTIFACT_INLINE_MAX_BYTES",
    "N_AGENT_PUBLISHED_BASE_URL",
    "N_AGENT_ARTIFACT_READ_MAX_BYTES",
    "N_AGENT_ARTIFACT_DIFF_MAX_BYTES",
    "N_AGENT_ARTIFACT_DIFF_MAX_LINES",
    "N_AGENT_ARTIFACT_DIFF_MAX_OUTPUT_CHARS",
    "N_AGENT_ARTIFACT_EXPORT_MAX_BYTES",
)


def _clean_artifact_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _ARTIFACT_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_settings_artifact_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clean_artifact_env(monkeypatch)
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )
    assert s.artifacts_enabled is True
    assert s.artifacts_root == Path("/app/locals/artifacts")
    assert s.artifact_max_bytes == 20 * 1024 * 1024
    assert s.artifact_publish_max_bytes == 10 * 1024 * 1024
    assert s.artifact_inline_max_bytes == 256 * 1024
    assert s.published_base_url == ""
    # T11: revision/export limit defaults (frozen snapshot sources).
    assert s.artifact_read_max_bytes == 64 * 1024
    assert s.artifact_diff_max_bytes == 1 * 1024 * 1024
    assert s.artifact_diff_max_lines == 20000
    assert s.artifact_diff_max_output_chars == 200000
    assert s.artifact_export_max_bytes == 50 * 1024 * 1024


@pytest.mark.parametrize("kwargs", [
    {"artifact_max_bytes": 0},
    {"artifact_max_bytes": -1},
    {"artifact_publish_max_bytes": 0},
    {"artifact_publish_max_bytes": -1},
    {"artifact_inline_max_bytes": 0},
    {"artifact_inline_max_bytes": -1},
    {"artifact_read_max_bytes": 0},
    {"artifact_read_max_bytes": -1},
    {"artifact_diff_max_bytes": 0},
    {"artifact_diff_max_bytes": -1},
    {"artifact_diff_max_lines": 0},
    {"artifact_diff_max_lines": -1},
    {"artifact_diff_max_output_chars": 0},
    {"artifact_diff_max_output_chars": -1},
    {"artifact_export_max_bytes": 0},
    {"artifact_export_max_bytes": -1},
])
def test_settings_artifact_size_limits_must_be_positive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict
):
    _clean_artifact_env(monkeypatch)
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            **kwargs,
        )


def test_settings_artifact_publish_max_le_max(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clean_artifact_env(monkeypatch)
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            artifact_max_bytes=100,
            artifact_publish_max_bytes=101,
            artifact_inline_max_bytes=50,
        )


def test_settings_artifact_inline_max_le_max(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clean_artifact_env(monkeypatch)
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            artifact_max_bytes=100,
            artifact_inline_max_bytes=101,
            artifact_publish_max_bytes=50,
        )


def test_settings_artifact_publish_equal_max_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clean_artifact_env(monkeypatch)
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        artifact_max_bytes=100,
        artifact_publish_max_bytes=100,
        artifact_inline_max_bytes=50,
    )
    assert s.artifact_publish_max_bytes == 100


def test_settings_artifact_inline_equal_max_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clean_artifact_env(monkeypatch)
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        artifact_max_bytes=100,
        artifact_inline_max_bytes=100,
        artifact_publish_max_bytes=50,
    )
    assert s.artifact_inline_max_bytes == 100


def test_settings_artifacts_root_path_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clean_artifact_env(monkeypatch)
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        artifacts_root="/tmp/artifacts",
    )
    assert s.artifacts_root == Path("/tmp/artifacts")


def test_settings_artifacts_root_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clean_artifact_env(monkeypatch)
    monkeypatch.setenv("N_AGENT_ARTIFACTS_ROOT", "/tmp/env-artifacts")
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )
    assert s.artifacts_root == Path("/tmp/env-artifacts")


def test_settings_artifact_env_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clean_artifact_env(monkeypatch)
    monkeypatch.setenv("N_AGENT_ARTIFACTS_ENABLED", "false")
    monkeypatch.setenv("N_AGENT_ARTIFACT_MAX_BYTES", "1024")
    monkeypatch.setenv("N_AGENT_ARTIFACT_PUBLISH_MAX_BYTES", "512")
    monkeypatch.setenv("N_AGENT_ARTIFACT_INLINE_MAX_BYTES", "128")
    monkeypatch.setenv("N_AGENT_PUBLISHED_BASE_URL", "https://cdn.example.com")
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
    )
    assert s.artifacts_enabled is False
    assert s.artifact_max_bytes == 1024
    assert s.artifact_publish_max_bytes == 512
    assert s.artifact_inline_max_bytes == 128
    assert s.published_base_url == "https://cdn.example.com"


@pytest.mark.parametrize("url,expected", [
    ("https://example.com", "https://example.com"),
    ("http://localhost:8201", "http://localhost:8201"),
    ("https://example.com/", "https://example.com"),
    ("http://example.com:8080", "http://example.com:8080"),
])
def test_settings_published_base_url_accepts_valid_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, expected: str
):
    _clean_artifact_env(monkeypatch)
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        published_base_url=url,
    )
    assert s.published_base_url == expected


@pytest.mark.parametrize("url", [
    "ftp://example.com",              # non-http scheme
    "file:///etc/passwd",             # non-http scheme
    "https://example.com/foo",        # path
    "https://example.com?q=1",        # query
    "https://example.com#frag",       # fragment
    "https://user:pass@example.com",  # userinfo
    "example.com",                    # relative, no scheme
    "//example.com",                  # relative, no scheme
    "/just/path",                     # relative path
    "https://",                       # no host
])
def test_settings_published_base_url_rejects_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
):
    _clean_artifact_env(monkeypatch)
    with pytest.raises(ValidationError):
        Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            published_base_url=url,
        )


def test_settings_published_base_url_empty_is_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clean_artifact_env(monkeypatch)
    s = Settings(
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        _env_file=None,
        published_base_url="",
    )
    assert s.published_base_url == ""


# ---------------------------------------------------------------------------
# Observability (OTel + profiling) settings
# ---------------------------------------------------------------------------

_OTEL_ENV_KEYS = (
    "N_AGENT_OTEL_ENABLED",
    "N_AGENT_OTEL_EXPORTER_OTLP_ENDPOINT",
    "N_AGENT_OTEL_TRACES_SAMPLE_RATIO",
    "N_AGENT_OTEL_GRAFANA_METRICS_BASE_URL",
    "N_AGENT_OTEL_GRAFANA_LOGS_BASE_URL",
    "N_AGENT_OTEL_GRAFANA_PROFILE_BASE_URL",
    "N_AGENT_OTEL_GRAFANA_TRACES_BASE_URL",
    "N_AGENT_OTEL_JAEGER_BASE_URL",
    "N_AGENT_PROFILING_ENABLED",
    "N_AGENT_PROFILING_PYROSCOPE_ENDPOINT",
    "N_AGENT_PROFILING_INTERVAL_SECONDS",
)


def _clean_otel_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _OTEL_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


class TestObservabilitySettings:
    def test_defaults(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _clean_otel_env(monkeypatch)
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
        )
        assert s.otel_enabled is False
        assert s.otel_exporter_otlp_endpoint == ""
        assert s.otel_traces_sample_ratio == 1.0
        assert s.otel_grafana_metrics_base_url == ""
        assert s.otel_grafana_logs_base_url == ""
        assert s.otel_grafana_profile_base_url == ""
        assert s.otel_grafana_traces_base_url == ""
        assert s.otel_jaeger_base_url == ""
        assert s.profiling_enabled is False
        assert s.profiling_pyroscope_endpoint == ""
        assert s.profiling_interval_seconds == 60

    def test_env_mapping(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _clean_otel_env(monkeypatch)
        monkeypatch.setenv("N_AGENT_OTEL_ENABLED", "true")
        monkeypatch.setenv("N_AGENT_OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel:4317")
        monkeypatch.setenv("N_AGENT_OTEL_TRACES_SAMPLE_RATIO", "0.5")
        monkeypatch.setenv("N_AGENT_OTEL_GRAFANA_METRICS_BASE_URL", "http://grafana:3000/d/nagent-metrics")
        monkeypatch.setenv("N_AGENT_OTEL_GRAFANA_LOGS_BASE_URL", "http://grafana:3000/d/nagent-logs")
        monkeypatch.setenv("N_AGENT_OTEL_GRAFANA_PROFILE_BASE_URL", "http://grafana:3000/d/nagent-profile")
        monkeypatch.setenv("N_AGENT_OTEL_JAEGER_BASE_URL", "http://jaeger:16686")
        monkeypatch.setenv("N_AGENT_PROFILING_ENABLED", "true")
        monkeypatch.setenv("N_AGENT_PROFILING_PYROSCOPE_ENDPOINT", "http://pyroscope:4040")
        monkeypatch.setenv("N_AGENT_PROFILING_INTERVAL_SECONDS", "120")
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
        )
        assert s.otel_enabled is True
        assert s.otel_exporter_otlp_endpoint == "http://otel:4317"
        assert s.otel_traces_sample_ratio == 0.5
        assert s.otel_grafana_metrics_base_url == "http://grafana:3000/d/nagent-metrics"
        assert s.otel_grafana_logs_base_url == "http://grafana:3000/d/nagent-logs"
        assert s.otel_grafana_profile_base_url == "http://grafana:3000/d/nagent-profile"
        assert s.otel_jaeger_base_url == "http://jaeger:16686"
        assert s.profiling_enabled is True
        assert s.profiling_pyroscope_endpoint == "http://pyroscope:4040"
        assert s.profiling_interval_seconds == 120

    @pytest.mark.parametrize("ratio", [1.5, -0.1, float("nan"), float("inf"), float("-inf")])
    def test_sample_ratio_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ratio: float
    ):
        _clean_otel_env(monkeypatch)
        with pytest.raises(ValidationError):
            Settings(
                sqlite_path=str(tmp_path / "sessions.db"),
                workspace_root=str(tmp_path),
                _env_file=None,
                otel_traces_sample_ratio=ratio,
            )

    @pytest.mark.parametrize("ratio", [0, 0.001, 0.5, 1])
    def test_sample_ratio_accepts_bounds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ratio: float
    ):
        _clean_otel_env(monkeypatch)
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            otel_traces_sample_ratio=ratio,
        )
        assert s.otel_traces_sample_ratio == ratio

    @pytest.mark.parametrize("endpoint", [
        "ftp://otel:4317",                     # non-http scheme
        "otel:4317",                           # no scheme
        "https://user:pass@otel:4317",         # userinfo
        "http://otel:4317?v=1",                # query
        "http://otel:4317#frag",               # fragment
        "http://",                             # no host
    ])
    def test_otlp_endpoint_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: str
    ):
        _clean_otel_env(monkeypatch)
        with pytest.raises(ValidationError):
            Settings(
                sqlite_path=str(tmp_path / "sessions.db"),
                workspace_root=str(tmp_path),
                _env_file=None,
                otel_enabled=True,
                otel_exporter_otlp_endpoint=endpoint,
            )

    @pytest.mark.parametrize("endpoint", ["http://otel:4317", "https://otel.example.com:4317"])
    def test_otlp_endpoint_accepts_valid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: str
    ):
        _clean_otel_env(monkeypatch)
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            otel_enabled=True,
            otel_exporter_otlp_endpoint=endpoint,
        )
        assert s.otel_exporter_otlp_endpoint == endpoint

    @pytest.mark.parametrize("field", [
        "otel_grafana_metrics_base_url",
        "otel_grafana_logs_base_url",
        "otel_grafana_profile_base_url",
        "otel_grafana_traces_base_url",
        "otel_jaeger_base_url",
    ])
    @pytest.mark.parametrize("url", [
        "ftp://example.com",
        "example.com",
        "https://user:pass@example.com",
        "https://example.com?q=1",
        "https://example.com#frag",
        "https://",
    ])
    def test_dashboard_base_url_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, url: str
    ):
        _clean_otel_env(monkeypatch)
        with pytest.raises(ValidationError):
            Settings(
                sqlite_path=str(tmp_path / "sessions.db"),
                workspace_root=str(tmp_path),
                _env_file=None,
                **{field: url},
            )

    def test_dashboard_base_url_accepts_valid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _clean_otel_env(monkeypatch)
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            otel_grafana_metrics_base_url="http://grafana:3000/d/nagent-metrics",
            otel_grafana_logs_base_url="http://grafana:3000/d/nagent-logs",
            otel_grafana_profile_base_url="http://grafana:3000/d/nagent-profile",
            otel_jaeger_base_url="http://jaeger:16686/search",
        )
        assert s.otel_grafana_metrics_base_url == "http://grafana:3000/d/nagent-metrics"
        assert s.otel_grafana_logs_base_url == "http://grafana:3000/d/nagent-logs"
        assert s.otel_grafana_profile_base_url == "http://grafana:3000/d/nagent-profile"
        assert s.otel_jaeger_base_url == "http://jaeger:16686/search"

    def test_profiling_enabled_requires_valid_endpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _clean_otel_env(monkeypatch)
        with pytest.raises(ValidationError):
            Settings(
                sqlite_path=str(tmp_path / "sessions.db"),
                workspace_root=str(tmp_path),
                _env_file=None,
                profiling_enabled=True,
                profiling_pyroscope_endpoint="",
            )

    @pytest.mark.parametrize("endpoint", ["ftp://pyroscope:4040", "pyroscope:4040", "not a url"])
    def test_profiling_enabled_rejects_invalid_endpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: str
    ):
        _clean_otel_env(monkeypatch)
        with pytest.raises(ValidationError):
            Settings(
                sqlite_path=str(tmp_path / "sessions.db"),
                workspace_root=str(tmp_path),
                _env_file=None,
                profiling_enabled=True,
                profiling_pyroscope_endpoint=endpoint,
            )

    @pytest.mark.parametrize("interval", [9, 301, 0, -1])
    def test_profiling_interval_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interval: int
    ):
        _clean_otel_env(monkeypatch)
        with pytest.raises(ValidationError):
            Settings(
                sqlite_path=str(tmp_path / "sessions.db"),
                workspace_root=str(tmp_path),
                _env_file=None,
                profiling_interval_seconds=interval,
            )

    @pytest.mark.parametrize("interval", [10, 60, 300])
    def test_profiling_interval_accepts_bounds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interval: int
    ):
        _clean_otel_env(monkeypatch)
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            profiling_interval_seconds=interval,
        )
        assert s.profiling_interval_seconds == interval

    def test_profiling_independent_of_otel(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # Profile 独立开启且 OTel 关闭合法
        _clean_otel_env(monkeypatch)
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            otel_enabled=False,
            profiling_enabled=True,
            profiling_pyroscope_endpoint="http://pyroscope:4040",
        )
        assert s.otel_enabled is False
        assert s.profiling_enabled is True

    def test_both_disabled_and_local_only_valid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _clean_otel_env(monkeypatch)
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            otel_enabled=False,
            otel_exporter_otlp_endpoint="",
            profiling_enabled=False,
            profiling_pyroscope_endpoint="",
        )
        assert s.otel_enabled is False
        assert s.otel_exporter_otlp_endpoint == ""
        assert s.profiling_enabled is False

    def test_unreachable_but_valid_endpoint_accepted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # 合法但不可达 endpoint 不作为配置错误拒绝启动；构造 Settings 不连接后端
        _clean_otel_env(monkeypatch)
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            otel_enabled=True,
            otel_exporter_otlp_endpoint="http://definitely-not-reachable.invalid:4317",
            profiling_enabled=True,
            profiling_pyroscope_endpoint="http://definitely-not-reachable.invalid:4040",
        )
        assert s.otel_enabled is True
        assert s.profiling_enabled is True

    def test_empty_endpoint_valid_when_disabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # otel_enabled=True 且 endpoint 为空 = local-only，合法
        _clean_otel_env(monkeypatch)
        s = Settings(
            sqlite_path=str(tmp_path / "sessions.db"),
            workspace_root=str(tmp_path),
            _env_file=None,
            otel_enabled=True,
            otel_exporter_otlp_endpoint="",
        )
        assert s.otel_exporter_otlp_endpoint == ""


def test_grafana_trace_url_is_validated(monkeypatch):
    monkeypatch.setenv("N_AGENT_OTEL_GRAFANA_TRACES_BASE_URL", "https://grafana.example.com/grafana/explore")
    settings = Settings(_env_file=None)
    assert settings.otel_grafana_traces_base_url == "https://grafana.example.com/grafana/explore"
    with pytest.raises(ValueError):
        Settings(_env_file=None, otel_grafana_traces_base_url="https://user:secret@grafana.example.com/explore")


def test_evaluation_enabled_by_default_and_env_can_disable(monkeypatch):
    monkeypatch.delenv('N_AGENT_EVALUATION_ENABLED', raising=False)
    assert Settings(_env_file=None).evaluation_enabled is True
    monkeypatch.setenv('N_AGENT_EVALUATION_ENABLED', 'false')
    assert Settings(_env_file=None).evaluation_enabled is False


# ---------------------------------------------------------------------------
# Evaluation 视觉/任务终态 B 类配置（plan T11）
# ---------------------------------------------------------------------------


def test_evaluation_vision_and_task_terminal_defaults():
    settings = Settings(_env_file=None)
    assert settings.evaluation_vision_enabled is False
    assert settings.evaluation_image_copy_key == ""
    assert settings.evaluation_task_terminal_enabled is False
    assert settings.evaluation_task_terminal_scan_seconds == 30
    assert settings.evaluation_task_terminal_verify_window_seconds == 600


def test_evaluation_vision_and_task_terminal_env_overrides(monkeypatch):
    monkeypatch.setenv("N_AGENT_EVALUATION_VISION_ENABLED", "true")
    monkeypatch.setenv("N_AGENT_EVALUATION_TASK_TERMINAL_ENABLED", "true")
    monkeypatch.setenv("N_AGENT_EVALUATION_TASK_TERMINAL_SCAN_SECONDS", "15")
    monkeypatch.setenv(
        "N_AGENT_EVALUATION_TASK_TERMINAL_VERIFY_WINDOW_SECONDS", "1200"
    )
    settings = Settings(_env_file=None)
    assert settings.evaluation_vision_enabled is True
    assert settings.evaluation_task_terminal_enabled is True
    assert settings.evaluation_task_terminal_scan_seconds == 15
    assert settings.evaluation_task_terminal_verify_window_seconds == 1200


@pytest.mark.parametrize(
    "field",
    ("evaluation_task_terminal_scan_seconds", "evaluation_task_terminal_verify_window_seconds"),
)
def test_evaluation_task_terminal_seconds_must_be_positive(field):
    with pytest.raises(ValueError):
        Settings(_env_file=None, **{field: 0})


def test_evaluation_task_terminal_requires_evaluation_enabled():
    with pytest.raises(ValueError, match="evaluation_task_terminal_enabled"):
        Settings(_env_file=None, evaluation_task_terminal_enabled=True, evaluation_enabled=False)


def test_evaluation_vision_requires_evaluation_enabled():
    with pytest.raises(ValueError, match="evaluation_vision_enabled"):
        Settings(_env_file=None, evaluation_vision_enabled=True, evaluation_enabled=False)

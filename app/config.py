import json
import re
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.task_config import (
    TaskConfig,
    TaskConfigValidationError,
    validate_task_config,
)


class Settings(BaseSettings):
    provider_base_url: str = Field(default="http://localhost:11434/v1")
    provider_api_key: str = Field(default="")
    provider_model: str = Field(default="qwen2.5")
    session_title_llm_enabled: bool = Field(default=False)
    sqlite_path: Path = Field(default=Path("locals/sessions.db"))
    workspace_root: Path = Field(default=Path.cwd())
    agent_iteration_limit: int = Field(default=10, ge=1, le=20)
    kb_enabled: bool = Field(default=False)
    kb_base_url: str = Field(default="")
    kb_default_top_k: int = Field(default=5, ge=1, le=50)
    kb_default_min_score: float = Field(default=0.5, ge=0, le=1)
    kb_timeout_seconds: float = Field(default=10, gt=0)
    web_fetch_enabled: bool = Field(default=True)
    web_fetch_timeout_seconds: float = Field(default=10, gt=0)
    web_fetch_max_bytes: int = Field(default=131072, ge=1024)
    web_fetch_allow_private_urls: bool = Field(default=False)
    mcp_connect_timeout_seconds: float = Field(default=10, gt=0)
    mcp_max_tools: int = Field(default=50, ge=1, le=500)
    mcp_max_schema_bytes: int = Field(default=65536, ge=1024)
    mcp_max_result_bytes: int = Field(default=262144, ge=1024)
    mcp_allow_private_hosts: bool = Field(default=False)
    gateway_enabled: bool = Field(default=True)
    # Migration maintenance window (config bundle import). Set by
    # docker/config-import.sh for the duration of an import and removed again
    # afterwards, so the user's own scheduler_enabled / feishu_enabled values
    # never have to be rewritten and restored.
    migration_maintenance: bool = Field(default=False)
    scheduler_enabled: bool = Field(default=True)
    scheduler_tick_seconds: float = Field(default=30, gt=0)
    scheduler_max_due_per_tick: int = Field(default=5, ge=1, le=100)
    scheduler_missed_grace_seconds: int = Field(default=300, ge=0)
    scheduler_lease_seconds: int = Field(default=900, ge=30)
    scheduler_execution_timeout_seconds: int = Field(default=600, ge=30, le=3600)
    scheduler_timezone: str = Field(default="Asia/Shanghai")
    feishu_enabled: bool = Field(default=False)
    feishu_app_id: str = Field(default="")
    feishu_app_secret: str = Field(default="")
    feishu_tenant_key: str = Field(default="")
    feishu_allowed_open_ids: list[str] | str = Field(default_factory=list)
    feishu_allowed_chat_ids: list[str] | str = Field(default_factory=list)
    skills_root: Path = Field(default=Path("/workspace/skills"))
    skills_inline_shell_enabled: bool = Field(default=False)
    skills_inline_shell_timeout: int = Field(default=10, ge=1, le=120)
    skills_max_view_bytes: int = Field(default=131072, ge=1024)
    skills_max_count: int = Field(default=200, ge=1, le=2000)

    # Skill 自进化配置
    skills_creation_nudge_interval: int = Field(default=10)
    skills_background_review_enabled: bool = Field(default=True)
    skills_background_review_max_iterations: int = Field(default=16)
    skills_background_review_timeout_seconds: int = Field(default=120)
    skills_background_review_max_concurrent: int = Field(default=1)
    skills_write_approval: bool = Field(default=False)
    skills_guard_agent_created: bool = Field(default=True)
    skills_backup_enabled: bool = Field(default=True)
    skills_backup_keep: int = Field(default=10)
    skills_archive_not_delete: bool = Field(default=True)

    # Skill Curator 周期维护配置
    skills_curator_enabled: bool = Field(default=True)
    skills_curator_interval_hours: int = Field(default=168, ge=1)
    skills_curator_min_idle_hours: float = Field(default=2.0, gt=0)
    skills_curator_stale_after_days: int = Field(default=30, ge=1)
    skills_curator_archive_after_days: int = Field(default=90, ge=1)
    skills_curator_prune_seeds: bool = Field(default=False)
    skills_curator_consolidate: bool = Field(default=False)
    skills_curator_consolidate_max_iterations: int = Field(default=64, ge=1)

    # Restricted host-terminal bridge (disabled unless every required value is set)
    host_terminal_enabled: bool = Field(default=False)
    host_terminal_bridge_url: str = Field(default="")
    host_terminal_policy_path: Path | None = Field(default=None)
    host_terminal_token_path: Path | None = Field(default=None)
    host_terminal_host_workspace_root: Path | None = Field(default=None)
    host_terminal_host_skills_root: Path | None = Field(default=None)
    host_terminal_tool_timeout_seconds: int = Field(default=120, ge=1, le=3600)
    host_terminal_bridge_timeout_seconds: int = Field(default=120, ge=1, le=3600)
    host_terminal_connect_timeout_seconds: float = Field(default=2.0, gt=0, le=60)
    host_terminal_transfer_margin_seconds: float = Field(default=5.0, gt=0, le=60)
    host_terminal_max_response_bytes: int = Field(default=1048576, ge=1024)
    host_terminal_max_stdout_bytes: int = Field(default=65536, ge=1)
    host_terminal_max_stderr_bytes: int = Field(default=16384, ge=1)
    host_terminal_max_concurrency: int = Field(default=1, ge=1)

    # 图片持久化：photo-upload 产出的 OSS 签名 URL 约 1h 过期，飞书投递时重传为
    # 永久 image_key，而 Dashboard Chat 存的是原始临时 URL、过期后裂图。后端在
    # 工具成功时把图片落地到 image_store_dir，经 /chat/images/{id} 永久对外服务。
    image_store_dir: Path = Field(default=Path("locals/images"))
    dashboard_base_url: str = Field(default="http://localhost:8201")

    # Plugin 配置
    plugins_root: Path = Field(default=Path("/workspace/plugins"))
    plugins_enabled: list[str] | str = Field(default_factory=lambda: ["hello"])
    plugins_disabled: list[str] | str = Field(default_factory=list)
    plugins_safe_mode: bool = Field(default=False)
    enable_project_plugins: bool = Field(default=False)
    enable_plugin_entrypoints: bool = Field(default=False)
    plugin_tool_timeout_seconds: int = Field(default=30, ge=1, le=300)
    # override allowlist: 非空时仅允许名单内插件加载，精确匹配（不支持前缀/glob）
    plugins_override_allowlist: list[str] | str = Field(default_factory=list)
    # hook 执行超时（秒），覆盖 plugin_tool_timeout_seconds 的默认 30s 仅用于 hook 场景
    plugin_hook_timeout_seconds: float = Field(default=5.0, gt=0, le=60)

    # 外部记忆配置
    external_memory_provider: str | None = None
    external_memory_enabled_providers: list[str] | None = None
    external_memory_path: str = "./locals/external-memory"
    external_memory_memory_limit: int = 4000
    external_memory_user_limit: int = 2000
    # project_root 复用 workspace_root，不需要新增配置

    # 沙盒配置
    sandbox_enabled: bool = Field(default=False)
    sandbox_type: str = Field(default="docker")
    sandbox_timeout_seconds: int = Field(default=300, gt=0)
    sandbox_max_tool_calls: int = Field(default=50, ge=1)
    sandbox_max_stdout_bytes: int = Field(default=50000, ge=1024)
    sandbox_max_stderr_bytes: int = Field(default=10000, ge=1024)
    sandbox_summary_max_stdout_bytes: int = Field(default=2000, ge=256)
    sandbox_summary_max_stderr_bytes: int = Field(default=500, ge=128)
    sandbox_docker_image: str = Field(default="python:3.11-slim")
    sandbox_docker_cpus: float = Field(default=1.0, gt=0)
    sandbox_docker_memory_mb: int = Field(default=512, ge=64)
    sandbox_docker_network: bool = Field(default=False)
    sandbox_callback_tools: list[str] | str = Field(
        default_factory=lambda: [
            "read_file", "write_file", "search_files", "patch",
            "web_extract", "web_search",
        ]
    )
    sandbox_web_search_enabled: bool = Field(default=True)
    sandbox_search_provider: str = Field(default="duckduckgo")
    sandbox_idle_seconds: int = Field(default=900, gt=0)
    sandbox_release_wait_timeout_seconds: int = Field(default=30, gt=0)
    sandbox_docker_host_workspace_root: Path | None = Field(default=None)
    sandbox_docker_host_locals_root: Path | None = Field(default=None)
    sandbox_scratch_root: Path | None = Field(default=None)

    # ACP 配置
    acp_host_workspace_root: Path | None = Field(default=None)
    acp_container_workspace_root: Path | None = Field(default=None)

    # 上下文压缩配置
    context_compression_enabled: bool = True
    context_length: int = Field(default=32000, ge=1024)
    context_compression_threshold: float = Field(default=0.50, gt=0, le=1)
    context_compression_target_ratio: float = Field(default=0.20, gt=0, le=1)
    context_compression_tail_budget_enabled: bool = False
    context_compression_protect_first_n: int = Field(default=3, ge=0)
    context_compression_protect_last_n: int = Field(default=10, ge=0)
    context_compression_cooldown_seconds: int = Field(default=300, ge=0)

    # Policy 治理配置
    # Turn
    agent_turn_timeout_seconds: int = Field(default=900, gt=0)
    # LLM
    llm_fallback_enabled: bool = Field(default=False)
    # Memory
    memory_cross_session_read_enabled: bool = Field(default=False)
    memory_unattended_write_enabled: bool = Field(default=False)
    # Budget
    budget_max_wall_seconds: int = Field(default=900, gt=0)
    budget_max_llm_calls: int = Field(default=10, gt=0)
    budget_max_tool_calls: int = Field(default=100, gt=0)
    budget_max_token_cost: int | None = Field(default=None, ge=0)
    budget_max_usd_cost: Decimal | None = Field(default=None, ge=0)
    # Budget -- Sandbox 累计配额
    budget_max_sandbox_seconds: float | None = Field(default=None, ge=0)
    budget_max_sandbox_cpu_seconds: float | None = Field(default=None, ge=0)
    budget_max_sandbox_memory_mb_seconds: float | None = Field(default=None, ge=0)
    budget_max_sandbox_callback_calls: int | None = Field(default=None, ge=0)
    # Gateway
    gateway_confirmation_ttl_seconds: int = Field(default=900, gt=0)
    gateway_require_actor_for_managed_actions: bool = Field(default=True)
    # InformationFlow
    information_log_llm_payloads: bool = Field(default=False)
    information_store_usage_payloads: bool = Field(default=True)
    information_redact_secrets: bool = Field(default=True)

    # Task 子域配置 (T18 S3). N_AGENT_TASK_ 前缀.
    # 基础时长与并发
    task_enabled: bool = Field(default=True)
    task_dispatch_interval_seconds: int = Field(default=30, gt=0)
    task_lease_seconds: int = Field(default=900, gt=0)
    task_heartbeat_timeout_seconds: int = Field(default=300, gt=0)
    task_max_runtime_seconds: int = Field(default=3600, gt=0)
    task_failure_limit: int = Field(default=3, ge=1)  # 映射 Task.max_retries 默认
    task_max_concurrency: int = Field(default=4, ge=1)
    task_shutdown_grace_seconds: int = Field(default=30, gt=0)
    # 审批 note 上限（C 类可配，env N_AGENT_TASK_NOTE_MAX_CODEPOINTS）
    task_note_max_codepoints: int = Field(default=2000, ge=1)
    # 规划与附件上限（下游 T13/T16/T19 依赖）
    task_planning_max_children: int = Field(default=20, ge=1)
    task_goal_max_turns: int = Field(default=10, ge=1)
    task_attachment_max_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    task_attachment_task_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    # 附件根路径（相对路径在 main.py 装配时 resolve 到 workspace_root 下）
    task_attachments_root: Path = Field(default=Path("locals/task-attachments"))

    # Browser 子域配置 (B class env-only). N_AGENT_BROWSER_ 前缀.
    # disabled unless explicitly enabled; container backend is the default.
    browser_enabled: bool = Field(default=False)
    browser_default_backend: str = Field(default="container")
    browser_container_endpoint: str = Field(default="")
    browser_container_profile_runtime_endpoint: str = Field(default="")
    browser_container_novnc_endpoint: str = Field(default="http://browser:6080")
    browser_action_timeout: int = Field(default=30, gt=0)
    browser_navigation_timeout: int = Field(default=30, gt=0)
    browser_max_observe_chars: int = Field(default=4000, ge=1, le=20000)
    browser_max_observe_elements: int = Field(default=80, ge=1, le=200)
    browser_max_screenshot_bytes: int = Field(
        default=1048576,
        ge=1024,
        le=16 * 1024 * 1024,
    )
    browser_max_screenshot_pixels: int = Field(default=10_000_000, ge=1)
    browser_screenshot_ttl_seconds: int = Field(default=86400, gt=0)
    browser_per_session_screenshot_quota: int = Field(default=20, ge=1)
    browser_poll_interval_seconds: int = Field(default=2, ge=1, le=5)
    browser_global_session_limit: int = Field(default=4, ge=1)
    browser_host_bridge_url: str = Field(default="")
    browser_host_bridge_token_path: Path | None = Field(default=None)
    browser_host_grant_ttl_seconds: int = Field(default=300, gt=0)
    browser_takeover_ttl_seconds: int = Field(default=60, gt=0)
    browser_trusted_dev: bool = Field(default=False)

    # Artifact 制品工作台配置
    artifacts_enabled: bool = Field(default=True)
    artifacts_root: Path = Field(default=Path("/app/locals/artifacts"))
    artifact_max_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    artifact_publish_max_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    artifact_inline_max_bytes: int = Field(default=256 * 1024, gt=0)
    published_base_url: str = Field(default="")
    # Artifact revision/export limits (T11): frozen snapshots are constructed
    # from these in the composition root (ArtifactServiceConfig /
    # ArtifactExporterConfig); the Application layer never reads Settings.
    # gt=0 rejects non-positive values at construction time.
    artifact_read_max_bytes: int = Field(default=64 * 1024, gt=0)
    artifact_diff_max_bytes: int = Field(default=1 * 1024 * 1024, gt=0)
    artifact_diff_max_lines: int = Field(default=20000, gt=0)
    artifact_diff_max_output_chars: int = Field(default=200000, gt=0)
    artifact_export_max_bytes: int = Field(default=50 * 1024 * 1024, gt=0)

    # Delegation 子域配置（多 Agent 委派与并行）. N_AGENT_DELEGATION_ 前缀.
    # 默认全部关闭，三开关渐进开放（enabled 总开关 + realtime/task 分开关）.
    delegation_enabled: bool = Field(default=False)
    delegation_realtime_enabled: bool = Field(default=False)
    delegation_task_enabled: bool = Field(default=False)
    delegation_max_children: int = Field(default=8, ge=1)
    delegation_max_concurrency: int = Field(default=8, ge=1)
    delegation_max_concurrency_per_parent: int = Field(default=3, ge=1)
    delegation_max_runtime_seconds: int = Field(default=1800, gt=0)
    delegation_member_max_runtime_seconds: int = Field(default=900, gt=0)
    delegation_max_total_tokens: int = Field(default=100000, gt=0)
    delegation_max_tokens_per_child: int = Field(default=50000, gt=0)
    delegation_result_max_bytes: int = Field(default=65536, gt=0)
    delegation_structured_result_max_bytes: int = Field(default=32768, gt=0)
    delegation_event_payload_max_bytes: int = Field(default=32768, gt=0)
    delegation_member_max_retries: int = Field(default=1, ge=1)
    delegation_cancel_retry_max_attempts: int = Field(default=5, ge=1)
    delegation_cancel_retry_max_backoff_seconds: int = Field(default=60, gt=0)

    # Observability 配置（B 类启动期 env-only，Dashboard 无写入口）. N_AGENT_ 前缀.
    # OTel tracing 总开关；endpoint 为空表示 local-only（ConsoleSpanExporter）
    otel_enabled: bool = Field(default=False)
    # B 类启动期 env-only；每个命名详情正文的 UTF-8 字节上限。
    otel_content_max_bytes: int = Field(default=1024000, gt=0)
    # 仅支持显式 http/https 的 gRPC endpoint（http 对应 insecure、https 验证系统 CA），
    # 禁止 userinfo/query/fragment，不提供关闭 TLS 验证的开关
    otel_exporter_otlp_endpoint: str = Field(default="")
    otel_traces_sample_ratio: float = Field(
        default=1.0, ge=0, le=1, allow_inf_nan=False
    )
    # 以下 base_url 仅浏览器外链用途，非空须为合法 http/https URL；
    # Metric/Log/Profile 分别对应 Grafana 大盘，Trace 对应 Grafana Explore（Tempo）
    otel_grafana_metrics_base_url: str = Field(default="")
    otel_grafana_logs_base_url: str = Field(default="")
    otel_grafana_profile_base_url: str = Field(default="")
    otel_grafana_traces_base_url: str = Field(default="")
    # Legacy explicit Jaeger link; new deployments use Grafana traces above.
    otel_jaeger_base_url: str = Field(default="")
    # Profiling 独立于 otel_enabled；启用须提供合法 http/https 上传地址
    profiling_enabled: bool = Field(default=False)
    profiling_pyroscope_endpoint: str = Field(default="")
    profiling_interval_seconds: int = Field(default=60, ge=10, le=300)

    # 定价目录配置（B 类启动期 env-only，Dashboard 无写入口）
    # 目录 JSON 路径；为空表示成本目录不可用（成本按 pricing_unavailable 处理）
    pricing_catalog_path: str = Field(default="")
    # 目录内容的预期 SHA-256（64 位十六进制小写）；两服务部署必须提供同一预
    # 期值；为空按目录不可用处理
    pricing_catalog_expected_sha256: str = Field(default="")
    # 受信计价身份映射（B 类启动期 env-only，Dashboard 无写入口）。JSON 数
    # 组，每项 {"provider_id","requested_model","billing_provider","billing_model"}
    # 均为非空字符串；由组合根解析为 (provider_id, requested_model) ->
    # (billing_provider, billing_model) 精确映射并绑定到运行时 provider 持有
    # 器。未配置或无命中 => 成本按 identity_unresolved 处理，不猜测计价身份；
    # 请求 options、URL、响应模型不参与映射。
    model_billing_identity_map: str = Field(default="")

    # Evaluation producer 接收端配置（B 类启动期 env-only，Dashboard 无写
    # 入口）。服务专属 Bearer 凭据（绑定 service=n-kb）；为空表示 producer
    # 通道关闭（所有请求 401）。禁止硬编码默认凭据，凭据不落库不进日志。
    evaluation_producer_token: str = Field(default="")
    # 单条 producer 消息 UTF-8 字节上限（与证据快照 2MiB 上限对齐；超限 413）
    evaluation_producer_max_bytes: int = Field(default=2097152, gt=0)
    # agent_run 实验目标的 N-Agent 服务地址（#3，B 类 env-only）：CLI 进
    # 程不重建应用全图，agent_run 目标经该地址的 OpenAI 兼容端点执行；
    # 空串 = agent_run 目标未接线（CompositeTargetRunner 按
    # target_unwired 诚实上报，不影响 retrieval 目标）
    evaluation_agent_base_url: str = Field(default="")

    # Evaluation 子域总闸与生命周期上限（B 类启动期 env-only，Dashboard 无
    # 写入口）。evaluation_enabled=False 时整个子域不装配（worker/路由/
    # 捕获 hook/Judge 调用全部缺省，E2E 兼容）；True 时装配失败 fail-fast。
    evaluation_enabled: bool = Field(default=True)
    # 评估独立账本 DB 与证据正文目录（与业务 sessions.db 分离）
    evaluation_ledger_path: str = Field(default="locals/evaluations.db")
    evaluation_snapshots_root: str = Field(default="locals/evaluation_snapshots")
    # 审核后导出数据集根目录（B 类 env-only，T21 受控导出）：导出
    # manifest 与 fixture/rubric 落盘位置，相对路径在装配时 resolve 到
    # workspace_root 下
    evaluation_export_datasets_root: str = Field(
        default="locals/evaluation-datasets"
    )
    # C 类 worker 并发的 B 类部署上限（C evaluation_worker_concurrency 不得
    # 超过此值；跨字段约束在 domain validate_evaluation_config 单一来源）
    evaluation_worker_max_concurrency: int = Field(default=4, ge=1, le=16)
    # worker C 类基线（DB 覆盖可改；当前装配下启动期生效）
    evaluation_worker_concurrency: int = Field(default=1, ge=1)
    evaluation_worker_lease_seconds: int = Field(default=300, gt=0)
    evaluation_worker_shutdown_grace_seconds: int = Field(default=30, gt=0)
    # Judge 日调用预算（C 类基线；0 = 不设上限）
    evaluation_daily_call_ceiling: int = Field(default=0, ge=0)
    # 捕获 C 类基线：抽样率/policy 版本（DB 覆盖可热改，捕获点即时生效）
    evaluation_capture_enabled: bool = Field(default=False)
    evaluation_sampling_rate: float = Field(
        default=0.0, ge=0, le=1, allow_inf_nan=False
    )
    evaluation_failure_sampling_rate: float = Field(
        default=0.0, ge=0, le=1, allow_inf_nan=False
    )
    evaluation_sampling_policy_version: str = Field(default="capture-sampling-v1")
    # 捕获队列容量（B 类生命周期上限；C 并发/队列不得超过 B 允许范围）
    evaluation_capture_queue_maxsize: int = Field(default=1000, ge=1)
    # 证据正文保留天数（B 类保留边界；TTL 回收；spec 13 快照保留 7 天）
    evaluation_evidence_retention_days: int = Field(default=7, ge=1)
    # 待执行作业上限（B 类容量边界；spec 343 默认 10000）
    evaluation_max_pending_jobs: int = Field(default=10000, ge=1)
    # 证据目录总容量上限（B 类容量边界；spec 343 默认 256 MiB）
    evaluation_max_evidence_bytes: int = Field(
        default=256 * 1024 * 1024, gt=0
    )
    # Langfuse sink 连接（B 类启动期绑定；四字段须同时为空或同时非空，
    # 部分设置在装配期 fail-fast）。base_url 有意不走 Settings 的
    # _validate_http_url（n2）：默认空 = sink 禁用必须放行（gating 语义
    # 与 provider_base_url 的"总以非空装配"不同），非空时的 scheme/host/
    # 内嵌凭据校验保持在装配期由 LangfuseScoreSink._validate_base_url
    # 执行（组合根 fail-fast）
    evaluation_langfuse_base_url: str = Field(default="")
    evaluation_langfuse_public_key: str = Field(default="")
    evaluation_langfuse_secret_key: str = Field(default="")
    evaluation_langfuse_project: str = Field(default="")
    # Judge 独立 Provider 连接（B 类启动期绑定；三字段须同时为空或同时
    # 非空，部分设置在装配期 fail-fast）。base_url 同上：禁用态（空串）
    # 不校验，非空时由 judge provider 构造期校验（保持装配期校验）
    evaluation_judge_provider_base_url: str = Field(default="")
    evaluation_judge_provider_api_key: str = Field(default="")
    evaluation_judge_provider_model: str = Field(default="")
    evaluation_judge_timeout_seconds: int = Field(default=60, ge=5, le=600)
    # 线上评估会话类型准入白名单（C 类基线；逗号分隔 env 串，未设置走
    # 默认 "dashboard"，显式空串 = 关闭会话评估；解析归一单一来源在
    # application evaluation_config，非法值启动 fail-fast）
    evaluation_session_source_allowlist: str = Field(default="dashboard")
    # 线上评估 run_context 扩展总开关（B 类启动期 env-only，Dashboard 无
    # 写入口；任务安全策略 A/B/C 三类中的 B 类）。同时约束采集端
    # （ContextService/AgentGraph 候选收集与 capture 快照嵌入）与 Judge
    # 外发（部署级授权读取函数）；关闭时不建立来源副本，快照维持原形，
    # 已冻结 run_context 的快照外发按 redacted_evidence 跳过。按部署生效
    # （重启后），不假定环境变量热加载。默认开启（2026-12-15 产品决策），
    # 部署可用 N_AGENT_EVALUATION_RUN_CONTEXT_ENABLED=false 显式关闭。
    evaluation_run_context_enabled: bool = Field(default=True)
    # 线上评估视觉 Judge 总开关（B 类启动期 env-only，Dashboard 无写入口；
    # 任务安全策略 A/B/C 三类中的 B 类）。四条件 AND 门之一：关闭时任何
    # 图片不出站（vision 定义作业按 capability_disabled 跳过）；开启后仍
    # 需 C 类 evaluation_vision_data_release_enabled 数据释放允许、独立
    # vision Provider（supports_vision=True）与预算足够（worker 预留路径）。
    # 按部署生效（重启后），不假定环境变量热加载。默认 False。
    evaluation_vision_enabled: bool = Field(default=False)
    # 评估图片副本 Fernet 密钥（B 类启动期 env-only，Dashboard 无写入口）。
    # 空串 = 首次装配时生成并持久化到 {evaluation_ledger_path 所在目录}/
    # evaluation_image.key（0600）；非空必须是合法 Fernet 密钥（非法值装配
    # 期 fail-fast）。凭据不落库不进日志。
    evaluation_image_copy_key: str = Field(default="")
    # 线上评估任务终态 reconciler 总开关（B 类启动期 env-only，Dashboard
    # 无写入口；任务安全策略 A/B/C 三类中的 B 类）。开启后组合根装配
    # EvaluationTaskTerminalService 并在 lifespan 启动周期扫描循环（启动
    # 即扫一次）；关闭时循环永不启动，已落库任务关联不补查。依赖 task
    # 与 artifact 子域（终态补查/制品核验端口），任一缺失装配期 fail-fast。
    evaluation_task_terminal_enabled: bool = Field(default=False)
    # 终态扫描循环间隔秒数（B 类；>0）
    evaluation_task_terminal_scan_seconds: int = Field(default=30, gt=0)
    # 终态后制品完成确认重查期秒数（B 类；绝对截止持久化于关联记录，
    # 重启不续期；>0）
    evaluation_task_terminal_verify_window_seconds: int = Field(
        default=600, gt=0
    )

    model_config = SettingsConfigDict(env_file=".env", env_prefix="N_AGENT_", extra="ignore")

    @staticmethod
    def _validate_http_url(value: str, field_name: str) -> str:
        """Validate an optional http/https URL: empty is allowed; non-empty
        must have an explicit http/https scheme, a host, and no
        userinfo/query/fragment."""
        if value == "":
            return value
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(
                f"{field_name} must be an http/https URL "
                f"(invalid scheme: {parsed.scheme!r})"
            )
        if not parsed.netloc:
            raise ValueError(
                f"{field_name} must include a host "
                f"(relative URLs are not allowed)"
            )
        if parsed.username or parsed.password:
            raise ValueError(f"{field_name} must not contain userinfo")
        if parsed.query:
            raise ValueError(f"{field_name} must not contain a query")
        if parsed.fragment:
            raise ValueError(f"{field_name} must not contain a fragment")
        return value

    @field_validator("pricing_catalog_expected_sha256")
    @classmethod
    def validate_pricing_catalog_expected_sha256(cls, value: str) -> str:
        # 非空时必须是 64 位十六进制小写（与目录内容的 SHA-256 核对格式一致）
        if value != "" and not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError(
                "pricing_catalog_expected_sha256 must be 64 lowercase hex chars "
                f"(got {len(value)} chars)"
            )
        return value

    @field_validator("otel_exporter_otlp_endpoint")
    @classmethod
    def validate_otel_exporter_otlp_endpoint(cls, value: str) -> str:
        return cls._validate_http_url(
            value, "otel_exporter_otlp_endpoint"
        )

    @field_validator(
        "otel_grafana_metrics_base_url",
        "otel_grafana_logs_base_url",
        "otel_grafana_profile_base_url",
        "otel_grafana_traces_base_url",
        "otel_jaeger_base_url",
        "profiling_pyroscope_endpoint",
    )
    @classmethod
    def validate_observability_urls(cls, value: str) -> str:
        # field name is not known per-field here; use a generic message with
        # the value itself for context
        return cls._validate_http_url(value, "observability base/endpoint URL")

    @model_validator(mode="after")
    def _validate_profiling_config(self) -> "Settings":
        """When profiling_enabled is True, a valid pyroscope upload endpoint
        is required. No validation when disabled (allows local-only mode)."""
        if self.profiling_enabled:
            if not self.profiling_pyroscope_endpoint.strip():
                raise ValueError(
                    "profiling_pyroscope_endpoint is required when "
                    "profiling_enabled is True"
                )
        return self

    @field_validator("sandbox_type")
    @classmethod
    def validate_sandbox_type(cls, value: str) -> str:
        if value not in ("local", "docker"):
            raise ValueError(
                f"invalid sandbox_type: {value!r} (must be 'local' or 'docker')"
            )
        return value

    @field_validator("browser_default_backend")
    @classmethod
    def validate_browser_default_backend(cls, value: str) -> str:
        if value not in ("host_cdp", "container"):
            raise ValueError(
                f"invalid browser_default_backend: {value!r} "
                "(must be 'host_cdp' or 'container')"
            )
        return value

    @model_validator(mode="after")
    def _validate_evaluation_subsystem(self) -> "Settings":
        # C 并发基线不得超过 B 类部署上限（domain validate_evaluation_config
        # 对 DB 覆盖层执行同一约束；此处为 env 基线的启动期同源校验）
        if self.evaluation_worker_concurrency > self.evaluation_worker_max_concurrency:
            raise ValueError(
                "evaluation_worker_concurrency must be <= "
                "evaluation_worker_max_concurrency"
            )
        # 视觉/终态是评估子域的能力开关（B 类）：总闸关闭时开启子开关是
        # 矛盾配置（静默 no-op 会掩盖部署错误），启动期 fail-fast
        if self.evaluation_vision_enabled and not self.evaluation_enabled:
            raise ValueError(
                "evaluation_vision_enabled=True requires evaluation_enabled"
                "=True（评估子域总闸关闭时视觉能力不可用）"
            )
        if (
            self.evaluation_task_terminal_enabled
            and not self.evaluation_enabled
        ):
            raise ValueError(
                "evaluation_task_terminal_enabled=True requires "
                "evaluation_enabled=True（评估子域总闸关闭时终态补查不可用）"
            )
        return self

    @model_validator(mode="after")
    def _validate_context_compression_ratios(self) -> "Settings":
        if self.context_compression_target_ratio >= self.context_compression_threshold:
            raise ValueError(
                "context_compression_target_ratio must be less than "
                "context_compression_threshold"
            )
        return self

    @model_validator(mode="after")
    def _validate_task_subsystem(self) -> "Settings":
        # 重叠的跨字段规则复用 domain 层单一权威校验（与
        # app/application/task_config_service.py 的 DB 覆盖层共用），
        # 构造 TaskConfig 的字段映射与 _env_config 保持一致。
        try:
            validate_task_config(
                TaskConfig(
                    task_max_concurrency=self.task_max_concurrency,
                    task_lease_seconds=self.task_lease_seconds,
                    task_heartbeat_timeout_seconds=self.task_heartbeat_timeout_seconds,
                    task_max_runtime_seconds=self.task_max_runtime_seconds,
                    task_goal_max_turns=self.task_goal_max_turns,
                    task_attachment_max_bytes=self.task_attachment_max_bytes,
                    task_attachment_task_max_bytes=self.task_attachment_task_max_bytes,
                    task_failure_limit=self.task_failure_limit,
                    note_max_codepoints=self.task_note_max_codepoints,
                ),
                self.task_dispatch_interval_seconds,
            )
        except TaskConfigValidationError as exc:
            # 统一为 ValueError，保持启动 fail-fast 且由 pydantic 包装成
            # ValidationError（与既有测试口径一致）。
            raise ValueError(str(exc)) from exc
        # attachments_root: 拒绝 ".." 穿越；不以字符串前缀代替路径校验
        #（路径字段不入 TaskConfig，校验保留在 Settings 本地）
        if any(part == ".." for part in self.task_attachments_root.parts):
            raise ValueError(
                "task_attachments_root must not contain '..' traversal"
            )
        return self

    @model_validator(mode="after")
    def _validate_browser_backend_config(self) -> "Settings":
        """Cross-field validation for browser backend configuration.

        When browser_enabled is True and the default backend is host_cdp,
        require the host bridge URL, token path, and trusted_dev flag. When
        the default backend is container, require the container endpoint.
        When browser_enabled is False, no validation is applied (allows
        constructing Settings without backend config in disabled mode).
        """
        if not self.browser_enabled:
            return self
        if self.browser_default_backend == "host_cdp":
            if not self.browser_host_bridge_url.strip():
                raise ValueError(
                    "browser_host_bridge_url is required when "
                    "browser_default_backend is host_cdp"
                )
            if self.browser_host_bridge_token_path is None:
                raise ValueError(
                    "browser_host_bridge_token_path is required when "
                    "browser_default_backend is host_cdp"
                )
            if not self.browser_trusted_dev:
                raise ValueError(
                    "browser_trusted_dev must be True when "
                    "browser_default_backend is host_cdp (host Chrome access "
                    "requires explicit trusted_dev opt-in)"
                )
        elif self.browser_default_backend == "container":
            if not self.browser_container_endpoint.strip():
                raise ValueError(
                    "browser_container_endpoint is required when "
                    "browser_default_backend is container"
                )
        return self

    @model_validator(mode="after")
    def _validate_artifact_size_bounds(self) -> "Settings":
        if self.artifact_publish_max_bytes > self.artifact_max_bytes:
            raise ValueError(
                "artifact_publish_max_bytes must be <= artifact_max_bytes"
            )
        if self.artifact_inline_max_bytes > self.artifact_max_bytes:
            raise ValueError(
                "artifact_inline_max_bytes must be <= artifact_max_bytes"
            )
        return self

    @model_validator(mode="after")
    def _validate_delegation_bounds(self) -> "Settings":
        """Cross-field validation for Delegation subsystem configuration."""
        if self.delegation_max_concurrency_per_parent > self.delegation_max_concurrency:
            raise ValueError(
                "delegation_max_concurrency_per_parent must be <= "
                "delegation_max_concurrency"
            )
        if self.delegation_member_max_runtime_seconds > self.delegation_max_runtime_seconds:
            raise ValueError(
                "delegation_member_max_runtime_seconds must be <= "
                "delegation_max_runtime_seconds"
            )
        if self.delegation_max_tokens_per_child > self.delegation_max_total_tokens:
            raise ValueError(
                "delegation_max_tokens_per_child must be <= "
                "delegation_max_total_tokens"
            )
        return self

    @model_validator(mode="after")
    def _validate_published_base_url(self) -> "Settings":
        """Validate/normalize published_base_url to either empty string or an
        http/https origin with no path/query/fragment/userinfo. A trailing
        slash on an otherwise clean origin is stripped; any other path is
        rejected. Relative URLs (no scheme/netloc) are rejected.
        """
        url = self.published_base_url
        if url == "":
            return self
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(
                f"published_base_url must be an http/https origin "
                f"(invalid scheme: {parsed.scheme!r})"
            )
        if not parsed.netloc:
            raise ValueError(
                "published_base_url must include a host "
                "(relative URLs are not allowed)"
            )
        if parsed.username or parsed.password:
            raise ValueError(
                "published_base_url must not contain userinfo"
            )
        if parsed.path not in ("", "/"):
            raise ValueError(
                f"published_base_url must not contain a path "
                f"(got: {parsed.path!r})"
            )
        if parsed.query:
            raise ValueError(
                f"published_base_url must not contain a query "
                f"(got: {parsed.query!r})"
            )
        if parsed.fragment:
            raise ValueError(
                f"published_base_url must not contain a fragment "
                f"(got: {parsed.fragment!r})"
            )
        # normalize: scheme://netloc, strip trailing slash
        self.published_base_url = f"{parsed.scheme}://{parsed.netloc}"
        return self

    @field_validator(
        "sqlite_path", "workspace_root", "skills_root", "plugins_root",
        "sandbox_docker_host_workspace_root", "sandbox_docker_host_locals_root",
        "sandbox_scratch_root",
        "acp_host_workspace_root", "acp_container_workspace_root",
        "host_terminal_policy_path", "host_terminal_token_path",
        "host_terminal_host_workspace_root",
        "host_terminal_host_skills_root",
        "task_attachments_root",
        "browser_host_bridge_token_path",
        "artifacts_root",
        mode="before",
    )
    @classmethod
    def expand_path(cls, value: str | Path | None) -> Path | None:
        if value is None or value == "":
            return None
        return Path(value).expanduser()

    @field_validator("workspace_root")
    @classmethod
    def resolve_workspace(cls, value: Path) -> Path:
        return value.resolve()

    @field_validator("scheduler_timezone")
    @classmethod
    def validate_scheduler_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception as exc:
            raise ValueError(f"invalid scheduler timezone: {value}") from exc
        return value

    @field_validator("feishu_allowed_open_ids", "feishu_allowed_chat_ids", "sandbox_callback_tools", "plugins_enabled", "plugins_disabled", "plugins_override_allowlist", mode="before")
    @classmethod
    def parse_csv_list(cls, value: list[str] | str) -> list[str]:
        if isinstance(value, str):
            items = [item.strip() for item in value.split(",") if item.strip()]
        else:
            items = value
        # stable dedupe: preserve first-occurrence order
        seen: set[str] = set()
        result: list[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                result.append(item)
        return result


_IDENTITY_MAP_ENTRY_FIELDS = frozenset(
    {"provider_id", "requested_model", "billing_provider", "billing_model"}
)


def parse_model_billing_identity_map(
    raw: str,
) -> dict[tuple[str, str], tuple[str, str]]:
    """解析受信计价身份映射（启动期 env-only 精确映射，B 类安全策略）。

    输入为 Settings.model_billing_identity_map 原始字符串：JSON 数组，每项
    含且仅含 provider_id / requested_model / billing_provider / billing_model
    四个非空字符串字段。返回 (provider_id, requested_model) ->
    (billing_provider, billing_model) 精确映射；重复键视为配置错误。非法输
    入 fail-fast（启动期绑定，禁止带可疑配置运行）。
    """
    if not raw or not raw.strip():
        return {}
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("model_billing_identity_map 不是合法 JSON") from error
    if not isinstance(document, list):
        raise ValueError("model_billing_identity_map 必须是 JSON 数组")
    result: dict[tuple[str, str], tuple[str, str]] = {}
    for item in document:
        if not isinstance(item, dict) or set(item.keys()) != _IDENTITY_MAP_ENTRY_FIELDS:
            raise ValueError(
                "model_billing_identity_map 每项必须且只能包含 "
                "provider_id/requested_model/billing_provider/billing_model"
            )
        values = {}
        for key in sorted(_IDENTITY_MAP_ENTRY_FIELDS):
            value = item[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"model_billing_identity_map 字段 {key} 必须是非空字符串"
                )
            values[key] = value
        key = (values["provider_id"], values["requested_model"])
        if key in result:
            raise ValueError(
                "model_billing_identity_map 存在重复的 provider_id+requested_model "
                f"映射: {values['provider_id']}/{values['requested_model']}"
            )
        result[key] = (values["billing_provider"], values["billing_model"])
    return result

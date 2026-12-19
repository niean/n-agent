<!-- SUMMARY: N-Agent 与后续完整 Agent 能力相关术语定义，含 Gateway/CLI/ACP、ToolPolicy、Host Terminal、Context 与 Usage 观测、Skill 自进化、Artifact 制品工作台术语（ArtifactRevision/CAS/publish_sync_state/rollback/diff/Exporter/ui.artifact 卡片/artifact_guidance）、Delegation 多 Agent 委派术语（Delegation/delegation_key/fingerprint/join policy/delegate_agents/delegation capability/cancel outbox）、Activated Skills 会话级激活技能术语（draftActivatedSkills / sessionActivatedSkills 双轨 / 三层过滤 / _INTERNAL_OPTION_KEYS）、Config Bundle 配置迁移术语（Config Bundle/manifest/段/秘密四态/redacted/degraded/action 与 outcome 正交/退出码契约/migration_maintenance/N_AGENT_INSTALL_ROOT）、OTel 可观测术语（GenAI semconv/invoke_agent/chat/execute_tool span/ChatAttempt/caller-owns-end/OTLP/sample ratio/ring buffer/spike/metric-name-mapping/observability handle/profiler bridge/Pyroscope v2 ingest/观测失败隔离/LogSanitizer/上下文现场 live scene/三重封口 triple-seal）、模型成本观测术语（AttemptCost/计价身份/TokenValue/content_version@sha256/JCS/成组校验/计价覆盖率）、统一评估闭环术语（Sample/EvidenceSnapshot/Job/Result/Delivery/external_id/unlinked/dead_letter/ScoreSink/四态门禁/execute/replay/人工反馈/删除传播 tombstone/评估窗口指标/评估器能力目录/多值目标类型/预设正本/DefinitionUsage/材料 hash 双摘要/标注队列/金标导出回流/描述性对比/experiment 会话来源/run_context.v1/run_context 采集/context_policy（评估 judge_params 键，与 ContextPolicy 同名异义）/来源投影（contexts_projection，v2 冻结 + v3 范围投影）/MemorySegment/detail_code/图片副本与 eimage 引用/任务关联 task link/终态对账 terminal reconciler/applicability 适用性/vision_policy） -->
# 术语表

- Agent Runtime：Agent 的内部运行机制，负责加载上下文、调用 LLM、执行工具、更新 Memory、判断结束条件，并产出应用级运行事件。
- AgentRun：一次完整 Agent 执行的持久身份，统一承载对话、Task Worker/Judge、定时、委派、审查及 Curator；agent_runs 是执行事实账本。RunBinding 为进程内所有权绑定，AgentState 为运行时工作状态；app/domain/agent.py 原 AgentRun DTO 保留兼容，不是持久账本。
- AgentState：Agent Runtime 在运行过程中传递的状态，包含工作消息、待执行工具调用、工具结果、摘要、状态和迭代次数。
- Application Layer：应用层，负责编排用例和 LangGraph 状态图，依赖 Domain 端口，不依赖 Infrastructure 具体实现。
- ChatEvent：Application 层输出的聊天运行事件，供 Interfaces 层编码为 OpenAI-compatible SSE chunk 或非流式响应；含 `metadata: dict[str, Any]` 字段携带 Gateway confirmation/duplicate 等事件元信息，避免 CLI 解析中文提示文案提取结构化数据。
- ChatEventType：聊天事件类型枚举，包括 MESSAGE_START、CONTENT_DELTA、TOOL_CALL_DELTA、MESSAGE_DONE、ERROR、DONE；AgentGraphRunner.stream_events 按此顺序产出事件流。
- GatewayService.handle_message_stream：Gateway 流式接口，`async def handle_message_stream(event, *, model_override=None, options_override=None, trusted_metadata_override=None, approval_decider=None, allowed_confirm_tools_override=None) -> AsyncIterator[ChatEvent]`，与 `handle_message` 共享幂等、destructive preflight、session 解析、Slash 分流、默认模型和 trusted metadata 逻辑；ACP `session/prompt` 通过 override 保留 ACP model/mode/cwd/permission bridge 语义后复用 Gateway → ChatCompletionService 链路；destructive preflight 命中时 yield MESSAGE_DONE(finish_reason="confirmation_required", metadata=confirmation) 供 CLI 发起 /confirm 回调。
- CliChatAdapter：CLI Interfaces 层的聊天入口适配器，构造 InteractionMessage（注入 `actor_id=cli:{conversation_id}`）并委托 GatewayService.handle_message_stream/handle_message/handle_confirmation；CLI REPL/单次消息/确认操作均通过此适配器。
- patch_stdout：prompt_toolkit 提供的 stdout 重定向上下文管理器，REPL 内 rich console.print 必须在 patch_stdout 内执行，避免与 prompt_toolkit 抢占 TTY 导致 TUI 乱屏。
- Domain Layer：领域层，定义核心业务模型、值对象、领域规则和端口协议，不依赖 FastAPI、LangGraph、SQLite、OpenAI SDK 或工具 handler。
- Domain Port：领域层定义的外部能力协议，如 LLMProvider、ToolExecutor、MemoryStore、Summarizer，由 Infrastructure 实现。
- Evolution Baseline：演进基线。当前阶段只实现既定验收范围，但架构边界必须支持后续完整 Agent 能力持续扩展。
- Infrastructure Layer：基础设施层，实现 Domain 端口和外部依赖细节，如 Provider SDK、SQLite store、工具 handler、配置加载。
- Interfaces Layer：接口层，实现 FastAPI、OpenAI-compatible API、Dashboard、SSE 编码和错误映射，只调用 Application 用例。
- LLM Adapter：模型适配层，通过 LLMProvider 端口屏蔽不同模型 Provider 的协议差异。
- LLMProvider：领域端口，定义模型列表、聊天调用、流式事件和工具支持能力的统一接口。
- Memory/Context：Agent 的会话历史、消息、工具调用、任务状态、摘要和上下文预算管理能力。
- MemoryStore：领域端口，定义会话、消息、工具调用、任务状态和摘要的读写接口。
- N-KB：独立知识库服务，N-Agent 通过 HTTP 检索接口消费其通用知识，不把索引和文档管理能力嵌入自身。
- OpenAI-compatible API：对外兼容 OpenAI Chat Completions 风格的 HTTP API，用于接入 Open-WebUI 等客户端。
- Open-WebUI：使用 OpenAI-compatible API 接入模型或 Agent 服务的 Web UI 客户端。
- Platform：交互平台领域枚举，面向 feishu、dingtalk、wecom 等外部消息平台；用于真实平台的 trusted_metadata、任务 origin 和 Dashboard 平台视图。CLI/TUI 终端聊天使用 GatewaySessionKey.source=`cli`，不进入 Platform 枚举或 PlatformRegistry。
- PlatformLifecycle：平台运行态端口，提供 is_connected 与 fatal_error；当前 FeishuImAdapter 实现该端口并由 PlatformRegistry 暴露给 PlatformService。
- PlatformRegistry：平台注册端口，提供平台 descriptor 与 lifecycle 查询；当前由 InMemoryPlatformRegistry 在 main.py 启动装配时构建。
- PlatformService：Application 层平台只读用例，组合 PlatformRegistry 与 GatewaySessionRegistry，输出平台状态、配置摘要、会话统计和会话分页。
- Provider：具体 LLM 服务提供方或协议实现，如 OpenAI-compatible endpoint、Claude、Ollama、OpenRouter。
- ProviderConfig：Provider 注册表中的脱敏配置实体，描述 id、name、provider_type、base_url、model、api_key_present、is_active 等字段，永不包含 api_key 明文。
- ProviderRegistry：领域端口，定义多 Provider 配置的 CRUD、active 切换、明文 api_key 单独读取（仅供 Infrastructure 工厂调用）。
- ActiveProviderHolder：Application 层适配器，实现 LLMProvider 协议；通过工厂回调懒加载底层 Provider 实例并以 asyncio.Lock 保护 swap，使下游服务无感知地热切换 active provider。
- search_knowledge：N-Agent 暴露给 LLM 的 safe tool，用于按需调用 N-KB 通用知识检索。
- Summarizer：领域端口，定义上下文摘要生成能力，当前可用启发式摘要，后续可替换为模型驱动压缩。
- ContextEngine：Domain 端口（`app/domain/context.py`），定义上下文短期记忆压缩能力；协议方法 `should_compress(messages, *, prompt_tokens, force)` 判定是否需压缩，`compress(messages, *, current_tokens, force, existing_summary)` 返回 `ContextCompressionResult`。由 Infrastructure 的 `ContextCompressor` 实现。
- ContextCompressor：Infrastructure 实现类（`app/infrastructure/context/context_compressor.py`），实现 `ContextEngine`；提供 token 估算、cooldown 防抖、三段式压缩（head `protect_first_n` 保护 + 中段 LLM 摘要 + tail `protect_last_n` + token 预算分配）、增量压缩（`_find_latest_context_summary` 定位上次摘要切点，middle 只取新增消息）、工具组完整性对齐、sanitize 剥离未配对 tool 消息、LLM 摘要失败回退到 `fallback_summarizer`。
- CONTEXT_SUMMARY_PREFIX：Domain 常量（`app/domain/context.py`），值为 `"[CONTEXT SUMMARY]: "`；运行时识别摘要消息的 content 前缀，ContextCompressor 用它在 messages 中定位上次摘要切点，prepare_context 的压缩阶段用它识别 result.messages 中的摘要消息。
- ContextCompressionResult：frozen dataclass（`app/domain/context.py`），字段包括 messages（压缩后的消息列表）、summary（生成的摘要文本）、compressed（是否实际压缩）、skipped_reason（跳过原因，如 cooldown/threshold/empty/summary_in_tail）、original_tokens、compressed_tokens。
- prepare_context：LangGraph 节点（`app/application/agent_graph.py`），位于 `call_llm` 之前；加载历史消息与摘要，构造 working_messages，并调用 `ContextEngine.should_compress` 按需执行增量三段式压缩；仅在真正压缩时调 `external_memory_manager.pre_compress_all` 提取 rescued_context，rescued_context 拼入 state.summary 但不进入摘要消息 content。
- Three-segment compression（三段式压缩）：ContextCompressor 的压缩策略；head 段保留前 `protect_first_n` 条消息（含 system prompt + 早期关键上下文），中段送入 LLM 生成结构化摘要，tail 段保留最后 `protect_last_n` 条消息并按 token 预算分配；工具组完整性对齐避免截断 assistant tool_calls 与对应 tool 消息，sanitize 剥离未配对的 tool_calls/tool 消息。
- Incremental compression（增量压缩）：ContextCompressor 对齐 HermesAgent 的压缩方法；`_find_latest_context_summary` 从后往前扫描 messages 定位最后一个 content 以 `CONTEXT_SUMMARY_PREFIX` 开头的 user 消息，middle 只取该摘要之后的新增消息，`_generate_summary` 分首次路径（空 existing_summary + FIRST 模板）和迭代路径（previous_summary=body + ITERATIVE 模板）两条 prompt 路径。
- is_summary / is_summarized（摘要双标记）：`is_summary=1` 表示摘要消息，`is_summarized=1` 表示已被摘要吸收的原消息。`ContextService.prepare_context` 通过 `append_summary_message` 追加新摘要，再用 `mark_messages_summarized` 标记 middle 原消息；Provider Context 只选最新摘要并过滤已被吸收的原消息。`_message_to_provider` 不传递这两个持久化标记，Dashboard API 使用 is_summary 做特殊渲染。
- Cooldown（压缩冷却）：ContextCompressor 内存中的 monotonic 时间戳（`_last_compressed_at`），防止在 `cooldown_seconds` 窗口内重复压缩同一会话上下文造成抖动；`should_compress` 检测 cooldown 未到期时返回 False（force=True 可绕过）。
- Policy（Shared Kernel）：`app/domain/policy.py` 的通用策略协议，不是独立全局核心子域或中央服务；只统一 `Policy` Protocol、`PolicyOutcome`、`PolicyDecision`，具体业务规则归各领域 `XPolicy`。
- PolicyOutcome / PolicyDecision：公共策略结果枚举与值对象；结果为 allow、deny、require_approval，decision 同时携带非空 reason。
- Tool Registry：服务端工具注册表，管理工具定义；工具真正可用还要求存在对应 `ToolExecutor` 执行路由。
- ToolDefinition：工具定义值对象，描述工具名称、说明、输入 schema、风险等级、权限、超时和启用状态，不包含具体 handler。
- ToolExposurePolicy：Tool Domain 的模型暴露场景，当前为 default、safe_only。
- ToolPolicyRequest / ToolPolicy：工具策略请求与 Tool Domain 具体策略；负责定义校验、模型暴露、执行允许/拒绝/需审批和一次授权。
- ToolExecutionEvaluation：Application 层执行评估结果，包含 `PolicyDecision` 和审批快照，并以内部 token 绑定原请求与原定义，供 `ToolService` 防止审批期间定义替换。
- ToolDefinition.managed：布尔字段，标记需要服务端 ChatCompletionService 显式授权才能执行的工具；当前 `manage_schedule` 是唯一 managed 工具，必须 `risk_level=CONFIRM` 且来源为 AGENT。
- ToolExecutionContext.trusted_metadata：服务端注入的 metadata 字典，仅 GatewayService/Feishu 长连接适配器在 ChatCompletionInput 中写入；OpenAI HTTP 客户端 metadata 不进入此字段，作为 managed-tool 授权的事实来源。
- permitted_managed_tools：ToolExecutionContext 字段，记录当前请求允许执行的 managed 工具集合；非 realtime 模式或非可信 Gateway 来源时为空集，managed 工具被 fail-closed 拒绝。
- manage_schedule / schedule_query：Agent 定时任务管理 / 查询工具，source_type=AGENT、toolset=schedule；前者 managed=True 仅飞书 trusted_metadata 触发，后者 SAFE 但在 unattended（safe_only）模式仍被过滤避免调度器递归。
- ToolExecutor：领域执行 SPI，具体实现属于各支撑子域或 Infrastructure；ToolDefinition 与执行路由必须同时存在。
- ToolResultStatus：工具执行结果状态枚举，描述成功、错误、权限拒绝和超时等标准状态。
- ToolService：Application 层工具强制执行边界，统一注册定义、按 ToolPolicy 暴露和评估、生成一次授权并在调用 `ToolExecutor` 前复判；调用方不得绕过。
- GatewayToolApprovalService：Application 层进程内 ToolPolicy 会话授权服务，按 session_id、actor_id、tool_name 隔离“本会话信任”；不替代 ToolService 的一次授权与执行前复判。
- FeishuToolApprovalBridge：Interfaces 层 ApprovalDecider 协议桥，把 ToolPolicy 审批转换为飞书 interactive card 和 Future；只持有带 TTL、actor/chat/card message id 绑定及原子 claim 的 pending，不拥有业务授权。
- CliToolApprovalBridge：Interfaces 层 ApprovalDecider 协议桥（CLI/TUI），把 ToolPolicy 审批转换为进程内 Future + 精确命令路由（`/confirm once`/`/confirm trust`/`/cancel`）；持有带 900 秒 TTL、actor_id+GatewaySessionKey 双绑定及原子 claim 的 pending，不拥有业务授权；仅在 TTY REPL 构造，非 TTY/单次消息/stdin pipe 不注入 decider。
- Toolset：工具集合或能力分组，用于后续按场景启用、禁用、检查依赖和控制权限。
- ExternalMemoryProvider：外部记忆提供者领域端口（SPI），定义 prefetch/sync_turn/system_prompt_block/handle_tool_call + 生命周期钩子；实现分为 builtin、multi-project 和 external-query（mem0/holographic/honcho）三个槽位。
- Memory Slot：ExternalMemoryManager 的三槽模型：builtin、multi-project、external-query。仅 external-query 至多一个 active provider，`swap_external_query_provider` 不影响前两槽。
- 系统记忆（builtin slot）：ExternalMemoryManager 的 builtin 槽位中文名，对应槽位常量 `_BUILTIN_SLOT`。全局内置 Markdown 记忆，由 `BuiltinProjectMemory` 实现，存储 `{project_root}/locals/external-memory/{memory,user}.md` + sidecar `memory.meta.json`；含 trust 评分、时间衰减、矛盾检测机制，是唯一内置可信度体系的槽位。
- 文件记忆（multi-project slot）：ExternalMemoryManager 的 multi-project 槽位中文名，对应槽位常量 `_MULTI_PROJECT_SLOT`。按项目子目录管理多组 `{memory,user}.md`，由 `MultiProjectMemory` 实现；通过 `set_enabled_projects` 选择启用项，跨 enabled project 合并打分取全局 top-K，返回文本用 `## Project: {name}` 前缀区分来源。
- 检索记忆（external-query slot）：承载 mem0、holographic 或 honcho，由 `swap_external_query_provider` 单独替换，不影响 builtin / multi-project。
- 检索记忆 provider：通过结构化或语义检索召回记忆，也可提供工具和 `sync_turn`。当前支持 mem0（HTTP）、holographic（本地 SQLite + MemoryRetriever）、honcho（HTTP）。
- ActiveExternalMemoryReader：Application 层只读端口，`get_active_provider_names() -> list[str]`，读 ExternalMemoryManager 内存状态、无 IO；由 ExternalMemoryProviderService 实现。当前不消费于默认 profile 派生（未传 `external_memory_enabled` 时统一默认 `[]`，不自动启用 builtin 或 active 检索记忆 provider），接口留存供未来别处使用。
- tool_surface_refresh_failed：activate/swap 返回的布尔标志，标记工具面回调（刷新 ToolService dynamic_definitions + Composite routes）是否失败。回调在 swap_lock 内同步执行，异常不阻塞 swap 本身，仅置标志供 API 响应透传。
- provider_swapping：ExternalMemoryManager.handle_tool_call 在 swap_lock 持有期间对检索记忆槽工具返回的错误，避免 swap 进行中路由到不一致的工具实现。
- has_override：ChatCompletionService 首轮 profile 派生时的字段存在性判断（`"external_memory_enabled" in request.options`），区分"客户端未传字段"与"客户端显式传 []/['builtin']"。前端 chat.js 维护 `externalMemoryTouched` 标志，未操作时不发送该字段，使后端派生默认空 profile；操作后发送用户显式选择。
- Plugin：N-Agent 的插件子系统领域聚合，遵循 Hermes plugin 模式（`plugin.yaml` + `register(ctx)` entrypoint），支持零成本移植开源插件生态。Plugin 聚合包含 key/name/version/kind/source/enabled/config/secret_refs/capabilities/manifest 等字段，`to_public_view` 输出 secret_refs 为 `{field: bool}` 占位标记（不含明文）。
- PluginManifest：Plugin 的值对象，由 `plugin.yaml` 解析而来，包含 name/version/kind/provides_tools/requires_env/config_schema 等字段；`from_yaml(raw, source, key, path)` 接受显式 key 参数（不从路径推导）。
- PluginContext：Application 层提供给 plugin `register(ctx)` 的上下文对象，`register_tool(name, toolset, schema, handler, check_fn, requires_env, is_async, description, emoji, override)` 与 Hermes 签名兼容；P1/P2 unsupported stub（register_hook/register_cli_command/register_platform 等）记录到 unsupported_capabilities 但不崩扫描。
- PluginKind：插件类型枚举，standalone（独立工具插件，本期唯一支持扫描注册的 kind）/backend/exclusive/platform/model_provider（后四类本期仅识别不执行）。
- PluginSource：插件来源枚举，bundled（出厂 seeds）/user（PLUGINS_ROOT 用户目录）/project（项目内插件，需 enable_project_plugins）/entry_point（Python entry points，需 enable_plugin_entrypoints）。
- PluginToolRegistration：Application 层工具注册值对象，封装 plugin 暴露的工具定义（name/toolset/schema/handler/check_fn/requires_env/is_async/description/emoji/override）+ plugin_config/secret_config 缓存，供 PluginToolExecutor 执行时使用。
- PluginToolExecutor：Application 层 ToolExecutor 实现，将 plugin 工具调用委托给 PluginService.call_tool；在 main.py 中通过 `CompositeToolExecutor(routes, fallback=McpToolExecutor)` 显式路由 plugin 工具名，MCP fallback 不回归。
- secret_refs：Plugin 的 secret 字段占位标记，`{field: bool}` 形式，由 SQLitePluginRegistry 查询 plugin_secrets 表填充；API 响应永不返回 secret 明文，前端据此显示"已设置，留空保持不变"提示。
- ACP (Agent Client Protocol)：Zed Industries 提出的开放协议，基于 JSON-RPC 2.0 over stdio，让编辑器/IDE（VsCode/Zed 等）以 stdio 方式接入外部 Agent runtime。N-Agent 通过 `agent-client-protocol` PyPI 包实现服务端，stdout 承载 JSON-RPC 帧，stderr 走日志。
- ACP stdio 服务端：N-Agent 内置的 ACP 服务端入口，由 `n-agent acp` 命令启动（无 flag 进入 JSON-RPC 主循环，`--check` 验证依赖可导入，`--setup` 输出 provider 配置提示）。VsCode ACP Client 通过 `docker exec -i n-agent-n-agent-1 n-agent acp` 或 `kubectl exec -i <pod> -- n-agent acp` 接入容器内 Agent。
- NAgentACPAgent：`app/interfaces/cli/commands/acp/agent.py` 中实现 `acp.Agent` 的类，提供 13 个 SDK 方法（initialize/authenticate/session/new/prompt/load/list/fork/cancel/close_session 等）；ACP 协议生命周期留在此 adapter，`session/prompt` 用户消息转换为 InteractionMessage 后经 GatewayService → ChatCompletionService。
- 路径映射 (path mapping)：ACP cwd 来自宿主/editor，N-Agent 文件工具运行在容器/Pod，必须通过 `N_AGENT_ACP_HOST_WORKSPACE_ROOT` + `N_AGENT_ACP_CONTAINER_WORKSPACE_ROOT` 环境变量配置映射。映射规则：(1) cwd 在 host root 下时替换前缀为 container root；(2) cwd 已在 container root 下时原样使用；(3) cwd 为空时使用 container root；(4) cwd 不可映射时 `session/new` 拒绝并返回协议错误，不回退到 `Path.cwd()`。
- ApprovalDecider：Domain 可调用端口（`app/domain/tool.py`），输入 `ApprovalRequest`、返回同步或异步 `ApprovalDecision`；ACP 桥接选项 ID 为 allow_once、allow_session、reject_once。
- ApprovalRequest / ApprovalDecision：审批输入/输出值对象。ApprovalRequest 携带 session_id、tool_name、tool_call_id、arguments 等上下文；ApprovalDecision 携带 allowed 与 scope（once/session/deny）。
- ACP session metadata：`sessions.acp_metadata_json` 列存储的 ACP 会话元数据（host cwd、container cwd、ACP session id 等映射信息），仅 `source="acp"` 的会话写入；ACP 服务端在 `session/new` 时写入，`session/load` 时读取复用，用于在 ACP 客户端重连后恢复会话上下文与 cwd 映射。
- _BenignMethodNotFoundFilter：`app/interfaces/cli/commands/acp/command.py` 中的 logging.Filter，抑制 ACP SDK 通过 `logging.exception` 记录的 benign method-not-found 错误（code=-32601 且 method 为 `_ping`/`_health`/`ping`/`health`），避免 stderr 被客户端探测噪声污染；非 benign 方法（如 `session/prompt`）的异常仍透传。
- supports_vision：`ProviderConfig` 的字段，表示 provider 是否支持图片输入。openai-compatible 类型默认 True，anthropic 类型默认 False。Dashboard provider 表单可在线编辑；`AgentGraphRunner.call_llm` 在 vision preflight 中检查此字段，不支持 vision 时遇到 image content 直接返回友好 assistant 消息而非调用 provider（避免 HTTP 500）。
- vision_analyze：内置 safe 工具（toolset=vision），由 `VisionAnalyzeToolExecutor`（`app/application/vision_tool_executor.py`）实现。LLM 调用时传入 `image_url` 和 `question`，executor 校验 URL 后调用 active provider.chat（无工具、无递归）分析图片并返回文本结果；不支持 vision 或 URL 非法时返回 ERROR 友好提示。
- data URL：RFC 2397 定义的 inline 资源格式 `data:{media_type};base64,{data}`，N-Agent 多模态对话中用于在消息 content 内嵌入图片。`content_utils.validate_image_url` 对 data URL 做 MIME 白名单（image/png|jpeg|gif|webp）+ 20MB 上限 + base64 合法性校验；Anthropic provider 将 data URL 转换为 Anthropic 风格 `{"type":"image","source":{"type":"base64","media_type":...,"data":...}}` 块，http(s) image_url 在 Anthropic 路径抛 ValueError（保守路径，无 SDK 依赖）。
- image_url content array：OpenAI Chat Completions 风格的多模态用户消息 content，格式为 `[{type:"text",text:...},{type:"image_url",image_url:{url:...}}]`。N-Agent 各入口（OpenAI HTTP API、Dashboard、飞书 IM、ACP）归一化为该格式后进入 provider；`content_utils.normalize_content` 负责归一化，`extract_text` 负责从数组中提取纯文本供摘要/标题使用。
- content_utils：`app/utils/content_utils.py`，多模态内容共享工具模块，提供 validate_image_url/parse_data_url/normalize_content/extract_text/has_image_part/prepend_text_part。被 Domain（不直接依赖，通过 Application 间接消费）、Application（chat_service/agent_graph/heuristic_summarizer/vision_tool_executor）、Infrastructure（anthropic_provider）、Interfaces（openai_compatible/dashboard 路由、ACP event_bridge）各层共享，不依赖任何外层模块。

## Artifact 制品工作台术语

- Artifact：制品工作台的统一交付物聚合根（`app/domain/artifact.py`，frozen dataclass），由 TaskAttachment 上传、TaskArtifact 产出或手动创建而来。text kinds（document/markdown/code/html/data/csv/json/text）支持 inline_content 或 content_ref（XOR），binary kinds（image/pdf/other）仅 content_ref。source_kind 区分 task_attachment/task_artifact/session/manual。to_public_view 排除 content_ref/inline_content/source_ref 等内部存储细节。
- PublishedArtifact：Artifact 的不可变发布快照实体（`app/domain/artifact.py`，frozen dataclass）。artifact_id nullable，支持源 Artifact 删除后快照独立存活（FK ON DELETE SET NULL）。新增 published_revision_id（nullable，记录被发布的 Revision；新发布非空，旧数据 null 按 outdated 处理）。快照字段（snapshot_name/kind/mime/content_ref/inline_content/size/checksum）在发布时固化，仅 status 与 revoked_at 可变。is_active 属性判定是否未撤销。
- ArtifactRegistry：Artifact 元数据持久化 async 端口（`app/domain/artifact.py`），定义 Artifact CRUD、PublishedArtifact 生命周期（register_published/get_published/get_active_publish/list_published/revoke_published）、source 查询（get_by_source，unique (source_kind, source_ref) 防重复注册）、backfill 批量读取（list_attachment_sources）。Infrastructure 的 SQLiteArtifactRegistry 实现该端口。
- ArtifactContentStore：Artifact 原始内容存储 async 端口（`app/domain/artifact.py`），定义 read（bounded）/write_atomic（原子写）/delete_owned（ownership-scoped 删除）/materialize_source（源文件拷贝到 owned 存储）/copy_to_publish_snapshot（快照拷贝）。Infrastructure 的 LocalArtifactContentStore 实现该端口。
- publish_id：PublishedArtifact 的公开访问标识，>=128-bit URL-safe 随机字符串（22-64 字符 `[A-Za-z0-9_-]`），由 `secrets.token_urlsafe` 生成，不可枚举。公开路由 `/p/{publish_id}` 以此为唯一路径参数。
- write-through registration（write-through 注册）：TaskService 附件上传与 TaskRunService TaskArtifact 产出时，通过注入的 `artifact_register_callback` 回调 ArtifactService.register_from_attachment/register_from_task_artifact，幂等注册为 Artifact（unique (source_kind, source_ref) 防重复）。best-effort，回调失败不回滚主流程。
- backfill（启动回填）：ArtifactService.backfill_attachments 在 main.py lifespan 启动期幂等执行，通过 ArtifactRegistry.list_attachment_sources 游标分页重扫 task_attachments 表，为未注册的附件补建 Artifact。幂等（已注册的 source 跳过），不 gated on table-empty（每次启动都扫），单条失败 continue。
- ReleaseTarget.PUBLIC_ARTIFACT：InformationFlow 新增的公开文本释放目标（`app/domain/information_flow.py`）。InformationFlowPolicy 对 PUBLIC_ARTIFACT 采用最严格边界：SECRET/SENSITIVE 分类 DENY；known-secret text 经 redaction 后 ALLOW；无 secret 的 text ALLOW raw。binary 发布不经此路径（由 ArtifactPolicy 的 classification=public 门禁控制）。
- content_ref：ArtifactContentStore 的不透明内容引用方案（`app/infrastructure/artifact/content_store.py`），格式为 `{scheme}:{id}/{server_filename}`。scheme 取值：item（owned，可删）、published（快照，可删）、attachment（只读源引用）、workspace（只读源引用）。仅 item/published ref 可通过 delete_owned 删除；attachment/workspace ref 只读不可删。磁盘文件名由 server 生成（uuid4 hex + safe ext），客户端 filename 仅展示用。

- ArtifactRevision：Artifact 的不可变内容版本快照（`app/domain/artifact.py`，frozen dataclass）。含 revision_number（per-artifact 从 1 递增）、parent_revision_id、rollback_from_revision_id、kind/mime、inline_content 或 content_ref（XOR）、checksum/size、change_summary、created_by/at。内容更新只追加新 Revision 并移动 Artifact.current_revision_id，不覆盖历史。无 Revision 的 legacy Artifact 首次写返回 artifact_migration_incomplete/503（只读仍可用）。
- current_revision_id：Artifact 指向当前 Revision 的指针（artifacts 表列）。内容更新/rollback 在单 BEGIN IMMEDIATE 事务内 CAS re-verify 后移动。详情与列表返回该字段作为内容更新 CAS 令牌来源。
- expected_revision_id / CAS（compare-and-swap）：内容更新令牌。内容 PATCH 携带 JSON body expected_revision_id 或 If-Match header（quoted strong ETag）恰一，service 校验 == current_revision_id，不一致返回 artifact_revision_conflict/409 不静默覆写。两者皆空 -> 409；分歧 -> 422。metadata-only PATCH 不带令牌。rollback 同款 CAS（expected_revision_id）。
- publish_sync_state：Artifact 派生同步状态（不单独持久化）：unpublished（无 active publish）、current（active publish 的 published_revision_id == 当前 Revision）、outdated（active publish 指向旧 Revision）。创建新 Revision 不撤销 active publish（变 outdated、旧公链仍 200），重新发布才原子切换到当前 Revision。outdated 仍是 Artifact.status=published，差异只经 publish_sync_state 表达。
- rollback：以操作前 current 为 parent、以目标为 rollback_from 创建新当前 Revision（编号连续、完整历史可查、共享内容不被提前删除、可再次回滚）。POST `/chat/artifacts/{id}/rollback` body {target_revision_id, expected_revision_id, change_summary}。
- diff：比较同一 Artifact 任意两个文本 Revision（unified diff，头与 context_lines 确定）；二进制对返回 checksum/mime/size 摘要；文本与二进制混合 422；超限 artifact_diff_too_large/413（不返回半截）。POST `/chat/artifacts/{id}/diff` body {from_revision_id, to_revision_id, context_lines}。
- ArtifactExporterPort / OfficeArtifactExporter：Domain 导出端口（`app/domain/artifact_exporter.py`）与 Infrastructure Office 实现（`app/infrastructure/artifact/exporters.py`）。DOCX/PPTX/XLSX 由 python-docx/python-pptx/openpyxl 生成（格式库仅在 exporters.py 导入，Domain/Application/Tools 不得导入）。capabilities 逐格式返回，未支持返回 artifact_export_unsupported；历史 revision_id 与 export 使用同一版本。ArtifactExporterConfig(max_output_bytes) 注入 ArtifactService.exporter。
- artifact_* 工具：普通 Chat 暴露的 8 个 Agent 原生制品工具（`app/application/artifact_tools.py` 定义、`app/infrastructure/tools/artifact_management.py` ArtifactToolExecutor 实现）：create/list/read/update/list_revisions/diff/rollback/publish。风险等级 create/update/rollback=CONFIRM、publish=DANGEROUS、其余 SAFE。可信溯源（session_id/run_id/actor_id）仅取自 ToolExecutionContext，工具参数不接受也不覆盖。artifact_list 按 ctx.session_id 过滤（source_session_id 隔离）。
- ui.artifact 卡片：写工具（artifact_create/update/rollback/publish）成功后由 Chat 编排层（agent_graph.execute_tools）持久化的系统消息（role=system、name=ui.artifact），metadata 统一 {artifact_id, revision_id, name, kind, revision_number, publish_sync_state}。失败/审批拒绝/只读工具不写卡片。best-effort，append 失败不影响工具结果。
- artifact_guidance：artifacts_enabled 时注入 system prompt 的制品工具使用指引（`app/application/prompt_builder.ARTIFACT_GUIDANCE`），经 main.py -> AgentGraphRunner(artifact_guidance=) -> ContextService -> build_system_prompt(artifact_guidance=) 线程装配（与 browser_guidance 同款），引导 LLM 优先用 Artifact 工具产出/修改/比较/恢复/发布、artifact_list 选候选不猜测、artifact_read 处理脱敏。

- terminal：内置 safe 工具（toolset=sandbox），由 `TerminalToolExecutor`（`app/application/terminal_tool_executor.py`）实现。LLM 直接调用 shell 命令，命令在 session 级 sandbox 容器内执行（DockerSandbox 用 `docker exec`，LocalSandbox 用 `sh -c`），与 execute_code 共享同一 session sandbox 和 scratch。非零退出码仍为 SUCCESS（shell 语义 — 命令已执行，只是失败）；仅 timeout 返回 TIMEOUT、spawn 失败返回 ERROR。workdir 按 backend 校验：Docker 仅允许 /scratch 和 /workspace 前缀（posixpath.normpath），Local 仅允许 scratch_root/workspace_root 内（Path.resolve）。无危险命令审批机制 — sandbox 本身是安全边界。
- host_terminal：宿主执行工具（`source_type=AGENT`、`toolset=host`、`risk_level=SAFE`、`managed=false`），与 `terminal`、`execute_code` 同级；只执行 Host Terminal Policy 白名单中的精确命令或 SHA-256 匹配的 Skill 脚本，不是 Sandbox 的 host backend。
- Host Terminal Bridge：运行在宿主机、只监听 loopback 的最小执行服务；校验 token 和自身加载的 Policy，使用已验证字节的私有快照以 argv 启动进程，不走 shell。
- Host Terminal Policy：容器与宿主 Bridge 独立加载的同一份执行授权配置，按命令目标/argv 或 `skill_name + relative_path + SHA-256` 进行 fail-closed 校验；合法 reload 发布不可变快照，非法 reload 保留 last-good 快照。
- shell 语义（shell semantics）：terminal 工具的状态映射约定。非零退出码表示命令已执行但失败（如 `exit 7`、command-not-found returncode=127），映射为 `SandboxStatus.SUCCESS`；仅命令执行超时映射为 `TIMEOUT`（returncode=124），仅 spawn/write 失败映射为 `ERROR`（returncode=-1）。与 execute_code 的 Python 语义不同（非零退出码在 Python 中为 ERROR）。
- CanonicalUsage：Domain 值对象（`app/domain/usage.py`），归一化后的 token 五桶（input/output/cache_read/cache_write/reasoning），由 `UsageService.normalize_usage` 从 Provider 原始 usage dict（OpenAI/Anthropic 不同键名）转换而来；`prompt_tokens` = input + cache_read、`total_tokens` = 五桶之和为派生属性。raw_usage 保留原始 dict。
- 归一化 Token（Tn）：本项目特有的固定权重折算量，`Tn = Ti + 0.2×Tic + 5×To`（Ti 非缓存输入、Tic 缓存读、To 输出；缓存写/推理不参与），先对每次模型尝试按 `int(round(...))` 折算再累加。系数与计算的唯一权威源是 `app/domain/usage.py` 常量与 `compute_normalized_tokens`；观测侧经组合根注入引用、不复制公式，是折算量而非真实 token 数，不代表实际费用（费用以 Usage 账本为准）。
- 缓存命中率（派生指标）：无独立 ratio instrument，由 PromQL `cache_eligible_read / cache_eligible_prompt` 派生（分母 > 0，无流量不出数据）。cache-eligible 尝试：Anthropic 需 Ti/Tic/Ticw 全部已知（分母 Ti+Tic+Ticw）；OpenAI-compatible 需 Ti/Tic 已知且缓存写不适用（分母 Ti+Tic）；未知 provider 不预设 cache-write-free、不入分母。
- UsageCost：Domain 值对象（`app/domain/usage.py`），成本估算结果，含 amount_usd（Decimal str）、status（`estimated`/`unknown`）、pricing_version。`estimated` 表示价格表命中，`unknown` 表示未命中且 amount_usd=0。
- PricingEntry：Domain 值对象（`app/domain/usage.py`），模型定价条目，含 model_pattern、provider、input/output/cache_read/cache_write 各项 cost_per_million（Decimal）、pricing_version、source_url。Infrastructure 的 InMemoryPricingProvider 按 model 前缀最长匹配查表。
- SessionUsageStats：Domain 值对象（`app/domain/usage.py`），会话级累计统计，对应 sessions 表新增的 token/cost/api_call_count 列。
- ContextBreakdown：Domain 值对象（`app/domain/usage.py`），上下文分类 token，含 system_prompt/tool_definitions/memory/conversation 四桶 + 派生 total。由 ContextBreakdownCalculator 计算，用于观测页展示当前 context 占用。
- UsageRecorder：Domain 端口（`app/domain/usage.py`），定义 record_call/get_session_stats/list_records/record_compression/list_compressions 接口。Infrastructure 的 SqliteUsageRecorder 实现，与 sessions.db 共享 path，sessions 表迁移幂等。
- PricingProvider：Domain 端口（`app/domain/usage.py`），定义 `get_pricing(model, provider) -> PricingEntry | None`。Infrastructure 的 InMemoryPricingProvider 实现硬编码 9 款主流模型定价。
- ContextBreakdownCalculator：Domain 端口（`app/domain/usage.py`），定义 `compute(system_prompt, tool_definitions, messages, external_memory_block) -> ContextBreakdown`。Infrastructure 的 ContextBreakdownCalculatorImpl 实现，复用 ContextCompressor 的 ~4 chars/token 估算逻辑。
- usage_records：SQLite 表，持久化每次 LLM 调用的 usage 明细，由 SqliteUsageRecorder.record_call 写入；sessions 表同步累加 token/cost/api_call_count。
- compression_stats：SQLite 表，持久化上下文压缩前后的 token 对比，由 SqliteUsageRecorder.record_compression 写入；`tokens_saved` 用 `max(before-after, 0)` clamp 防止负值。

## 模型成本观测术语

- AttemptCost：单次模型尝试的成本事实值对象（`app/domain/cost.py`，frozen dataclass，schema_version=1），finalization 恰计算一次；status 取 estimated/unknown，estimated 携带 USD 总额、适用分项、pricing_version/price_id，unknown 只携带受控 reason。不变量：分项 Decimal 和严格等于总额、unknown 无金额。Span/完成日志/Counter/Langfuse 消费同一结果。
- AttemptUsage：单次尝试的四桶用量事实（`app/domain/cost.py`），每桶为 TokenValue；保留原始已知性，不从 CanonicalUsage 默认 0 推断。
- TokenValue：用量桶三态值对象：known（非负 int，真实值）、unknown（缺失或非法，保持未知）、not_applicable（协议不适用，只能由 Provider 适配器声明，如 OpenAI 无 cache_write）；unknown/not_applicable 都不补零。
- UnknownReason：AttemptCost unknown 的 8 值受控枚举（missing_usage/invalid_usage/price_not_found/price_ambiguous/unsupported_pricing/identity_unresolved/pricing_unavailable/amount_unrepresentable）；多因并存按固定判定顺序取最优先者。
- 计价身份（billing identity）：`(billing_provider, billing_model)`，由启动期受信映射 `N_AGENT_MODEL_BILLING_IDENTITY_MAP` 提供，请求启动时冻结并绑定实际选中 Provider 实例；请求 options/URL/响应模型不能覆盖；无映射记 identity_unresolved。账本与观测共用同一冻结身份。
- content_version@sha256：价格目录版本标识 = 目录内 `content_version` 字段 + 实际内容哈希（JCS 规范化 SHA-256，与启动期预期哈希核对）；版本与哈希共同锁定目录内容，不重标历史成本。
- JCS（RFC 8785）：JSON Canonicalization Scheme，JSON 规范化序列化标准；价格目录哈希对 JCS 规范化后的 UTF-8 字节计算，实现位于 `app/infrastructure/usage/pricing_catalog.py`（仓内最小实现，含官方向量测试），禁止用 sort_keys 的 json.dumps 冒充。
- 成组校验：Langfuse 投影侧成本字段成组守卫，不部分成功——estimated 组要求币种/原因缺省/金额与 decimal 齐全/适用分项齐全/身份合法/容差内，非法字段整组拒绝（不投影 cost_details 与 model.name），合法诊断键保留进 metadata 供审计，独立合法 Token 保留；unknown 组必须有 reason 且无金额。
- unknown 不推价：cost_status != estimated 时 Langfuse 不投影 observation.model.name，阻断平台按模型名自动推价掩盖未知；原始模型键保留在 metadata 供分析。
- 计价覆盖率（派生指标）：estimated attempts 除以全部 cost_attempts（先 rate/increase 再 sum）；分母为 0 显示无数据不补 100%，分子缺序列显示 0%；采样下样本覆盖率不代表全部请求的计价情况，报告只称已观测下界。
- 计价覆盖率报告口径：数值一致性 E2E 报告中的 coverage estimated N + unknown M，同一用例只计一次；混合未知的总金额称已观测下界，不按采样率外推。

## Dashboard 顶导菜单术语

- 顶导（topnav）：Dashboard 可选的子域横向导航组件（`topnav.js` NAGENT.topnav），按子域配置（`topnavConfig`）渲染当前子域的横向关注点（如任务子域：管理/观测）。顶导只展示当前子域 items，不跨子域；左导整体不变。样式参考 odin-fe（50px 高、选中主色+加粗无 border-bottom、溢出平移+箭头）。顶导点击经 `onActivate` 回调交由 `navigatePath`，不直接 pushState。
- topnavConfig：`management-navigation.js` 中按子域（tab key）配置顶导 items 的映射表，每项含 tab/path/label/concern/scope/topnavParent；与 `tabConfig`（左导配置）和 `routeConfig`（多路径路由表）分离，未配置的子域不渲染顶导。
- routeConfig：`management-navigation.js` 中独立于 `tabConfig` 的路由表，支持多路径映射到同一 renderer（如 `/tasks/observations` 与 `/observations/tasks` 均映射到 `tasks-observations`）；`buildRouteByPath` 校验后生成 routeByPath 映射，`resolveRoute` 优先查此表。
- sidebarOverride：`management-navigation.js` 中的路径->sidebarTab 覆盖映射（如 `/observations/tasks`->`observations-sessions`），使左导入口下钻到 scoped 路由时左导高亮对齐原入口而非"任务"项。

## Task 审批术语

- revise（Task approval 第三决策）：Task 意图审批中 approve/reject 之外的第三决策。用户通过 `revise_task` 工具、`/task revise` CLI 子命令或 POST `/chat/tasks/{id}/revise` 路由下达修订指示（note 必填），把 WAITING_APPROVAL 任务重新入队（`Task.revise()`：WAITING_APPROVAL->QUEUED，状态机合法转换集合不变），worker 下次 run 在 `build_worker_context` 决策段看到 `change_revised` 事件与修订 note，可遵循修订路径或提出新提案。与 reject 的区别：reject 表示不同意原提案且不期望 worker 继续，revise 表示期望 worker 带着修订指示继续执行。三决策经 TaskService 统一 `_resolve_proposal` helper + Registry 单事务原子 `resolve_proposal` 端口编排，并发唯一成功无孤立事件。

## Policy Mesh 治理术语

- Policy Mesh：N-Agent 运行时治理架构，由 16 个独立领域 Policy + Shared Kernel + RunPolicySnapshot + 审计通道组成；每个 Policy 治理一个维度，Application Service 在外部调用前封口执行。
- RunPolicySnapshot：不可变 frozen dataclass（`app/application/policy_snapshot.py`），携带 11 个 typed config（含 DelegationPolicyConfig）+ IngressFacts（run_id/session_id/execution_mode/trusted_claims）；由 RunPolicySnapshotFactory 从 PolicyProfileProvider 构造；不持有任何 mutable runtime state。
- RunPolicySnapshotFactory：Application 层工厂（`app/application/policy_snapshot.py`），从 PolicyProfileProvider 解析 profile 并构造 RunPolicySnapshot；不持有 Settings 引用。
- IngressFacts：RunPolicySnapshot 中的不可变运行时入口事实，含 run_id、session_id、execution_mode、actor_id、trusted_claims。
- BudgetPolicy / BudgetService：Domain 预算策略 + Application 服务；reserve(settle/release) 三段式预算生命周期，覆盖 LLM_CALL / TOOL_CALL / SANDBOX_RESOURCE / WALL_TIME 四种 reserve kind。
- RunBudgetAccount：BudgetService 内部 per-run mutable 账户，asyncio.Lock 序列化所有 reserve/settle/release，保证 no-oversell。
- InformationFlowPolicy / InformationFlowService：Domain 信息流策略 + Application 服务；评估 content 对 ReleaseTarget 的释放决策（allow+redaction / deny），覆盖 LLM_PAYLOAD_LOG / USAGE_RETENTION / CLIENT_RESPONSE / TOOL_MCP_PLUGIN / stream。
- InformationFlowStreamGuard：InformationFlowService 创建的增量流脱敏守卫，lookbehind buffer 防止 secret 跨 chunk 泄漏。
- SandboxExecutionGrant：SandboxPolicy authorize 返回的不可变授权令牌，含 timeout/cpus/memory/callbacks 限制；SandboxToolExecutor 持有 grant 执行。
- MemoryPolicy / RuntimeMemoryService：Domain 记忆策略 + Application 非绕过 facade；MemoryPolicy 评估 read/write/sync/external 操作，deny -> store 不调用。
- GatewayPolicy：Domain 出站策略，评估消息目标（origin/dashboard/silent）与内容。
- SchedulePolicy：Domain 调度策略，评估 cron 安全 + claim 原子性 + 投递。
- TurnPolicy / EndReason：Domain 轮次策略 + 结束原因枚举，控制 AgentGraph 迭代上限与路由。
- ContextPolicy：Domain 上下文策略，评估压缩阈值与保护段。
- LLMPolicy / LLMConfig：Domain LLM 策略 + 配置，控制 fallback 与 vision preflight。
- PolicyAuditService / PolicyAuditSink：Application 审计服务 + Domain 审计 sink Protocol；生产实现 LoggingPolicyAuditSink 输出 JSON 日志。
- PolicyAuditEvent：Domain 不可变审计事件，含 policy/version/decision_kind/reason/run_id/session_id/outcome；无 raw prompt/secret/tool arguments 字段。
- PolicyDecisionKind：审计决策类型枚举（admission/plan/selection/allocation）。
- 封口（sealing）：Policy Mesh 的执行模式，指 Application Service 在调用外部资源（LLM/Tool/Sandbox/Memory/Gateway）前必须经过 Policy 评估，deny -> 外部资源不被调用。

## Skill 自进化术语

- Skill 自进化（Skill Self-Evolution）：Agent 自主从对话中学习非平凡流程并沉淀为可复用 Skill（SKILL.md），形成"用-学-进化"闭环；参考 HermesAgent。
- skill_manage：Skill 写入工具，Agent 通过它 create/patch/edit/delete/write_file/remove_file 管理 Skill；SAFE 工具，toolset=skills。
- SkillPolicy：第 12 个领域 Policy，治理 Skill 写入（deny > require_approval > allow）；后台 review 只能改 agent-owned Skill，foreground 不可删 seed/pinned，read-before-write，write_approval staged。
- SkillSource：Skill 所有者类型枚举（seed 出厂模板/agent Agent 创建/user 用户创建），与写入 origin 正交。
- SkillWriteOrigin：写入来源枚举（foreground 前台/background_review 后台自进化），决定写权限边界。
- Background Self-Improvement Review：turn 结束后按 nudge 计数 fork 受限 Agent（工具白名单 skills+memory），review 对话自主 patch/create Skill；fire-and-forget，失败不影响主 turn。
- SkillEvolutionService：Background Review 的 Application 编排服务，maybe_trigger（nudge+并发）+ run_background_review（fork chat + 注入 origin）。
- provenance origin 防伪造：origin 经 ToolExecutionContext.trusted_metadata["skill_write_origin"] 注入（服务端注入），OpenAI HTTP 直连客户端无法伪造，防绕过 SkillPolicy。
- write_approval staged gate：skills_write_approval 开启时，skill_manage 写入被 staged 到 SkillPendingStore 而非直接落盘，经 Dashboard/CLI approve 后 replay（approved_replay 绕过 require_approval 但不绕过 deny）。
- read-before-write guard：background_review 修改既有 Skill 前必须先 skill_view 读取（exact_target_loaded），SkillPolicy 否则 deny。
- SkillUsage telemetry：Skill 使用遥测（created_by/use_count/view_count/patch_count/state/pinned/时间戳），存 SQLite skill_usage 表。
- archive-not-delete：delete/remove_file 默认移到 .archive/ 而非物理删除，可恢复。
- SkillBackupStore：Skill 目录 tar.gz 快照 + rollback，写入前 backup（fail-closed，backup 失败拒绝写入）。

## Delegation 委派术语

- 产品功能与执行来源：产品功能描述用户要完成的业务，如对话、后台任务、定时任务，不包括多 Agent 委派。多 Agent 委派是完成既有业务时的内部并行提效机制，负责分派执行与汇总结果；执行来源可以包括多 Agent 委派（`delegation`），用于标识 AgentRun 的触发与归属。产品功能列表不得将多 Agent 委派与对话、后台任务、定时任务并列，也不得根据执行来源枚举推导产品功能列表。
- Delegation：多 Agent 委派聚合根（`app/domain/delegation.py`），深度固定 1、一次创建后 worker 集合与可选 aggregator 不可变；状态机 pending/running/joining/succeeded/failed/cancelling/cancelled/expired；同 (parent.source, parent.scope_id, delegation_key) 唯一，同 key 同规范化指纹重放返回原委派，不同指纹返回 delegation_conflict。
- DelegationParentRef：父来源不透明引用（source 取 realtime|task、scope_id、run_id、session_id）；领域层不解析这些 ID，scope 只能由服务端 capability 填入，调用参数不接受 parent ref。
- delegation_key / fingerprint：父作用域内稳定语义键（NFC+strip+lower 规范化）与请求规范化指纹（SHA-256），共同承载模型重试/Task retry/网络重放的幂等；空白、自动生成或服务端静默改写均被拒绝。
- DelegationMember：委派成员（worker|aggregator），ordinal 创建时固定、所有查询按 role 后 ordinal 排序不依赖并发完成顺序；终态不可回退。
- DelegationJoinPolicy：join 策略枚举 all_completed/all_succeeded/best_effort，决定部分失败、deadline、父取消时取消 siblings 与否及终态（全失败 FAILED、deadline EXPIRED、父取消 CANCELLED）。
- DelegationAggregationPolicy：聚合策略 parent|agent；agent 模式在 workers 全部终态后运行一个无委派/审批能力的最小权限 aggregator，只读取经 InformationFlowPolicy 过滤后的 ResultSet。
- delegate_agents：唯一模型可见委派工具（source_type=AGENT、risk_level=SAFE、managed=false、toolset=agent），joined delegation 语义：工具调用在父 run 内等待 join 完成后把有界 ResultSet 作为 tool result 返回；closed schema + allOf 条件校验（aggregation=agent 才允许 aggregator 字段）。
- delegation capability（_ServerSentinel）：`app/application/delegation_parent_adapter.py` 用进程内 sentinel 对象签发不可 JSON 序列化的服务端 capability，写入 trusted_metadata["delegation_capability"]；反序列化副本（伪造 dict / 跨进程副本）经 is_valid() 拒绝，OpenAI HTTP 客户端无法伪造。
- DelegationService / DelegationRunService / ChildAgentExecutor：Application 委派三件套——delegate 唯一创建入口（capability 验证 -> 规范化指纹 -> DelegationPolicy -> 父级预算 reserve -> 非扩权 child snapshot -> 单事务 create_or_reconnect -> join -> InformationFlow release(PARENT)）；RunService 持久化状态驱动调度（CAS claim/恢复/cancel outbox at-least-once）；ChildAgentExecutor 复用 ChatCompletionService 执行受限 child（delegation- 前缀 UUIDv5 独立 session、UNATTENDED、persist_messages=False、剥离 delegate_agents/审批工具防递归）。
- delegation_cancel_outbox：取消意图 outbox 表，DB 状态变更与 outbox 插入同一事务，dispatcher 提交后 at-least-once 投递取消；迟到 child 成功只保存为审计事件，不能把 CANCELLED/EXPIRED 改回成功。
- DelegationPolicy：第 17 个领域 Policy（`app/domain/delegation_policy.py`），纯校验委派请求（capability 来源、child 数量/深度/schema/重复 spec、child 工具集必须是父 allowlist 与系统 child allowlist 交集、预算总额），不查数据库不导入其他 Policy。
- Activated Skills（会话级激活技能）：用户对当前请求希望被哪些 Skill 显式启用的声明。Dashboard 对话输入框工具条"记忆"之后的"技能"popover 选择其内容，选择按会话持久化到 `localStorage['nagent.chat.activated-skills']`、随对话请求以 `options.activated_skills` 下传，最终在 system prompt 中生成 `## Activated Skills` 段落指示模型先 `skill_view(name)` 再执行。与"Available Skills 发现索引"职责分离：发现索引是 LLM 自助查找的入口，Activated Skills 是用户显式声明的意图。详见模式三十七、spec-260824-chat-composer-skill.md。
- draftActivatedSkills / sessionActivatedSkills：Activated Skills 的双轨持久化模型，与 `draftDebugSettings` / `sessionDebugSettings` 同构。`draftActivatedSkills` 仅存内存（用户在新会话或空态选择时），`ensureSession` 仅在 `api.createSession` 成功后把 draft 提升到 `sessionActivatedSkills[currentSessionId]` 并落盘；`createSession` 失败时 draft 与 UI 都保留供重试（不静默丢弃选择）。`sessionActivatedSkills` 的会话键在 `handleDelete` 成功时被清除。
- getActivatedSkills（前端） / _normalize_activated_skills（后端） / build_context_state 实时过滤（context_service）：Activated Skills 的三层过滤入口，合计构成 defense-in-depth。前端 `getActivatedSkills()` 决定"用户能选什么、上报什么"（cap 10、跳过失效名字、不写 localStorage）；`chat_service._normalize_activated_skills` 只做形状归一（去重/strip/裁剪到 10，不做存在性校验）；`context_service.build_context_state` 用 `await skill_service.list_for_llm()` 实时求交，过滤被禁用/删除的名字并降级异常。三层上限必须一致为 10，前端 cap 与后端 cap 错位会引发 UI 数量与模型实际看到数量不一致。
- _INTERNAL_OPTION_KEYS：模式三十三定义的内部控制键集合，三处必须同步（agent_graph / openai_compatible / anthropic_provider），包含 `activated_skills`、`external_memory_enabled`、`dashboard_approval_event_queue` 等运行态控制信号。新增内部 key 时必须三处一并加，否则定时任务/unattended worker 会以 `unexpected keyword argument` 整体失败。

## Config Bundle 配置迁移术语

- Config Bundle（配置包）：一台机器的 N-Agent 配置打成的单个 tar.gz，含 env/compose/policy/token/oss.env/workspace 内层归档/DB 段与 manifest。只承载配置，不含会话历史、消息、Usage、Task/Delegation 运行态等任何运行时数据。
- manifest.json：包的自描述清单，含 schema_version、source、时区感知 created_at、redacted 标志与逐成员 sha256。预检双向核对清单与实际成员集合，多出成员与列而未打的成员都直接拒绝。
- 段（section）：DB 配置的迁移单位，共 10 个（`SECTION_NAMES`），元组顺序即导入顺序。external_memory_global_config 与 task_config 是单例段，无行时导出 null。
- 秘密四态：字段缺席 = 保持目标现值；`""` = 明确清除；非空 = 覆盖；`null` = 导出时被脱敏、导入侧保留目标现值并记 degraded。四态不可压缩为三态，否则会误清目标机凭据。
- redacted（脱敏包）：`--no-secrets` 导出的包，manifest 标记 redacted=true。整文件跳过 oss.env 与两个 token，对混合 env 文件按键名 marker 清值，并显式披露 workspace 文件/URL/参数内嵌凭据的残留风险 —— 不等于"包内无凭据"。
- degraded（降级）：记录被有意识地部分应用或未应用（缺依赖、脱敏、目标槽位被占、插件版本不匹配），与 FAILED 不同，重复导入可重复报告但不得重复写入。
- action 与 outcome：`action`(created|updated|none) 回答"是否真的改了目标"，`outcome`(OK|SKIPPED|DEGRADED|FAILED) 回答"这条记录的处置结论"，两者正交；只有 action 可以驱动是否重启。
- 退出码契约：0 全成功 / 1 部分记录失败其余已应用 / 2 包或参数格式错误且目标未被改动 / 3 运行依赖缺失或启动失败 / 4 只读挂载源被目录占据。`docker/install.sh` 对被调方的码原样透传。
- migration_maintenance（迁移维护窗口）：B 类 env-only 开关，导入期间关停 scheduler 与飞书长连接以消除后台写入，由 config-import.sh 临时写入并在结束后移除，不改写用户自己的 scheduler_enabled / feishu_enabled 取值。
- N_AGENT_INSTALL_ROOT / N_AGENT_CODE_ROOT：compose 挂载的宿主安装根与 checkout 根，用 `${VAR:?}` 形式声明，未设置时 compose 直接报错而非代入空串产生错误挂载。

## OTel 可观测术语

- OTel（OpenTelemetry）：N-Agent 内部观测的标准协议族，覆盖 Log/Trace/Metric/Profile 四信号，经 OTLP 导出到后端栈；Domain 零 OTel 依赖，SDK 隔离在 Infrastructure。
- GenAI semconv：OTel GenAI 语义约定（草案优先、无双层结构）。N-Agent 遵循草案命名：span invoke_agent n-agent / chat {model} / execute_tool {tool} / compress；属性优先 gen_ai.*（gen_ai.operation.name、gen_ai.request.model、gen_ai.usage.input_tokens 等），nagent.* 仅补充 GenAI 未覆盖的项目信号，不提供敏感属性的双层等价物。
- invoke_agent span：一次 Agent 运行的操作 Span（name `invoke_agent n-agent`，SpanKind INTERNAL），通常位于接口或应用业务入口 Span 下，不等同于整条 Trace 的根；调用方负责生命周期，遵循 caller-owns-end。
- 业务入口 Span：接口或应用层对一次业务用例的观测边界，覆盖准入、编排、Agent 和必要收尾；本地入口可继承有效上游父级，因此不要求它总是全局 Trace 根。具体名称与范围见 `07-observability.md`。
- Span Link：表达操作间因果关联的引用，不是 parent_span_id。独立后台任务可用新 Trace + Link 关联触发者；同一业务流程内的同步子操作仍使用父子关系。
- chat span：单次 Provider 往返 span（name `chat {model}`，SpanKind CLIENT），由 ChatAttempt 状态机驱动，携带 usage input/output tokens 与 finish reasons；LLM 客户端 max_retries=0 保证一 attempt 一 span。
- execute_tool span：单次工具执行 span（name `execute_tool {tool}`，INTERNAL）；ToolPolicy deny/budget deny 不执行 executor，走 record_tool_denial/record_budget_denied 计数。
- ChatAttempt：Application 层 usage 记录状态机（telemetry_semantics.py），一次 Provider 真实往返对应一次进入；hook 接口 ChatAttemptHook 由 Infrastructure telemetry_hook.py 的 ChatAttemptHook/ProviderTelemetryCallback 实现，openai_compatible 与 anthropic_provider 共享消费。
- OTLP：OpenTelemetry Line Protocol，gRPC 导出协议；N-Agent 用 opentelemetry-exporter-otlp-proto-grpc 导出到 Collector。
- sample ratio（采样率）：Trace 采样比例（N_AGENT_OTEL_TRACES_SAMPLE_RATIO），ParentBased(TraceIdRatioBased)；Metric/Log 不采样。
- ring buffer（快照环形缓冲）：Observability handle 内保存最近 span 投影的有界缓冲（100 条上限），Dashboard OTel 自检页经 `_OTEL_SNAPSHOT_KEYS` 精确枚举 key 白名单投影读取；只存白名单属性，不存完整 Span/events/Resource。
- caller-owns-end span 协议：Span 生命周期由开启它的业务作用域负责，辅助绑定不提前 end；在自身活跃时发完成日志和对应指标，在 finally 中结束并恢复上下文。Infrastructure 的 flush/shutdown 不替代业务作用域结束。
- spike（技术验证 spike）：实现前的短周期验证实验（如 py-spy 0.4.2 + Pyroscope 1.21.1 的 ingest 合同 spike），结论固化为代码注释/文档后再实现。
- metric-name-mapping：OTel 指标名到 Prometheus 指标名的翻译规则权威表（docker/observability/metric-name-mapping.md）：`.`/`-` 转 `_`，Counter 加 `_total`，秒 Histogram 加 `_seconds`（不再加 `_total`），token 等 `{...}` 括号单位不产生后缀。
- observability handle：configure_observability(settings) 返回的运行句柄（disabled/local/export 三 mode），持有 TracerProvider/MeterProvider/LoggerProvider 与 ring buffer；`_published` 缓存防止 reconfigure 时句柄泄漏；main.py application_runtime contextmanager 统一 configure -> build -> yield -> shutdown。
- profiler bridge：main.py 装配的 py-spy 桥（profiler_on_status/mark_profiler_attached），把 Infrastructure 侧连续 profiling 状态透传给观测自检页；py-spy 串行窗口循环按 per-PID registry 运行，仅 SYS_PTRACE（profiling compose override），无 privileged/host PID。
- Pyroscope v2 ingest：连续 profiling 上传合同，POST /ingest `name=n-agent&format=folded&units=samples&aggregationType=sum`；v1 legacy 端点会静默丢弃 folded 上传。
- observability failure isolation（观测失败不破坏业务）：观测 SDK、导出、投影和关联读取故障隔离在观测侧，可降级并保留安全诊断；业务 IO、返回值及业务异常/取消传播保持原有语义，不能吞掉业务失败。
- LogSanitizer：纯函数日志脱敏器（`app/infrastructure/observability/sanitizer.py`），固定规则（Authorization Bearer/Basic、URL userinfo、凭据字段值、完整 JWT、PEM 私钥）+ 注入密钥目录，命中一律不可逆替换为 `[REDACTED]`；每次 sanitize 取原子版本快照，最左最长优先、单趟重入安全；跨 Log 与 span 属性共享。
- 上下文现场（live scene）：`_scene_var` ContextVar 携带的实时执行现场（operation/iteration/message_count/tool/call_id/risk_level/model/provider/stream），在 agent_run/iteration_scope/tool_execution/ChatAttempt 作用域发布、退出 reset 恢复；`execution_log_snapshot()` 合并 `{scene, completion, execution_ids}` 供每条日志携带执行阶段上下文。
- 三重封口（triple-seal）：原始敏感数据不得进入任何出口；Log/Span 的显式详情通道允许统一脱敏限长后的正文/异常，自检缓冲、Metric、Profile 不带业务正文。字段按精确枚举白名单审核；模板未注册时仍保留有效脱敏内容，使用 application_log/library_log/diagnostic_log 等通用事件名，仅在脱敏器未就绪时退回安全事件码。详见 `07-observability.md`。


## 关联观测
- Tempo：替换 Jaeger 的 Trace 存储后端，应用继续经 Collector OTLP 导出；Grafana 数据源 UID 为 nagent-tempo。
- Exemplar：某次指标测量的代表性样本，携带 Trace/Span ID；Grafana 通过 Prometheus exemplar 跳转 Tempo，不构成普通时序 label，不覆盖全部请求。有样本不证明入口完整，缺少样本也不能单独证明没有 Trace；关联合同须同时核对 Trace ID 与 Span ID。
- Trace to logs：Grafana Tempo 数据源 tracesToLogsV2 基于服务标签、Trace ID 与时间窗口检索 Loki；日志 derivedFields 提供反向 Tempo 链接。

## 观测身份与结果

AgentRun 是一次 Agent 执行，TaskRun 是一次后台任务运行，请求 ID 是一次入口请求的身份；三者不是同一种 run_id。request.channel 表示入口渠道，agent.source 表示本次 Agent 执行来源。completed 事件只表示处理结束，结果使用 success/failure/denied/cancelled/timed_out/skipped/deferred/unknown；审批状态、业务状态和结束原因分别保存。字段与测量权威见 07-observability.md。

## Langfuse 并存观测

- Langfuse Observation：Langfuse 对 OTel Span 的平台投影；本项目实际映射 agent、generation、tool 和普通 span，保留相同 Trace/Span 身份，不替代 AgentRun 或 Usage 账本。
- ocb：OpenTelemetry Collector Builder，用固定版本组件组装发行镜像；本项目仅为 Langfuse 分支增加 Link 属性清理组件，默认禁用模式仍使用原 contrib 镜像。
- 序列化字节队列：发送队列按编码数据字节有界，16MiB 是队列预算，不是整个 Collector 的堆内存上限；副本、在途请求与其他信号仍共同占用进程资源。

## 统一评估闭环

- 评估样本（Sample）：producer 按 target 上报的评估输入行，producer_event_id 全局幂等（同 ID 同 hash 重放复用、同 ID 异 hash 409）。样本携带 snapshot_ref/snapshot_hash 指向 EvidenceSnapshot。
- EvidenceSnapshot：脱敏证据快照，content 构造期冻结为 MappingProxyType 并按 canonical JSON 算 sha256；超过 2MiB 拒绝构造（EvidenceSnapshotOversizedError）。读取时按 Mapping 直读，不得 json.loads。
- 评估作业（Job）：样本 x 评估定义展开出的评分任务；同一 job/metric 至多一个终态 result（部分唯一索引保证）。llm_judge 作业由 worker 异步领取评分，deterministic 作业即时计算。
- 评估结果（Result）：一次评分的正式事实（value/skipped/error）；低分仍 succeeded，超时/解析失败为 error，缺参考为 skipped。
- 投递（Delivery）：result 向外部 sink（Langfuse/OTel）的投影任务，状态机 pending/accepted/verified/retry_wait/failed/unlinked/disabled/dead_letter；lease CAS 保证单一持有者；冻结 payload 幂等（重投复用同 external_id）。
- external_id：投递的 Langfuse Score 预登记身份，UUIDv5(NAMESPACE_URL, "{project}:{result_id}:{projection_version}")；同 result 重投必然同 ID，是 read_back 降级合同下目标一致性的确定性保证。
- unlinked：无真实目标身份（未采样/无 Trace/主体已删除）的投递终态——本地 result 有效、外部不伪造 Trace 关联，不产生 Score 或产生后按删除任务收敛。
- dead_letter：24h 退避窗口耗尽或不可恢复冲突的投递隔离终态，仅管理员显式 retry-delivery 补发。
- ScoreSink / projection_version：外部 Score 投影适配器端口与投影版本（当前 v1）；人类反馈、Judge、确定性指标各自独立 ScoreConfig（如 agent.answer_relevance.judge-v1 / *.human-v1）。
- 四态门禁：gate_pass / gate_fail / inconclusive / infrastructure_error，退出码 0/1/3/2；状态收敛优先级 infrastructure_error > gate_fail > inconclusive > gate_pass。Judge error 阻断门禁；未校准指标仅 advisory；证据缺失留分母（系统异常不吞，读失败上抛转 infrastructure_error）。
- execute / replay 实验：execute 逐 case 冻结配置重调目标（每 replicate/attempt 独立会话防污染）；replay 只对既有 EvidenceSnapshot 重评分、绝不调目标，源类型映射固定 REPLAY_SOURCE_KIND_MAP（agent_run->experiment_item、retrieval->retrieval、experiment_item->experiment_item），评分定义 kind 必须匹配映射。
- 人工反馈（session feedback）：Run 级有用/无用反馈，definition_version 锁定 + revision CAS，历史保留、统计取最新 revision；同 definition+subject 上自动与人评冲突构成 disputed 复核项。
- 删除传播（tombstone）：会话/文档删除生成不含正文的 tombstone，撤销待执行 job 与 pending delivery；发送中删除的投递不得转 verified（改判 unlinked(subject_deleted)），并按预登记 external_id 走外部删除任务。
- 评估窗口指标：nagent.evaluation.window.* Gauge（24h current 视图），OTel 导出实测名带 _ratio 后缀（unit 1 Gauge 的 Prometheus 命名行为）；producer/queue_depth 无后缀。
- 评估器能力目录（capabilities catalog）：创建评估定义的合法能力集合，由 EvaluationService._PRESET_* 预设属性派生单源，前端表单与服务端校验同源；能力/参数越界抛 UnsupportedCapabilityError（422，路由按 exc.code 显式映射）。
- 多值目标类型（multi-target-kind）：评估器定义的 target_kind 为目标成员元组（词表四类、非空、去重、字典序规范化，单值与数组等价、顺序不影响身份与 hash）；一个定义可同时适用于多个目标，线上抽样与实验共用同一定义按成员展开，不再维护 experiment-v* 镜像副本；依赖参考答案的预设（answer_correctness/answer_completeness）仅声明 experiment_item——线上快照无 reference 槽，线上作业展开按成员匹配自动不派；admin 列表按 definition_id 聚合并以 version_count（筛选匹配数）/history_version_count（完整版本数）双计数呈现。
- 预设正本（preset canonical）：评估预设定义的唯一权威形态，_PRESET_TARGET_KINDS 声明各预设的目标成员集，经 _preset_target_kinds helper 统一取值；v9 升级时以正本为准重建预设 usage，历史实验镜像版本随账本原子重置清除。
- DefinitionUsage（在线使用状态）：definition_id+version 维度的使用计数行；每个非 human 定义始终自动启用自然序最新版本（注册与启动期无条件收敛，同 ID 旧版本自动停用，仅最新版本可启用；旧版本保留注册供冻结实验与历史结果重放）。迁移账本独立版本段 1001 仅保留历史兼容标记。
- 材料 hash（material_hash）：评估定义评分材料的内容指纹；llm_judge 恒为 sha256(rubric)，服务端按公式生成、客户端不传（传入显式拒绝）。携带 context_policy 的新格式定义（如 agent.answer_relevance v3 预设）为双摘要：material_hash 必须同时含 rubric 与 context_policy 两键，各自按 UTF-8 原文独立 sha256，一致性校验单源 domain validate_judge_material_consistency；不携带 context_policy 的既有定义沿用旧单摘要，不做强制。
- 标注队列（annotation queue）：人工标注待办列表，目标/定义身份由服务端从 source_result 派生（客户端不自带）；提交生成新 result 并保留同完整线程 supersedes，原自动结果不变。
- 金标导出回流（audit export）：人工标注审核导出生成新数据集版本（dataset_id/版本/哈希/audit_id 可对应），不将自动评分当金标，原数据集版本保持不变。
- 描述性对比（descriptive compare）：同数据集基线实验的配对指标对比，只读、不产生通过/失败门禁结论；异数据集/冻结配置不兼容抛 IncomparableExperimentsError。
- experiment 会话来源（实验）：评估实验业务执行会话的一级会话来源（第 12 个 SessionSource，非 IM 平台）；session_id 命中 `EXPERIMENT_SESSION_ID_PREFIX = "eval-experiment-"` 即归类（模式十六显式例外，前缀已被 evidence_targets 与删除传播反向索引消费不可改名）。派生顺序：显式 gateway.source > 前缀 > api；HTTP 入口按前缀权威分类进 IngressFacts 与 describe(expected_source)；存量 api 行由启动迁移修为 experiment；Dashboard 两处会话列表默认不展示、筛选弹框可勾选。
- run_context.v1：评估快照可选扩展的数据模型（spec-261214），单次模型调用可见上下文的声明式投影；schema 固定 run_context.v1、policy 固定 visible.v1，status 四态 complete/empty/partial/unavailable，omitted 三计 budget/policy/unverified（仅 call_index=None 与 unverified=None 两处合法 null），items 最多 8 项、单条目正文 512 码点、整份规范 JSON 8192 字节；领域契约在 app/domain/evaluation/run_context.py，写入与读取共用同一套构造期校验。同名异义消歧：与观测业务执行现场的 run_context（telemetry_semantics ContextVar，`clear_run_context()` 清理业务 ContextVars）完全无关，检索时注意区分。
- run_context 采集（收集器/核验/绑定）：run 局部采集链路——RunContextCandidateCollector 按 run_id 隔离收集记忆/历史/工具候选（ContextService 装配时登记）；候选核验凭分段 offset/digest 或规范 JSON 偏移确认片段仍在最终输入原位，核验失败记 verified=False 占位（unverified 口径，不猜测正文）；AgentGraph 以 run 局部 scope 维护调用计数并在 finalize 时把候选快照绑定到最终调用（call_index 从 1 起，无法绑定为 null）。
- context_policy（评估 judge_params 键）：评估定义声明的运行上下文判分策略版本，当前唯一允许值 visible.v1，仅支持 agent.answer_relevance 指标且目标含 agent_run；同名异义——与 Context 装配策略 `app/domain/context_policy.py` 的 ContextPolicy（压缩阈值与保护段 Policy）完全无关，检索时注意消歧。
- 来源投影（contexts_projection）：忠实性评估（agent.answer_faithfulness）的上下文投影标记，快照 content 键与评估定义 judge_params 键同值（v2=faithfulness-contexts.v2）；投影条目为紧凑 JSON（键序 kb_name/backend_type/kb_alias/source/text），由共享模块 project_contexts 从已脱敏检索记录生成，线上与实验路径字节等值；v2 定义 material_hash 含 code 键（投影版本摘要），历史快照无此标记时按旧格式槽位消费。v3 范围投影（SOURCE_PROJECTION_VERSION_V3=faithfulness-contexts.v3，spec-261216 faithfulness v3 预设）：在同一脱敏规则上为每个检索调用补充调用隔离 ID、边界与完整性标记；v2 投影输出冻结不变，v2 定义与冻结实验按定义携带版本原路径解析。
- detail_code：结果行（evaluation_results.detail_code）的封闭细分原因词表（spec-261216，DETAIL_CODES frozenset 单源 app/domain/evaluation/state.py），与 SkipReason 正交——同一 skip_reason 可对应多个 detail_code（如 evidence_missing 细分 image_missing/vision_unavailable/image_expired）；不进 EvaluationValue（缺细分不改变“缺证据不是数值 0”语义），随结果行落库并进入 /results 与 run-scores 投影。
- 图片副本（image copy）与 eimage 引用：评估图片证据的短期加密副本（EvaluationImageStore，Fernet 密文绑定 subject/位置/字节摘要/尺寸/创建时间，目录 0700 文件 0600，TTL 24h 到期 sweep 清理、load 判过期，subject 绑定不符拒绝）；快照 images 块只允许受控引用 eimage:{copy_id} 指向副本，禁 URL/base64 直址；无副本条目用哨兵 eimage:missing-{ordinal} 占位。
- 任务关联（task link）：evaluation_task_links 记录（task_id 主键，status 封闭词表 pending/closed），采集端从已选样本本轮成功 create_task 提取 task_id 写入，或 task_api 直接创建经受信入口白名单（dashboard/cli）+ task_id 采样独立准入；终态 reconciler 按键补查任务库构建终态评估快照（subject_id=task:{task_id}），禁遍历任务库重新准入。
- 终态对账（terminal reconciler）：EvaluationTaskTerminalService 对 open task links 周期按键补查任务终态并提交终态评估样本；三态判分（全部约束证明 -> true、确认违反 -> false、存在未知且无确定违反 -> skipped(evidence_missing)），制品经 Artifact 子域按键端口核验（不借父/子任务制品），producer_event_id=task-terminal:{task_id}:{version} 幂等，制品确认重查 10 分钟绝对截止持久化于 link.terminal_deadline_at（重启不续期）。
- applicability（适用性）：快照可选 applicability 块（definition_id -> applicable/not_applicable/unknown，可附 detail），采集端确定性判定；worker 在预算预留前消费，not_applicable 跳过且不预留预算，消费定义版本单源 APPLICABILITY_CONSUMING_VERSIONS。
- vision_policy：视觉 Judge 的 judge_params 策略键（当前唯一值 same_turn_images.v1，仅 agent.answer_relevance 支持），与 context_policy 并列声明；出站授权另受四条件 AND 门（B 类总闸 + C 类数据释放 + Provider supports_vision + 预算）约束，与 TaskTerminal 无关的 provider 绑定为独立 C 类 evaluation_vision_provider_id。
- MemorySegment：注入文本中一个事实行片段的最小信息（offset/length 按 Unicode 码点、digest 为正文 UTF-8 SHA-256 前 16 位），定义于 app/application/external_memory_manager.py；mem0 adapter 经 prefetch 可选参数 segments_out 旁路返回分段，上层凭 offset/length 从注入文本切片还原片段并核验 digest，不重复传递正文明文。

<!-- SUMMARY: N-Agent 的领域数据模型、配置模型、SQLite schema、协议边界和 Docker Compose 数据挂载边界，含 Host Terminal 宿主侧密钥与只读权威文件边界、Artifact 制品工作台表与 artifacts_root 存储边界、Delegation 委派 7 表（delegations/members/policy_snapshots/results/events/budget_ledger/cancel_outbox）与 delegation_* 配置、delegation- 前缀 child 会话边界、Dashboard 浏览器侧 localStorage（nagent.chat.debug / nagent.chat.activated-skills / nagent.chat.session-source-filter.v1，按前缀归类不进 DB/模型消息/日志/Artifact）、Config Bundle 配置迁移边界（10 段 DB 白名单 + 排除全部运行时数据 + 秘密四态语义 + manifest sha256 双向核对 + 0/1/2/3/4 退出码契约 + N_AGENT_INSTALL_ROOT/N_AGENT_CODE_ROOT 驱动挂载）、OTel 可观测边界（N_AGENT_OTEL_*/N_AGENT_PROFILING_* B 类 env-only 配置 + endpoint 禁 userinfo/query/fragment 校验 + _OTEL_SNAPSHOT_KEYS 快照键白名单 + ring buffer 100 条上限/精确 key 白名单 + 20 instrument 的 metric-name-mapping 权威表 + n-observability独立Compose/external n-telemetry/八个external卷/127.0.0.1绑定/SYS_PTRACE仅业务override + 自检页外链 C 类运行时配置 otel_link_config 单行表三态 overrides/version CAS + GET/PATCH /chat/observations/otel/links）；AttemptCost 域数据结构与 12 个 nagent.model 成本属性键；定价目录配置（N_AGENT_PRICING_CATALOG_PATH/EXPECTED_SHA256、N_AGENT_MODEL_BILLING_IDENTITY_MAP，B 类 env-only，JCS 哈希锁定，E2E 测试目录 override）；1024000 字节观测详情；Evaluation 统一评估闭环数据边界（locals/evaluations.db 评估账本表（含 evaluation_definition_usage 在线使用状态）+ schema v9 原子重置与只读判版 + A/B/C 配置（含 B 类 evaluation_run_context_enabled）+ producer 协议 + 快照可选 run_context.v1 扩展（status 四态/omitted 三因/8 项 512 码点 8192 字节上限）+ TOOL_RESULT_FIELD_ALLOWLIST 注册机制 + MemorySegment segments_out 旁路 + 忠实性证据链扩展（record/chunk 级来源元数据 + contexts redact-then-project 投影与 contexts_projection 标记，不进 64 项裁剪与 8192 切片）+ spec-261216 证据链扩展（schema v10 增量迁移：detail_code 列 + evaluation_task_links 表 + TASK_LINK_STATUSES，不重置历史；schema v13 门禁契约增量链（v11 experiments.manifest_digest、v12 evaluation_gate_slot_state 授权重跑 CAS、v13 evaluation_business_terminal）；schema v14 评分修订（evaluation_results.score_revision 列 + evaluation_score_revisions 绑定表，online-evidence-v1.1）与 schema v15 视觉派发凭据表（evaluation_vision_dispatches 逐调用绑定）；schema v16 执行交付事实表（evaluation_execution_facts + idx_task_links_parent_run + load_receipt_fact 纯受理正向事实默认接线）；E2E 报告契约单层判定字段（单一 verdict、checklist.json 冻结清单 schema_version=3 + 评分保险丝 metrics 数值证据与死字段不得 PASS + record_check extra_json metrics/target 生产方契约 + 隔离 manifest 正向所有权五字段 ownership/owned_projects/write_kinds/endpoint_verification/endpoint_states）；快照可选 images 块（eimage:{copy_id} 受控引用，禁 URL/base64 直址，missing 哨兵）与 applicability 块（applicable/not_applicable/unknown）；B 类 evaluation_vision_enabled/evaluation_image_copy_key/evaluation_task_terminal_enabled/evaluation_task_terminal_scan_seconds/evaluation_task_terminal_verify_window_seconds + C 类 evaluation_vision_provider_id/evaluation_vision_data_release_enabled；图片副本密文存储 Fernet/0700/0600/TTL 24h））；通用定时任务投递与来源隔离、可信飞书会话及导入证据冻结；Skill 自动发现与受控 Python 脚本自动授权、宿主私有授权记录和撤销；Langfuse独立部署与Collector并存；E2E 第二轮整改（plan-261222 T22-T26：保险丝数值域与 eligibility 严格布尔在场口径[false=诚实证据]、业务会话 ID 套件维度格式、隔离 manifest 新字段 container_ids/endpoint_evidence/ownership_conflict/endpoint_states 扩值、生产方布尔规范化） -->
# 数据与类型边界

## 领域模型

完整 DDD 子域划分、聚合实体和应用服务调用流见 `.harness/knowledge/06-domain-model.md`。

`AgentState`（`app/domain/agent.py`）：Agent Runtime 的运行状态，字段包括 session_id、input_messages、working_messages、pending_tool_calls、tool_results、summary、run_status、iteration_count、error、final_message、finish_reason。该模型属于 Domain，不包含 LangGraph 类型。

`AgentState.persisted_input_message_ids` 为本次输入与落盘副本的运行期关联，类型 `list[str]`、默认独立空列表，追加在 dataclass 末尾以兼容既有位置构造。仅由 `ChatCompletionService` 收集本次 `append_user_message` 返回的真实消息 ID；`ContextService` 在历史候选选择前排除这些 ID，随后追加完整 `input_messages`，不同 ID 的同文历史仍保留。`persist_messages=False` 或未落盘输入时为空，不按内容猜测关联。该字段随 Graph 状态及 `AgentState(**result)` 恢复，不新增数据库列、不进入 Provider options 或消息协议。

持久执行身份在 `agent_runs`；`RunBinding`/`AgentRunRegistry`（`app/domain/agent_run.py`）定义所有权及存储端口。`app/domain/agent.py` 的旧 `AgentRun` DTO 保留兼容，运行期使用 AgentState，不把旧 DTO 当作已持久化的账本。

`ConversationSession`（`app/domain/session.py`）：会话聚合根，字段包括 id、title、source、external_memory_enabled、created_at、updated_at、acp_metadata。external_memory_enabled 是会话级外部记忆 profile 锁定值，首轮消息前可由 Chat/Dashboard 选择，首轮后不可变；未锁定的新会话为 null，发送首轮时写入规范化列表。acp_metadata 是 ACP 会话元数据（host cwd、container cwd、ACP session id 等映射信息），仅 `source="acp"` 的会话写入，其他来源会话为 null。

`ConversationMessage`（`app/domain/session.py`）：会话消息值对象，字段包括 id、role、content、tool_call_id、name、created_at、is_summary、is_summarized、source、card。role 支持 user、assistant、tool 等 Provider 消息角色。content 类型为 `str | list[dict] | dict`：str 为纯文本；list 为 OpenAI 风格多模态内容数组（`[{type:text,text:...},{type:image_url,image_url:{url:...}}]`），user 消息支持 text+image_url 混合，assistant 消息支持 `{content,tool_calls}` dict；持久化前由 `content_utils.normalize_content` 归一化，摘要/标题/外部记忆 prefetch 通过 `content_utils.extract_text` 提取纯文本避免 base64 泄漏。source 为消息级生产来源（复用 SessionSource 值，如 task/schedule/curator/dashboard/api/cli/feishu 等），仅 user 消息由 ChatCompletionService 按本轮受信入口（snapshot.run_context.source -> IngressFacts.source -> SessionSource.API.value 三级回落）赋值，区别于 ConversationSession.source（会话入口）；assistant/tool/system 与 summary 消息默认为 None；但进程来源（task/schedule/curator）worker 的 assistant 消息由 ChatCompletionService 经 AgentState.message_source 标记为对应来源（`_PROCESS_MESSAGE_SOURCES`，session_source 命中即置为 source，否则 None），供 Dashboard 隐藏 worker 内部推理：worker 在 origin Chat 会话执行（任务会话复用创建会话 ID），其 chain-of-thought 不对用户可见，与 judge 推理 persist_messages=False 不落库同理；worker 需历史故采用 source 标记 + 前端 shouldRenderMessage 隐藏（task/curator 进程来源 assistant 不渲染，schedule 最终投递保留），推理仍落库供 goal_mode 续轮与 LLM 上下文；所有带非空 tool_calls 的 assistant 中间步即使同时带正文也不渲染，无 tool_calls 的 realtime 最终答复正常渲染，worker 的工具调用结果仍按工具调试卡片独立渲染；source 仅参与 Dashboard 会话详情展示，不进 provider 上下文。card 为可选结构化交互载荷 `dict[str, Any] | None`（末尾默认 None，不破坏既有位置/关键字构造）；仅 `ui.task_lifecycle` system 消息在 waiting_approval/failed/expired 三态携带版本化 card payload，其余 lifecycle 消息（succeeded/cancelled/开始运行/决策回执）与 `ui.task_command`/`ui.task_result` 传 None；card 不进入 LLM 上下文（`role=system` 被 ContextService.build_context_state 过滤出 ContextPolicy 候选/压缩/外部记忆/Provider history），Domain 只持有载荷不解析 UI 字段；持久化由 `messages.card_json` 承载，Dashboard `_message_to_dict` 始终输出 `card: object | null`。

`ToolCall`（`app/domain/session.py`）：工具调用记录，字段包括 id、session_id、message_id、tool_name、arguments、result、status、duration_ms、created_at。

`TaskState`（`app/domain/session.py`）：任务状态，字段包括 session_id、status、iteration_count、last_error、updated_at。

`Summary`（`app/domain/session.py`）：摘要记录，字段包括 session_id、summary、source_message_id、updated_at。

`Platform` / `PlatformKind` / `PlatformDescriptor` / `PlatformLifecycle` / `PlatformRegistry`（`app/domain/platform.py`）：平台聚合的领域枚举、描述和生命周期端口，用于表达飞书、钉钉、企微等外部消息平台及其 configured/connected/disconnected/fatal 状态，不包含具体 SDK、HTTP 或长连接对象。CLI/TUI 终端聊天只使用 GatewaySessionKey.source=`cli`，不进入 Platform。

`GatewaySessionKey` / `InteractionMessage` / `GatewayOutboundMessage` / `InteractionResponse`（`app/domain/gateway.py`）：交互入口标准化模型，用于把 CLI、飞书、ACP 等入口消息转换为 Application 层可处理的统一事件和回复；GatewaySessionKey 使用 `source` 与 `platform_session_id` 组成外部 conversation 标识，不包含 FastAPI、飞书 SDK 或传输对象。`InteractionMessage` 字段包括 id、session_key、text、images（`list[str]`，data URL 列表，可选）、metadata；`GatewayService` 在无 images 时直接使用 text，有 images 时通过 `content_utils` 风格构造 OpenAI content array 传给 ChatCompletionService；slash 命令附带 images 时被拒绝。

`GatewaySessionLink`（`app/domain/gateway.py`）：外部 conversation 与内部 session 的映射记录，字段包括 conversation_id、session_id、display_name、created_at、updated_at、id。

`GatewayHomeTarget`（`app/domain/gateway.py`）：平台级 home chat 投递目标，字段包括 platform、receive_id、receive_id_type、thread_id、display_name、updated_at。定时任务的 Feishu origin 通知可以保存 `target=home` 逻辑引用，发送时动态解析当前 home target，因此 home chat 切换后既有任务自动跟随新目标。

`GatewayToolApprovalService`（`app/application/gateway_tool_approval_service.py`）：Application 层进程内授权状态，键为 `(session_id, actor_id, tool_name)`，只表达 ToolPolicy 的“本会话信任”；不持久化、不跨进程共享，也不替代 `ToolService` 的执行前复判。

`FeishuToolApprovalBridge` pending（`app/interfaces/feishu_tool_approval.py`）：Interfaces 层短生命周期协议状态，绑定 request/session/actor/reply target、创建/过期时间、等待中的 Future、服务端返回的 card message id 与原子 claim 状态；完成、超时、取消或发送失败即清理。它不保存会话授权，卡片参数只使用脱敏摘要，回调身份以服务端 pending 绑定的 actor/chat/card message id 为准，不信任客户端回传的 kind/thread/platform。

`ProposalResolutionCommand` / `ProposalResolutionResult`（`app/domain/task.py`）：Task 意图审批决策的 Domain 值对象。`ProposalResolutionCommand`（frozen dataclass）携带 task_id、expected_version、decision（`"approved"` / `"rejected"` / `"revised"`）、event_kind（`change_approved` / `change_rejected` / `change_revised`）、可选 note（revise 必填）；不携带 `proposal_event_id`，由 Registry 在事务内定位未决 `change_proposed`。`ProposalResolutionResult` 携带 proposal_event_id（非空 int，Registry 定位不到未决提案时抛 `TaskStateError`）、决策后的 Task、新追加的 decision_event。`change_revised` 事件复用 `task_events.payload`（`{"decision", "note", "proposal_event_id"}`），无 schema 变化；`task_events` 表由 `SQLiteTaskRegistry` 管理（6 表之一，与 sessions.db 共享 path 独立 _connect），event kind 集合扩展为 `change_proposed` / `change_approved` / `change_rejected` / `change_revised`。

## Provider 与工具模型

`ModelInfo`（`app/domain/provider.py`）：模型能力描述，字段包括 id、display_name、provider、supports_tools、supports_streaming。

`ProviderConfig`（`app/domain/provider.py`）：Provider 注册表的脱敏配置实体（frozen dataclass），字段包括 id、name、provider_type、base_url、model、api_key_present、is_active、extra_headers、created_at、updated_at、supports_vision。**永远不包含 api_key 明文字段**；明文 api_key 通过 `ProviderRegistry.get_secret(id)` 单独读取且仅供 Infrastructure 工厂调用。`supports_vision` 表示 provider 是否支持图片输入：openai-compatible 类型默认 True，anthropic 类型默认 False；由 `ProviderService.create_provider`/`update_provider` 按 `ProviderCreateInput`/`ProviderUpdateInput` 传入值设置，Dashboard 可在线编辑；`AgentGraphRunner.call_llm` 在 vision preflight 中通过 `ActiveProviderHolder.current_config.supports_vision` 判断，不支持 vision 时遇到 image content 直接返回友好 assistant 消息而非调用 provider。

`LLMResult`（`app/domain/provider.py`）：非流式模型结果，字段包括 message、finish_reason、usage、raw。

`LLMEvent`（`app/domain/provider.py`）：流式模型事件，类型包括 message_start、content_delta、tool_call_delta、message_done、error。

`ToolDefinition`（`app/domain/tool.py`）：工具定义值对象，字段包括 name、description、input_schema、risk_level、permissions、timeout_seconds、enabled、source_type、toolset，不包含 handler。source_type 表示工具来源（builtin、knowledge、skill、mcp、plugin、agent），toolset 表示能力分组；执行风险仍由 risk_level 表达，不能与来源混用。

`ToolCallRequest`（`app/domain/tool.py`）：工具执行请求，字段包括 id、name、arguments。

`ToolExecutionContext`（`app/domain/tool.py`）：单轮工具执行上下文，字段包括 allowed_confirm_tools、session_id、metadata、trusted_metadata、execution_context_mode、permitted_managed_tools、enabled_override。metadata 可来自客户端但不可信；trusted_metadata 只由 Gateway/服务端可信入口写入，用于 managed tool 授权和外部记忆写入权限判断；该对象不持久化、不跨轮复用、不进入 provider request。

`ToolResultStatus`（`app/domain/tool.py`）：工具执行状态枚举，取值包括 success、error、permission_denied、timeout、skipped。

`Policy` / `PolicyOutcome` / `PolicyDecision`（`app/domain/policy.py`）：Domain Shared Kernel。`Policy` 是泛型规则协议；`PolicyOutcome` 统一 allow、deny、require_approval；`PolicyDecision` 携带 outcome 与非空 reason。Shared Kernel 不承载具体业务规则。

`ToolExposurePolicy`（`app/domain/tool_policy.py`）：工具模型暴露场景枚举，包括 default、safe_only。

`ToolPolicyRequest`（`app/domain/tool_policy.py`）：工具执行策略请求，组合 `ToolDefinition` 与 `ToolCallRequest`。

`ToolPolicy`（`app/domain/tool_policy.py`）：Tool Domain 具体策略，负责定义合法性、模型暴露、执行决策和一次授权。它消费 `ToolExecutionContext`，返回公共 `PolicyDecision`。

`ToolExecutionEvaluation`（`app/application/tool_service.py`）：Application 层一次执行评估结果，包含 `PolicyDecision` 与稳定的审批快照；内部 token 绑定原请求和原定义，防止评估后工具定义被替换仍继续执行。

`ToolResult`（`app/domain/tool.py`）：工具执行结果，字段包括 tool_call_id、tool_name、status、content、duration_ms，其中 status 使用 ToolResultStatus。

## Usage 观测模型

`CanonicalUsage`（`app/domain/usage.py`）：归一化后的 token 五桶值对象（frozen dataclass），字段包括 input_tokens、output_tokens、cache_read_tokens、cache_write_tokens、reasoning_tokens、request_count、raw_usage。派生属性 `prompt_tokens`（= input_tokens + cache_read_tokens）、`total_tokens`（= input + output + cache_read + cache_write + reasoning）。raw_usage 保留 Provider 原始 usage dict 供调试。

`UsageCost`（`app/domain/usage.py`）：成本估算值对象（frozen dataclass），字段包括 amount_usd（Decimal str）、status（`estimated`/`unknown`）、pricing_version。新增可选 components/price_id 透传字段（默认 None 保持兼容）；账本兼容形态保持 `unknown` 写 `amount_usd="0"` 占位，观测侧不再消费该占位。

`AttemptCost`（`app/domain/cost.py`）：单次模型尝试的成本事实值对象（frozen dataclass，schema_version=1），字段包括 status（`estimated`/`unknown`）、currency（USD）、amount_usd（Decimal|None）、components（桶 -> Decimal 映射）、pricing_version、price_id、reason。不变量在 `__post_init__` 校验：estimated 金额非空、components 恰好覆盖适用桶、分项和严格等于总额、非空 pricing_version/price_id；unknown 金额与分项为空、reason 非空且仅唯一命中价格项后保留计价身份。配套 `AttemptUsage`（四桶 `TokenValue`：known(nonnegative int)/unknown/not_applicable）、`UnknownReason` 八值枚举（missing_usage/invalid_usage/price_not_found/price_ambiguous/unsupported_pricing/identity_unresolved/pricing_unavailable/amount_unrepresentable）、`PricingCatalogEntry`、`CatalogResolution`（显式区分 unavailable/not_found/ambiguous/unsupported/unique）与纯函数 `calculate_attempt_cost`。判定顺序固定：identity_unresolved -> invalid_usage -> missing_usage -> pricing_unavailable -> price_not_found -> price_ambiguous -> unsupported_pricing -> amount_unrepresentable。生命周期与观测投影语义见 07-observability.md 成本语义章节。

`PricingEntry`（`app/domain/usage.py`）：模型定价条目（frozen dataclass），字段包括 model_pattern、provider、input_cost_per_million、output_cost_per_million、cache_read_cost_per_million、cache_write_cost_per_million、pricing_version、source_url。`InMemoryPricingProvider` 已退役为目录 exact-match 适配器（`app/infrastructure/usage/pricing_table.py` 的 `CatalogPricingProvider`，包装 `JsonPricingCatalog`），子串最长前缀匹配入口不再使用。

`SessionUsageStats`（`app/domain/usage.py`）：会话级累计统计值对象，字段包括 session_id、input_tokens、output_tokens、cache_read_tokens、cache_write_tokens、reasoning_tokens、total_tokens、api_call_count、estimated_cost_usd、cost_status。

`ContextBreakdown`（`app/domain/usage.py`）：上下文分类 token 值对象（frozen dataclass），字段包括 system_prompt、tool_definitions、memory、conversation，派生属性 `total`。

`UsageRecord` / `CompressionStat`（`app/domain/usage.py`）：单次调用记录 / 压缩记录值对象，分别映射 usage_records 和 compression_stats 表行。

端口 `UsageRecorder`（`app/domain/usage.py`）：定义 record_call/get_session_stats/list_records/record_compression/list_compressions 接口。Infrastructure 的 `SqliteUsageRecorder`（`app/infrastructure/usage/sqlite_usage_recorder.py`）实现该端口，与 sessions.db 共享 path，sessions 表迁移幂等（PRAGMA table_info 检查列存在再 ALTER），async 方法内部直接调用同步 sqlite3（与 SQLiteMemoryStore 一致，技术债 D018）。

端口 `PricingProvider`（`app/domain/usage.py`）：定义 `get_pricing(model, provider) -> PricingEntry | None`。Infrastructure 的 `InMemoryPricingProvider`（`app/infrastructure/usage/pricing_table.py`）已改为 `CatalogPricingProvider`，包装版本化价格目录（`app/infrastructure/usage/pricing_catalog.py` 的 `JsonPricingCatalog`：JCS（RFC 8785）规范化哈希锁定、price_id 唯一、`(billing_provider, billing_model, operation)` 大小写敏感精确匹配 + aliases + 条件单命中），不再硬编码定价或按前缀最长匹配。

端口 `ContextBreakdownCalculator`（`app/domain/usage.py`）：定义 `compute(system_prompt, tool_definitions, messages, external_memory_block) -> ContextBreakdown`。Infrastructure 的 `ContextBreakdownCalculatorImpl`（`app/infrastructure/usage/context_breakdown_calculator.py`）复用 ContextCompressor 的 ~4 chars/token 估算逻辑，按 system_prompt/tool_definitions/memory/conversation 四类分桶。

## Knowledge 模型

`KnowledgeBase`（`app/domain/knowledge.py`）：KB 后端实例的脱敏配置实体，字段包括 id、name、description、base_type、base_url、dataset_id、api_key_present、enabled、default_top_k、default_min_score、last_probe_status、last_probe_error、last_probed_at、created_at、updated_at。该模型不包含 api_key 明文字段。

`KnowledgeBaseSecret`（`app/domain/knowledge.py`）：KB 密钥值对象，字段包括 kb_id、api_key，仅供 probe/search 时从 registry 单独读取。

`KnowledgeSearchRequest`（`app/domain/knowledge.py`）：LLM 工具侧检索请求，字段包括 kb_id、query、top_k、min_score。`kb_id` 必填，不支持默认 KB。

`KnowledgeBackendSearchRequest`（`app/domain/knowledge.py`）：后端 adapter 检索请求，字段包括 query、top_k、min_score；已解析的 KnowledgeBase 与 secret 由 Application 显式传入 adapter。

`KnowledgeSnippet` / `KnowledgeSearchResult`（`app/domain/knowledge.py`）：检索结果标准形态，用于屏蔽 N-KB、Ragflow 等后端响应差异。

`KnowledgeBaseType` 支持 `n_kb` 与 `ragflow`，表示通信协议类型，不表示独立业务子域。`KnowledgeProbeStatus` 支持 unknown、success、failed。

## 端口协议

`LLMProvider`（`app/domain/provider.py`）：定义 list_models、chat、supports_tools。Infrastructure 的 OpenAI-compatible Provider 实现该端口；运行时由 Application 层 `ActiveProviderHolder` 适配实现热切换。

`ProviderRegistry`（`app/domain/provider.py`）：定义 list_providers、get_provider、create_provider、update_provider、delete_provider、set_active、get_active、get_secret 接口。Infrastructure 的 SQLiteProviderRegistry 实现该端口；`get_secret` 只供 ActiveProviderHolder 工厂调用，不通过 HTTP 暴露。

`MemoryStore`（`app/domain/memory.py`）：定义 session、message、tool_call、task_state、summary 的读写接口。Infrastructure 的 SQLiteMemoryStore 实现该端口。

`GatewaySessionRegistry`（`app/domain/gateway.py`）：定义 get_active_session、create_session_link、set_active_session、list_session_links、delete_session_link、mark_event_processed、set_home_target、get_home_target、list_conversations、count_conversations、get_last_active 接口。Infrastructure 的 SQLiteGatewaySessionRegistry 实现该端口，用于多入口 conversation 与内部 session 的映射、平台级 home chat、事件幂等和 PlatformService 会话统计。

`PlatformRegistry`（`app/domain/platform.py`）：定义 list、get、get_lifecycle 接口。Infrastructure 的 InMemoryPlatformRegistry 实现该端口，应用启动时由 main.py 基于配置与已装配 lifecycle 单例构建；Application 的 PlatformService 只依赖该端口和 GatewaySessionRegistry。

`McpSiteRegistry`（`app/domain/mcp.py`）：定义 MCP 站点和工具映射的 list/get/create/update/delete、replace_site_tools、update_probe_status、update_tool_enabled 接口。站点支持 streamable_http、sse 和 stdio 传输；stdio 配置包含 command、args、env。Infrastructure 的 SQLiteMcpSiteRegistry 实现该端口；Application 只依赖该端口和 McpClient 协议。

`KnowledgeBaseRegistry`（`app/domain/knowledge.py`）：定义 KB 后端实例的 list/get/create/update/delete、get_secret、update_probe_status 接口。Infrastructure 的 SQLiteKnowledgeBaseRegistry 实现该端口；api_key 明文只通过 get_secret 单独读取，不通过 HTTP 或 ToolDefinition 暴露。

`KnowledgeRetriever` / `KnowledgeRetrieverFactory`（`app/domain/knowledge.py`）：定义检索和探测端口。Infrastructure 的 Knowledge HTTP adapters 根据 KnowledgeBaseType 选择 N-KB 或 Ragflow 协议实现，Application 只依赖端口，不 import 具体 HTTP client。

`Summarizer`（`app/domain/memory.py`）：定义摘要生成接口。默认 HeuristicSummarizer 实现。

`ToolExecutor`（`app/domain/tool.py`）：定义工具执行 SPI。具体实现属于各支撑子域或 Infrastructure；Infrastructure 的 BuiltinToolExecutor 实现内置 handler。

## 配置模型

`Settings`（`app/config.py`）：运行时配置模型，从 `.env` 和环境变量读取，前缀为 `N_AGENT_`。字段：

- provider_base_url
- provider_api_key
- provider_model
- sqlite_path
- workspace_root
- agent_iteration_limit
- kb_enabled
- kb_base_url
- kb_default_top_k
- kb_default_min_score
- kb_timeout_seconds

`N_AGENT_KB_*` 当前作为 legacy seed 配置：当 knowledge_bases 表为空且 `kb_enabled=True`、`kb_base_url` 非空时，启动时写入一条 `legacy-n-kb`；表非空后以 SQLite registry 为准，配置不覆盖已有 KB。

- mcp_connect_timeout_seconds
- mcp_max_tools
- mcp_max_schema_bytes
- mcp_max_result_bytes
- mcp_allow_private_hosts
- gateway_enabled
- feishu_enabled
- feishu_app_id
- feishu_app_secret
- feishu_tenant_key
- feishu_allowed_open_ids
- feishu_allowed_chat_ids
- context_compression_enabled (bool, 默认 True)
- context_length (int, 默认 32000, ge=1024)
- context_compression_threshold (float, 默认 0.50, gt=0, le=1)
- context_compression_target_ratio (float, 默认 0.20, gt=0, le=1)
- context_compression_protect_first_n (int, 默认 3, ge=0)
- context_compression_protect_last_n (int, 默认 20, ge=0)
- context_compression_cooldown_seconds (int, 默认 300, ge=0)

跨字段校验：`context_compression_target_ratio` 必须 < `context_compression_threshold`，由 `Settings._validate_context_compression_ratios` model_validator(mode="after") 强制，违反抛 ValueError。

上下文压缩 summary 持久化边界（增量压缩 + 摘要持久化）：`messages` 表使用 `is_summary` 标记摘要消息、`is_summarized` 标记已被摘要吸收的原消息；`summaries` 表保存当前滚动摘要。`ContextCompressor.compress` 返回 `ContextCompressionResult`，`result.messages` 含恰好 1 条 `role="user"` + `content` 以 `CONTEXT_SUMMARY_PREFIX`（`"[CONTEXT SUMMARY]: "`，定义在 `app/domain/context.py`）开头的摘要消息。`ContextService.prepare_context` 在 `result.compressed=True` 时依次调用 `append_summary_message`、`mark_messages_summarized(middle_ids)`、`save_summary(source_message_id=新摘要消息 id)`，再更新 state。降级语义：`append_summary_message` 失败时 state 不变；`mark_messages_summarized` 失败时记录警告并继续；`save_summary` 失败时 messages 表已有新摘要，summaries 表滞后一轮，不回滚。

Docker Compose 项目名不属于应用配置，由 Docker Compose 读取 `COMPOSE_PROJECT_NAME`。

- migration_maintenance (bool, 默认 False)：配置迁移维护窗口。B 类（启动期绑定、env-only），唯一消费点在 `app/main.py` 的 lifespan 内，为 True 时跳过 scheduler 与飞书长连接的启动，使导入期间无后台写入。由 `docker/config-import.sh` 在导入期间写入 `docker/.env` 并在结束后移除，因此不必改写并恢复用户自己的 `scheduler_enabled` / `feishu_enabled` 取值。不进 Dashboard 编辑白名单。

- pricing_catalog_path (str, 默认 "")：版本化价格目录 JSON 文件路径。B 类 env-only（`N_AGENT_PRICING_CATALOG_PATH`），启动期加载一次、重启生效；Docker 部署默认 `/etc/n-agent/model-pricing.json`（只读挂载 `docker/observability/model-pricing.json`）。出厂目录为空 prices（`content_version: "2026-11-09-init"`，真实价格由人工核实后追加，不预置通配零价）。E2E 测试经部署期 env override 注入隔离测试目录（`tests/e2e/fixtures/model-pricing-e2e.json`），不改模板默认值。
- pricing_catalog_expected_sha256 (str, 默认 "")：目录内容的预期 SHA-256（64 位小写 hex 校验，`N_AGENT_PRICING_CATALOG_EXPECTED_SHA256`）。哈希对目录 JSON 经 RFC 8785（JCS）规范化后的 UTF-8 字节计算；`content_version` 字段与实际哈希共同构成版本标识。缺失按目录不可用处理，不符时目录失效（成本 unknown），业务继续、输出受控诊断。
- model_billing_identity_map (str, 默认 "")：受信计价身份映射原始字符串（`N_AGENT_MODEL_BILLING_IDENTITY_MAP`），JSON 数组，每项 provider_id + requested_model -> billing_provider/billing_model；`parse_model_billing_identity_map` 解析并拒绝重复键。启动期注入组合根闭包，provider 配置 ID + 解析后真实模型名精确匹配，请求 options/URL/响应模型不能覆盖；默认空表示全部 identity_unresolved。两服务（N-Agent/N-KB）部署相同内容的目录文件并核对同一预期哈希。

## SQLite schema

apply_journal_mode 消费并关闭 PRAGMA 游标，确认实际返回 DELETE；不支持切换或数据库锁冲突时明确失败。侧文件生命周期由 SQLite/VFS 管理，残留 -shm 路径不是 WAL 生效的依据，不由应用直接删除。迁移必须保留已提交数据，不能破坏并发读取快照。

agent_runs 记录 Session、入口、用途、独立父/重试身份、至多一种业务归属及租约终态。messages/tool_calls/usage_records 增加可空 run_id，写事务校验 Session 与当前所有权；消息 origin_kind 区分 agent/notification/legacy_unknown/context_copy，历史不猜测回填。task_states/summaries 仍为 Session 投影，写入同样隔离失效持有者。persist_messages=False 只保留最小执行事实。

Task 创建保存 created_by_run_id，pending_trigger_run_id 在 claim 时移入 TaskRun.trigger_run_id。定时执行透传真实 ScheduledTaskExecution ID。删除 Task/委派成员后保留的 Run 填 business_owner_deleted_at；定时定义删除仍保留执行历史。活跃 Run 阻止 Session 删除；终态 Session 清理删除其执行账与映射，其他可空父/触发引用清空。前置业务清理与最终删除不是跨服务原子事务。

trace_links 以 biz_type/biz_id/trace_id 唯一映射 AgentRun、TaskRun、ScheduledTaskExecution；服务校验真实业务身份，不把映射存在当作后端可查询。Trace 传播保持原合同。

Run 读取投影与执行身份响应暴露（对话 Turn footer 读取模型）：`GET /chat/sessions/{sid}/runs` 列表与 run 详情行增加 `tool_call_count`（按 tool_calls.run_id 参数绑定分批 COUNT，超过 SQLite 单批参数上限时分批，空列表直接返回；不暴露 owner_token/process_id/lease_expires_at）。Dashboard `/chat/completions` 与 OpenAI `/v1/chat/completions` 的非流式成功响应顶层及流式 MESSAGE_DONE/ERROR 终结 chunk 顶层增加可选 `run_id`，取自本请求已登记 Run 的事件元数据；流式经 chat_service 包装器透传并覆写冲突身份，不保留外来 run_id；中途 chunk、`[DONE]`、审批 envelope 与既有错误 HTTP 状态不变；无已登记身份时省略该键，账本未注入时行为完全不变。

delegations.canonical_parent_run_id 是可空的新账本关联，新增委派从匹配的真实执行绑定写入，重启后用于子执行 parent_run_id；旧行保持 NULL，和旧 parent_run_id/capability 合同分开。委派成员登记还校验 execution_session_id 或 delegation-{member_id} fallback。定时执行新增 cancelled 终态；用户取消不投递普通运行结果。

前序执行事实按业务尝试和 created_at 排序，同时间戳按 SQLite 已有 rowid 插入顺序确定先后，不以随机 Run ID 判断前序。pending 取消若已失去租约则拒绝并返回冲突，数据库故障不冒充正常冲突。

全局 journal 模式约束：所有写连接统一 `journal_mode=DELETE`（回滚日志），禁止使用 WAL。原因：WAL 强制对 `-shm` 共享内存区做 mmap，而 Docker 部署中 `locals/` 是 macOS 宿主 bind mount（virtiofs），其 mmap 语义不完整，并发写入时会以 SIGBUS（容器 exit 135，无 traceback）杀掉进程。统一入口为 `app/infrastructure/sqlite_support.py` 的 `apply_journal_mode(conn)`；设置点伴随 `busy_timeout`（写期间全库互斥，读写都需等待兜底）。已有 WAL 库首次设置 DELETE 时自动 checkpoint 并清除 `-wal`/`-shm`。代价已接受：写期间读也阻塞，单实例产品写入短促可忽略。

SQLite store 位于 `app/infrastructure/memory/sqlite_store.py`，初始化以下表：

```sql
sessions(id, title, created_at, updated_at, source, external_memory_enabled_json, acp_metadata_json)
messages(id, session_id, role, content_json, created_at, provider_message_id, tool_call_id, name, is_summary, is_summarized, source, card_json)
tool_calls(id, session_id, message_id, tool_name, arguments_json, result_json, status, duration_ms, created_at)
task_states(session_id, status, iteration_count, last_error, updated_at)
summaries(session_id, summary, source_message_id, updated_at)
providers(id, name UNIQUE, provider_type, base_url, model, api_key, extra_headers_json, is_active, supports_vision, created_at, updated_at)
gateway_conversations(id, platform, platform_session_id, thread_id, display_name, active_session_id, created_at, updated_at, receive_id_type)
gateway_session_links(id, conversation_id, session_id, created_at, updated_at, provider_id, model_id)
gateway_processed_events(id, platform, event_id, message_id, created_at)
gateway_home_targets(platform, receive_id, receive_id_type, thread_id, display_name, updated_at)
mcp_sites(id, name UNIQUE, transport_type, url, command, args_json, env_json, enabled, last_probe_status, last_probe_error, last_probed_at, created_at, updated_at)
mcp_tools(id, site_id, remote_name, local_name UNIQUE, description, input_schema_json, enabled, last_seen_at)
knowledge_bases(id, name UNIQUE, description, base_type, base_url, dataset_id, api_key, enabled, default_top_k, default_min_score, last_probe_status, last_probe_error, last_probed_at, created_at, updated_at)
external_memory_providers(id, name UNIQUE, provider_type, base_url, api_key, enabled, extra_config, last_probe_status, last_probe_error, last_probed_at, created_at, updated_at)
external_memory_global_config(id INTEGER PRIMARY KEY CHECK (id = 1), enabled_providers TEXT, updated_at)
skills(id, name UNIQUE, relative_path, description, platforms_json, frontmatter_json, enabled, readiness, last_scan_status, last_scan_error, last_seen_at, source, created_at, updated_at, chat_selectable)
plugins(id, key UNIQUE, name, version, description, author, kind, source, source_path, enabled, config_json, capabilities_json, manifest_json, last_scan_status, last_scan_error, last_scanned_at, created_at, updated_at)
plugin_secrets(plugin_key, field_name, secret_value, updated_at, PRIMARY KEY(plugin_key, field_name), FOREIGN KEY(plugin_key) REFERENCES plugins(key) ON DELETE CASCADE)
scheduled_tasks(id, name, prompt, cron_expression, timezone, enabled, status, session_id, origin_json, delivery_target, delivery_context_json, execution_policy_json, next_run_at, lease_until, lease_owner, claim_id, last_run_at, last_status, last_error, last_delivery_error, unread_count, created_at, updated_at)
scheduled_task_executions(id, task_id, session_id, claim_id, lease_owner, claimed_next_run_at, started_at, completed_at, status, output, error, delivery_status, delivery_error, created_at)
sandbox_released_history(id, session_id, sandbox_type, sandbox_id, created_at, released_at, reason)
sandbox_execution_history(id, session_id, code_hash, code, result_json, status, duration_ms, authorized_callback_tools_json, created_at, execution_type)
usage_records(id, session_id, model, provider, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, total_tokens, estimated_cost_usd, cost_status, latency_ms, created_at)
compression_stats(id, session_id, before_tokens, after_tokens, tokens_saved, compression_ratio, created_at)
skill_usage(name PRIMARY KEY, created_by, use_count, view_count, patch_count, created_at, last_used_at, last_viewed, last_patched_at, state, pinned, archived_at)
skill_pending_writes(pending_id PRIMARY KEY, action, skill_name, origin, summary, diff, payload_json, state, error, created_at, updated_at)
curator_state(key PRIMARY KEY DEFAULT 'default', value TEXT NOT NULL) -- 单行 KV，value 为 JSON 含 last_run_at/last_run_duration_seconds/last_run_summary/last_report_path/paused/run_count，由 SqliteCuratorStateStore 实现，与 sessions.db 共享 path 独立连接，损坏 JSON 回退默认 state
```

sessions 表 token/cost 列（迁移幂等，由 `SqliteUsageRecorder.init` 通过 `PRAGMA table_info` 检查列存在再 `ALTER TABLE ADD COLUMN`）：

```sql
input_tokens INTEGER DEFAULT 0
output_tokens INTEGER DEFAULT 0
cache_read_tokens INTEGER DEFAULT 0
cache_write_tokens INTEGER DEFAULT 0
reasoning_tokens INTEGER DEFAULT 0
total_tokens INTEGER DEFAULT 0
api_call_count INTEGER DEFAULT 0
estimated_cost_usd REAL DEFAULT 0
cost_status TEXT DEFAULT 'unknown'
pricing_version TEXT
```

providers 表唯一索引：

```sql
CREATE UNIQUE INDEX idx_providers_active ON providers(is_active) WHERE is_active = 1
```

该 partial unique index 保证全表至多一条 active 记录，由 `SQLiteProviderRegistry.set_active` 通过先 `UPDATE is_active=0 WHERE is_active=1` 再 `UPDATE is_active=1 WHERE id=?` 实现切换；providers.api_key 与 knowledge_bases.api_key 列以明文形式落地 `locals/sessions.db`，依赖 Docker volume 持久化与文件系统隔离保护，不通过 HTTP 暴露、不写入日志。KnowledgeBase 更新中 `api_key=None` 表示保持不变，空字符串表示清空，非空字符串表示覆盖。external_memory_providers 表存储 mem0/holographic/honcho 三类检索记忆 provider 配置，`at-most-one-enabled` 约束由 `SQLiteExternalMemoryProviderRegistry._assert_no_other_enabled` 在 create/update enabled=True 时校验；api_key 三态更新同 providers/knowledge_bases；holographic adapter 的 facts 数据存储在 extra_config.db_path 指向的独立 SQLite 文件（默认 `locals/external-memory/holographic.db`），不与 sessions.db 共享。

skills 表 source 列（TEXT NOT NULL DEFAULT 'user'）记录 SkillSource（seed/agent/user），迁移幂等（PRAGMA table_info 检查列存在再 ALTER TABLE ADD COLUMN）；replace_all 操作保留既有 source 值，防止 agent/seed 来源的 Skill 被 rescan 降级为 user。skills 表 chat_selectable 列（INTEGER NOT NULL DEFAULT 1）记录该 Skill 是否出现在对话输入框的"技能"选择器中（与 enabled 独立：停用 Skill 不强制隐藏，停用后再启用仍按各自最新值生效），迁移幂等（PRAGMA table_info 检查列存在再 ALTER TABLE ADD COLUMN）；replace_all 操作保留既有 chat_selectable 值，防止 rescan 把运行时设置重置为默认 True。skill_usage 表与 skill_pending_writes 表分别由 SkillUsageStore、SkillPendingStore 实现，与 sessions.db 共享 path 但使用独立连接：skill_usage 记录 Skill 使用遥测（use_count/view_count/patch_count 等），skill_pending_writes 在 write_approval gate 开启时持久化 staged writes，state 取值 pending/approved_in_progress/approved/rejected/failed，重启后仍存活。

索引：

```sql
idx_messages_session_created_at ON messages(session_id, created_at)
idx_messages_summary_session ON messages(session_id) WHERE is_summary = 1
idx_tool_calls_session_created_at ON tool_calls(session_id, created_at)
idx_skills_enabled ON skills(enabled)
idx_plugins_enabled ON plugins(enabled)
idx_scheduled_tasks_due ON scheduled_tasks(enabled, status, next_run_at)
idx_scheduled_tasks_session ON scheduled_tasks(session_id)
idx_scheduled_executions_task_created ON scheduled_task_executions(task_id, created_at)
idx_scheduled_executions_created ON scheduled_task_executions(created_at)（跨任务执行记录总览 `list_all_executions` 无过滤 ORDER BY created_at DESC 用，幂等迁移随 `_initialize_schedule_schema` 建/复）
idx_sandbox_released_history_released_at ON sandbox_released_history(released_at)
idx_sandbox_execution_history_created_at ON sandbox_execution_history(created_at)
idx_sandbox_execution_history_session_created_at ON sandbox_execution_history(session_id, created_at)
idx_usage_records_session ON usage_records(session_id)
idx_compression_stats_session ON compression_stats(session_id)
```

JSON 边界：

- `sessions.external_memory_enabled_json` 存储会话级外部记忆 profile 的 JSON 数组；null 表示尚未锁定，非 null 表示该 Chat Session 后续所有轮次必须使用同一 profile
- `sessions.acp_metadata_json` 存储 ACP 会话元数据（host cwd、container cwd、ACP session id 等映射信息），仅 `source="acp"` 的会话写入；其他来源会话为 null。ACP stdio 服务端在 `session/new` 时写入，`session/load` 时读取复用，用于在 ACP 客户端重连后恢复会话上下文与 cwd 映射
- `messages.content_json` 存储消息内容
- `messages.card_json` 存储可选结构化交互载荷（nullable TEXT）：None 写 NULL，dict 使用 `json.dumps(..., ensure_ascii=False)`；幂等迁移 `_migrate_add_card_column`（PRAGMA table_info 检测后 ALTER TABLE ADD COLUMN card_json TEXT，不新增索引）；`_decode_message_card(row)` 容错读取（列缺失/NULL->None，合法 JSON object->dict，非法 JSON/array/scalar->None+warning 不丢失整条消息，不掩盖 content_json 或数据库错误）；card schema 固定为 version 1 的 `{schema_version:1, kind:"task_lifecycle", task_id, status, title, summary, available_actions}`，其中 status 取 `waiting_approval|failed|expired`，available_actions 取 Domain `available_lifecycle_actions(status)` 元组顺序（WAITING_APPROVAL->approve/reject/revise/cancel，FAILED->retry/cancel，EXPIRED->retry）；payload 不含密钥、worker token、expected_version 或 HTML；`SessionService._normalize_card` 在入库前 `copy.deepcopy` 调用方 dict 并按 `_truncate_task_message_utf8` 把 summary 截断到 65536 UTF-8 字节上限，不原地修改调用方 dict
- `tool_calls.arguments_json` 存储工具参数
- `tool_calls.result_json` 存储工具结果
- `sandbox_execution_history.result_json` 存储 execute_code 沙盒执行结果，`authorized_callback_tools_json` 存储本次实际授权的 callback tool 名称列表，`execution_type` 区分执行类型（`execute_code` 或 `terminal`，默认 `execute_code`，由 `SQLiteSandboxExecutionHistoryRegistry._migrate_add_execution_type` 为旧库补列）
- `mcp_tools.input_schema_json` 存储 MCP 远端工具 schema
- `mcp_sites.args_json` 和 `mcp_sites.env_json` 存储 stdio MCP server 的参数数组和环境变量映射
- `scheduled_tasks.origin_json` 存储任务来源上下文（platform、receive_id 等），`delivery_context_json` 存储投递目标上下文，`execution_policy_json` 存储执行策略（mode、tool_exposure_policy、allow_confirm_tools）
- `skills.platforms_json` 存储适用平台列表，`frontmatter_json` 存储 skill 文件 frontmatter 元数据，`source` 列记录 SkillSource（seed/agent/user）
- `skill_pending_writes.payload_json` 存储 staged write 的 payload，`state` 列取值 pending/approved_in_progress/approved/rejected/failed，`diff` 列存储变更 diff（TEXT，非 JSON）
- `plugins.config_json` 存储非敏感配置（明文），`plugins.capabilities_json` 存储 provides_tools/unsupported 能力声明，`plugins.manifest_json` 存储 plugin.yaml 完整 manifest；`plugin_secrets.secret_value` 存储 secret 明文（与 providers.api_key 同等保护级别，依赖文件系统隔离，不通过 HTTP 暴露、不写入日志）；`Plugin.to_public_view().secret_refs` 仅返回 `{field: bool}` 占位标记，由 registry 查询 plugin_secrets 表填充
- `external_memory_global_config.enabled_providers` 存储全局启用的外部记忆 provider 名称列表
- SQLite JSON 字段在 Infrastructure 内部序列化/反序列化，不泄漏到 Domain 端口外

飞书会话 Provider 和模型覆盖存储在 `gateway_session_links.provider_id/model_id` 两个可空列。无 Provider 覆盖时继承系统当前启用项；有 Provider 且模型为空时继承该 Provider 配置默认模型。更新校验原组合并在单条写入中保存新组合。凭据由 Provider 注册表在服务端读取。

会话级联删除：`MemoryStore.delete_session` 在 SQLiteMemoryStore 内单连接顺序清理 gateway_session_links、gateway_conversations.active_session_id、messages、tool_calls、task_states、summaries、sessions，返回 sessions 受影响行数 > 0；缺失 session 返回 False，由 Application 层（SessionService.delete_session）映射为 `SessionNotFoundError`。沙盒审计数据不属于 Chat Session 级联删除范围：`sandbox_released_history` 与 `sandbox_execution_history` 由沙盒 Dashboard 显式删除动作或运维清理策略处理，释放沙盒和删除会话均不应自动删除这些长期历史。

Skill 自进化文件系统存储边界：SKILLS_ROOT 下维护两个特殊目录。`.archive/<name>-<utc-iso>/` 由 delete_skill/remove_linked_file 写入，采用 archive-not-delete 策略，归档内容可恢复。`.backups/<utc-iso>-<uuid>/skills.tar.gz` 由 SkillBackupStore 创建快照（打包时排除 .backups 与 .archive 目录），rollback 时先将当前 skills 目录归档到 `.archive/rollback-<iso>/`，再解包快照覆盖。

## OpenAI-compatible 协议边界

Interfaces 层请求模型位于 `app/interfaces/http/openai_compatible.py`，仅作为外部协议适配：

- `ChatCompletionRequest` 支持 model、messages、stream、tools、tool_choice、temperature、max_tokens、metadata，并允许额外字段
- `ChatMessage` 支持 role、content，并允许额外字段
- Interfaces 将请求转换为 `ChatCompletionInput`，不把 OpenAI 请求模型传入 Domain
- 非流式响应编码为 `chat.completion`
- 流式响应编码为 `chat.completion.chunk`，并以 `[DONE]` 结束

## Session 边界

会话 id 解析优先级：

1. `X-Session-ID` header，由 Interfaces 传入 `ChatCompletionInput.session_id`
2. 请求体 `metadata.session_id`
3. 自动创建 `tmp-{uuid}` 临时持久化 session

Dashboard 使用 `metadata.session_id` 绑定会话。

Chat Session 的外部记忆 profile 由 `ChatCompletionService` 在首轮消息时锁定，优先级：(1) session 已锁定 → 沿用；(2) legacy session → `[]`；(3) 显式传 `options.external_memory_enabled` → 归一化值；(4) 未传字段 → `[]`。系统记忆 builtin 与 active 检索记忆 provider 都不自动纳入默认 profile，需在会话首轮显式启用。后续轮次即使客户端传入不同值，也必须使用 sessions 表里的锁定值。

## Docker Compose 数据边界

只考虑 Docker Compose 运行时，容器内路径为：

- SQLite：`/app/locals/sessions.db`
- workspace：`/workspace`

当前 compose 挂载策略（宿主路径由两个必填变量驱动，不再硬编码具体用户目录）：

```yaml
volumes:
  - ${N_AGENT_INSTALL_ROOT:?N_AGENT_INSTALL_ROOT is required}/locals:/app/locals
  - ${N_AGENT_INSTALL_ROOT:?N_AGENT_INSTALL_ROOT is required}/workspace:/workspace
```

`N_AGENT_INSTALL_ROOT` 指向宿主安装根（locals/workspace/secrets 的父目录），`N_AGENT_CODE_ROOT` 指向 checkout 根。两者均用 `${VAR:?}` 形式：未设置时 `docker compose config` 直接报错，不代入空串产生错误挂载。`docker/.env.example` 只列空占位，实际值写在 `docker/.env`（不入库）。`docker/docker-compose.yml.example` 保持 `${VAR:-default}` 占位（无 `:?` 必填，干净 checkout 下 `docker compose config` 可通过），拓扑与实际部署一致为 n-agent + browser 双服务。下文以 `<install_root>` 代指该变量的值。

因此：

- SQLite 数据保存在宿主机 `<install_root>/locals/sessions.db`
- 废弃沙盒历史保存在同一 SQLite 的 `sandbox_released_history` 表；释放沙盒会删除 scratch 运行目录，但不会删除该历史表记录
- execute_code 执行历史保存在同一 SQLite 的 `sandbox_execution_history` 表；Dashboard 兼容读取旧 `tool_calls` 记录，但长期保存以沙盒历史表为准，删除 Chat Session 不会清理该表
- 文件工具只能访问宿主机 `<install_root>/workspace` 对应的容器路径 `/workspace`
- Host Terminal 的 Policy 与 token 从宿主机 `<install_root>/locals/host-terminal-policy.yaml`、`host-terminal.token` 以单文件只读方式挂载到容器；容器和宿主 Bridge 各自加载并校验同一份权威内容，不能把整个 `locals` 目录作为可写授权面
- 用户 Skill 在容器内使用 `/workspace/skills`，宿主 Bridge 使用对应的 `<install_root>/workspace/skills`；Policy 以 Skill 名、相对脚本路径和 SHA-256 绑定允许执行的字节
- OSS 密钥只保存在宿主机 `<install_root>/secrets/oss.env`，默认不由 Docker Compose 自动加载，也不挂载或注入 N-Agent 容器；仅宿主 Bridge 启动被允许的上传脚本时按需读取
- Host Terminal Bridge 只监听 `127.0.0.1`；容器客户端通过固定的 `host.docker.internal` 地址访问，不接受 Policy 中的任意远端 URL
- Host Terminal 语音规则：command target 必须为 `/usr/bin/say`，`args` 配置为单项 `speech_text: true`；该规则只接受一个非空单行文本参数，拒绝以 `-` 开头的选项及控制字符。空格和标点作为 argv 原文传递，不经 Shell；长度仍受 `max_arg_length` / `max_total_args_length` 限制，`max_args` 至少为 1。未配置规则时不授权语音，其他命令和 Skill 保持原有严格参数规则。容器执行器与宿主 Bridge 共用 Domain 校验；规则类型变更后需同时更新容器和重启宿主 Bridge。
- KB 后端是外部独立服务，Dashboard 中每条 knowledge_bases 记录的 base_url 必须从 N-Agent 运行环境可达；容器内不能使用指向 N-Agent 容器自身的 localhost，应使用 Compose service name、共享 network 或宿主机网关地址
- N-Agent compose 访问 N-KB 时应把 n-agent 容器加入 N-KB 所在 Docker 网络（`n-kb_default`，external），并以 KB base_url `http://n-kb:8212` 通过 service name 直连。否则 hostname 会被 Docker Desktop 内部 DNS 解析到不可达代理地址，TCP 表面 connect 成功但 HTTP 响应被丢弃，httpx 抛 RemoteProtocolError

## 边界约定

- Domain 不接触 SQLite row、OpenAI SDK 对象、FastAPI 请求对象或 LangGraph 内部事件
- Application 通过 Domain 端口访问 Provider、工具和 Memory
- Infrastructure 负责 SDK、SQLite、文件系统和具体工具 handler
- Interfaces 负责 HTTP 请求/响应、SSE 编码和 Dashboard JSON，不承载工具权限或 Agent Loop 规则

## Browser 子系统数据边界

Browser 子系统复用 sessions.db（独立 `_connect()` + asyncio.to_thread + 幂等迁移），新增 4 表：

- `browser_sessions`：id PK、n_agent_session_id、backend_type（CHECK host_cdp/container）、status（CHECK 6 态）、profile_ref、document_revision、pre_takeover_status、created_at/updated_at/closed_at；部分唯一索引 `idx_browser_session_active ON (n_agent_session_id, backend_type) WHERE status!='closed'` 保证每 session/backend 最多一个非 closed 会话（DB 级强制）
- `browser_profile_leases`：profile_ref PK、browser_session_id UNIQUE、acquired_at、FK session ON DELETE CASCADE
- `browser_host_grants`：browser_session_id PK、n_agent_session_id、actor_id、policy_version、expires_at、created_at、FK session ON DELETE CASCADE
- `browser_actions`：id PK、browser_session_id、action_type、arguments_summary_json（navigate 仅安全 URL 剥 userinfo/query/fragment；click/scroll 仅 element role/name；type 仅 char_count+clear_first，永不存完整 text）、status、safe_url、title、text_summary、warning_code、error_code、duration_ms、document_revision、created_at、FK session ON DELETE CASCADE；索引 (browser_session_id, created_at, id) 稳定 cursor 翻页

登录态存储：Container profile_ref 映射 browser 服务持久卷目录；Host profile_ref 映射由宿主 Bridge 持有。cookies/localStorage/sessionStorage/password/autofill/payment 仅存在浏览器 profile，不进 DB/模型消息/日志/Artifact。截图落地 `locals/browser-screenshots/`（随机 ref + session->ref 元数据 + TTL/配额 + Close 清理），不进 browser_actions 或 tool_calls。

容器持久 profile 运行面：browser 容器内 `docker/browser/profile_runtime.py` 是持久 Chromium profile 私有控制面（entrypoint 后台启动，`CHROMIUM_USER_DATA_DIR` 默认 `/data/profiles`），`POST /profiles/{profile_ref}` 复用或启动 profile（profile_ref 格式 `bp-(container|host_cdp)-<12位hex>`，目录 0700，启动前清理残留 SingletonLock/SingletonSocket/SingletonCookie，socat 将容器内 CDP 端口转发到 20222 起的对外端口）并返回 `cdp_port` + `runtime_id`，`GET /health` 返回就绪与 runtime_id；n-agent 经 B 类 env-only `N_AGENT_BROWSER_CONTAINER_PROFILE_RUNTIME_ENDPOINT`（compose 默认 `http://browser:9223`）由 `ContainerProfileRuntimeClient.ensure_profile` 解析 CDP 端点，响应校验 cdp_port 1024..65535 与 runtime_id 非空，异常收敛为 `profile_runtime_unavailable`/`profile_runtime_invalid_response`/`profile_runtime_invalid_endpoint`/`profile_runtime_host_unresolved`。

Dashboard 浏览器侧 localStorage（按前缀 `nagent.chat.*`，会话维度无 DB 副本）：
- `nagent.chat.debug`：会话级调试设置（`sessionDebugSettings` 与 `draftDebugSettings` 双轨，键为 `<sessionId>` -> `{showToolCalls, ...}`，空态 draft 仅内存，`ensureSession` 成功后提升到会话键）。
- `nagent.chat.activated-skills`：会话级激活技能（`sessionActivatedSkills` 与 `draftActivatedSkills` 双轨，键为 `<sessionId>` -> `string[]`）。每个数组经前端归一（strip/去空/去重/保序/上限 10），坏 JSON 或非对象安全降级为 `{}`，不影响发送。删除会话清自己的键；空态选择不落盘，新建失败时 draft 保留可重试。请求体在 `body.options.activated_skills` 独立字段携带，与 `external_memory_enabled` 并存不耦合。
- `nagent.chat.session-source-filter.v1`：会话来源筛选，Dashboard 对话侧栏（chat.js）使用。
- `nagent.sessions.source-filter.v1`：会话来源筛选，Dashboard 会话表格页（sessions.js）使用；与侧栏筛选同构（默认集合排除 delegation 与 experiment）。
- 这四个键分别由 chat.js 与 sessions.js 直接读写，不进 SQLite、不进模型消息、不进日志/Artifact；与外部凭证隔离的 browser profile 存储边界一致。

## Artifact 子系统数据边界

Artifact 子系统复用 sessions.db（独立 `_connect()` + asyncio.to_thread + WAL + 幂等迁移），新增 3 表：

- `artifacts`：id PK、name、kind（CHECK 11 kind 枚举）、mime、content_ref（nullable）、inline_content（nullable）、size、checksum（`sha256:` + 64 hex）、source_kind、source_ref、source_context_ref（nullable）、source_session_id（nullable，任务制品的可查询会话关联，由注册时 task_session_resolver 解析 task_execution_session_id 写入）、summary（DEFAULT ''）、classification（nullable）、labels_json（nullable）、status（DEFAULT 'draft'）、current_revision_id（nullable，指向当前 ArtifactRevision；legacy 无 Revision 行为 NULL，首次写返回 artifact_migration_incomplete/503）、created_by（DEFAULT ''）、created_at、updated_at；唯一索引 `idx_artifacts_source ON (source_kind, source_ref)` 防重复注册；查询索引 `idx_artifacts_updated_at_id ON (updated_at, id)`（游标分页）、`idx_artifacts_source_kind ON (source_kind)`、`idx_artifacts_kind ON (kind)`、`idx_artifacts_status ON (status)`、`idx_artifacts_source_session_id ON (source_session_id)`（对话面板按会话查制品）；source_session_id 列由幂等迁移 `_migrate_add_source_session_id`（PRAGMA table_info 检查 + ALTER TABLE ADD COLUMN）补入既有库。checksum/size 在迁移后取自当前 Revision（Artifact 自身列保留为 legacy/登记期值）。
- `artifact_revisions`：id PK、artifact_id（FK REFERENCES artifacts(id)，随 Artifact 强删除级联）、revision_number（per-artifact 递增，从 1）、parent_revision_id（nullable，前一当前版本）、rollback_from_revision_id（nullable，rollback 操作的目标版本）、kind、mime、content_ref（nullable）、inline_content（nullable）、size、checksum（`sha256:` + 64 hex，以实读 bytes 重算）、change_summary（DEFAULT ''）、created_by（DEFAULT ''）、created_at；Revision 内容不可变（无 UPDATE 路径），只追加新行并移动 artifacts.current_revision_id。索引按 artifact_id + revision_number 查询。content_ref 仅允许 inline 或自有 `item:` ref（`attachment:`/`workspace:` 仅作登记输入源、提交前物化；`published:` 仅属发布快照）。
- `published_artifacts`：publish_id PK、artifact_id（nullable FK REFERENCES artifacts(id) ON DELETE SET NULL）、published_revision_id（nullable，记录被发布的 Revision；新发布非空，旧数据 null 在同步状态中按 outdated 处理）、snapshot_name、snapshot_kind、snapshot_mime、snapshot_content_ref（nullable）、snapshot_inline_content（nullable）、snapshot_size、snapshot_checksum、snapshot_summary（DEFAULT ''）、published_by（DEFAULT ''）、published_at、status（DEFAULT 'active'）、revoked_at（nullable）；部分唯一索引 `idx_published_active_artifact ON (artifact_id) WHERE status='active' AND artifact_id IS NOT NULL` 保证每 artifact 至多一个 active 发布

`register_published`/`register_revision_publish` 在单 `BEGIN IMMEDIATE` 事务内：revoke old active（若 `revoke_artifact_id` 设置）-> insert new active -> sync ArtifactStatus=PUBLISHED，异常全 rollback；并发 unique-violation 时 reread 已有 active 返回。`register_revision_publish` 额外 CAS re-verify artifacts.current_revision_id == expected_current_revision_id，同 checksum reuse，否则 revoke old + insert new。Revision 创建 + current 指针移动也在单 `BEGIN IMMEDIATE` 事务内 CAS re-verify expected_revision_id，并发同 expected 只一成功。

artifacts_root 存储边界（`settings.artifacts_root`，默认 `/app/locals/artifacts`）：
- `{root}/items/{artifact_id}/`：Artifact owned 内容目录（含 Revision 持久内容），磁盘文件名 server-generated（uuid4 hex + safe ext），客户端 filename 仅展示
- `{root}/published/{publish_id}/`：PublishedArtifact 快照内容目录
- content_ref 方案：`item:{artifact_id}/{server_filename}`（owned，可删）、`published:{publish_id}/{server_filename}`（快照，可删）、`attachment:{task_id}/{stored_name}`（只读源引用，不可删）、`workspace:{relative_path}`（只读源引用，不可删，解析到 `settings.workspace_root`，与 execute_code 沙箱 cwd `/scratch/sess-.../call-<uuid>/` 不同根）
- 安全不变量：per-component lstat symlink 拒绝（非单次 resolved is_symlink）、bounded read（max_bytes 前置检查 + 流式累积）、原子写（same-dir temp + fsync + os.replace）、delete_owned 仅 item/published ref
- ArtifactContentStore 端口方法：read（bounded 读）、probe（仅 lstat/resolve 校验可读性、不读内容，用于 task_complete workspace ref 前置校验避免大文件双读）、write_atomic、delete_owned、materialize_source（attachment/workspace 源物化为 owned item）、copy_to_publish_snapshot、delete_publish_snapshot

Artifact 尺寸阈值配置（Settings，`artifact_` 前缀，gt=0）：artifact_read_max_bytes（默认 64KB）、artifact_diff_max_bytes（默认 1MB）、artifact_diff_max_lines（默认 20000）、artifact_diff_max_output_chars（默认 200000）、artifact_export_max_bytes（默认 50MB）；artifacts_enabled=False 时 artifact 工具/路由/迁移/Exporter 均不装配。

## Task Trace 上下文数据边界

`Task.trace_context` 为 Domain 不透明字典；SQLite `tasks.trace_context_json TEXT NOT NULL DEFAULT '{}'` 与任务创建同事务写入，旧库按列存在性幂等迁移。仅由 Application 捕获服务端当前 W3C traceparent，不保存 baggage、tracestate、正文或凭据，不参与业务权限。创建 API 不接受该字段，普通及批量编辑拒绝 trace_context / trace_context_json 覆盖；claim、自动重试、恢复和人工操作沿用原上下文。Run 从持久化 carrier 显式恢复；空值标 missing，损坏或无效值标 invalid，不从调度器 tick 猜测上游，也不补造历史关系。Task 运行数据仍不进入 Config Bundle。

## Delegation 子系统数据边界

Delegation 子系统复用 sessions.db（统一 schema 版本序列，不独立猜测 user_version），新增 7 表（`app/infrastructure/registry/sqlite_delegation_registry.py`）：

- `delegations`：id PK、parent_source（realtime|task）、parent_scope_id、parent_run_id、delegation_key、fingerprint、status（8 状态枚举）、join_policy、aggregation、deadline_at、policy_snapshot_id、budget_total_tokens、version、created_at/updated_at/completed_at；唯一约束 (parent_source, parent_scope_id, delegation_key) 承载幂等创建/重连（create_or_reconnect 内部生成 delegation_id）
- `delegation_members`：id PK、delegation_id（FK）、role（worker|aggregator）、ordinal、title/instruction/skills_json/allowed_tools_json/model_override/execution_session_id/deadline_at/budget_tokens、status（pending|running|succeeded|failed|cancelled|expired）、run_id/lease/retry、result_id、version、timestamps；唯一 (delegation_id, role, ordinal)；跨行不变量（连续 worker ordinal、至多一个 aggregator）由创建事务的请求规范化保证，非 SQLite CHECK
- `delegation_policy_snapshots`：delegation_id、profile version、父/child/aggregator 不可扩权配置投影与 checksum，只存白名单字段不存 secret
- `delegation_results`：result_scope（member|delegation）+ member_id（nullable）区分 member 级与聚合级结果；summary、bounded JSON、artifact_refs、error code/message、usage、classification、checksum；partial unique index 保证每 scope 至多一个被采纳 result
- `delegation_events`：append-only 审计（单调 ID、delegation/member/run refs、kind、受限 payload、created_at）
- `DelegationCreateRequest.trace_context` 是应用侧捕获的关联元数据，仅含 W3C `traceparent`（不含 baggage/tracestate/正文/凭据），随已有 `created` 事件 payload 的 `trace_context` 同事务保存，不新增表/列。幂等重连保留原始事件，worker 从首条事件恢复所属父链；旧记录无此字段或损坏时独立创建 `delegation.member` 根，禁止继承领取 tick。该元数据不参与权限、策略 checksum 或请求 fingerprint。
- `delegation_budget_ledger`：per delegation/member 的 allocation/reserved/settled/released token 数值 + version；reserve/settle 事务 CAS，重启不丢失（恢复权威）；对账按幂等 reservation ID，不重复扣减已结算额度
- `delegation_cancel_outbox`：delegation/member、reason、attempts、next_attempt_at、acked_at；DB 状态变更与 outbox 插入同一事务，dispatcher 提交后 at-least-once 投递取消

配置（Settings，`delegation_` 前缀，C 类热重载，默认全关）：delegation_enabled、delegation_realtime_enabled、delegation_task_enabled、delegation_max_children（默认 8）、delegation_max_concurrency（默认 8）、delegation_max_concurrency_per_parent（默认 3）、delegation_max_runtime_seconds（默认 1800）、delegation_member_max_runtime_seconds（默认 900）、delegation_max_total_tokens、delegation_max_tokens_per_child、delegation_result_max_bytes、delegation_structured_result_max_bytes、delegation_event_payload_max_bytes、delegation_member_max_retries（默认 1）。kill switch 关闭只收紧（拒绝新建 + 取消未终结），热重载不扩大既有权限/预算/deadline；main.py `delegation_enabled` gating（false 全部子组件为 None、true 初始化异常 fail-fast）。

会话边界：child execution session 为 `delegation-` 前缀（UUIDv5 派生自 delegation/member ID），对应 SessionSource.DELEGATION 内部触发枚举（同 CURATOR/TASK，不进 im_platforms）；child prompt/逐轮消息不进用户会话或通用 message store。

## Config Bundle 配置迁移数据边界

配置迁移把一台机器的 N-Agent 配置打成单个 tar.gz，在另一台机器上幂等导入。它不迁移会话历史、消息、Usage、Task/Delegation 运行态等任何运行时数据。

包结构与 manifest：外层 tar.gz 含 `manifest.json` + `env/`（docker.env、install-root.env、docker-compose.yml）+ `locals/`（host-terminal-policy.yaml、两个 token）+ `secrets/oss.env` + `workspace/`（skills.tar.gz、plugins.tar.gz 两个内层归档）+ `db/config.json` + `install.sh`。`manifest.json` 携带 `schema_version`（当前 `BUNDLE_SCHEMA_VERSION = 1`，定义在 `app/domain/config_bundle.py`）、`source`、时区感知的 `created_at`、`redacted` 标志，以及 `files` 逐成员 sha256。预检双向核对 `files` 与实际成员集合：多出成员和列而未打的成员都直接拒绝。

DB 段 10 个段落（`SECTION_NAMES`，顺序即导入顺序）：providers、knowledge_bases、mcp_sites、external_memory_providers、external_memory_global_config、plugins、skills、scheduled_tasks、gateway_home_targets、task_config。其中 external_memory_global_config 与 task_config 是单例段（无行时导出 `null`）。skills/plugins 段只迁移启停标志与 config，不迁移文件内容（文件走 workspace 内层归档）。明确排除、不进包：sessions、messages、summaries、tool_calls、tasks 及 task_*、delegations 及 delegation_*、artifacts 及 published_artifacts、usage、sandbox_execution_history、sandbox_released_history、skill_pending/backup、curator_state。

秘密四态语义（导入侧按字段是否出现与取值区分，不能合并为三态）：字段缺席 = 保持目标现值不变；`""` = 明确清除；非空 = 覆盖；`null` = 导出时被 `--no-secrets` 脱敏，导入侧保留目标现值并记 degraded，不当作清除。承载秘密的字段包括 providers.api_key、providers.extra_headers、knowledge_bases.api_key、mcp_sites 的 header/env、plugin_secrets.secret_value、plugins.config 与 extra_config 内的嵌套秘密。

脱敏边界：默认导出为明文包，落地权限 0600 且输出目录必须 git-ignored 或在仓库外，导出时打印明文告警。`--no-secrets` 整文件跳过 `secrets/oss.env` 与两个 token，并对 docker.env / install-root.env 按键名 marker（`_API_KEY`/`_SECRET`/`_TOKEN`/`PASSWORD`/`ACCESS_KEY`/`PRIVATE_KEY`，`_PATH` 结尾除外，因其为容器路径）清空取值，同时对 DB 段结构化脱敏；它不宣称包内无凭据，残留风险（workspace 文件、URL、命令参数内嵌凭据）在报告中显式披露。除 `--stdout` / `--out` 的机器可读载荷外，导出与导入的诊断、日志、差异和报告一律不出现明文秘密，异常只记类型不记 message。

宿主路径与只读挂载源：导入侧按 `--install-root` / `--code-root` 落地，`locals/host-terminal-policy.yaml` 与两个 token 是单文件只读挂载源，必须在任何 compose 调用之前以文件形式存在；该路径若被目录占据则退 4 且不删除既有目录。包内自带的 `install.sh` 从不被执行（导入报告显式声明已忽略），避免包携带的脚本获得执行权。

退出码契约（`docker/config-import.sh`，前端 `docker/install.sh` 原样透传）：0 全部成功；1 部分记录失败、其余已应用；2 包或参数格式错误、目标未被改动；3 运行依赖缺失或服务启动失败；4 只读挂载源被目录占据。该契约是外部可观测行为，任何在"已提交数据库之后"发生的失败都不得报成 2。

只读保证：`--dry-run` 与导出侧读取 DB 均通过 `app/infrastructure/sqlite_support.open_sqlite(path, read_only=True)`（URI `mode=ro`）打开，构造上不可写，不建 schema、不建目录、不落临时文件；目标库不存在时 DB 差异报 unknown 而非报错。

## OTel 可观测数据边界

执行摘要不新增存储表：真实 AgentRun、TaskRun、请求分别使用 nagent.agent.run_id、nagent.task.run_id、nagent.request.id，禁止把内部 run_id 一概当成 AgentRun。会话标识、运行标识及完成阶段摘要只在 ContextVar 中暂存并退出复原；summary 最长 512 字符，由入口、消息数量、调用数、Token 已知性、状态与耗时生成，不含消息正文或原始工具载荷。日志 JSON 顶层保留 event/severity/trace_id/span_id，Collector 把批准的安全字段放在 context；这些标识和摘要不进入 Prometheus dimensions 或 Loki 索引标签。

OTel 观测信号不新增 SQLite 表；trace/metric/log 经 OTLP gRPC 出进程，profile 经 Pyroscope /ingest 出进程；本地仅进程内 ring buffer（非持久化）。唯一例外是自检页外链运行时配置表 otel_link_config（见下）。

配置模型（Settings，B 类 env-only，`N_AGENT_OTEL_` / `N_AGENT_PROFILING_` 前缀，不进 Dashboard 编辑白名单）：

- otel_enabled（bool，默认 False）：总开关；关闭时零 SDK 装配，Application facade 退化为 NoopSpan。
- otel_exporter_otlp_endpoint（str，默认空）：OTLP gRPC endpoint；空 = local-only 模式（建 provider 不建网络 exporter）。URL 经 field_validator 禁止 userinfo/query/fragment（对齐 browser navigate 的 sanitize 语义）。
- otel_traces_sample_ratio（float，默认 1.0）：Trace 采样率，ParentBased(TraceIdRatioBased)。
- otel_grafana_metrics_base_url / otel_grafana_logs_base_url / otel_grafana_profile_base_url / otel_grafana_traces_base_url（str，默认空）：自检页浏览器外链（宿主可访问地址），分别对应 Metric/Log/Profile/Trace，前三者为 Grafana 大盘、Trace 为 Grafana Explore（Tempo）；旧 otel_jaeger_base_url 仅在新 Trace 字段为空时回退，DB trace_base_url overrides/CAS 语义不变；Profile 用 Grafana 大盘代替 Pyroscope UI；空时隐藏对应链接；同为禁 userinfo/query/fragment 的 origin 校验集合。
- profiling_enabled（bool，默认 False，独立于 otel_enabled）：py-spy 连续 profiling 开关；启用时 profiling_pyroscope_endpoint 必填（跨字段校验 `_validate_profiling_config`）。
- profiling_pyroscope_endpoint（str）、profiling_interval_seconds（int，默认 60，ge=10 le=300）：上传地址与窗口间隔。
- 浏览器外链的 service label 由组装根注入 setup.SERVICE_NAME（单一来源），未注入时省略该参数。

自检页外链运行时配置（C 类，对齐 task_config 模式）：单行表 `otel_link_config`（id INTEGER PRIMARY KEY CHECK(id=1)、config_json TEXT、version INTEGER CHECK>=1、updated_at、updated_by），复用 sessions.db 独立连接（`SqliteTaskConfigStore` 同款 asyncio.to_thread 包装）；config_json 存三态 overrides（key 缺席=不覆盖沿用 env 默认、null=显式清空隐藏链接、非空字符串=覆盖），四键 metrics/logs/profile/trace 对应上述四个 base_url env 项，值同受禁 userinfo/query/fragment 的 origin 校验。`OtelLinkConfigService.current()` 运行面热重载读（read-through Store，异常降级 last-known-good/env），`update(partial, expected_version)` 合并 overrides -> 校验 -> CAS 保存 -> best-effort 审计（`OtelLinkConfigLoggingSink` 结构化 JSON 脱敏投影，不含明文 URL 之外的敏感面）；`GET/PATCH /chat/observations/otel/links`（no-store，错误码 otel_link_config_invalid 422/conflict 409/load_failed 500）；dashboard.py `GET /chat/observations/otel` 响应在注入 service 时合并 links 字段。

Dashboard snapshot API 键白名单（`app/interfaces/http/dashboard.py` `_OTEL_SNAPSHOT_KEYS`，Interfaces 只消费注入的 snapshot callable，不 import observability 内部）：status、mode、instance_id、sample_ratio、semconv_version、instruments、signals、spans、dropped_after_deadline；`_OTEL_SNAPSHOT_FIELD_CAP`=256 限字符串长度。

ring buffer 数据边界：`RING_BUFFER_MAX`=100（setup.py），只存 `_RING_BUFFER_ALLOWED_ATTR_KEYS` 精确枚举白名单内的 span 投影（不存完整 Span/events/exceptions/Resource，字符串有 cap）；敏感属性（gen_ai.input/output.messages、tool.call.arguments/result、system_instructions、tool.definitions）不采集，不存在于任何缓冲/导出路径。

Prometheus 指标名翻译：20 个 instrument 的 OTel 名到 Prometheus 名权威表在 `docker/observability/metric-name-mapping.md`（Counter 加 `_total`、秒 Histogram 加 `_seconds`、token 等括号单位不产生后缀；USD 单位实测产生字面 `_USD` 后缀）；新增 instrument 必须同步该表。

模型成本遥测数据（Span/完成日志同键，不新增存储表）：`telemetry_contract.py` 精确登记 12 个新增模型成本属性键——`nagent.model.cost_status`（estimated/unknown）、`nagent.model.cost_reason`（8 枚举，unknown 才写）、`nagent.model.cost_currency`（USD）、`nagent.model.cost_decimal`（规范十进制字符串，estimated 才写）、`nagent.model.cost_input_usd/cost_output_usd/cost_cache_read_usd/cost_cache_write_usd`（number，适用分项，不适用桶省略）、`nagent.model.pricing_version`、`nagent.model.price_id`、`nagent.model.billing_provider/billing_model`（受信计价身份投影）；既有 `nagent.model.cost_usd` 沿用（estimated 才写）。三个新 instrument：`nagent.model.cost`（Counter/USD）、`nagent.model.cost_components`（Counter/USD，另加 cost_component 维度）、`nagent.model.cost_attempts`（Counter/{attempt}，另加 cost_status/cost_reason 维度），模型维度走 map_model_name 白名单（未登记归 other）。每次尝试 finalization 恰一次测量，Metric 不随采样丢弃。语义与投影权威见 07-observability.md 成本语义章节。

Docker Compose 数据边界：观测后端 6 服务（otel-collector/tempo/prometheus/grafana/pyroscope/loki）由 `docker/observability/docker-compose.yml` 独立项目 n-observability 管理，业务仅经 external n-telemetry 连接 Collector/Pyroscope，端口一律 `127.0.0.1` 绑定（Grafana 宿主侧改绑 13000 避开 3000）；Collector/Prometheus/Loki 不发布宿主端口（Loki 仅容器内网 + Grafana 代理）；配置只读挂载自 `docker/observability/`（otel-collector.yaml、tempo.yaml、prometheus.yml、pyroscope.yaml、loki.yaml、grafana/provisioning/*）；Grafana 大盘 UID nagent-overview/nagent-metrics/nagent-logs/nagent-infra；应用侧稳定资源指标（system.*/process.* cpu/mem/disk/network，由 opentelemetry-instrumentation-system-metrics 0.66b1 + psutil 产生）随业务指标同一 OTLP remote write 通路；观测栈组件自监控经 Prometheus scrape 四目标（prometheus-self/otel-collector:8888/loki:3100/pyroscope:4040）；观测栈容器卷为八个显式 external 卷（tempo-data/prometheus-data/grafana-data/pyroscope-data/loki-data 及 Pyroscope 的 /data、/data-compactor、/data-metastore；迁移映射保存在 docker/observability/.volumes.json，数据不落 `<install_root>/locals`；Loki retention 168h 与 Prometheus/Pyroscope 对齐）；日志数据流：应用 OTLP -> Collector logs 管线（transform/loki_json 行体 JSON 化）-> Loki 主交付 + debug exporter stdout 证据，Loki 仅索引 resource label（service_name/service_instance_id），其余属性进 structured metadata（无 label 基数爆炸）；profiling 的 SYS_PTRACE 能力仅经 docker-compose.observability.yml override 合入（Profile 验收时经 COMPOSE_FILE），无 privileged、无 host PID；观测验收使用 `N_AGENT_COMPOSE_STOP_TIMEOUT=10` 平滑停栈。`docker/.env.example` 新增 Observability/Profiling 段空占位（`N_AGENT_OTEL_ENABLED=false` 等实际值写 docker/.env，n-agent 经 env_file 接收）。

## 观测详情数据边界

新增 Settings `otel_content_max_bytes`（环境变量 `N_AGENT_OTEL_CONTENT_MAX_BYTES`，默认 1024000，gt=0，启动绑定）。不新增数据库表或详情附件存储。固定字段为 user_message、assistant_message、system_prompt、input_messages、tool_definitions、output_messages、tool_arguments、tool_result、error、http_request、http_response、log_fields；每项 `{content, original_bytes, truncated}`，流式可带 incomplete/observed_bytes。original_bytes 为完整脱敏文本 UTF-8 长度，无法计算时为未知（stderr null，OTel/Loki 键缺席）；observed_bytes 为已观察字节数（HTTP 传输字节或 LLM 字符串增量），不等于完整脱敏长度。Log 顶层 details、OTLP/span 的 `nagent.content.<field>` 及 `_original_bytes/_truncated/_incomplete/_observed_bytes` 后缀与 Collector 的显式逐字段投影共享该合同；不将正文写入 metric labels 或自检 snapshot。

Tempo 使用 tempo-data:/var/tempo 独立命名卷（WAL/blocks），168h 保留，API 3200 仅绑定 127.0.0.1，OTLP 4317 仅容器内网。Prometheus exemplar 存储保存代表性 Trace/Span 关联；其保留与时序常规样本不同，不承诺每个指标点都有 Trace。

Pyroscope 配置 filesystem bucket 到已持久化 /var/lib/pyroscope，compactor 保留168h；/data 保留 ingester 热数据。v1.21.1 的低磁盘百分比计算单位偏差可能过早清理本地块，因此显式设置 min_free_disk_gb=1、min_disk_available_percentage=0.01（零值会被上游忽略），保留正常已上传块清理与 bucket 保留策略；不使用 disable_enforcement 导致本地无限保留。旧本地only部署曾出现61个分钟桶的样本减少，详情见 D079。

## 定时任务投递目标编辑

投递与创建渠道分离：delivery_target 支持 dashboard、silent、feishu，origin 只保留历史兼容。默认值不变；所有方式保留任务执行对话，dashboard 标记未读，silent 不外发、不标未读，feishu 外发成功或失败均不增加 Dashboard 未读。

Dashboard 创建和更新的 delivery_conversation_id 只允许与显式 feishu 同时提交，值为已连接飞书会话内部 ID；服务端生成独立 context（conversation_id/platform/receive_id/receive_id_type），前端不能提交原始 origin、delivery_context、receive_id/type。省略目标完整保留；显式 null、空白、错误类型、未知枚举或非法字段组合返回422。切为 dashboard/silent 清空独立 context，再切回显式 feishu 必须重新选择。编辑目标不改变来源及任务 session。历史飞书来源可由持久 origin 恢复旧投递规则，不伪造来源以授权新目标。

gateway_conversations.receive_id_type 可空，写模式幂等加列，只读旧库缺列按 None 读取、不执行 DDL。可信飞书入站在平台、地址与身份匹配时记录 chat_id；未知类型不靠前缀猜测，仅从本机精确匹配的可信记录、home 或历史 ORIGIN 任务取得证据，冲突失败关闭，FEISHU 快照不能自证。删除 N-Agent 会话关联不删除投递地址；分页为 updated_at DESC,id DESC，不以 active_session_id 判断能否投递。

GET /chat/gateways/feishu/sessions 保留原分页包裹及字段，增加 delivery_available、delivery_unavailable_reason、delivery_label、delivery_parent_chat、delivery_is_representative、platform_status，以及可空群名备注 delivery_chat_name，兼容已有无前缀字段；地址类型未知的会话仍返回且禁选。单 ID 路径 /chat/gateways/{platform}/sessions/{conversation_id} 可回显不在首页的当前目标。相同聊天线程按最早 created_at,id 选稳定代表，新选择发父聊天、不承诺回复线程。标签附 opaque 父聊天标识供选择前区分，不新增原始地址。

任务响应保留原 API 字段，增加 delivery 白名单投影：kind/conversation_id/label/available/reason/legacy/home/home_configured/legacy_restore_available。旧飞书 origin 按实际 home 优先语义显示目标；target=home 未配置时明确不可用。旧目标可只读映射到实际 home 优先地址对应的可信代表会话 ID，供表单回显，不改变既有投递语义。FE 只保留“飞书IM接收会话”选择框，选项为“不投递飞书IM”及可用聊天（标识附群名备注），不展示不可用聊天。打开弹窗自动加载全部分页，无刷新接收会话或加载更多按钮；失败可刷新浏览器重试。弹窗不重复展示当前接收位置、结果保留、线程或来源会话等说明备注。新建未选聊天显式提交 silent；旧配置普通编辑仍省略投递字段，只有明确改选或关闭才更新，已有不可用目标保留草稿原ID，选择框仅使用通用占位，未修改时不改变原配置。继续使用独立草稿、单项回显及异步代次保护，不展示原始上下文 JSON。

新 feishu context 作为认领快照，运行时按已保存原行重新核验平台、地址、类型与在线状态，不重选代表、不受 home 覆盖；校验、授权、信息流释放任一步失败都不发送，不改变已完成的执行记录。

Config Bundle 保存完整目标，但导入忽略源实例内部 ID，按目标实例可信平台、地址、类型精确重绑定；不迁移 Gateway 运行身份。每次导入在任何段写入前冻结本机 home/ORIGIN 证据到本次 _ImportContext，预解析及 ScheduleService 写入前二次重绑复用同一不可变映射，空映射不回读 live evidence。merge 先跳过，dry-run 同样解析但不写入；无法匹配或证据读取失败按相关 feishu 条目失败并给入站修复指引，其他段继续，保持原退出码。失败不创建孤儿 session、不半覆盖原任务；离线配置迁移不构造外部客户端。

## 受控脚本授权存储边界

应用 SQLite 的 host_script_intents 保存 revision 主键、skill_name、script_relative_path、sha256、origin、updated_at、state、error。状态为 prepared/pending/active/pending_revoke/revoked；展示只取每脚本最新非 prepared 记录，没有时才展示 prepared，避免失败写入隐藏旧的可撤销授权。prepared 不自动授权；状态更新按 revision 和原状态 CAS。新受控写入的 revision 取 UTC 微秒、本机最大值加一、宿主该身份最大值加一的最大值；旧意图重试不重新分配版本。

HostScriptGrant 的 origin 仅为 foreground/background_review，脚本必须是规范 scripts/*.py 路径，授权绑定精确 SHA-256。宿主默认将最新授权及 tombstone 写到 host-terminal-runtime/snapshots-script-grants/grants.json，目录 0700、文件 0600、当前用户所有，使用目录 fd、NOFOLLOW、非阻塞读取后验证普通文件、锁、原子替换和 fsync；拒绝模型可写目录重叠。损坏文件只关闭自动授权，仍可按 YAML 手工授权执行。

POST /v1/script-grants 使用现有宿主 token、请求体大小和读取期限，operation 为 list/grant/revoke，grant 为严格结构或 list 时 null；响应为 grants 和 error_code。grant 由宿主重新读取脚本核对哈希，同 revision 幂等，旧 revision 不覆盖新状态，同 revision 撤销后不能恢复。撤销失败仅在意图已持久化时报告 pending_revoke 并重试；数据库持久化失败使当前请求失败，明确文件移除可能已完成。

Config Bundle 不导出 host_script_intents、宿主授权文件、Policy 或 token，也不从导入 Skill 标签重建权限。Dashboard revision 以十进制字符串传输，避免浏览器整数精度损失；界面状态 stale 是 active 授权与当前扫描或文件哈希不一致的投影，不会自动刷新授权。

## Langfuse 并存数据边界

不新增 N-Agent SQLite 表或应用 Settings。N_OBSERVABILITY_LANGFUSE_ENABLED、LANGFUSE_ENV_FILE、LANGFUSE_OTEL_ENDPOINT 是共享观测启动期 env-only 参数，进程环境优先于共享 .env；相对凭据路径以仓库根解析。禁用时不读取 Langfuse 凭据，迁移需先禁用新分支。

Langfuse 独立的五个卷为 postgres-data、clickhouse-data、clickhouse-logs、redis-data、minio-data（项目 n-langfuse），不复用或删除原八个观测 external 卷。密钥和管理员密码仅在 docker/langfuse/.env（0600）；LANGFUSE_PORT/LANGFUSE_S3_PORT 可启动期覆盖，默认 loopback 13001/19090，不发布数据库、Worker 或 MinIO 管理控制台。

Collector 派生配置位于 locals/harness_tmp/langfuse-collector/，目录0700、文件0600，内容 hash 命名且原子发布，不替换已挂载 inode。认证仅进入新增 HTTP exporter，不进入应用、Dashboard、指标或报告。新增正文仅投影现有已脱敏且每项最多1024000 UTF-8字节的字段；未知 usage 不填0，缓存读写与普通输入为不重叠用量桶。费用仍以 Usage 账本为准。

## Langfuse 语义边界

观测固定详情包含 retrieval_query/retrieval_results/judge_verdict/judge_reason，仅允许相应专用操作；普通操作仍最多十二项。模型参数为有限数值白名单，费用必须有同次调用的完整已知桶及定价版本；不新增数据库表或运行配置。具体属性与出口规则见 07-observability.md。

## Evaluation 统一评估闭环数据边界

- Dashboard 执行账本新增 evaluation_executions：execution_id 主键、request_key 唯一、request_fingerprint、名称、数据集身份/hash、frozen_request_json、phase、真实 experiment_id、owner_token/lease_until、report_json/error_code、起止/评分开始时间及 created_at/updated_at。迁移账本独立版本 1002，既有主 schema/user_version 所有者不变。冻结请求和配置指纹仅内部存储，HTTP POST/list/get 均受控投影，不返回凭据、租约或冻结输入。
- /chat/evaluations/executions 提供能力、提交、cursor+limit 列表和详情；重复键异载荷 409，非法参数 422，容量或未就绪 503（不同 code）；B 总闸关闭不装配。queue 20、active 1、case×replicate 100、重复次数 1–10；评分等待 900 秒。running 超租约不可重放，scoring 恢复只查已有评分。

- 独立账本库 locals/evaluations.db（DELETE journal，与业务存储分离），核心表：evaluation_samples（producer_event_id UNIQUE 幂等键）、evaluation_jobs（sample_id x definition 展开，claim/lease + attempt_cap）、evaluation_results（部分唯一索引 uq_results_job_metric 保证同 job/metric 唯一终态、uq_results_feedback 人评唯一）、evaluation_feedback（revision CAS + uq_feedback_revision_key）、evaluation_deliveries（状态机 + lease_token/lease_expiry + payload_json 冻结 + external_id 预登记 + attempt_count/retry_count 语义分离）、evaluation_definitions（definition_id+version 锁定）、evaluation_experiments（冻结快照 dataset_hash/evaluator_set_hash/target_config_hash）、evaluation_attempts（Judge 调用行，费用/usage/起止）、evaluation_budget_ledger（日预算 reserve/ledger，恢复权威）、evaluation_deletion_tombstones / evaluation_deletion_tasks（删除传播）、evaluation_evidence_targets（反向索引：result->目标，撤销待执行 job/pending delivery 用）、evaluation_producer_state（高水位幂等计数）、evaluation_config（C 类覆盖单行表 + expected_version CAS）、evaluation_sink_configs、evaluation_calibrations、evaluation_export_audit、evaluation_schema_migrations、evaluation_definition_usage（定义在线使用状态：definition_id+version 维度、use_count/frozen_use_count、updated_by 区分来源；每个非 human 定义只在线启用自然序最新版本，注册与每次启动无条件收敛最新版本并同事务停用同 definition_id 旧版本、递增其修订号，非最新版本管理面启用被拒绝，human 定义无 usage 行；迁移账本独立版本段 1001 仅作历史兼容标记，不再作为跳过收敛的条件）。
- evaluations.db schema v9（SCHEMA_VERSION=9，user_version 唯一所有者）：evaluation_definitions.target_kind 为 JSON 数组列（成员包含筛选 EXISTS (SELECT 1 FROM json_each(d.target_kind) WHERE value = ?)）；v9 升级（含旧账本检测：user_version<9 且存在账本表）在单写事务内逐条 DDL 原子重置账本历史（_RESET_LEDGER_TABLES 22 表枚举 DROP/重建、evaluation_config 与同库非账本数据保留、迁移标记按枚举清除 1-8/1001/1002/1003 由子适配器重开时恢复、异常整体回滚、提交后仅记录一次重置日志；逐条 execute 禁止 executescript 防隐式提交、异常禁止删库文件切换版本）；只读入口（CLI show/compare 诊断装配）经 mode=ro URI 打开：缺库不创建、版本超前/落后均 EvaluationStoreError 拒绝、不触发重置；identity_recovery 恢复写入前按 user_version 守卫（非当前版本账本拒绝执行恢复写入，须先完成升级）。
- evaluations.db schema v10（spec-261216 忠实性评估证据链，_SCHEMA_VERSION_NAME=v10-detail-code-task-links）：纯增量幂等迁移（v9 -> v10 单写事务，PRAGMA table_info 检查 + ALTER TABLE + CREATE TABLE IF NOT EXISTS，不重置账本历史，旧结果保持可读，旧读者忽略新列）：evaluation_results 增 detail_code TEXT 列（skip_reason 之外的封闭细分原因，存量行 NULL，与 SkipReason 正交、同一 skip_reason 可对应多个 detail_code，如 evidence_missing 细分 image_missing/vision_unavailable/image_expired）；新表 evaluation_task_links（task_id TEXT PRIMARY KEY、service/owner/selected/parent_task_id/protected_goal/terminal_version/frozen_submission/revoked_at/source/origin_session_id/parent_run_id/policy_version/constraint_summary_json/status/terminal_deadline_at/created_at/updated_at，status 封闭词表 TASK_LINK_STATUSES={pending,closed}，索引 idx_task_links_status(status, terminal_deadline_at)）；新表 CRUD：upsert_task_link（task_id 幂等）、insert_task_link_if_absent、get_task_link、list_open_task_links（status='pending'）、close_task_link；user_version 高于当前支持版本拒绝打开。
- evaluations.db schema v13（spec-261220-evaluation-trust P0 门禁契约化，v10→v11→v12→v13 纯增量幂等迁移链，模式同 v10，不重置历史）：v11 experiments 增 manifest_digest TEXT（DEFAULT ''，冻结 manifest v2 规范摘要，与 manifest_json 内嵌策略快照成对保存）；v12 新表 evaluation_gate_slot_state（experiment_id+case_id+replicate+metric 主键，revision/rerun_count/last_auth_request_id/current_result_ref/content_digest，授权重跑 CAS 与幂等判等权威，record_slot_result 同摘要幂等/异摘要 conflict）；v13 新表 evaluation_business_terminal（experiment_id+item_id 唯一，terminal_status/basis_ref/source，同内容幂等、异内容 EvaluationConflictError；生产写入方接线见 debt-tracker D136，重跑投递管道见 D135）。
- evaluations.db schema v14（plan-261222 T5 评分修订 online-evidence-v1.1，v13→v14 纯增量幂等迁移，不重置历史）：evaluation_results 增 score_revision TEXT 列（综合分评分修订继承投影，权威归属在绑定表；历史结果不改写保持 NULL 按 v1 展示）；新表 evaluation_score_revisions（target_service+run_id 主键、score_revision、created_at：同一运行首次采集冻结一次综合分修订，按服务+运行唯一键绑定并覆盖未产生 job 的采集，分项/迟到/重试继承，并发首次以已提交绑定为准，显式冲突 EvaluationConflictError；v13 旧库经 _upgrade_schema_v13_to_v14 幂等补建并按既存在线采集事实登记 v1）。领域常量 SCORE_REVISION_ONLINE_EVIDENCE="online-evidence-v1.1" 与 KNOWN_SCORE_REVISIONS 封闭词表（weighted_score.py），store 构造 default_score_revision 校验非法值 fail-fast。
- 综合分 reason 码 task_internal（20270101 评分投影层修复）：任务内部机制轮（agent_runs.execution_kind=task_worker/task_judge，task_run_id 绑定）综合分恒 unscored/task_internal、components 空——任务质量权威评估经任务终态链产出（目标是任务本身），capture 侧对常规采样恒跳过 task_success（evaluation_capture applicability 判定硬编码 not_applicable，终态快照走独立路径），计分侧 task_bound 正向改判若照常生效将永久"证据不足"；与 receipt_only 同构排除会话均值，修订冲突/未知修订仍优先 fail-closed。综合分为投影期计算（非存储列），存量 run 显示即时生效。
- 任务终态快照样本计分口径（20270101 同批）：终态链产出的快照（subject task:{task_id}，run_id 取任务执行序号，内容仅 applicability{task_success=applicable}/side_effect_evidence/task_facts/verification_scope/completion_reported，无回答/检索/工具调用）在计分侧按专用证据形态（task_facts 或 verification_scope 键在场）识别——task_success 为唯一权威口径，其余指标显式 not_applicable（分项 reason"任务终态样本仅承载任务终态证据，该指标不适用"），综合分 = 终态判分值（成功 1.0 / 失败 0.0），不得按无回答证据推理成"证据不足"。
- evaluations.db schema v15（plan-261222 T6 视觉派发凭据，v14→v15 纯增量幂等迁移 _upgrade_schema_v14_to_v15，CREATE TABLE IF NOT EXISTS 与新库全量 DDL 同源，不重置历史）：新表 evaluation_vision_dispatches（result_id+call_id 主键、job_id、required_image_ids_json/sent_image_ids_json 冻结必需图片标识与实际出站图片标识多重集、created_at）：被采纳 vision 结果按调用 ID 记录逐调用绑定派发凭据（重试间不可拼接），与结果行同事务落库；评分读取链路 load_vision_dispatch_facts 按服务+运行装配派发事实（images_required/required_image_ids/dispatches）传入领域计分。刻意不建 job_id 索引（唯一读查询经 result_id JOIN，无消费方按 job_id 查询）。孤儿行债务见 debt-tracker D142。
- evaluations.db schema v16（plan-261222 整改轮 T15 执行交付事实源，v15→v16 纯增量幂等迁移 _upgrade_schema_v15_to_v16，不重置历史；迁移链累计 v9→v10→v11→v12→v13→v14→v15→v16 全为增量分流）：新表 evaluation_execution_facts（task_id TEXT PRIMARY KEY、service TEXT NOT NULL DEFAULT ''、parent_run_id TEXT、has_execution_run INTEGER NOT NULL DEFAULT 0、terminal_status TEXT、created_at/updated_at TEXT NOT NULL）：受理关联任务入账时同事务落库本轮执行交付事实（受理时刻任务刚创建恒 has_execution_run=0、terminal_status=pending），按 task_id 唯一 INSERT OR IGNORE 幂等、冻结首次事实；v16 同批新增 idx_task_links_parent_run(service, parent_run_id) 索引（load_receipt_fact 读取链路消费方）。评分投影经存储端口 load_receipt_fact(service, run_id) 默认接线（对齐 load_vision_dispatch_facts 模式）：受理事件关联已创建任务且本轮无独立执行运行 → {"task_created": True, "execution_delivered": False}；任一关联任务有独立执行运行 → execution_delivered=True；无关联任务或事实记录缺失（如 v15 期历史关联）返回 None——评分侧维持保守 insufficient，不推测不降级。
- 会话评分测试流量（spec-261228）在评估账本启动时幂等补建 evaluation_e2e_sessions，主键 (service, session_id)，记录 run_id、case_id 与真实运行来源 source。单条及批量 session 删除标记与登记清除同事务。GET /chat/evaluations/session-scores 接受 traffic=all（默认）/production/e2e，逐行返回 is_e2e，筛选绑定分页游标。登记记录及 e2e-、eval-e2e- 前缀归入测试流量。生产质量聚合在分组前排除测试和已删除会话，保留真实开销与运维计数。
- E2E 本机授权：经使用者确认，工作区内被 Git 忽略的 `locals/e2e-project` 可写入单行 `owned-shared n-agent`，允许默认 E2E 重建本机 n-agent 并写入测试配置。删除文件撤销。tests/e2e/environment.sh 仅在未显式指定项目、地址、项目目录、Compose 文件、共享名单和所有者时读取，显式冲突确认值优先，仍须通过隔离预检与资源复核。
- E2E 报告契约单层判定字段（plan-261222 T3/T4/T12，plan-261228 v3 单层化：tests/e2e/result_report.py schema_version=3 + e2e_verdicts.py schema_version=3）：report.json 顶层含 schema_version、单一 verdict（PASS/BLOCKED/FAIL）、必需计数（required_total/passed/failed/blocked，恒等式 required_total==passed+failed+blocked）、blockers（check_id+dependencies 依赖清单）、failures（可选未通过计入 failures 并递增 optional_not_run 不额外增加 failed，延期必需项参与统计）；检查清单 checklist.json 由 e2e_verdicts.py freeze 产出（schema_version=3、run_id、suite、items、canonical sha256 digest，内容变更必改摘要；清单项携带 layer 字段被 fail-closed 拒绝），清单项含 check_id/required/category/metrics/dependencies/expected_skip（status+reason 精确匹配，SKIP 记录 reason 逐字一致才判 BLOCKED）/must_score/negative/requires_digest（本地必跑检查摘要绑定声明，判定层按声明启用守卫——PASS 记录 target 须携带非空 app_digest/tests_digest 绑定本轮代码版本，缺失判 failed；不按 check_id 集合或 target 字段存在性自证，未声明检查不误伤，2026-12-25 审阅修复追加）；结果记录 records 含 parent_run_id/run_id/check_id/case_id/attempt/status(PASS|FAIL|SKIP)/reason/target/metrics/score。父层 recompute_parent 按冻结子清单以 suite 前缀重命名合并重算（无 scope 概念），子清单缺失注入合成失败项不静默丢弃；run.sh 发布前 e2e_validate_parent_verdict 核验 verdict.json（v3 对象、合法结论、PASS=0/BLOCKED=3/FAIL=2 映射），失败退 2 保留 incomplete，退出码契约 0=PASS、3=BLOCKED、2=FAIL/判定错误。整改轮追加（plan-261222 T14-T20）：评分保险丝（声明必需指标且 must_score 的检查 PASS 记录须逐指标携带有效数值证据 metric/value/eligible，value 非数值/None 判失败、0/false 有效，负例与可选检查不适用；聚合级死字段兜底——检查声明 metrics 非空且记录有效数值数为 0 时追加单一覆盖死字段失败、不得 PASS，与逐检查保险丝互为纵深）；record_check 第 7 参 extra_json 生产方契约（检查记录 metrics=[{metric,value,eligible}...] 与 target={...}，kb-isolated-recall/recon-ledger-results/experiment-replay-gate 三生产方接真实数值，无有效数值留空由保险丝 fail-closed）；延期项 expected_skip 仅在依赖旋钮未设时 SKIP(dependency_missing)，T20 延期项单向转正探针使前置交付后 SKIP 转执行（只升不降）；隔离预检 manifest 新字段（T18 正向所有权）：ownership（owned/shared/unknown 三态，仅实例实际运行时判定）/owned_projects（授权唯一来源，shared_projects 仅作失败信号不参与授权，哨兵 shared_projects=none 语义废弃）/write_kinds（声明写类型，端点未核验时写前阻断）/endpoint_verification（verified/endpoint_unverified）/endpoint_states（provider/delivery 逐端点状态）。第二轮整改追加（plan-261222 T22-T26）：评分保险丝数值证据口径升级（T26）——value 须为有限数（math.isfinite，NaN/Infinity 拒绝）且 bool 显式排除（True/False 非合法 score）、声明指标（kb.recall_at_5/agent.answer_relevance/agent.tool_contract）落归一化 [0,1] 数值域，eligibility 须字段在场且严格布尔（缺失/非布尔均视为资格声明缺失，不构成有效证据；eligible=false 为诚实证据——值在但非门禁合格来源，正式资格覆盖分子排除它，不判缺证）；recon/gate 生产方出口同域守卫（非法值不写入留空由保险丝 fail-closed）+ gate 布尔值规范化为 1.0/0.0 后才写入。业务会话 ID 套件维度格式（T24）：编排模式 e2e-{run_id}-{suite}-{case_id}（conversations.sh 编排段透传 N_AGENT_E2E_SUITE_NAME，awe 下 conversations 与 evaluation_reconciliation 子套件身份不再冲突），直跑回退 e2e-{run_id}-{case_id}，attempt 由重试派生 run_id（{run_id}-r{N}）承载。隔离预检 manifest 新字段（T22）：container_ids（docker inspect 容器实例 Id，两段式身份——重建前比对允许变化记 rebuild_evidence、写入前 write_lock 要求与基线锁定一致）、endpoint_evidence（端点核对事实来源与留痕）、endpoint_states 取值扩为 ok/self_attested/missing（self_attested=实际运行配置不可得的自证留痕，写轮次经 N_AGENT_E2E_ENDPOINT_SELF_ATTESTED_ACK 显式 ACK 放行，默认 1、置 0 时要求实际运行配置核对命中）、ownership_conflict（owned∩shared 项目交集冲突登记，须 N_AGENT_E2E_OWNED_CONFLICT_ACK=1 确认留痕）、reverify_required（快照解析失败或身份漂移时的复核结论）。
- 写入边界：全部多行写入经 BEGIN IMMEDIATE 单事务（result+delivery 同事务、feedback+result+deliveries 同事务、UNIQUE 冲突回滚映射 EvaluationConflictError）；连接按调用开启，依赖 CPython 引用计数回收。
- 评估配置 A/B/C 分类：B 类 env-only（N_AGENT_EVALUATION_* 前缀）——producer token/max_bytes、总闸 evaluation_enabled（默认 true，显式 N_AGENT_EVALUATION_ENABLED=false 可停用；自动采样仍由独立 capture_enabled/采样率控制）、账本/证据/导出路径、langfuse 连接四字段（部分设置须同时为空或同时非空，装配期 fail-fast）、judge 三字段+timeout、容量/保留上限（默认 10000 样本/256MiB 证据/7 天保留）、worker_max_concurrency/lease_seconds/shutdown_grace/capture_queue_maxsize；C 类运行时可配（Dashboard GET/PATCH /chat/evaluations/config，expected_version CAS）——evaluation_enabled 之外的 8 个旋钮（enabled/采样率/失败采样率/policy 版本/worker 并发/日预算/评估默认 Provider evaluation_judge_provider_id/会话类型准入白名单 evaluation_session_source_allowlist——SessionSource 枚举子集（去重按枚举序归一，空=关闭会话评估生产环，属运行时 C 类可逆操作非安全边界，约束会话反馈、运行反馈和本地 AgentRun 自动采样。反馈提交按服务端会话来源或 Run 来源检查白名单，自动采样在入队前按可信运行来源检查白名单），env 基线 N_AGENT_EVALUATION_SESSION_SOURCE_ALLOWLIST 逗号分隔（默认 dashboard，显式空串/纯空白=空名单，空项/未知值启动 fail-fast），归一单源 domain normalize_session_source_allowlist，PATCH 三态：省略保留覆盖/null 清除恢复 env/[] 为有效空覆盖），单源 app/domain/evaluation/config.py 白名单校验 + C≤B 上限 + 读取面 last-known-good 回退；worker 并发与日预算为启动期生效（重启生效，Dashboard 已标注）；evaluation_judge_provider_id 为主 Provider Registry 中 openai-compatible Provider 的 id 引用（存储仅存 id 不复制 Provider 数据；空串清除=回落 env 基线 N_AGENT_EVALUATION_JUDGE_PROVIDER_*，热重载即时生效；Provider 删除后引用失效回落 env 并在模型页投影标注 default_provider_missing；legacy 键 evaluation_judge_model 读时归一：config_store 读路径单键剥离不写回存储、PATCH/replace 载荷严格拒绝，下一次 CAS 保存自然物理移除；Judge 供给 base_url/api_key 仍为 B 类 env-only 不进 C 类）；日预算校验统一条件（env 三字段就绪 judge_configured 或 provider_id 非空）且 ceiling<=0 时拒绝（0 投影 None 后等于关闭预算预留，绕过 B 类保护，validate_evaluation_config 统一两层校验，两个布尔由应用层调用点传入）。A 类不变量（tombstone 门禁、删除传播、预算防超限语义）不在任何配置面。
- spec-261216 配置扩展：B 类 env-only 新增 evaluation_vision_enabled（默认 False，开启要求 evaluation_enabled=True 启动校验 fail-fast）、evaluation_image_copy_key（Fernet 密钥单一来源，空则生成并持久化 {账本目录}/evaluation_image.key 0600，非法值装配期 fail-fast 禁止静默降级）、evaluation_task_terminal_enabled（默认 False，开启要求 evaluation_enabled=True）、evaluation_task_terminal_scan_seconds（默认 30，gt=0）、evaluation_task_terminal_verify_window_seconds（默认 600）；C 类新增 evaluation_vision_provider_id（空串=关闭/清除覆盖，须指向 supports_vision=True 的 openai-compatible Provider，运行时校验在组合根 vision supply resolver）与 evaluation_vision_data_release_enabled（部署级数据释放允许：允许将本轮请求图片发往指定 vision Provider）；两类均入 domain config 白名单（EVALUATION_CONFIG_FIELDS/覆盖解析/校验/C≤B 上限）与 evaluation_routes 读写投影。
- producer 入口协议：POST 评估采集（Bearer compare_digest + 封闭 target_kind 白名单 + 413 增量限流），负载 schema_version=evaluation.sample.v1；producer 状态消息封闭三通道（sample/capture-state/target-deleted），重建计数必须换 counter_epoch。
- 账本 schema v7（2026-11-12 三方审阅修正）：evaluation_results 增 evaluation_trace_id/evaluation_span_id（worker 在 evaluation_run_scope 作用域内提交 result 时冻结的 evaluation.run Trace hex 身份，OTel 投影 evaluation_trace 字段的数据来源；旧行 NULL，不回退目标业务身份——业务 Trace 与评估 Trace 经 Link 关联是两条 Trace）；evaluation_samples 增 cohort（抽样 cohort：random/failure，非捕获路径空串；capture 提交链 SubmitSampleRequest.cohort 贯通落列，纳入样本幂等 payload hash）。窗口快照 query_window_snapshot 按 sampling_cohort 分组返回新键 sampling_cohort，window.* Gauge 增 sampling_cohort 标签维度（random/failure，空串与未知收敛 other）——故障定向 cohort 偏置分布不与随机样本混算总体质量（spec 7.1/AC17）。
- 线上采集快照内容新增槽位：tool_calls（tool_traces 的契约投影：tool/schema_valid/permission_granted/side_effects，权限拒绝调用照记不早退）与 allowed_tools（轨迹出现过的工具集）；contexts（faithfulness 槽位，spec-261215 起改为来源投影，见下方忠实性证据链扩展）；capture_completeness.evidence_drops > 0 时 Judge Provider 评分准入直接 skipped(evidence_missing)。
- 快照 run_context.v1 扩展（spec-261214，开关关闭时快照字节与旧版逐字节一致）：EvidenceSnapshot.raw 顶层可选 run_context 键，结构固定 schema=run_context.v1、policy=visible.v1、status 四态（complete 有条目零遗漏/empty 可核验无候选/partial 有条目有遗漏/unavailable 无条目）、call_index（从 1 起，无法绑定 null）、items（最多 8 项、position 严格升序唯一、单条目正文 512 码点、tool 条目必带 tool_name/field_path、observed_at 为可选 UTC RFC3339 源事件时间）、omitted 三计 budget/policy/unverified（总数未知时 unverified=null，禁止当零）；整份规范 JSON 上限 8192 UTF-8 字节（恰达可收），仅 call_index=null 与 unverified=null 两处合法 null。
- B 类开关 evaluation_run_context_enabled（app/config.py，默认 True（2026-12-15 产品决策），env N_AGENT_EVALUATION_RUN_CONTEXT_ENABLED=false 显式关闭，启动期 env-only 不进 C 类）：同时约束采集侧（AgentGraph/ContextService 收集、EvaluationCaptureService 选择嵌入）与 Judge 外发授权（部署级授权读该开关，关闭时携带 run_context 的快照按 redacted_evidence 跳过）。
- 快照忠实性证据链扩展（spec-261215）：检索记录 record 级新增 kb_name/backend_type（原值透传，仅 2048 截断，不做控制字符清洗以免造出别名原值匹配）与 chunk 级 source（安全文件名 ≤256，缺失/不安全写 null，键始终写入）；快照 content.contexts 改为 redact-then-project 来源投影（先逐条 _redact_capture_value+_snapshot_redactor 再 project_contexts，紧凑 JSON 键序 kb_name/backend_type/kb_alias/source/text，不经过全局 64 项裁剪与 8192 切片）并写 contexts_projection=faithfulness-contexts.v2 标记；实验路径产出字节等值投影（contexts 投影副本，chunk_texts 原逻辑保留，二者可合法不同）；旧快照（纯字符串 contexts、无投影标记）照常构建 Judge 槽位。
- 快照 images 块（spec-261216 图片证据链）：EvidenceSnapshot.content 可选 images 列表，条目必填 {version, media_type(image/* 模态), ordinal(非负且不重复), digest(sha256 hex), ref}；ref 仅允许受控引用 eimage:{copy_id}，出现 url/base64 等直址键整条拒绝（防直址绕过受控副本）；无副本条目（外链图/丢图/字节超限拒绝）以哨兵 ref=eimage:missing-{ordinal} 占位；快照不携带原图字节、可访问地址或明文预期内容。图片副本密文存储边界：目录 {evaluation_snapshots_root}/images/（0700、单文件 0600、文件名 uuid4 hex）；Fernet 密文载荷 = JSON 头（subject_digest/ordinal/digest/size/created_at）+ 原始字节，TTL 24h（时间戳在密文头内，sweep/load 解密后判定过期，损坏即释放）；load(copy_id, subject_digest) 对 subject 绑定不符/过期/摘要不符一律返回 None；释放失败计数 image_release_failed 后向上传播由调用方隔离重试；status_reason 投影 expired/scope_mismatch/missing 供 judge 侧 image_expired 细分；受保护内容摘要 HMAC 密钥经 derive_constraint_digest_key 单一权威公式派生（消费方禁止复制公式）。
- 快照 applicability 块（spec-261216 适用性判定）：EvidenceSnapshot.content 可选 Mapping，键为 definition_id，值为 applicable/not_applicable/unknown 或 {applicability, detail}（未知键拒绝）；采集端 answer_faithfulness 的检索意图仅取自本轮请求文本（无检索/知识库信号记 "none"，显式信号或缺失保持未知，工具可见性不参与）；worker 在预算预留前按消费版本单源 APPLICABILITY_CONSUMING_VERSIONS（domain state.py）消费：not_applicable -> skipped(not_applicable) 且不预留预算，unknown 或旧快照重放缺必要字段 -> skipped(evidence_missing)，块缺失时旧定义行为完全不变；vision 图片作业在价格门之前消费与 Judge 同源的四条件授权门，拒绝记 skipped(evidence_missing, 固定码)，价格未知/预留被拒才记 price_unknown/budget_insufficient。
- 任务关联记录 constraint_summary_json：ParsedConstraints.summary 安全投影（schema_version=1：规则标识列表 delivery / word_count(target 固定词表 report|answer + max 整数上界) / file_names(count) / content(key_version) / unparsed + counts + digest_key_version），不含明文预期内容、文件路径与目标原文。
- 工具字段采集白名单 TOOL_RESULT_FIELD_ALLOWLIST（app/application/run_context_projection.py 模块级表，生产初始为空、模块加载后不自动登记）：仅经 register_tool_fields 显式登记（tool_name -> 点路径元组，默认合并语义、replace=True 整体替换）；arguments/attachment/screenshot 等保留根路径永久禁止注册与采集（双保险）；测试可经 project_tool_result 的 allowlist 参数注入局部不可变表，不污染全局状态。
- MemorySegment segments_out 旁路通道：mem0 adapter prefetch 增加可选 segments_out 参数返回 MemorySegment（offset/length 码点 + digest 前 16 位）分段；不支持旁路的旧 provider 保持原签名调用不传新增关键字；纯进程内传递，不新增 DB 表、不改动消息/会话存储结构。

## 评估列表分页元数据

GET /chat/evaluations/results、experiment-results、evaluators、annotations、executions 的列表响应保留 items / next_cursor，并返回 total_count、total_pages。总数按完整筛选集统计，不随游标边界缩小；总页数按实际生效的 limit 向上取整，空集为 1。结果 v2 分页的计数沿用游标中的 snapshot_at 时间上界；评估器、标注和执行列表维持实时查询口径。SQLite 的计数和当前页使用同一读事务。原 tuple 存储端口继续兼容，带计数的管理列表经独立 page 用例返回元数据。

评分列表按入口固定场景：GET /chat/evaluations/results 仅返回线上（关联 job.experiment_id 为空，无 job 人工评分归线上）；GET /chat/evaluations/experiment-results 仅返回实验（关联 job.experiment_id 非空）。接口强制限定查询和计数，显式 evaluation_scene 与入口冲突时返回 422，不能通过参数跨场景查询。底层存储仍支持省略 evaluation_scene 查询全部，供内部用例使用；场景纳入 v2 游标指纹，跨场景复用游标拒绝。experiment-results 支持 experiment_id 与其他筛选组合。单条评分详情继续共用 /chat/evaluations/results/{result_id}。

评分列表条目附 session_id、run_id、target_service：自动评分来自 sample.target，人工评分来自 feedback.target，缺失为 null，不从 subject_id 推断。两个评分列表列结构完全一致：来源会话/实验/指标/评分/状态/评分来源/时间/操作；线上实验列显示“—”，结果ID移入详情。仅 target_service=n-agent 且存在 session_id 时链接 /observations/sessions/{session_id}；外部服务只展示会话ID，缺失显示未关联会话。评分详情保留结果ID、Run ID、来源会话及实验关联。

## 实验评分会话关联与恢复

execute 将目标适配器实际返回的 output.session_id 与业务 run_id 写入评分 target，并在新证据正文记录 business_session_id；replay 继承源 sample 的实际 session_id/run_id，实验根 trace/span 保持独立。检索显式身份与根身份不同时，不拼接不相干的另一半。

历史关联通过新增 evaluation_sample_identities 旁表补充（sample_id 主键、session_id/run_id/source/evidence_json/created_at），不改原样本 target_json、payload_hash、评分或证据快照。load_sample 与列表投影原值优先、仅补缺失；恢复字段登记 evidence_targets，写入及读取均受删除 tombstone 约束。该表以 CREATE TABLE IF NOT EXISTS 幂等新增，不改变既有 schema 版本。

人工恢复入口 python -m app.infrastructure.evaluation.identity_recovery，仅在 Docker 内运行。默认只读生成报告；--apply 前保存审计与 SQLite 一致性备份。依据包括哈希校验后的冻结快照 business_run_id 与 AgentRun 账本、CLI/ACP 的实际 session_id、冻结任务ID对应的 tasks.origin_session_id。拒绝身份冲突、损坏/越界快照及已删除关联，不从实验命名或 conversation_id 猜测。

线上综合分在读侧计算。使用线上作业每个指标最新可见结果，结果筛选不改变计分输入。布尔结果按 1/0，明确不适用的指标移出权重分母，缺证据和评估失败不会补零。会话平均使用未舍入的运行分。覆盖率分母来自已开始且已结束、未删除的本地运行登记，包括未抽样运行；登记无法核对时标记覆盖率未知。

run-scores/session-scores 新增 score_filter 查询参数（20261220，评分筛选下拉）：full=综合分满分、not_full=不满分、缺省=全部分数；综合分是投影期计算（非存储列），筛选在 EvaluationScoreService 投影层按页累积判定（store 白名单外键不透传、不进游标指纹，前端筛选变更重置分页）；无综合分值（未评分/失败/证据不足）的行不参与满分/非满分匹配；筛选激活时不返回 total_count/total_pages（前端回落“第 N 页”口径）。score_service 缺位回落 EvaluationService 的直连签名接受 score_filter 但忽略（回落路径无综合分投影）。

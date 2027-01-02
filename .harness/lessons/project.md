<!-- SUMMARY: N-Agent 开发中的经验教训，AI自主维护。近期主题：任务cancel三层收敛与跨边界token单源权威、fake巧合匹配掩盖生产缺陷（P115）、采集与计分适用性裁决须同源对齐（P116）、评估链大面积失败先排查环境级联（P114）、报告渲染扩展必须严格以 PROJECT.md 展示约定为边界（P113）、评估器升版同步扩展历史消费版本集合、读时校验按版本判等会追溯作废历史数据（P110）、评估视图上线前必须验证目标类型生产环存在（P099）、会话来源推断覆盖预创建入口（P098）、评分生产路径的会话身份传递与冻结证据恢复（P097）、空态/加载/错误辅助文字字号须在共享状态类显式声明 token，禁止依赖 body 继承（P094）、bind-mount 配置的容器不随文件更新重载（collector 配置漂移致评估投影缺失，P093）、E2E会话清理与真实Run身份/进程中断（P091）、OpenAI缓存写已知零与命中率Counter准入漂移（P090）、观测脱敏正则回溯阻塞事件循环与 multipart 文件隔离（P086）、Collector Link属性白名单与分支副本隔离（P087）、实例指标增量验收（P088）、工具循环内回合记忆快照保留、记忆工具可见性与执行权限共享会话选择、文件项目名与 adapter 名区分、mem0 正常云端延迟超过短等待预算、过程消息按 tool_calls 结构过滤且保留模型上下文、共享观测迁移与Pyroscope有效保留策略、unknown 日志治理（固定模板审计、空上下文占位降噪）、加载态重建 select options 被浏览器 value 回落语义吞掉选中值（Node 桩须模拟浏览器 value 语义）、E2E 清理 RUNNING 任务的三层叠加失效（CLI cancel 进程边界、.task.status 响应包装、容器重启孤儿 900s 租约）、派生资源的级联删除与中断恢复对称覆盖（task-{uuid5} 会话泄漏、cli intent 窗口）、级联删除领域异常路由映射、acp SDK spawn env 白名单 scrub 与子进程配置透传、会话开关 create/send 两段式生效时机、SSE 断连的 GeneratorExit/CancelledError 双路径与 detach 语义、跨层契约漂移与前端实测、夹具与真实产物的形态差、退出码契约与提交后失败的阶段划界、宿主 TUN 断流与 Docker 构建排障、OTel span 生命周期与 SDK 真实 API 参数陷阱（start_span+use_span/bucket kwargs/remote_write_queue）、敏感属性前缀过滤被命名空间搭车（枚举键白名单+全出口哨兵）、全局 Provider 重复 configure 泄漏（发布缓存+幂等 shutdown）、单一动作跨多份存储的语义对齐与 usage 对账自愈 fail-fast（P085） -->
# 项目教训

### P094: 辅助文字字号必须在共享类显式声明，禁止依赖继承

- 现象：评测工作台七个视图的空态提示（`.empty-state`）字体明显偏大；同一问题此前已在对话框右边栏（`#chat-artifact-list`、`#chat-run-detail`）出现并修过一次，用户第二次反馈。
- 根因：`body` 未声明 font-size，浏览器默认 16px；共享状态类 `.empty-state, .loading-state, .error-state` 只设了颜色/间距/边框，没有字号声明，所有挂载点继承 16px，而面板正文与辅助文字口径是 12-13px。右边栏那次只在两个容器上补了 `font-size: var(--font-size-sm)`（见 test_static_assets.py::test_chat_side_panel_empty_hints_use_auxiliary_font_size），没有治共享类，其他页面继续踩坑。
- 教训：空态、加载、错误、hint/note 等辅助性文字的字号必须在共享类（而非逐个消费容器）显式使用 `var(--font-size-sm)` 等 token，禁止依赖继承；新增状态类先查共享类是否已覆盖视觉属性。修复同类问题时先判断根因在共享类还是消费方，能上收就不只补当前容器，并补静态合同锁共享类，防止第三次复发。
- 来源：2026-11-12 评测 FE 规范对齐后续精调；styles.css 共享状态类加 `font-size: var(--font-size-sm); line-height: 1.5`，新增 test_static_assets.py::test_shared_state_classes_use_auxiliary_font_size（RED→GREEN，125 passed）；规范回填 knowledge/03-conventions.md Dashboard 前端章节。
- 复发记录（2026-11-24，第三次同根因）：评分详情 modal 的 `.otel-link` 外链挂在无字号声明的裸 div 内，再次继承 body 16px，比正文（13px）大一圈。修在共享类 `.otel-link { font-size: var(--font-size-md) }`（与 `.otel-links` 容器既有 md 口径统一），而非补消费容器；合同 test_static_assets.py::test_langfuse_session_link_single_source_and_otel_link_font_contract 锁定。教训补充：链接/徽标/徽章等非纯文本元素同样受继承影响，共享视觉类必须自带字号 token，无字号容器是高发场景，评审新增外链时先查类是否声明字号。
- 复发记录（2026-11-24，第四次同根因）：评估筛选区 input/select/placeholder 整体 16px。全局 `button,input,textarea,select { font: inherit }` 使表单控件继承 body 字号，而筛选共享规则只约束宽度未声明字号；用户感知为“筛选器提示字体过大”。修在 `.evaluations-filter__item > input/select` 共享规则加 `font-size: var(--font-size-md)`，placeholder 随 input 自动归一，六个评估视图一次覆盖；合同 test_evaluation_filter_controls_use_normal_font_size 锁定。教训补充：表单控件（input/select/text area）与纯文本一样受继承支配，新增筛选区先确认共享控件规则自带字号 token，不能只看 label/help 文本类。

### P082: 本次输入的历史副本须按消息身份排除

- 现象：定时任务模型调用 Span `8244159c20354f96` 的输入出现两份相同 user 指令，中间夹有定时任务 system 指令；另发现不持久化输入与历史末尾同文时，旧去重逻辑会误删真实历史。
- 根因：ChatCompletionService 先保存 user 消息，再把完整本次输入传入 ContextService；后者靠历史尾部与整组输入的 role/content 比较去重。`[system,user]` 与只落盘的 `[user]` 不匹配，而不同轮次的同文输入又可能被误认成同一消息。
- 教训：持久历史与本次输入的关联须传递真实消息 ID，不从文本或角色位置推断。本次新落盘 ID 在上下文历史候选选择前排除，完整本次输入只拼接一次；历史同文不同 ID 保留，未落盘输入不触发历史排除。回归同时覆盖持久化开关、运行状态恢复、工具循环及压缩标记的 ID 对齐。
- 来源：2026-11-04 修复输入重复装配；红绿及验收证据见 `.harness/specs/verify/verify-261104-fix-input-message-duplication.md`。

### P081: 应用限长元数据不能证明后端未再次截断

- 现象：Trace `40519b4e8dec9617fe43469498aff668`、Span `f05bf49d0f7e628a` 的 input_messages/system_prompt/tool_definitions 均只存 2048 个 UTF-8 字节，original_bytes 分别为 23839/14605/7500，truncated 却均为 false。
- 根因：应用的 1024000 字节预算未触发，Tempo 2.9 的 distributor 默认 max_attribute_bytes=2048 在入库前静默二次截断属性，不会更新应用定义的截断标志；原配置未显式覆盖，运行时截断计数为 33。
- 教训：正文预算和完整性元数据必须由同一投影维护，下游不再做无元数据的二次截断。核对锁定版本的默认值、实际配置和截断指标；真实回读比较 UTF-8 字节与摘要，覆盖 Span 和 Event，不能以字段存在或 truncated=false 证明完整。整条 Trace 的拒绝预算与单项预算分别验证，历史缺失不能补造。
- 来源：2026-11-04 修复 Tempo 属性截断；tempo.yaml 显式 max_attribute_bytes=0，配置合同 RED 1 failed、GREEN 32 passed；现场与红绿摘要见 locals/harness_tmp/tempo-truncation-evidence.md。
- 后续验收：关闭属性截断后，3 条安全合成 Trace 约 4.3MiB 的 Collector 合批被 Tempo OTLP receiver 默认 4MiB 拒绝，ResourceExhausted 导致 dropped_items=3。同时核对到 5MB 整 Trace 与 16MiB 内部发送限制。按完整 12 项在 Span/Event 各一份设置 32MiB protobuf/单 Trace/内部发送预算，JSON 接收为 160MiB；容量合同 RED 后 GREEN 33 passed。排查容量须贯穿接收、入库、查询回复，不只检查 server9095 而遗漏独立的 OTLP4317 receiver；真实满载回读证据由验收追加。
- 满载复核：24.576MB 正文信封仍被默认 20MB ingestion burst 永久拒收，实际日志 batch size=24579755、dropped_items=1；burst 小于单次合法信封，等待令牌恢复无效。将 ingestion.burst_size_bytes 对齐 32MiB，持续 rate 保持默认 15MB/s，新增合同再次 RED 1 failed→GREEN 33 passed。容量核对同时包含速率令牌桶的单次 burst，不能只查传输与存储上限。

### P080: 临时记忆注入须覆盖完整工具循环

- 现象：首个模型请求已携带默认北京的 mem0 记忆，读取 weather 技能后第二个请求丢失记忆，模型再次调用 mem0_profile。
- 根因：ContextService 只在最后消息为 user 时注入请求副本，而 AgentGraph 仅向原始 working_messages 追加 assistant/tool；下一次投影时记忆既不在历史中，也未重新注入。
- 教训：长期存储、run 级召回快照和单次模型请求应分别管理。每回合读取一次，工具循环的每次请求都投影同一快照；空结果也需记住，且不污染持久化历史。验收必须覆盖至少两次模型调用，不能只检查首个请求。
- 来源：2026-11-03，trace 92306f54125e9fca3e046a7e93d6ff61、span cd50739342bfea75；回归证据见 .harness/specs/verify/verify-261103-retain-memory-context.md。

### P079: 记忆工具可见性与执行权限必须使用同一份会话选择

- 现象：会话只勾选文件记忆，模型仍调用 mem0_profile，执行端返回 provider not enabled。
- 根因：记忆工具按全局装载状态注册，模型上下文只经过 ToolPolicy 暴露过滤，未使用会话 profile；执行端却使用 enabled_override。文件记忆还有 adapter 名 multi-project 与选择项项目名不一致的问题。
- 教训：模型工具投影与实际路由都应按 provider 归属解析同一份会话选择，文件工具额外检查目标项目；筛选只缩小原安全策略允许的集合，不修改全局工具表。回归同时验证模型实际工具列表、跨会话不泄露、未选工具拒绝、所选文件可写和目录故障降级。
- 来源：2026-11-03 修复 Trace e654314e3123d705288846a612dfd3f8 / Span 4d6a5360786ef809；新增 tests/application/test_memory_tool_visibility.py。

### P078: 观测历史清理须核对锁定后端的真实响应和删除粒度

- 现象：历史工具单测通过，真实 Tempo 空时窗和省略前导零的 TraceID 却被误判；Loki 查询接受的纳秒整数不能用于同版本删除接口。完整盘点还发现 27 条同时包含 N-Agent/N-KB 的 Trace，不能按整条删除。
- 根因：模拟响应假设零值字段始终存在、TraceID 始终是 32 位、查询与删除共用时间格式；未在同版本源码和实际响应中验证这些边界。共享 Trace 的删除粒度也不同于按服务查询的粒度。
- 教训：使用锁定版本源码与真实只读盘点建立边界测试，再生成可执行清单。默认零值和 ID 规范化必须有接口依据；时间精度、完整枚举和整条 Trace 的归属分别验证。安全集合与受阻集合分开报告，只有全部检查完成后才生成安全 allowlist；提交、不可查询和物理回收分别记录。冻结后重验选择集，官方工具离线执行，并校验被保护的旧数据与新数据。
- 来源：2026-11-03 统一观测语义任务；历史工具 54 项测试，508 条安全旧 Trace 清理后全部 404，31 条保护 Trace 指纹一致；具体证据见 locals/observability-migration/switch-261103/。

### P077: 记忆预取预算应覆盖正常云端延迟，不能把成功请求误判为服务异常

- 现象：对话反复出现 `memory.prefetch mem0` 超时，目标 Trace 中后台搜索与 HTTP 请求却均为成功。
- 根因：mem0 搜索实际耗时约 1.61 秒，略超过 1.5 秒预取等待预算；调用方先按超时返回空结果，后台请求约 0.1 秒后正常完成。根因定位跨越 Mem0Adapter 与 memory_operation 的父子 Span 时序。
- 教训：调整自动记忆预算前应读取后台搜索及 HTTP 子 Span，区分等待预算与真实服务失败。预算应覆盖观测到的正常延迟并保留最终超时边界；回归须证明预算内迟到结果会注入上下文，预算外仍如实记录 timed_out，不能只隐藏错误状态。
- 来源：2026-11-02 修复 trace ca0df63a6f12466ccfac9fd35629e757；等待预算 1.5 秒调整为 3 秒，1.75 秒延迟用例 RED 后转 GREEN，全量 8914 项通过。

### P076: 过程消息展示须按工具调用结构判断，不能只看来源或正文是否为空

- 现象：realtime 会话把两段“正在查询/正在调用工具”的模型正文显示为普通答复，刷新后仍存在；它们与最终天气答复属于同一 Run。
- 根因：AgentGraphRunner 为续轮模型上下文持久化带正文和 tool_calls 的 assistant 中间步，Dashboard API 将其投影为独立 content 与顶层 tool_calls；前端只按 source 隐藏 task/curator 推理，再用正文是否可见兜底，导致 source=None 且正文非空的工具调用中间步被渲染。根因定位跨 agent_graph.py、dashboard.py、chat.js。
- 教训：模型上下文持久化与对话框展示是两个契约，不应为隐藏过程消息删除上下文记录。前端应将带非空 tool_calls 的 assistant 统一识别为中间步，正文非空也不例外；无 tool_calls 的最终答复和 schedule 投递继续展示。回归必须同时覆盖泄露形态与 schedule 可见性，避免重演 P024 的过宽过滤。
- 来源：2026-11-02 修复 dashboard-f381858e-9bf8-49c7-94e0-e4173d6d49ff 过程消息泄露；chat_frontend_harness RED 3 项、修复后全量 8913 项通过。

### P075: 客户端自动埋点必须覆盖独立入口，验收须沿实际传输链

- 现象：ACP Trace 有 chat Span，却没有下游 LLM HTTP Span；E2E 只检查 Agent Trace 而通过。
- 根因：HTTPX/SQLite 全局注册被绑定到 FastAPI create_app，独立 CLI/ACP 进程只配置 SDK。服务端进程的全局包装不能跨进程生效。
- 教训：公共装配在 SDK 配置后、业务客户端创建前注册客户端埋点，服务端中间件保留独立时机与失败边界。真实 SDK 验证 chat -> HTTP、实际请求/结果、同 Span Event/Log、短输出脱敏、长输出限长和流式关闭。E2E 持续跟踪未通过的 Trace，不能被后续合法搜索命中掩盖；后端查询不可用与采集缺失分开诊断，保留失败尝试。
- 来源：verify-261031-fix-client-http-tracing；相关785项通过，CLI/ACP实际6个HTTP与Tempo/Loki内容一致；全套E2E中Tempo OOM已登记D082，恢复后任务重试成功。

### P074: 异步任务必须按业务归属持久化上游上下文

- 现象：同一 Task 首次执行和自动重试显示为两个未关联的根 Trace，无法从触发对话查看完整任务链。
- 根因：Task 未持久化触发时的上下文，run_claim 每次 detached=True；HTTP 管理创建与独立 CLI 创建也缺少可捕获的入口 Span。
- 教训：在创建事务中保存服务端 traceparent，首次执行、自动重试和恢复只从所属 Task 恢复，不能继承 dispatcher tick；仅无效/缺失上下文允许明确标记的根 Trace。用真实 SDK、SQLite 重开、独立进程以及 Tempo 验证同 Trace、不同 Run Span、直接父级和未采样继承。
- 来源：2026-10-31 修复 Task Trace 上下文，TaskService / TaskRunService / SQLiteTaskRegistry / HTTP/CLI 入口。

### P073: E2E 功能通过不能代替逐消息 Trace 现场验收

- 现象：12 个真实会话用例功能通过，最终报告却都没有 Trace；Tempo 实际存在相关记录。
- 根因：会话 runner 未接入仅供 OTel E2E 使用的 Trace 报告链路，退出码只验证业务结果；Task 的执行会话还可能复用 origin 或由 uuid5 派生，不能只查持久化 execution_session_id。
- 教训：Trace 报告必须逐消息/尝试，在清理前按真实会话、来源、时间窗口回读后端详情并保存；同会话 Task 须核对 Task ID 与全部 Run ID 的结束根 Span，不能互借 Trace 或看到第一轮就成功。开启 OTel 时缺失现场必须影响验收，纯管理检查则明确不产生对话 Trace 的原因。
- 来源：2026-10-31 修复 E2E Trace 报告，conversations_runner.py / trace_report.py / result_report.py。

### P065: 信息完整性必须检查采集、投影和入库全链路

- 现象：逐个补 Span 后，其他调用仍缺请求内容、异常原因和流式输出；未注册日志被统一折叠，Collector 也漏传详情。
- 根因：把事件注册和字段白名单当成内容丢弃开关，只验证“有日志”，没有验证日志能解释操作、输入、结果和失败原因。
- 教训：默认保留有界脱敏正文、异常、extra；HTTP 观察实际消费字节，EOF/关闭后完成；中断保留脱敏前缀和诚实标志。凭据逐字段遮盖，Token 数值保留。回归同时验证业务 IO 不变、上下文隔离、Trace/Log 等值与实际 Loki/Tempo 入库。
- 来源：2026-10-27 全面可观测审计，test_information_completeness.py。

### P064: 过滤自动埋点时，要保留能够解释请求的安全信息

- 现象：出站 HTTP Span 只剩 GET/200，没有目标、事件或同 Span 日志，无法判断一次执行中外部请求的用途。
- 根因：白名单过滤掉 HTTPX 的原始 URL，却没有提供安全替代；代理同时禁止全部事件；HTTPX 普通日志在传输 Span 退出后才生成，无法替代自身完成日志。
- 教训：request hook 投影安全主机、分段脱敏路由和静态代码调用位置；未知路径保留结构词，只模板化动态或敏感片段，不把整条路径抹掉；response hook 补状态；结束前由已投影元数据生成一次事件和同 Span 日志，原始 URL 不直接导出；正文经统一脱敏限长投影保留。覆盖真实 SDK、HTTPX 同步/异步、错误、取消和未采样场景。
- 来源：2026-10-27 出站 HTTP 观测补全；Span 377df317cbfe6179，test_http_client_observation.py。

### P063: 动态审计正文不能作为事件模板，执行现场不能代替日志内容

- 现象：Loki 中大量 Policy 审计与 HTTPX INFO 变为 `log_event_unknown`；只带模型和操作现场的占位记录仍持续写入。
- 根因：Policy sink 直接将动态 JSON 作为 record.msg，无法匹配固定模板注册表；Collector 又把继承的非空执行现场当作保留条件。
- 教训：有业务价值的日志使用固定模板和脱敏结构化字段；低级别 unknown 只有现场而无正文、详情或异常时过滤，WARNING/ERROR 保留。用实际 sink、应用 stderr、OTel bridge 和 Collector 配置验证同一规则。
- 来源：2026-10-27 unknown 日志治理；近 24 小时 609 条来源审计，test_log_event_governance.py 与 test_main_logging.py 回归。

AI 自主维护，人工可通过提示或建议触发新增/修正。
项目教训绑定{{项目名称}}，不随 Harness 模板提取。

---

### P001: 跨 Compose 项目调用必须显式声明 external network

现象：n-agent 容器调用 `http://nkb.localhost` 或 `http://n-kb:8212` 时，TCP connect 成功但 HTTP 收不到响应，httpx 抛 RemoteProtocolError("Server disconnected without sending a response.")，被 KnowledgeToolExecutor 通用 except 吞成 generic "knowledge search failed"。

根因：n-agent 与 n-kb 由不同 docker compose 项目独立创建，n-agent 默认只连入 `n-agent_default` 网络。Docker Desktop 的内部 DNS 仍能把 `n-kb` 解析到代理 IP（198.18.x.x），TCP 经 NAT 看似可达，但流量没有路由到目标网络，HTTP 响应被丢弃。

教训：跨 Compose 项目消费外部服务时，必须在调用方 compose 文件显式声明被调用方的 network 为 external 并把服务加入；同时 base_url 通过 service name 直连，禁止用 .localhost 这类依赖宿主机 DNS resolver 的占位主机名。诊断 generic 错误前优先检查容器网络拓扑（`docker inspect <container> --format '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}'`），不要只看 base_url 字符串。

来源：bug fix 260614 search_knowledge 功测失败

### P002: tool message content 持久化必须与 LLM 协议一致（string）

现象：第二轮请求时 OpenAI-compatible Provider 返回 400 InvalidParameter，提示 messages.content 期望 string 或对象数组，实际是 dict。Task State 显示 failed iter=0。

根因：app/application/agent_graph.py 中 `execute_tools` 给当前 `working_messages` 拼 tool message 时用 `json.dumps(result_payload)` 是 string；但 `update_memory` 给 `memory_store.append_message` 的 `ConversationMessage.content` 直接传了 dict。下一轮 `load_context` 读出后透传到 `working_messages`，发到 Provider 即触发 400。两条路径对同一概念用了两种格式，单轮工作但跨轮回放失败。

教训：把要发给外部协议的字段，持久化时就按协议形态存（tool message content 必须 string）。同时给 `_message_to_provider` 加兜底序列化，覆盖历史已写入的脏数据，避免老会话踩雷。涉及"在内存与持久化间穿梭再回喂给外部 API"的字段，必须有"出协议"和"入存储"格式一致性的测试。

来源：bug fix 260614 跨轮 tool message 400

### P003: 事件幂等唯一键不得让缺失外部 ID 互相冲突

现象：飞书长连接中 `/new` 新建 session 成功，但后续普通 IM 消息收不到回复。Gateway 返回 duplicate，未进入 ChatCompletionService。

根因：飞书事件有时缺失 message_id，Gateway 传空字符串给 SQLiteGatewaySessionRegistry.mark_event_processed。gateway_processed_events 表将 message_id 定义为 NOT NULL DEFAULT '' 且 UNIQUE(source_type, message_id)，导致不同 event_id 的缺失 message_id 事件都以空字符串冲突，第一次事件后后续事件被误判重复。

教训：外部系统的可选 ID 不应以空字符串参与唯一约束；缺失值应存 NULL，并保留主事件 ID 作为幂等主键。修改 SQLite schema 时要补旧库迁移测试，确认 create_app 启动初始化能升级既有本地数据库。

来源：bug fix 260616 飞书 IM 普通消息被误判 duplicate

### P004: 飞书长连接事件的可选字段必须在入口归一化

现象：飞书长连接收到 IM 事件后没有回复，日志显示 feishu event handler failed，最终异常为 sqlite3.IntegrityError: NOT NULL constraint failed: gateway_conversations.thread_id。

根因：飞书消息事件中的 thread_id 可能为 null，FeishuLongConnectionGateway 直接把 message.get("thread_id", "") 传给 GatewaySessionKey；当 key.thread_id 为 None 时，SQLiteGatewaySessionRegistry 创建 gateway_conversations 写入 TEXT NOT NULL 字段失败。

教训：外部事件入口不能依赖 dict.get 的默认值处理 null；get 只在 key 缺失时生效，字段存在但值为 null 时仍会透传 None。飞书入口所有进入 Domain/SQLite 的可选字符串字段（chat_id/open_id/thread_id/message_id/event_id/content.text）必须先归一化为字符串。

来源：bug fix 260616 飞书 thread_id null 导致长连接处理失败

### P005: 平台主动外发能力不该用 per-message capability 抽象

现象：飞书会话里通过自然语言创建的定时任务到点执行成功（LLM 输出正常），但飞书投递阶段全部 fail-closed 失败：`origin does not support active_text_delivery`。

根因：origin 字段从飞书入口（feishu_long_connection.py）→ Gateway `_build_trusted_metadata` → 工具 `_origin_from_trusted` → ScheduleService → SQLite 链路上，`capabilities=["active_text_delivery"]` 被工具层 `_origin_from_trusted` 丢弃；ScheduleOutboundDelivery 用 `capabilities` 守门，落库的 origin 缺字段就投递失败。同时 trusted_metadata 用 `gateway.source_type` 命名而 origin/outbound 期望的是 `source_type`，工具层也未做映射，导致整个链路双重断点。

教训：把"平台是否支持主动文本外发"这种 platform-级固有能力，放进每条消息 metadata 让中间层逐跳搬运，会变成"任意一环漏传就 fail-closed"的隐式契约。正确做法是按 platform 注册（feishu_client 是否注入）作为单一来源，outbound 只按 `source_type` 路由。所有"携带语义在多层间穿梭、又只在末端校验"的字段，要么去掉中间环节、要么作为类型化值对象（不是裸 dict）保证字段不丢；裸 dict 透传 + 末端 fail-closed 是组合反模式。

来源：bug fix 260617 飞书定时任务投递失败

### P006: 冗余落库上下文字段必须成对迁移

现象：定时任务 `sched-a406eae127164f3a970f63dbfab24c5d` 每 5 分钟执行成功，LLM 输出正常，但飞书投递全部失败，执行记录显示 `delivery_status=failed`、`delivery_error=origin missing platform`。

根因：旧数据里 `origin_json.source_type` 和 `delivery_context_json.source_type` 同时存在。此前迁移只把 `origin_json.source_type` 改为 `platform`，但实际投递路径 `ScheduleOutboundDelivery.deliver` 读取的是 `delivery_target.context`，也就是 `delivery_context_json`。因此 Dashboard/任务详情看到 origin 已经有 platform，但 outbound 仍从 delivery context 读不到 platform。

教训：同一业务上下文如果为了展示/执行分别冗余存两份，字段改名或 schema 迁移必须覆盖所有读取路径对应的列，并用一条回归测试同时断言展示侧字段和执行侧字段。排查时不要只看 `origin_json` 这类语义主字段，要顺着实际调用链确认运行时读的是哪一份持久化数据。

来源：bug fix 260617 飞书消息投递失败 origin missing platform

### P007: Docker Desktop published port 卡死要区分容器内健康与宿主端口健康

现象：执行 `docker/restart.sh` 后，容器内访问 `http://127.0.0.1:8201/health` 返回 200，但宿主 `curl http://nagent.localhost/health` 长时间卡住，最终 nginx 返回 504。

根因：`nagent.localhost` 先进入宿主 nginx，再反代到 Docker published port `127.0.0.1:8201`。Docker Desktop 的 port proxy 在 `docker compose up --force-recreate` 后偶发进入半坏状态：TCP 可建连，但请求没有被正确转发/回写；此时应用和容器网络都正常，重启 service 会刷新 port proxy。

教训：本地 Compose 重启脚本必须分别检查容器内 health、宿主端口 health 和 public nginx health，并给所有 curl 设置硬超时。若容器内 health 通过但宿主端口无响应，应自动 `docker compose restart <service>` 刷新 Docker Desktop port proxy，而不是继续等待 nginx 504 或误判为应用启动慢。

来源：bug fix 260626 restart 后 nagent.localhost health 偶发卡死

### P008: 沙盒审计历史不能复用会话 tool_calls 作为唯一持久源

现象：沙盒废弃/释放后，Dashboard 虽能看到释放记录，但 execute_code 执行历史仍会在删除 Chat Session 或清理会话消息后消失，用户感知为“SQLite 存储了但长期保存没达成”。

根因：上一次只把废弃沙盒生命周期写入 `sandbox_released_history`，执行历史仍从 MemoryStore 的 `tool_calls` 表读取。`tool_calls` 属于 Chat Session 上下文，会被 `MemoryStore.delete_session` 级联删除，不适合作为沙盒审计记录的唯一来源。

教训：审计/运维历史如果要求长期保存，必须有独立于业务会话生命周期的 registry/table，并在 Dashboard 读路径上优先使用该表；兼容旧数据可以合并 legacy 表，但不能继续把 legacy 表当作权威来源。

来源：bug fix 260701 沙盒执行历史长期保存

### P009: 上下文压缩必须持久化"已被摘要"标注，否则跨轮 load 无法恢复压缩后状态

现象：spec 03-prd-specs.md:328 把摘要持久化从 replace 改为 append（保留所有摘要记录供 Dashboard 渲染）后，用户报告压缩后 head 3 消失。第一轮 fix 用"保留全部非摘要消息"恢复 head，但引入 middle + summary 冗余（违背压缩算法）；第二轮 fix 用"head + summary + 之后"丢弃 middle，但同时丢掉了 tail（tail 在 DB 中位于 summary 之前）。

根因：DB 只持久化消息详情（role/content/is_summary），没有标注哪些原始消息已被摘要吸收。压缩算法执行后 in-memory working_messages = head + [summary] + tail，middle 已移除；但 DB 中 middle 仍在（append 语义只 INSERT summary 不 DELETE middle）。跨轮 load 时拿到 [head, middle, tail, summary, new_msgs]，无法区分 middle（应丢弃）和 tail（应保留）--两者都是非摘要消息、都在 summary 之前。错误根因跨 Application（agent_graph.py load/compress）、Infrastructure（sqlite_store.py 持久化）、Domain（context.py 压缩结果）三层。

教训：上下文消息需要动态计算的加载，持久化层必须标注好每条消息的压缩状态。加 is_summarized 字段标记"已被摘要吸收的原始消息"，压缩成功后 mark_messages_summarized(middle_ids)，load 时 WHERE is_summarized=0 过滤。这样 load 拿到的就是 [head, tail, summary, new_msgs]（middle 已过滤），_filter_to_latest_summary 只需处理旧摘要去重。涉及"持久化形态变更"的改动必须有跨轮加载的回归测试，断言 middle 被标记、load 后 working_messages 不含 middle 且保留 head/tail。

来源：bug fix 260711 head 3 被遗弃 -> 260711 is_summarized 标注

### P010: uvicorn 0.30+ 默认 LOGGING_CONFIG 不配置 root logger，应用 INFO 日志会静默

现象：观测页验收 3.1 失败——发送对话后服务日志只出现 uvicorn access log（`INFO: 192.168.65.1:xxx - "POST /v1/chat/completions HTTP/1.1" 200 OK`），完全没有 `API call model=... provider=... in=... out=... total=... latency=...ms` 行。但 usage_records 表有数据、sessions 表 api_call_count 已累加，代码逻辑本身正确。

根因：uvicorn 0.30+ 默认 `LOGGING_CONFIG` 移除了 root logger（`""`）的配置项，只配置 `uvicorn` / `uvicorn.access` 两个独立 logger。应用层 `logger = logging.getLogger("app.application.agent_graph")` 创建后，root logger 无 handler、effective level 回落到 WARNING，`logger.info()` 完全静默。uvicorn.access logger 单独配置了 handler + level=INFO，所以 access log 仍可见，造成"只有 access log 没有 app log"的假象，容易误判为代码逻辑 bug。诊断时容器内 `python -c "import logging; print(logging.getLogger().handlers, logging.getLogger().level)"` 返回 `[] WARNING` 即可确认。

教训：升级 uvicorn 主版本后必须验证应用 logger 可见性。uvicorn 0.30+ 移除了 root logger 配置，HTTP 应用工厂必须显式 `logging.basicConfig(level=logging.INFO, format=...)`（幂等，root logger 已有 handler 时不覆盖），但不能在共享装配模块 import 时配置：CLI/TUI 也会导入 `app.main` 复用 `build_application_services()`，import 副作用会把插件注册、启动扫描等 INFO 日志泄漏到终端 UI。诊断"日志缺失/多余"类问题先按 HTTP、CLI、ACP 入口分别验证 root logger 的 handlers 与 effective level，再检查业务日志。还要避免在多层输出重复日志——call_llm 和 UsageService.record_call 都输出 "API call" 时，前者用原始 usage dict、后者用归一化后的 CanonicalUsage，Anthropic usage 无 `total_tokens` 字段导致前者 `total=0`，重复日志不仅冗余还会暴露归一化不一致的 bug。

来源：bug fix 260712 观测 3.1 API call 日志缺失

### P011: 面向用户/LLM/调试的 JSON 序列化必须 ensure_ascii=False，否则中文变 \uXXXX 字面

现象：Dashboard 对话页"工具调用调试信息"中，工具返回的中文显示为 \uXXXX 转义字面（如 查看天气），看不懂。

根因：tool 消息 content 经双层 json.dumps 产生：工具执行器（skill_service 等）用 `content=json.dumps(payload)`（默认 ensure_ascii=True）返回字符串型 content，agent_graph.py 再 `json.dumps(result_payload)`（默认 ensure_ascii=True）包一层存为 tool message content。前端 chat.js formatDebugJson 对该字符串只 JSON.parse 一次，只能解开外层；内层字符串里的 \uXXXX 字面无法还原，JSON.stringify 后显示字面转义。content 为 dict 的工具经前端单次 parse 可还原，仅字符串型 content 双层编码触发。根因跨 Interfaces（chat.js formatDebugJson）和 Application（agent_graph/skill_service）层。

教训：面向用户/LLM/调试输出的 JSON 序列化统一用 ensure_ascii=False，保证中文原文可读；多层 json.dumps 嵌套时前端单次 JSON.parse 只解一层，内层字符串里的 \uXXXX 字面无法还原，修复需同步改汇聚点（agent_graph 的 tool message content 序列化）和各字符串型 content 生成点（工具执行器）。审计日志等需字节级哈希稳定的场景才用 ensure_ascii=True。相关：P002 tool message content 持久化形态。

来源：bug fix 260716 工具调用调试信息中文被编码

### P012: Dashboard 是跨源调试 UI，ingress source 校验不应阻断跨源会话续发

现象：在 Dashboard Chat 上选中飞书类型的会话发消息，返回 409 `dashboard_session_scope_mismatch`，无法续发；8649dc4 前走 `/v1/chat/completions` 时可正常发送。

根因：commit 8649dc4（Policy领域自治，spec-260714）给 Dashboard 专用 `/chat/completions` 路由加了 `SessionBootstrapReader.describe(x_session_id, expected_source="dashboard")` 强校验，飞书会话 source=feishu != dashboard 触发 `SessionScopeMismatchError` 返回 409。同时 chat.js 从 `/v1/chat/completions` 迁到 `/chat/completions`，`/v1` 也加了 `expected_source="api"`，两条入口都被作用域校验封死。但 Dashboard 会话列表 `/chat/sessions` 展示所有来源会话，operator 期望能续发任意会话进行调试，作用域强校验与 Dashboard 的跨源调试定位冲突。根因跨 Interfaces（dashboard.py）和 Application（session_bootstrap.py）层，叠加一个 spec 设计决策。

教训：Dashboard 是 operator 跨源调试 UI（会话列表展示全部来源会话），其 chat 入口不应按 ingress source 强校验会话作用域，应用 `describe_unchecked(provisional_source=...)` 仅保留"会话必须已存在"校验。`describe(expected_source)` 适用于"ingress 与会话来源必须一致"的对外协议入口（如 `/v1/chat/completions` 限 api），`describe_unchecked` 适用于"接口已自行校验所有权、需跨源续发"的运维/调试入口（Dashboard、Gateway、Schedule）。IngressFacts.source 记录请求实际入口（dashboard），descriptor.source 记录会话原始来源（feishu），两者分离流入 PolicyProfileFacts，当前 system scope provider 忽略 source 不影响策略；`create_session` 用 INSERT OR IGNORE，续发不会覆盖既有会话 source。改动 ingress 作用域校验前必须检查会话列表是否跨源展示，避免"看得到选不了"。相关：spec-260714 第 350 行 Dashboard-scope 决策已被本修复反转。

来源：bug fix 260716 Dashboard 无法给飞书会话发消息

### P013: 外部临时资源（OSS 签名 URL）用于本地展示前必须持久化，不能假定 URL 永久可用

现象：photo-upload 拍照上传的图片，在飞书 IM 可正常预览，但在 Dashboard Chat 框先显示、约 1 小时后变成裂图。

根因：photo-upload Skill（宿主脚本）上传图片到阿里云 OSS 后返回 STS 签名 URL，`URL_LIFETIME_SECONDS=3600`（1 小时过期）。host_terminal_tool_executor 把该签名 URL 作为 `signed_url` 返回给 LLM，LLM 按 Skill 指令输出 `![照片](签名URL)`，该回复被原样存入会话消息并投递飞书。飞书投递链路 `send_markdown_reply` 会在投递瞬间把图片**下载并重传为飞书永久 image_key**，故飞书侧永久可预览；但 Dashboard Chat 直存原始签名 URL，超过 1 小时后 `<img>` 请求返回 403、变裂图。根因跨 4 层：宿主 Skill（photo-upload.py）-> Application（host_terminal_tool_executor 返回 signed_url）-> Infrastructure（消息存储原始 URL）-> Interfaces（Dashboard 直渲染原始 URL）。飞书与 Dashboard 对同一 URL 的"是否重传持久化"处理不对称，是 bug 根源。

教训：外部临时资源（签名 URL、临时 token、短链接）在用于本地展示前必须持久化，不能假定 URL 永久可用。不同渠道对同一资源可能做不同处理（飞书重传为永久 image_key，Dashboard 直存原始 URL），跨渠道展示一致性需在"资源进入会话消息"这一汇聚点统一持久化，而非依赖各渠道各自处理。本次在 host_terminal 工具成功时（URL 仍 fresh）下载图片落地 `LocalImageStore`，返回永久 serve URL 替换 `signed_url`，飞书投递和 Dashboard 展示都用该永久 URL。相关：D028 非默认部署下 base_url 限制。

来源：bug fix 260717 Chat 框飞书可预览图片过期裂图

### P014: Application service 返回类型契约变更必须同步迁移所有 Interface 消费方（CLI + HTTP routes）

现象：终端执行 `n-agent task ls` 直接报 `'TaskListPage' object is not iterable`，命令不可用。

根因：commit 71772ba（任务入口）把 `TaskService.list_tasks` 返回类型从可迭代的 `tuple[Task,...]` 改为分页包装 `TaskListPage(items, next_cursor)`。HTTP 路由 `task_routes.py` 全部正确迁移为 `page = await task_service.list_tasks(...)` 后访问 `page.items`/`page.next_cursor`，但 CLI `app/interfaces/cli/commands/task.py::_cmd_list` 仍 `for t in tasks` 直接迭代 page 对象，`TaskListPage` 未实现 `__iter__` 即报错。根因跨 domain（task.py 定义 TaskListPage）、application（task_service.py 返回 page）、interfaces（cli 漏迁 / http 已迁）三层。CLI 侧无 `task list` 回归测试，迁移时漏改未被发现。

教训：Application service 方法的返回类型是 CLI 与 HTTP routes 共享的契约（见模式十九 _load_xxx_service indirection），改返回类型（尤其可迭代对象 -> 包装对象，如 list/tuple -> Page/Result wrapper）时必须 grep 全部消费方同步迁移到新字段（`.items`/`.data`/`.result`），并给每个 Interface 消费方补一条回归测试（CLI 用 monkeypatch `_load_xxx_service` 返回 Fake，断言 rc==0 且渲染含期望 id）。CLI 子命令测试覆盖不全时，契约变更最易在 CLI 侧漏迁。相关：P006 冗余字段迁移必须覆盖所有读取路径。

来源：bug fix 260719 n-agent task ls 报 TaskListPage not iterable

### P015: Dashboard 前端必须按后端路由实际响应 shape 消费，并补 Node 行为夹具防契约漂移

现象：`n-agent task ls` 能看到 2 个任务（triage 状态），但 Dashboard 任务看板一列卡片都不显示。

根因：后端 `/chat/tasks/board` 返回 `columns` 为对象数组 `[{status, cards, total}, ...]`、`archived` 为布尔标志（`task_routes.py`，且有 `test_task_routes.py` 断言此数组 shape）；但前端 `tasks.js` 把 `state.board.columns` 当作以 status 为键的 dict 取（`columns[col.key]`），数组按字符串索引恒为 `undefined`，导致每列 `items=[]` 不渲染卡片；同时 `state.board.archived` 被当作卡片数组（实为布尔）取 `.length`，archived 开关也只调 `renderBoard()` 不带 `?archived=true` 重拉。前后端 shape 不匹配，且 `tasks.js` 无任何前端行为测试，靠人工验收才发现。根因跨 interfaces 层 3 文件（task_routes.py / tasks.js / management-api.js）。

教训：Dashboard 前端 JS 消费 HTTP 路由时，必须严格按路由实际响应 shape（数组/dict、字段名）解析，不能凭前端臆想的 shape 取值；后端 route 有 Python 合同测试但前端无对应消费测试时，shape 漂移只在浏览器暴露。新增/改动 Dashboard 前端模块时必须补一个无依赖 Node 行为夹具（vm + 最小 DOM mock + 返回真实后端 shape 的 mock api，仿 `security_frontend_harness.js` / `tasks_frontend_harness.js`），断言关键渲染分支（卡片数、列数、开关重拉参数）。archived/toggle 类开关必须走"重拉带查询参数"而非仅本地重渲染。相关：P014 接口消费方契约迁移。

来源：bug fix 260719 Dashboard 任务看板不显示任务

### P016: managed CONFIRM 工具对 unattended worker 有"暴露+执行"双闸门，两闸都依赖 permitted_managed_tools

现象：Task worker 执行任务时，系统提示让它用 task_complete/task_heartbeat/task_show 等 task 工具提交产物，但 worker 会话里根本没有这些工具，worker 只能放弃并把"无法完成"当结果，任务被标记 done（consecutive_failures=0）。

根因：task 工具是 `managed=True, risk_level=CONFIRM, toolset="task"`，TaskAgentExecutor 已把 7 个工具名写入 `trusted_metadata["permitted_managed_tools"]`，但 worker 实际看不到也调不了，因为两道闸门都断了：(1) 暴露闸 `ToolPolicy.can_expose` 在 `SAFE_ONLY`（unattended 模式自动启用）下只放行 SAFE 工具，CONFIRM managed 工具被隐藏，LLM 拿不到 schema；(2) `ChatCompletionService._compute_permitted_managed_tools` 对 `mode != "realtime"` 直接返回空集，把 executor 声明的 permitted_managed_tools 丢弃，`context.permitted_managed_tools` 为空，执行闸 `evaluate_execution` 也放行不了。两闸都依赖 `permitted_managed_tools`，缺一不可。根因跨 domain（tool_policy）、application（chat_service/tool_service）、executor（task_agent_executor）。无 worker 工具面端到端测试，靠人工跑任务才发现。

教训：managed CONFIRM 工具对 unattended worker 有双闸门--暴露闸（can_expose，LLM 是否看到 schema）与执行闸（evaluate_execution，调用是否 ALLOW），两闸都读 `context.permitted_managed_tools`。给 unattended worker 增加_managed 工具时必须同时：(a) executor 把工具名写入 permitted_managed_tools（已有）；(b) `_compute_permitted_managed_tools` 对 unattended 荣誉 executor 声明（不能一律返回空）；(c) `can_expose` 在 SAFE_ONLY 下对 `definition.managed and name in permitted_managed_tools` 放行（managed 是服务端声明、无需交互审批，不违背"unattended 无审批通道"原则，区别于普通 CONFIRM）。改动任一闸门必须配三处单测：can_expose 单元、_compute 传播、list_openai_tools 端到端暴露。相关：P017 trusted_claims 镜像。

来源：bug fix 260719 task worker 看不到 task 工具

### P017: executor 写入 trusted_metadata 的子字典必须镜像进 IngressFacts.trusted_claims

现象：P016 修复后 worker 能看到 task 工具了，但调用 task_show/task_complete 时被拒 `trusted_task_context_missing`，worker 无法读取任务上下文、无法提交结果。

根因：TaskAgentExecutor 把 worker 身份（task_id/run_id/claim_lock/write_origin）组装成 `task` 子字典放入 `trusted_metadata["task"]`，但 `IngressFacts.trusted_claims` 只放了顶级字段（task_id/claim_lock 等），没放 `task` 子字典。生产装配了 `policy_snapshot_factory`，ChatCompletionService 在 `_build_policy_snapshot` 用 `request.ingress_facts.trusted_claims` 构造 snapshot，随后 `trusted_metadata = dict(snapshot.run_context.trusted_claims)` 整体替换 trusted_metadata（chat_service.py:169）--只放在 trusted_metadata 的 `task` 子字典被丢弃，`ToolExecutionContext.trusted_metadata["task"]` 为空，`TaskManagementToolExecutor._origin_from_trusted` 读不到返回 None，工具报 `trusted_task_context_missing`。根因跨 application（chat_service policy snapshot 路径）与 executor（trusted_claims 构造）。

教训：服务端 executor 写入 `trusted_metadata` 的每个键（尤其子字典如 `task`）必须同时镜像进 `IngressFacts.trusted_claims`。原因：有 policy_snapshot_factory 时，ChatCompletionService 用 snapshot.run_context.trusted_claims（源自 IngressFacts.trusted_claims）整体替换 trusted_metadata，trusted_metadata-only 的键会被丢。trusted_claims 是"服务端声明经 snapshot 透传"的权威通道，trusted_metadata 在 snapshot 路径下只是初始值。诊断 managed 工具报 `trusted_*_missing` 时，先检查对应子字典是否同时在 ingress_facts.trusted_claims，而非只看 trusted_metadata。相关：P016 双闸门、模式十二 trusted_claims 镜像陷阱。

来源：bug fix 260719 task worker 调 task 工具报 trusted_task_context_missing

### P018: 状态机扁平化/去概念时必须全栈同步清理，E2E 旧状态断言也要改

现象：Task 状态机从 9 状态扁平化为 Manus 7 状态、移除 assignee/依赖图/swarm 时，逐层改 domain enum/field/policy/registry schema/service/run_service/executor/tools/routes/CLI/前端，但 test fixture（test_task_management_tools 引用 BlockKind、test_task_outbound_delivery 引用 TaskStatus.DONE）与 E2E 脚本（task.sh 断言 `"status": "triage"`）未同步，导致 pytest collection ImportError + E2E FAIL。同类复发（260923）：docker/restart.sh 新增 host/terminal-host.py 前置调用（消费 `docker compose config --format json`），test_restart_script.py 与 test_config_bundle_scripts.py 的 fake docker 桩未实现该子命令，桩返回空 stdout 使桩侧 json.loads 报 "Expecting value"，9 个脚本测试全红；docker-compose.yml.example 增加 browser 服务后 test_docker_compose_config.py 的拓扑断言（services/networks/depends_on）也未同步。

根因：状态值/字段/枚举是跨层契约，移除一个枚举值（如 BlockKind/DONE/TRIAGE）会连带所有引用它的测试 fixture 与 E2E 断言。测试与 E2E 脚本也是契约消费方，常被遗漏。

教训：状态机/领域概念扁平化或移除时，全栈清单必须包含：domain(enum+field+VO+port) -> policy -> infrastructure(schema+迁移+方法) -> application(service/run_service/executor/tools) -> interfaces(routes+CLI+前端) -> tests(fixture+断言) -> E2E 脚本(状态断言) -> knowledge(02-architecture/22-file-map/04-data-boundaries)。诊断 collection ImportError 或 E2E 断言 FAIL 时，先 grep 旧枚举值/字段名定位遗漏点。相关：P015 契约漂移、模式十九 CLI/HTTP 契约。

来源：feature 260719 task-flow-simplify（Manus 7 状态扁平化）

### P019: 新增会话来源时 session_id 必须是"前缀+完整 UUID"，禁止"前缀+业务 id"

现象：Task worker 的 execution_session_id 用 `f"task-{task.id}"`，而 task.id = `t_{uuid4().hex[:16]}`（带 `t_` 前缀、截断 16 hex 非完整 UUID），产出 `task-t_ef55165d8f52472c`。用户在会话列表看到该 id 指出不符合规范。双重违规模式十六：后缀非完整 UUID（16 hex + `t_`），且出现 `task-t_` 双前缀。同时模式十六表漏列 task 来源（SessionSource.TASK 枚举存在、知识库表无），枚举与知识脱节。

根因：新增 SessionSource.TASK（第 10 个来源）时，executor 为"同 task 跨 run 稳定复用 execution session、无需持久化"而用 `task-{task.id}` 派生，但 task.id 是业务 id（`t_` 前缀 + 截断 hex），不是 UUID，直接拼接违反模式十六"前缀+UUID"规则。根因跨 Application（task_agent_executor.py）+ Domain（session.py 枚举）+ 知识（05-key-patterns.md 模式十六表），叠加"为稳定性牺牲合规"的设计取舍错误。属 SessionID 命名反复犯错（见 memory feedback-apply-conventions-not-just-quote）。

教训：新增会话来源时三点必须同时做到：① session_id 严格 `{source}-{完整 UUID}`（模式十六），禁止 `{source}-{业务 id}`--业务 id 常自带前缀/非 UUID（如 `t_`/截断 hex），拼接会双前缀且后缀非 UUID；② 需要跨 run 稳定又不想持久化时，用 `uuid5(namespace, business_id)`（str 形式带连字符，与 `schedule-{uuid4()}`/`curator-{uuid4()}` 一致）从业务 id 确定性派生完整 UUID（同 id->同 UUID，stable），而非直接嵌业务 id；③ SessionSource 枚举与模式十六表必须同步更新（新增来源两处都加），避免枚举/知识脱节。UUID 必须用 str 带连字符形式（8-4-4-4-12，如 `d8701f7f-28f9-4875-94c1-20c2f28cc66e`），禁止 `.hex` 无连字符形式--所有既有来源（dashboard/schedule/curator）都是 `f"prefix-{uuid4()}"`（f-string 直接用 uuid 对象走 `__str__`），不用 `.hex`。修 session_id/source/naming 时必须把规则应用到实际 id 生成代码，不能边引用模式十六边 legitimatize 不合规代码。相关：模式十六、P015 契约漂移。

来源：fix 260720 task worker execution_session_id 合规（用户指出 `task-t_...` 不符规范）

### P020: Task worker 无 task_complete intent 时不可默认 COMPLETED，limit/error finish_reason 必须 FAILED

现象：任务 t_acfc2d6e33bf4ccc 预算耗尽（BUDGET_EXHAUSTED），run summary="已达到用量上限，请稍后重试或联系管理员。"，但任务被标 SUCCEEDED。看板显示 succeeded，Chat 框显示"已完成 | 已达到用量上限"，最终结果不一致。worker 实际未调用 task_complete（预算耗尽直接 finalize），却被误判成功完成。

根因：TaskAgentExecutor._build_result_from_chat 在无 intent event（complete_requested/change_proposed）时默认 COMPLETED。但 BUDGET_EXHAUSTED 在 agent_graph.finalize 设 finish_reason="length"（_END_REASON_TO_FINISH_REASON 映射，与 ITERATION_LIMIT 同）、不设 state.error；chat_service 据此返回 finish_reason="length"（非 "error"）。executor 只检查 `finish_reason == "error"` -> FAILED，"length" 漏网 -> 默认 COMPLETED -> SUCCEEDED。根因跨 task_agent_executor.py（默认 COMPLETED）+ agent_graph.py（BUDGET_EXHAUSTED 映射 length、不设 error）+ chat_service.py（finish_reason 传递），executor 与 agent-loop 的 finish_reason 语义脱节。注意：不能改 BUDGET_EXHAUSTED 映射为 "error"--openai_compatible.py 对 finish_reason=="error" 返回 HTTP error body（非消息体），会破坏正常 Chat UX 且 test_llm_policy_integration 断言 "length"。

教训：Task worker 完成判定必须以"worker 是否显式调用 task_complete（intent event）"为准；无 intent 时按 finish_reason 兜底：`error`/`length`（BUDGET_EXHAUSTED/ITERATION_LIMIT）-> FAILED（worker 未完成），`stop` -> COMPLETED（worker 给出最终答案）。禁止无 intent 一律默认 COMPLETED--任何 limit/error 都会被误标成功。修复优先在消费侧（executor）按 finish_reason 分流，不要改 agent-loop 的 EndReason->finish_reason 映射（该映射服务于正常 Chat 的 OpenAI 兼容编码与 UX，改它会破坏 openai_compatible error body 合同）。相关：P018 状态机全栈同步、模式十六。

来源：fix 260720 task t_acfc2d6e33bf4ccc 预算耗尽被误标 SUCCEEDED（用户指出看板/Chat 最终结果不一致）

### P021: goal_mode 必须把 judge 反馈喂回 worker 并在连续否决时早退，不能无脑跑到 max_turns

现象：任务 t_97d317e953b64edc（goal_mode）worker 连续 10 轮都调 task_complete（自认完成）、judge 连续 10 轮判 not achieved，goal_loop 无早退、耗满 goal_max_turns=10 才判 FAILED。用户质疑"明确失败后未标记错误结束、继续耗尽 10 轮"是否符合预期。

根因：`TaskAgentExecutor.run_goal_loop` 的 "Not achieved" 分支无条件 continue 到 max_turns，且未把 judge reason 喂回 worker--worker 每 turn 重复同一失败做法（task_show 读不到 judge 反馈），judge 持续否决，直到 max_turns。跨 task_agent_executor.py（goal_loop 无早退 + 无反馈）+ task_service.py（build_worker_context 进度段未含 judge 反馈）。对齐 Hermes Ralph loop（goals.py）：judge 每轮判、未达成则把反馈喂给下一轮 worker（continuation prompt）、worker 被指示"受阻则停"；turn budget 是兜底。N-Agent 后台任务无用户介入，额外需早退。

教训：goal_mode 多轮判定必须做到两点：① judge 否决后把 reason 持久化为事件（goal_judge_feedback）并经 build_worker_context 进度段透传给下一轮 worker（对齐 Hermes continuation prompt），使 worker 能 adapt 或主动 task_propose_change/task_cancel；② 连续 N 次（GOAL_MAX_CONSECUTIVE_REJECTIONS=2）judge 否决即"明确失败"早退 FAILED，不耗尽 max_turns--max_turns 仅作 max_turns < 阈值时的兜底。禁止"无反馈 + 无早退"的空转循环。相关：P018 状态机全栈同步、P020 worker 完成判定。

来源：fix 260720 task t_97d317e953b64edc goal_mode 耗尽 10 轮才判失败（用户指出明确失败后应早退）


### P022: Task 失败必须区分用户取消/worker 快速失败/系统失败三态，worker 不得用 task_cancel 表达快速失败

现象：任务 t_a742046a521d46eb（"无法用 execute_code 则直接失败"），worker 发现 execute_code 不可用，调 task_cancel 试图"快速失败"，run summary 自称"moved to the CANCELLED terminal state"，但 task.status 实际为 succeeded（run outcome=completed）。worker 摘要"Failed (cancelled)"与状态机 SUCCEEDED 矛盾，本该失败的任务落成成功。

根因：worker 工具集原本含 task_cancel，TASK_GUIDANCE 指示"无法继续时调 task_cancel"。但 task_cancel 不是 terminal intent（_build_result_from_chat 只识别 complete_requested/change_proposed，无 cancel/fail intent）-> 默认 COMPLETED；且 task_cancel->cancel_task->run_service.terminate->dispatcher.cancel(worker_token) 是 worker 自取消自己的 asyncio task，与 worker 正常 COMPLETED 终结 CAS 竞态，COMPLETED 先赢 -> SUCCEEDED。根因跨 task_tools.py（worker 工具集含 cancel）+ task_agent_executor.py（无 fail intent 检测、默认 COMPLETED）+ task_run_service.py（task_cancel 走 terminate 自取消竞态）+ task_service.py（无 fail 方法）+ task_management.py（_handle_cancel 分发）。语义混淆：把 worker 判定快速失败（应 FAILED）与用户取消（CANCELLED）混用 task_cancel。

教训：Task 终态失败必须三态分离：(1) 取消=用户明确指令 only（/task cancel/按钮 -> TERMINATED -> CANCELLED），worker 不得触发；(2) worker 快速失败=worker 判定无法继续、确定性放弃（必需工具不可用/指令禁止兜底）-> 用独立 task_fail intent（写 fail_requested 事件 -> ABORTED -> FAILED 绕过断路器不重试）；(3) 系统失败=crash/timeout/spawn 非确定性 -> FAILED 走断路器（可重试）。worker 工具集不得含 task_cancel；worker 无法继续必须调 task_fail。worker 主动失败（ABORTED）必须绕过断路器直接 FAILED（区别于可重试的系统 FAILED），否则确定性失败被反复重试。terminal intent 检测（_read_latest_intent）必须覆盖 complete_requested/change_proposed/fail_requested 三种。相关：P020 无 intent 默认 COMPLETED、P018 状态机全栈同步、模式二十八。

来源：fix 260720 task t_a742046a521d46eb worker 快速失败误用 task_cancel 致 run COMPLETED->SUCCEEDED（用户明确"取消只指用户指令，worker 快速失败不是取消"）

### P023: LLM Provider 黑名单滞后致内部 key 透传 SDK，定时任务/unattended worker 整体失败

现象：定时任务 sched-a406eae127164f3a970f63dbfab24c5d 执行报错 `AsyncCompletions.create() got an unexpected keyword argument '_policy_snapshot'`，任务无法完成。

根因：`ChatCompletionService.complete` 在 `policy_snapshot_factory` 可用时把 `RunPolicySnapshot` 实例写入 `options["_policy_snapshot"]`（[chat_service.py:190-191]）。该 options 经 `AgentGraphRunner.run` -> `state.run_options` -> `call_llm` 透传到 `OpenAICompatibleProvider.chat`。OpenAI provider 用黑名单 `_INTERNAL_OPTION_KEYS` 过滤内部 key（`_provider_options`），但该集合**漏了 `_policy_snapshot`**（agent_graph 的同名集合有、注释明示"Mirrors the filter in OpenAICompatibleProvider"但镜像失同步），导致 `_policy_snapshot` 经 `**kwargs` 透传给 `client.chat.completions.create()`，SDK 以 unexpected keyword argument 拒绝。同类滞后还漏了 `force_compress`（会话式压缩时置入）与 `max_iterations`（TaskAgentExecutor 传 `options={"max_iterations":20}`）。Anthropic provider 因用白名单 `_ALLOWED_OPTION_KEYS` 天然屏蔽，不受影响，故仅 OpenAI 路径报错。根因跨 chat_service.py（写入内部 key）+ agent_graph.py（权威黑名单，仅用于 usage gen_params 计算，不阻断 provider 调用）+ openai_compatible.py（黑名单滞后）三文件、跨 Application/Infrastructure 分层。

教训：`options` 字典同时承载 generation param 与内部控制 key，Provider 调 SDK 前必须剥离内部 key。`_INTERNAL_OPTION_KEYS` 有三处定义（agent_graph / openai_compatible / anthropic），agent_graph 集合是权威源，新增内部 key 时三处一并更新（Anthropic 白名单无需动）。治理结构脆弱点：agent_graph 的过滤只管 usage 记录、不阻断 provider 调用，故 agent_graph 有该 key 而 OpenAI provider 漏该 key 时不会在任何单测里暴露（除非专门断言 SDK kwargs）。修复=同步黑名单覆盖 `_policy_snapshot`/`force_compress`/`max_iterations`，并补 `test_provider_strips_policy_snapshot_and_internal_control_keys` 断言。长期改进：OpenAI provider 对齐 Anthropic 切白名单，根除黑名单滞后类问题。相关：模式三十三 options 过滤契约、模式五 LLM Adapter。

来源：fix 260726 定时任务 sched-a406eae127164f3a970f63dbfab24c5d 报错 unexpected keyword argument '_policy_snapshot'

### P024: Dashboard Chat 进程消息过滤范围过宽，误隐藏定时任务投递记录

现象：用户在 Dashboard Chat 查看定时任务会话，看不到投递记录（定时任务执行后投递到飞书的内容）。DB 与 `/chat/scheduled-tasks/{id}/executions` API 均有 delivery_status=success 记录，schedule 会话内 assistant 消息（"定点报时：..."，source=schedule）也正常落库，但前端不渲染。

根因：提交 5a43346（"任务: Chat交互支持自然语言-迭代"）为修复 task worker CoT 泄露（"The task requires querying weather..." 作为普通 assistant 气泡显示），在 `chat.js shouldRenderMessage` 增加过滤：`if (message.role === 'assistant' && PROCESS_SOURCES.has(message.source)) return false;`，PROCESS_SOURCES={task,schedule,curator}。该过滤把 schedule 的 assistant 消息一并隐藏，但 schedule 与 task/curator 语义不同：task 经 `ui.task_lifecycle`/`ui.task_result` 卡片对外（assistant 推理是内部 CoT，隐藏合理），curator 为内部维护，而 schedule 没有独立卡片机制--其 assistant 消息就是投递记录本身（`ScheduledAgentExecutor` 把 chat_service 的 assistant 输出作为 `result.output` 投递并落库）。根因跨 chat.js（前端过滤范围过宽）+ chat_service.py（`_PROCESS_MESSAGE_SOURCES` 标记 source=schedule）+ scheduled_agent_executor.py（assistant 输出即投递内容）。过滤按"来源类型"一刀切，未区分"有无独立对外卡片机制"。

教训：Dashboard Chat 隐藏进程来源 assistant 消息时，必须区分"worker 内部 CoT（有独立卡片对外，隐藏）"与"投递记录本身（无独立卡片，必须可见）"。task/curator 隐藏，schedule 可见（空内容由 hasVisibleContent 兜底隐藏中间步）。修改 shouldRenderMessage 的来源过滤范围时，必须同步检查 schedule 的投递可见性--schedule 的 assistant 消息是定时任务对用户/飞书的唯一输出凭证。修复=过滤条件加 `&& message.source !== 'schedule'`，并更新 chat_frontend_harness 断言 schedule 投递记录可见。相关：模式十六 task/schedule/curator 来源、模式三十三（无直接关联，同属进程消息处理）。

来源：fix 260726 Dashboard Chat 看不到定时任务投递记录（用户反馈）

### P025: 查询过滤条件必须有对应写入路径，字段不可跨语义混用

现象：对话右侧边栏制品面板对任务执行会话（如 task-{uuid5}）始终显示"暂无关联制品"，而任务实际产出了 TaskArtifact。同时 publish 流程把错误的 session_id 传给 InformationFlow。

根因：制品面板查询 `GET /chat/artifacts?source_kind=session&source_context_ref={会话ID}`，但任务制品注册时存的是 `source_kind=task_artifact` + `source_context_ref=任务ID`，AND 过滤两维全不匹配；且 `source_kind=session` 这个枚举值全仓无任何创建路径（手动创建硬编码 MANUAL，任务路径用 task_attachment/task_artifact），查询永远命中空集。深层根因是 `source_context_ref` 字段被跨语义混用：注册端写 task_id（provenance），消费端（面板查询、publish 的 InformationFlow.release session_id）却按会话ID理解。根因跨 artifact_service.py（注册写 task_id、publish 当 session_id 用）+ sqlite_artifact_registry.py（AND 过滤）+ chat.js（面板查询）+ artifact_routes.py（接口）+ task_session.py（会话派生）。

教训：新增查询过滤条件前必须确认存在对应的写入路径（grep 枚举值的创建点），无写入路径的过滤等于查空集且无报错，极易误判为"数据缺失"。一个字段不可同时承载 provenance（来源）和 display-key（展示关联）两种语义，consumers 会按各自需要解读导致错配；展示/会话维度应单独建字段（本例新增 source_session_id）与 provenance 字段分离。跨层（Application/Infrastructure/Interfaces）字段语义一致性必须由领域模型的 to_public_view 与端口签名共同守护。修复=注册时经 task_session_resolver 解析 task_execution_session_id 写入 source_session_id，面板改按 source_session_id 查询，存量数据 backfill_session_ids 回填，publish 改取 source_session_id。相关：模式二十二 write-through 注册与 source_session_id 会话关联、模式二十三面板查询。

来源：fix 260804 制品信息展示不对（会话 task-d1d97cd7、任务 e2e-art-...）

### P026: LLM 工具调用参数的空值表示非确定性，无值守任务需在执行器输入边界防御式归一化

现象：每日 10:00 的拍照上传定时任务（无值守 unattended）连续多日成功后，08-04 起两次运行（含一次手动重试）"成功返回"但内容是 `host_terminal` 返回 `host_arguments_invalid` 的道歉，未产出 signed_url，照片未投递。

根因：LLM 调用 `host_terminal` 时把空 argv 表达成 `args: ""`（空字符串）而非 `args: []`（空数组）。`host_terminal_arguments_allowed`（Domain，host_terminal_policy.py）用 `isinstance(args, (list, tuple))` 校验 argv 准入，空字符串不通过 -> `_validate_shape` 返回 `host_arguments_invalid`，Bridge 未被调用。DB tool_calls 证实：成功调用 `args: []`，08-04 失败调用 `args: ""`。根因跨 host_terminal_tool_executor.py（Application 校验）+ host_terminal_policy.py（Domain argv 准入）+ host_terminal_capability.py（Application photo 能力检测，`is_photo_capability_request` 用 `args == []` 严格匹配）+ tool_service.py（Application signed_url 保留，也读 `is_photo_capability_request`）。LLM 输出非确定性，无值守任务无人工干预容错，单次漂移即导致每日任务失败；08-03 及之前模型恰好输出 `[]`，08-04 起漂移为 `""`。

教训：LLM 工具调用参数的"空值表示"存在非确定性（空数组可能被表达成空字符串 `""` 或 `null`），无值守/定时任务对此尤为敏感（无人工干预容错，单次漂移即每日失败）。需在工具执行器 Application 输入边界对语义等价的空表示做防御式归一化（`""`/`null` -> `[]`）；归一化必须覆盖全部消费该字段的点（校验 `_validate_shape`、目标 `HostSkillScriptTarget` 构造、能力检测 `is_photo_capability_request` 在 executor 与 tool_service 两处、审计哈希），否则某消费点仍看到原值导致部分功能（如 photo 结果解析、signed_url 保留）静默失败。归一化仅限空表示，不削弱非空内容的类型/安全校验（非空字符串仍被 `host_terminal_arguments_allowed` 拒绝为 shell 字符串），Policy 白名单仍精确匹配位置参数（`_matches` 校验 `len(rule.positional_args) == len(target.args)`），不绕过授权。Domain 校验函数应保持严格类型契约（只接受 list/tuple），归一化属于 Application 反腐败层职责（把 LLM 的非规范输出翻译为 Domain 期望的规范类型）。相关：P004 入口 null 归一化（同类模式，不同入口）、模式二十四 Host Terminal 双重 Policy、P023 unattended 任务整体失败。

来源：fix 260804 定时任务拍照上传 sched-c6d0e455 返回 host_arguments_invalid（用户反馈）

### P027: 制品 kind/mime 分类必须回退到文件名扩展名，backfill 需覆盖历史数据

现象：会话 dashboard-53f61ffa-21b2-4cbc-b625-f348197bb8da 中 task-output-a.txt、task-output-b.md 制品被标记为 `其它`（OTHER）类型，前端 BINARY_KINDS 含 other 从而无法渲染；同时观感为"制品信息未正确关联"。

根因：task_complete 工具提交的制品 dict 只含 `{name, storage_ref, type}`，无 mime；main.py 注入 `artifact_normalizer=None`；task_run_service 的 `_normalize_artifacts` else 分支把 mime 置为空串；artifact_service.register_from_task_artifact 用 `_kind_from_mime("")` -> OTHER（mime 保持空）。前端 artifacts.js 的 BINARY_KINDS 含 `other`，故无法渲染。根因跨 task_run_service.py（Application 归一化）+ artifact_service.py（Application kind 推断）+ artifacts.js（前端渲染），3 文件 / 2 架构分层（Application + 前端）。"制品未正确关联"与"无法渲染"是同一根因（kind/mime 未从文件名捕获）的两个表现。

教训：制品 kind/mime 分类不能只依赖入参 mime（上游 task_complete 不带 mime、artifact_normalizer 可能未注入），必须回退到文件名扩展名推断（.md->MARKDOWN/.txt->TEXT/.html->HTML/.csv->CSV/.json->JSON 等）；分类错误会同时导致前端 BINARY_KINDS 渲染失败与"制品未关联"观感。新增分类逻辑后必须 backfill 历史数据（启动期 list_artifacts_with_empty_mime 重扫 + _resolve_mime 重推断），否则历史制品仍 OTHER 不可渲染；backfill 须 idempotent 且仅处理空 mime，避免误改已正确分类的制品。相关：P022/P023 backfill 模式、模式十六 write-through 注册、backfill_session_ids 同款 idempotent 游标重扫。

来源：fix 260808 dashboard-53f61ffa 制品 kind/mime 误分类导致无法渲染（用户反馈）

### P028: 单向注册回调必须有反向删除级联，孤儿清理的存活判断不能用 fallback resolver

现象：已删除任务（如 e2e-art-1785716569-85752-att2.txt 所属任务）的制品仍展示在制品工作台列表，期望不展示。

根因：Task 与 Artifact 是两个独立子系统（独立 DB）。注册方向是单向 write-through：TaskService 附件上传 / TaskRunService TaskArtifact 产出经 `artifact_register_callback` 回调 ArtifactService 注册为 Artifact（task -> artifact）。但 TaskService.delete_task 删除任务行（CASCADE 附件/事件）、附件文件、执行会话后，未反向级联清理 artifacts DB，导致 source_context_ref=task_id 的制品残留。叠加 artifacts DB 宿主挂载持久化跨 docker/restart.sh 重启，历史孤儿累积。根因跨 task_service.py（Application delete_task 缺反向回调）+ artifact_service.py（Application 无按 task 清理入口）+ main.py（wiring 未注入删除回调），3 文件 / 2 子系统（Task + Artifact）。

教训：单向注册回调（write-through 注册）必须配对反向删除级联，否则被注册方在源删除后成为孤儿；删除入口 delete_task 须注入 `artifact_delete_callback` best-effort 回调 delete_artifacts_by_source_task（失败 try/except+warning 不阻断主流程，与注册同款 best-effort 旁路语义）。孤儿 backfill 判活不能用 `task_session_resolver`：它对已删除 task 回落确定性 fallback session（非 None），无法区分"不存在"与"已删除"，会误判存活而漏删；须另注入 `task_exists`（task_id -> plain bool）回调。孤儿清理须 fail-safe：task_exists 抛异常时 failed++ 跳过不删（不确定时宁留勿误删）。DB 持久化跨重启的场景，修复须同时覆盖未来（级联）与历史（启动 backfill）两条路径。相关：P027 backfill 模式、模式二十二 write-through 注册 + delete 级联。

来源：fix 260808 已删除任务制品残留制品列表（用户反馈 e2e-art-1785716569-85752-att2.txt）

### P029: 跨层文件名校验必须共享同一规则，ASCII-only allowlist 会拒绝上传层接受的 Unicode 文件名

现象：任务 t_d214a4e52c64494e 的中文附件 `横向-邮箱归属.md`，任务详情页无"制品"链接、附件也不展示在制品工作台列表，疑似不支持中文文件名。

根因：附件上传与制品注册是两个层。TaskService 上传层（Application, task_service.py）用 denylist `_FILENAME_SAFE_RE = ^[^\x00-\x1f/\\<>:"|?*\x7f]+$` 校验文件名，允许 Unicode（中文），stored_name=`{uuid16}_{原文件名}` 保留原文，上传成功、文件落盘。但 register_from_attachment 构造 content_ref=`attachment:{task_id}/{stored_name}` 后调 LocalArtifactContentStore.read（Infrastructure, content_store.py），_parse_ref -> _validate_filename 用 `_FILENAME_RE = ^[A-Za-z0-9._-]+$`（ASCII-only allowlist）校验 stored_name，中文被拒绝抛 ArtifactValidationError，read 在碰到文件系统前就失败、返回 None，制品静默不注册。任务详情页 tasks.js `if (attachment.artifact_id)` 才渲染"制品"链接，注册失败则 artifact_id 缺失、无链接；制品列表也因无 artifact 行而不展示。根因跨 content_store.py（Infrastructure 校验）+ task_service.py（Application 上传校验），2 文件 / 2 架构分层，两层校验规则不一致（一个 denylist 允许 Unicode、一个 allowlist 仅 ASCII）。

教训：跨层文件名/路径校验必须共享同一规则（同 denylist 或同 allowlist），否则上游接受的值下游拒绝、中间静默失败、现象指向"不支持中文"实则校验不一致。LocalArtifactContentStore 的 _FILENAME_RE 应与 TaskService _FILENAME_SAFE_RE 对齐为 denylist（拒绝控制字符/路径分隔符/Windows 保留符，允许 Unicode 字母数字），路径穿越防御由 denylist + exact "."/".." 拒绝 + 嵌套路径 split 检查 + per-component lstat symlink 拒绝共同保证，allowlist 不是穿越防御的必要手段。"无制品链接 + 不展示"是同一根因（注册失败）的两个表现，不要当两个问题查。相关：P027 制品注册失败现象、模式二十二 content_ref 不透明方案 + 文件名校验对齐。

来源：fix 260808 中文附件 横向-邮箱归属.md 未注册为制品（用户反馈任务详情页无制品链接/制品列表不展示）

### P030: Content-Disposition legacy filename 必须 ASCII-only，非 ASCII 文件名用 RFC 5987 filename* 传递

现象：中文附件 `横向-邮箱归属.md` 制品已注册成功（Task 7 修复），制品工作台预览失败，前端提示"加载失败：request_failed"。

根因：artifact 内容/导出响应由 `_safe_content_disposition`（artifact_routes.py）构造 Content-Disposition header，其 legacy `filename="..."` 字段直接放入 sanitized 原文件名，sanitization 只清理 `/\"` 换行等、不处理非 ASCII，中文 `横向-邮箱归属.md` 原样进入 `filename="..."`。Starlette Response.init_headers 对 header value 做 `v.encode("latin-1")`，中文超出 latin-1 范围抛 `UnicodeEncodeError: 'latin-1' codec can't encode characters in position 18-19`，该 `_build_content_response` 调用在路由 try/except 之外、异常未捕获、propagate 到 ASGI -> HTTP 500 裸响应（无 error.code）-> 前端 fallback "request_failed"。同根因在 3 个 HTTP 路由文件重复：artifact_routes._safe_content_disposition（已修复）、task_routes.py 附件下载 inline（`filename="{stored_name}"` stored_name 含中文，同 bug）、published_artifact_routes._sanitize_filename（同 bug 且缺 filename* RFC 5987 fallback）。根因跨 3 文件 / 1 架构分层（HTTP Interface），三份重复的不完整 sanitization 是 bug 温床；修复方式：抽取共享 helper `app/interfaces/http/_content_disposition.py::build_content_disposition`，三个路由统一调用，从结构上消除漂移。

教训：HTTP header value 是 latin-1，Content-Disposition 的 legacy `filename` 参数必须 ASCII-only；非 ASCII 文件名用 RFC 5987 `filename*=UTF-8''<percent-encoded>` 传递真实名，legacy `filename` 回退为 ASCII 占位名（保留扩展名如 `artifact.md` 让旧客户端保留文件类型）。`filename*` 用 `quote(name, safe="")` 全 percent-encode（含 `/` `\`，防 header 注入）。新增 Content-Disposition 构造必须复用共享 helper `build_content_disposition`，禁止再各自实现（已收敛 artifact_routes/task_routes/published_artifact_routes 三处）。`_build_content_response` 之类 header 构造若在路由 try/except 之外，编码异常会变 500 裸响应无 error.code，前端只能 fallback 通用错误，定位需查服务端 traceback。相关：P029 中文文件名（content_ref 校验层）、模式二十二 Content-Disposition ASCII 安全 + 陷阱。

来源：fix 260808 中文制品 横向-邮箱归属.md 预览失败 request_failed（用户反馈）；同根因 task_routes 附件下载 / published_artifact_routes 已通过共享 helper `build_content_disposition` 一并修复

### P031: write-through 投影删除须反向级联删 source of truth 先删，否则启动 backfill 复活投影；级联失败须传播非 best-effort

现象：从制品工作台删除一个 task_attachment 制品后，任务详情页的附件仍存在（未同步删除），用户反馈"这种问题太Low了"。

根因：Task 与 Artifact 双向级联只实现了一半。P028 补齐了 task 删除 -> 制品清理（`artifact_delete_callback` -> delete_artifacts_by_source_task），但制品删除 -> 任务附件清理这一对偶方向缺失：ArtifactService.delete_artifact 注释明确"Does NOT delete source attachment/workspace files"，对 task_attachment 制品只删 artifacts DB 元数据，不删底层 TaskAttachment（tasks DB 记录 + 附件文件）。制品的 content_ref 是 `attachment:` 源引用（非 `item:` owned），_is_owned_ref 为 False，best-effort delete_owned 也跳过，故附件文件/记录原样残留，任务详情页仍展示。更严重：启动期 backfill_attachments 按 task_attachments 表游标重扫幂等注册为 Artifact，残留附件会在下次 docker/restart.sh 重启后把已删制品"复活"回制品列表。根因跨 artifact_service.py（delete_artifact 无反向回调）+ task_service.py（delete_attachment 已存在但未被制品删除调用）+ main.py（wiring 未注入 task_attachment_delete 回调），3 文件 / 2 子系统（Artifact + Task），与 P028 同一 write-through 体系的另一半。

教训：write-through 注册（source -> projection）+ 启动期 backfill（按 source 重扫重建 projection）的组合下，删除 projection 必须反向级联删 source，且 source of truth 须先于 projection metadata 删除——否则 source 残留 + backfill 复活 projection，删除"重启后失效"。这与 P028 方向相反但同体系：P028 是 source(task) 删 -> projection(artifact) 清理（projection 次要，best-effort）；本条是 projection(artifact) 删 -> source(task_attachment) 清理（source 是真相之源，须先删）。级联失败处理两方向不同：source 删失败必须传播异常、不删 projection metadata（best-effort + 继续删 projection 会让 source 残留 + backfill 复活，正是本 bug）；回调返回 False（source 已删，如 P028 级联已先 CASCADE 附件行）时继续删 projection 清理 stale 投影。仅 task_attachment 触发（manual/task_artifact/workspace 不触发，task_artifact 是 worker 产出不归用户管理）。回调注入沿用既有 late-bind 模式（`set_task_attachment_delete_callback`，对齐 `set_task_exists_callback`），ArtifactService 不直接依赖 TaskService（DDD 分层，回调解耦）。相关：P028 单向注册反向级联（task->制品方向）、模式二十二规则 8 制品删除反向级联、规则 6 backfill 复活风险。

来源：fix 260809 制品页删除附件后任务附件未同步删除（用户反馈"太Low了"）

### P032: 前端渲染 bug 必须浏览器实测 getComputedStyle，全局元素规则会经继承卡住特定 class；禁止仅推理 flex 链就下根因结论

现象：制品预览 py/json 最大高度未达预览面板底部，且与 markdown/html/pdf 异构（"这还能异构?!"）。第一次修复把 `.artifacts-shell` 由 `min-height` 改 `height: calc(100vh - 90px)`，推理"flex 高度链内容驱动致 pre 塌缩"，未在浏览器实测就回填知识、报完成。用户复测发现未修复。

根因（真）：styles.css 有一行通用元素规则 `pre { max-height: 320px; ... }`（line 164），作用于所有 `<pre>`。`.artifacts-preview__pre`（line 960）设了 `flex:1; min-height:0` 却未覆盖 `max-height`，故 pre 被全局规则死卡在 320px--无论 shell 用 min-height 还是 height、无论 flex:1 怎么长都超不过 320px。iframe 类（markdown/html/pdf 用 `<iframe>` 不是 `<pre>`，无此上限）能填满，pre 类被卡，遂异构。实测 `getComputedStyle(pre).maxHeight == '320px'`、pre_rect_h=320 而 wrap_rect_h=698。修法仅一行：`.artifacts-preview__pre` 加 `max-height: none` 覆盖全局上限，pre 即 674px 填满。

根因（错，第一次）：误判为 shell min-height/height 致 flex 链内容驱动。实测证伪：shell 改 height 后 pre 仍 320px。

教训：前端渲染/CSS bug 必须用浏览器 `getComputedStyle`/`getBoundingClientRect` 实测计算值再下根因结论，禁止仅推理 flex/盒模型链就修复并回填知识--CSS 特异性与全局元素规则（`pre {}`、`a {}`、`img {}`）会经继承作用于特定 class（当 class 未显式覆盖该属性时），这种"隐性上限"无法靠读 class 规则发现，只能靠 computed style 暴露。项目有浏览器容器（n-agent-browser，playwright + /usr/bin/chromium，可 `docker exec` 跑脚本访问 http://n-agent:8201），渲染 bug 一律走实测。回填知识前必须实测验证修复生效，避免把错误根因写进 knowledge 误导后续。相关：模式二十二规则 9 preview pre max-height 覆盖。

来源：fix 260809 制品预览 py/json 高度不达标、PDF 无法预览（第一次修复错误，用户复测指出未修复）

### P033: LLM 驱动的写工具 E2E 经 /v1/chat/completions 不可行（无 approval_decider，CONFIRM/DANGEROUS 被拒），写工具链路改确定性 HTTP E2E + 工具层单测

现象：计划要求写"五条普通 Chat 自然语言链路 E2E"驱动 artifact_create/update/rollback/publish，经 `/v1/chat/completions` 发自然语言让 LLM 调写工具。实际 LLM 调用写工具后被拒，制品未创建，链路无法成立。

根因：`/v1/chat/completions`（openai_compatible.py）调 `chat_service.complete` 时不注入 `approval_decider`（仅 Dashboard 对话路由经 `dashboard_tool_approval_bridge.create_decider` 注入阻塞式 decider）。agent_graph `_request_tool_approval` 在 decider 为 None 时直接返回 `approval_required`（permission_denied），不阻塞等待--CONFIRM（artifact_create/update/rollback）与 DANGEROUS（artifact_publish）写工具一律被拒。要经 Dashboard 阻塞式审批异步握手（发 NL -> 工具 pending -> POST 审批 -> 继续）才能跑通，但该握手对 E2E 过于脆弱且项目无既有模式。

教训：写工具（CONFIRM/DANGEROUS）的端到端验收不要经 `/v1/chat/completions` 的 LLM 链路（无 decider 必被拒）；改由确定性 HTTP E2E（artifacts.sh 直击 /chat/artifacts* API，含 CAS/Revision/publish 语义）覆盖端点契约 + 工具层单测（test_artifact_tool_executor.py 会话隔离/溯源不可伪造）+ agent_graph 单测（ui.artifact 卡片持久化）覆盖工具层专属行为。LLM 工具选择/guidance 装配由单测（test_main_artifact_wiring/test_prompt_builder）守护。涉及审批门控的写工具 E2E 须先确认调用路由是否注入 approval_decider。

来源：迭代 260809 artifact revision/export，T12 S2 偏离原"自然语言 LLM 链路"改确定性 HTTP 链路

### P034: task_complete 的 workspace: storage_ref 解析到 workspace_root 而非沙箱 cwd，worker 用 open() 写 scratch 会导致制品静默 drop + 任务假成功

现象：Task worker（如 t_d0cb902535d94089）用 execute_code 的 `open()` 在沙箱 cwd（`/scratch/sess-.../call-<uuid>/`）写文件，task_complete 以 `workspace:task3-output.md` 作为 artifacts 的 storage_ref 提交；task_complete 返回 success、任务标记 succeeded 并在 result 声称"submitted it as an artifact"，但 artifacts 表与 task_attachments 表均无该制品记录。

根因：`workspace:{path}` ref 经 LocalArtifactContentStore 解析到 `settings.workspace_root`（容器内 `/workspace`，与 content_store 同根），与 execute_code 沙箱 cwd（ephemeral scratch，每调用独立 `call-<uuid>` 子目录）不同根。worker 用 `open()` 写到 cwd 的文件不在 workspace_root，register_from_task_artifact 的 `content_store.read` 抛 ArtifactContentUnavailableError，回调 catch 后 return None（best-effort，不影响 Task finish 的设计），制品被静默 skip。execute_code 工具描述说"write only to cwd (scratch)"且把 write_file 回调示例只给 web_extract/web_search，prompt 与 task_complete schema 都只说"put a workspace: file ref"，三者都没指出 workspace: ref 必须先用 write_file（回父进程 RPC 写 workspace_root）写入同路径。

教训：opaque 引用方案（如 `workspace:{path}`）的解析根必须与写入路径的可达根一致，且该一致性须在工具描述/prompt 里显式说明并用前置校验守护，不能依赖 worker 推理。best-effort 旁路（register 回调失败不阻塞主流程）对"制品是任务主产出"的场景会产生假成功，致命副作用应改为前置确定性校验（task_complete 提交时 probe workspace ref 可读性，不可读抛 TaskValidationError 让 worker 自纠正用 write_file 或回落 inline content），而非 finalize 后静默 drop。诊断"任务成功但产出缺失"类 bug 时，优先比对工具调用记录里文件实际写入路径（execute_code 结果的 CWD/File path）与 storage_ref 解析根是否同根。修复涉及跨层（Application TaskService.complete -> Infrastructure content_store.probe -> Domain ArtifactContentStore 端口新增 probe）。

来源：bug fix 260810 t_d0cb902535d94089 task_complete workspace: ref 制品未创建

### P035: goal_mode judge 通过 task_show 看到 run 未 finalize 状态会循环否决（批准才 finalize vs 未 finalize 就否决），表现为 goal task 即建即败/无法创建

现象：goal_mode task worker 正确调 task_complete（complete_requested 事件已记录、workspace: 制品 probe 校验通过），但 task 仍 failed。事件序列：complete_requested -> goal_judge_feedback(achieved=false) -> 连续否决 -> finished(failed)；retry 时 worker 识别"engine finalization issue"后 task_fail abort。用户感知为"命令/自然语言都无法创建 task"（任务即建即败）。

根因：goal_mode 的 finalize 由 judge 批准触发（_execute_task -> run_goal_loop -> judge.achieved -> return COMPLETED -> _finalize_run），所以 judge 运行时 run 必然还是 running。但 judge prompt（prompt_builder TASK_GUIDANCE ### Goal Mode Judge）说"if the task is still in progress ... achieved=false"，judge 经 task_show（get_task_detail）读到 run 未 finalize 的状态——task.status="running"、runs[].status="running"/outcome=null/ended_at=null、worker_context 的 ## Identity 段 "status: running"、events 无 finished 事件——套用该指令否决，形成循环依赖。触发因素：前序 fix-bug 给 TASK_GUIDANCE item 5 加"task_complete validates... rejects the call if not"（worker/judge 共享可见），使 judge 更谨慎核查 run 是否真的 finalize，暴露了这个潜在的循环依赖。仅改 prompt 指令无效——LLM 仍基于具体 status 字段否决。

教训：评估器（judge）不得看到被评估对象的待决状态（run 未 finalize），否则形成"批准才 finalize vs 未 finalize 就否决"的死循环。必须从数据层面 redact：judge fork（write_origin=="judge"）的 task_show 返回中移除 task 的 run 生命周期字段（status/current_run_id/claim/heartbeat/failure 等）、runs 数组置空、worker_context 置 null，让 judge 仅基于 complete_requested intent + 可验证结果判定目标达成。prompt 指令对 LLM 不可靠，只能作为辅助，不能替代数据层 redact。诊断"goal task 即建即败"类 bug 时，看 task_events 是否有 goal_judge_feedback 否决且理由含"run still running/not finalized"。修复跨层：Infrastructure TaskManagementToolExecutor._handle_show redact -> Application task_service.get_task_detail 返回字段 -> judge LLM。

来源：bug fix 260811 goal_mode judge 循环否决导致 goal task 即建即败

### P036: tool input_schema 未展开 items 子字段导致 LLM retry-guess（artifact_update text_patch 连续构造错误），表现为制品修改过程消息爆炸

现象：task 制品在任务结束后通过 dashboard 自然语言修改成功，但修改过程暴露大量过程消息：3 次 artifact_update retry（错误 "text_patch op must have explicit mode" / "mode must be 'first' or 'all'"）+ 2 次 artifact_read（修改前预读 + 修改后验证读）+ 8 条冗长逐步 assistant 消息。用户感知为"修改过程中暴露了太多的过程消息"。

根因：artifact_update 的 text_patch input_schema 只声明 `{"type":"array","items":{"type":"object"},"description":"1..100 search/replace operations"}`，未展开 items 的 search/replace/mode 字段定义。LLM 不知道 op 结构，靠 description 猜测，连续 3 次构造错误 op（缺 mode / mode 值错 / 多余字段），被运行时校验 _validate_text_patch 拒绝后 retry。运行时校验（infrastructure artifact_management.py）正确但无法引导 LLM 一次构造正确——schema 是 LLM 的契约，必须独立完整。叠加 prompt TASK_GUIDANCE 未指示"优先 content""跳过预读""不验证读""简洁报告"，LLM 还做了不必要的 artifact_read（preliminary + verify）和冗长逐步汇报。

教训：给 LLM 的 tool input_schema 必须完整展开复合字段的子结构（array items 的 properties/required/enum/minLength 等），不能只给空 `{"type":"object"}` 让运行时校验兜底；schema 是 LLM 构造参数的契约，运行时校验只防穿透不负责引导。诊断"LLM 反复 retry 同一工具"类问题时，先查该工具 input_schema 是否对复合字段（array of object）展开了子字段定义。修复跨层：Application artifact_tools.py（schema 展开 search/replace/mode + required + additionalProperties:false + minItems/maxItems）+ Application prompt_builder.py TASK_GUIDANCE（优先 content、跳过预读/验证读、简洁报告）+ Infrastructure artifact_management.py _validate_text_patch（运行时校验，已存在，不替代 schema）。

来源：bug fix 260811 task 制品修改过程消息过多（schema 未展开致 text_patch retry + 多余 artifact_read）

### P037: 同资源的变更接口必须返回与读接口一致的视图，前端直接赋值响应会因精简形状丢字段

现象：编辑 markdown 制品后预览不自动更新（需手动刷新浏览器才更新），版本列表也有类似不刷新问题。

根因：content PATCH（JSON + multipart）返回 _write_result_to_dict（精简：artifact_id/revision_id/revision_number/name/kind/size/checksum/publish_sync_state，缺 id/current_revision_id/mime/updated_at），而 GET detail 与 metadata-only PATCH 返回 _artifact_view（完整视图）。前端 saveText 把 PATCH 响应直接赋给 state.detail，导致 detail.id=undefined -> renderMarkdownHtml 调 fetchExport(detail.id=undefined) -> /chat/artifacts/undefined/export 404 -> 预览不可用；同时 saveText 未调 loadRevisions，版本列表不刷新。手动刷新浏览器触发 loadDetail(id) 用真实 id 重新 GET 完整视图，预览恢复，故表现为"手动刷新才更新"。

教训：同一资源的变更（mutation）接口必须返回与读（read）接口一致的视图形状，因为前端常把变更响应直接赋给本地 state（state.detail = updated）。若变更返回精简形状缺了前端依赖的字段（如 id），下游功能（预览 fetchExport(detail.id)、版本 modal 标记当前版本、下次保存 CAS token）会静默失效。诊断"编辑后需手动刷新才更新"类前端问题时，先查变更接口响应形状是否与读接口一致、前端是否直接赋值。修复跨层：Interfaces artifact_routes.py（content PATCH JSON + multipart 改返回 _artifact_view，与 GET 一致）+ frontend artifacts.js（saveText 赋值完整视图 + 失效并重载 revisions；openRevisionsModal 打开时重拉）。

来源：bug fix 260811 制品编辑后预览/版本不自动刷新（content PATCH 响应缺 id 致 fetchExport 404 + 未重载 revisions）

### P038: 隔离子 Agent 的 ingress 身份必须绑定子会话，模型占位符也必须走统一解析

现象：实时父 Agent 成功调用 `delegate_agents`，但两个子成员都在几十毫秒内同时失败，结果仅显示 `delegation_child_execution_error`，没有发生真实 LLM 推理。

根因：ChildAgentExecutor 的请求使用 `delegation-<uuid>` 隔离会话，却把父会话 ID 写入 `IngressFacts.session_id`，被 ChatCompletionService 的策略快照入口以 `policy_context_invalid: ingress session mismatch` 拒绝。修复该错位后又发现 DelegationRunService 把子模型硬编码为 `default`；该字符串不是统一模型解析支持的占位符，会原样发给 Provider 并被拒绝。ChildAgentExecutor 还会把 `finish_reason=error` 的错误文本误判为成功摘要。

教训：派生执行上下文必须区分“本次执行身份”和“父级来源”：request.session_id 与 IngressFacts.session_id 必须都绑定隔离子会话，父会话只能放入 trusted claims 作为谱系信息。跨子系统调用 LLM 时必须使用项目统一占位符（当前为 `N-Agent`）或显式解析后的活动模型，禁止自行发明 `default`。捕获异常的安全边界应保留可观测日志或测试复放入口，同时必须按 finish_reason 判断结果，不能仅以非空 content 判成功。

来源：bug fix 260822 dashboard-d250c0b0 子 Agent 委派失败

### P039: 不持久化消息不等于不创建会话，内部会话必须在创建时显式携带业务标题

现象：委派子 Agent 会生成 `delegation-<uuid>` 隔离会话，但会话列表中的标题长期停留为 `New Session`，与普通会话和委派成员的任务语义不一致。

根因：ChildAgentExecutor 为避免把内部控制消息写入会话记录而设置 `persist_messages=False`；ChatCompletionService 仍必须为策略快照创建会话，但自动标题生成被消息持久化开关一并跳过。结果是“会话已创建、消息不落库、标题也无人更新”。

教训：会话存在性、消息持久化和标题来源是三个独立维度，不能用一个 `persist_messages` 开关隐式控制全部行为。服务端已知业务标题的内部执行（如委派成员）应通过类型化请求字段在创建会话时显式传入标题；复用历史默认标题时可以修复为业务标题，但必须保留用户已重命名或其他非默认标题。修复需同时覆盖调用方传递、会话服务创建/兼容修复，以及 `persist_messages=False` 的回归测试。

来源：bug fix 260822 delegation-cf976103 子 Agent 隔离会话未正确命名

### P040: capability 工具集不是工具暴露列表，签发时必须剥离 FORBIDDEN 工具

现象：task worker 调用 `delegate_agents` 稳定返回 `delegation_invalid: delegation policy denied the request`，同参数 realtime 源却成功；静态重建 Policy 请求评估结果为 ALLOW，无法从代码推断拒绝原因。

根因：TaskDelegationAdapter.grant_delegate_tool 把 `delegate_agents` 加入 worker 的 granted_tools（工具暴露列表，父要用它发起委派），TaskAgentExecutor 又把同一列表原样作为 parent_allowed_tools 传入 sign_task_capability；DelegationPolicy 检查 3(a) 禁止 parent_allowed_tools 与 FORBIDDEN_CHILD_TOOLS 相交（delegate_agents 在列），task 源委派自授权起即必然 DENY。realtime 源因 Dashboard 不设置 granted_tools（空集）而未触发。

教训：同一份工具名列表在不同语义下含义不同：granted_tools 是"本 Agent 可调用的工具"，capability 的 parent_allowed_tools 是"可授予子 Agent 的工具"，两者集合关系是子集收紧而非等价。capability 签发点是做剥离的正确位置（对 realtime/task 两个 adapter 统一生效），修复需配"含 FORBIDDEN 工具输入 -> 签发结果不含"的回归测试。当静态分析与运行时行为矛盾且所有可重建输入都评估为 ALLOW 时，应在拒绝点加一次性诊断日志（capability 摘要+逐项子检查结果）拿运行时证据，而不是继续枚举假设。

来源：bug fix 260823 dashboard-bf805e6d task 源委派被 policy 拒绝

### P041: 文本形态的 JSON 委派结果也必须在持久化前按字段脱敏

现象：子 Agent 返回 `{"secret":"…","credential":"…"}` 后，Dashboard 父会话展示了原始凭证值。

根因：InformationFlow 的精确值脱敏只知道运行配置中登记的 secret（通常仅 provider API key）；委派结果作为纯文本摘要写入数据库，未解析 JSON 并复用结构化字段脱敏，`credential` 也不在默认字段列表中。

教训：对模型返回的 JSON 文本，不能把它当作不透明字符串。应在第一个可持久化边界解析 object/list 并应用结构化凭证字段脱敏；在结果释放给父 Agent 时再作一次防御性过滤。测试必须断言原值既不在持久化摘要中，也不在父侧投影中。

来源：bug fix 260823 dashboard-1e0276ec-5180-461f-93dd-dc60789e3d72 委派结果敏感字段未脱敏

### P042: "自适应宽度"需求下 min(100%, Npx) 的常量上限在宽视口等价于固定宽度，必须用严格递增函数

现象：`.message-stack` / `.chat-composer` 用 `width: min(100%, 820px)` 实现"自适应"后，1440px 及以上视口的所有侧栏状态实测宽度全部为 820.00px，收起侧栏只让两侧留白变宽、内容宽度完全不动，被判为未达需求并触发同一 Task 内第二次迭代。

根因：`min(100%, Npx)` 是分段函数，只有在父内容盒 < N 时才随可用宽度变化；一旦可用宽度普遍超过 N，函数进入常量段。而侧栏开合恰好只在可用宽度较大的区间内切换（本项目每个侧栏列 280px + 16px gap = 296px），因此常量段覆盖了全部目标状态。写规范时把"有上限"当成了"自适应"，把窄屏兜底当成了主区间行为。

教训：需求说"随可用宽度自适应"时，先把它形式化为"在操作区间内宽度必须是可用宽度的严格递增函数"，再选函数形式，不要先选 CSS 写法。仿射衰减 `min(100%, calc(A + k*100%), Cap)`（本项目 A=240px, k=0.5, Cap=1360px）在主区间保持斜率 k 的严格递增、占比平滑衰减，只在超宽屏进入饱和。验收必须按视口 x 侧栏状态的笛卡尔积断言相邻档差值下界（本项目 >= 100px），单纯断言"等于目标值"无法暴露常量段。期望值要由运行时实测的父内容盒宽度推导，不写死像素基线——`body.sidebar-expanded` 会改变 `.main-content` 宽度，写死基线在另一侧栏状态下不可复现。

来源：feature 260824 chat-adaptive-width 第二次迭代，需求追加"或固定宽度"后 820px 方案被否决

### P043: 前端静态资源烘焙在镜像内，改完 styles.css/js 必须 docker/restart.sh 重建才能浏览器实测

现象：修改 `app/interfaces/http/static/styles.css` 后直接用 Playwright 打开 `http://localhost:8201/chat/` 实测，几何值与修改前完全一致；`curl http://localhost:8201/static/styles.css` 返回 200 但内容仍是旧声明。

根因：`docker/Dockerfile:21` 是 `COPY app ./app`，`docker/docker-compose.yml` 未对 `app/` 做 volume 挂载，因此容器提供的静态资源是构建期烘焙的副本，与宿主工作区文件无关。宿主编辑器改动不会反映到已运行容器，且服务健康检查、页面路由、HTTP 状态码全部正常，故障表现为"CSS 没生效"而不是任何报错。

教训：任何前端文件改动后的浏览器实测，前置步骤是 `sh docker/restart.sh` 重建镜像，而不只是确认 `/health` 可用。实测脚本应先用 `curl -fsS http://localhost:8201/static/<file> | grep <新声明片段>` 断言容器提供的资源已包含本次改动，再读取几何值；否则 RED/GREEN 结果都在测旧代码，GREEN 会假失败、RED 会假通过。

来源：feature 260824 chat-adaptive-width Phase 4 S6 GREEN 检查前发现容器提供旧 CSS

### P044: 前端数量/枚举校验必须用单一来源常量 + 严格顶层 envelope，禁止魔法数字 + 弱顶层 shape 检查

现象：Dashboard `/security` 页面加载失败，一直显示"策略加载失败"+"重试"。后端 `_POLICY_METADATA` 新增了第 11 个 Policy（`delegation`），`/chat/policies` 实际返回 11 项 Policy，但前端 `security.js` validator 同时有 `policies.length !== 10`（魔法数字）和 `EXPECTED_KEYS` 数组（10 项，缺 `delegation`），任一校验失败都抛 `policy_load_failed`。Node 行为夹具 `security_frontend_harness.js` 的 `validPayload()` 也只构造 10 项 Policy（与硬编码常量同步），所以 6 项前端测试全绿，浏览器实页全红。

根因：跨 3 文件 / 2 层（interfaces 静态 JS + 测试）。(1) 数量校验用魔法数字 10，没从唯一来源常量 `EXPECTED_KEYS.length` 派生；后端新增第 N 项 Policy 时，validator 与夹具必须同步手改 3 处常量（validator `10`、夹具 `meta.length`、夹具断言 `=== 10`），任何一处漏改都让前端彻底白屏。(2) 顶层 envelope 未做 `sameKeys(payload, ['profile_version', 'policies'])` 严格校验，只校验子字段是否存在，导致后端万一多加一个顶层字段（如 `extra`）前端也放行。(3) Node 行为夹具是"自参照"的——夹具的 `validPayload` 与被测 validator 共享同一个魔法数字，测试只验证"夹具 == validator"，不验证"夹具 == 真实后端 shape"，夹具漂移被掩盖。根因跨 `policy_dashboard_service.py`（后端新增 11 项）/`security.js`（validator 10）/`security_frontend_harness.js`（夹具 10）/`test_security_frontend.py`（静态合同仅检查前 5 个 key）。

教训：(1) 数量/枚举类校验必须用单一来源常量派生——`if (policies.length !== EXPECTED_KEYS.length) throw`，不写 `!== 10` 这类魔法数字；新增/删除 Policy 时只改 `EXPECTED_KEYS` 一处，数量校验自动跟随。(2) 顶层 envelope 必须用 `sameKeys(payload, [...expected])` 严格校验字段集合，不只校验"子字段是否各自有效"；这一调用必须位于读取任一 payload 字段之前。(3) 行为夹具的 `validPayload` 应从后端真实 `_POLICY_METADATA` 等权威元数据派生（如直接 import 或在编译期生成），不手维护与被测代码同源的常量数组；若必须手维护，须补一条 Python 静态合同用正则锁住源文件里的 `EXPECTED_KEYS` 完整顺序、`policies.length !== EXPECTED_KEYS.length` 派生形式、`sameKeys(payload, ['profile_version', 'policies'])` 调用存在——把"夹具"和"源"分离的护栏建在源端（regex 直接读源），避免夹具漂移时测试仍绿。(4) Dashboard 前端任一 JS validator 增改后，必须先 RED（夹具 + 静态合同双红）再 GREEN，并经 Playwright 真浏览器实测确认页面渲染数量符合契约（参考 P015/P032/P043）。相关：P015 契约漂移（JS 消费错 shape）、P032 浏览器实测根因、P043 静态资源烘焙重建。

### P045: 夹具与真实产物的形态差必然自成一类缺陷，构造侧夹具必须用被测产物的真实打包方式

现象：Config Bundle 任务中连续出现三个同源缺陷 —— (1) 预检把 `tar -C <staging> .` 产生的 `./` 根成员当成"空成员名"拒绝，而这正是导出器的真实打包形态；(2) macOS 打包带入 `._*` AppleDouble 成员，触发 manifest `packed - listed` 硬拒绝；(3) 宿主链路测试用停机服务的桩替代真实容器，掩盖了停机路径的行为差异。

根因：跨 `docker/config_bundle_files.py` 预检实现与 `tests/test_config_bundle_scripts.py` 夹具两侧。测试夹具用 `tarfile.addfile` 逐个添加成员来"构造一个包"，产物形态干净、成员集合精确；真实导出器用 `tar -C <dir> .` 打包一个目录，产物必然多出根成员，并在 macOS 上可能多出扩展属性伴生成员。夹具与产物同名同格式，却不同形态，于是所有"包结构"断言都在验证一个真实世界不存在的输入。

教训：凡是被测代码要消费"由另一段代码生产的产物"（归档、导出文件、序列化载荷），至少一条用例必须用生产侧的真实生产方式构造输入，而不是用测试库手工拼装 —— 本任务的做法是补 `_repack_like_the_exporter` 助手，用与 config-export.sh 相同的 `tar -C . ` 形式重新打包再送进预检。手工拼装的夹具保留用于负面用例（构造非法成员），但不能是唯一的正面用例。同时注意平台差异会进入产物形态（macOS AppleDouble、gzip 时间戳），跨平台产物的断言要么屏蔽这类成员，要么在打包侧显式关闭（`COPYFILE_DISABLE=1`）。相关：P015 契约漂移、P016 测试与 E2E 也是契约消费方、D064。

### P046: 已提交之后发生的失败，绝不能沿用"什么都没做"的错误码

现象：`import_bundle` 的段内逐行 guard 只保护单行写入，而读目标现状解冲突、写单例段这类工作落在所有 try 之外；一旦抛出，异常逃逸到 CLI 的兜底 `except Exception -> return 2`，而退 2 的公开语义是"包格式错误、目标未被改动"。此时前面若干段已经落库，`config-import.sh` 却打印"容器内配置导入无法运行"。

根因：跨 `app/application/config_bundle_service.py`（段编排）、`app/interfaces/cli/commands/config.py`（兜底 except）、`docker/config-import.sh`（退出码解读）三层。错误码是跨进程的唯一可观测契约，而"抛异常"这个动作在不同时刻有完全不同的含义：校验期抛异常时"目标未被改动"为真，执行期抛异常时它已经为假。代码只区分了异常类型，没有区分异常发生的阶段。

教训：设计退出码/错误码契约时，必须为"已经产生副作用之后的失败"预留一个独立码，并在实现里按阶段划界 —— 校验阶段继续抛（错误码准确），执行阶段每个提交单元用一层包裹把失败收敛为报告项（本任务的 `_apply_section`，段级失败记为 `section="*"` 的 FAILED item，从而落到"部分应用"的退 1）。收敛层只记异常类型不记 message，避免把正在写入的取值带进报告。判断"是否需要后续动作（重启/回滚）"只能依据显式的 `action` 字段，不能依据 outcome。同理 POSIX sh 侧：数据库已提交之后调用的 helper 一旦失败，不得让它的非零码成为脚本退出码，必须兜住并取安全默认值。相关：模式四十、P016。

### P047: 宿主 TUN 连接表耗尽会让 apt 在约 60 秒后整体断流，排障禁止用固定窗口轮询和管道退出码

现象：docker/restart.sh 构建 browser 镜像持续失败。首轮报 `ResourceExhausted: ... cannot allocate memory`；把 Docker Desktop VM 从 4096 MiB 调到 8192 MiB 后同样失败；换 tuna 源后改报 apt `exit code: 100`；再加 `Acquire::Retries "8"` + `Queue-Mode "access"` 串行下载仍失败（292 条 Ign、耗时 633 秒）。

根因：宿主 Clash/mihomo 运行在 TUN 模式，容器出网全部经其 NAT。该 apt 层要拉 239 个包，短连接密集建立，约 60 秒后 TUN 连接表耗尽，到 `198.18.0.59:80` 的通路彻底断死且本次构建内不再恢复。构建日志给出确定性证据：0-60.56 秒内第 1-203 个包全部成功（元数据 5901 kB/s），60.56 秒后静默 30 秒（正好等于 `Acquire::http::Timeout`），第 204 个包起无一例外全部失败，8 次重试也全部失败——是硬断点，不是随机丢包。首轮的 OOM 是同一断流的次生后果：apt 的 http method 在半死不活的流上无界缓冲，anon-rss 涨到 7.2 GiB 触发 `global_oom`（`oom-kill: constraint=CONSTRAINT_NONE, task=apt-get`），所以加 VM 内存从原理上不可能修复。修复方式是让 apt 走 Clash 的 HTTP 代理端口（单条上游通道，不进 TUN 的 NAT 表）：Dockerfile 加 `ARG APT_PROXY` 可选开关，compose 经 `${APT_PROXY:-}` 传入并配 `host.docker.internal:host-gateway`，实测 239 包 / 298 MB / 63 秒、Ign=0 Err=0。

教训：(1) 判断网络类构建失败必须先在日志里定位成功与失败的分界点，看清是随机分布还是某个时刻起的整体断流；本例"前 203 个全成功、第 204 个起全失败"一眼排除了丢包率模型，而我此前基于抽样测出的"约 1% 随机失败"完全误导了方向，抽样测试（20 次串行 curl 全通）无法复现只在持续负载下触发的连接表耗尽。(2) 增大重试次数和串行化下载只能对抗独立随机失败，对通路断死无效；这类护栏加上去仍失败时应立即改变假设，而不是继续加码。(3) 构建期 `cannot allocate memory` 不等于 VM 内存不足，必须先取 `~/Library/Containers/com.docker.docker/Data/log/vm/init.log` 里的 `oom-kill` / `Killed process` 行，看清进程、`anon-rss`、是 `global_oom` 还是 cgroup 限额；单个用户态进程 anon-rss 达 GiB 级说明该进程失控，而其失控往往又是上游网络故障的次生现象，不要停在第一层。(4) `198.18.x.x` 是宿主 Clash/mihomo 的 fake-IP 段，容器经宿主 TUN 可达（参考 P001），但可达不等于扛得住高并发短连接；宿主跑 TUN 时，容器内大批量下载应优先走代理端口而非 TUN。(5) 面向宿主特定环境的修复必须做成可选开关（ARG + compose 变量，默认空），不得硬编码进 Dockerfile，否则无 Clash 的机器和 CI 全部构建失败；同时代理配置不能残留进运行时镜像，需在后续层删除。(6) 判定 Docker Desktop 是否启动失败必须依据其自身日志中的明确失败记录，不得用固定时间窗口的进程/日志 mtime 快照推断——冷启动期 `docker info` 会挂起 20-30s，`for i in seq 1 120; do docker info; sleep 1; done` 的迭代数与真实秒数严重不等，我据 60s 内 `pgrep` 无 VM 进程误判"VM 启动静默失败"并执行硬杀，实际守护进程随后自行就绪。探测一律写成 `timeout N docker info`，冷启动至少给 5 分钟。(7) 需要判定退出码的命令禁止直接接管道——`docker compose build ... | tail -30` 的 `$?` 来自 `tail`，我据此误报"构建成功"而实际 EXIT=1；必须写成 `cmd > file 2>&1; echo "EXIT=$?" >> file`，且诊断日志全量落盘后再 grep，禁止在采集端截断。(8) 重启 Docker Desktop 必须硬杀后再启动：`osascript -e 'quit app "Docker"'` 之后仍会残留 8 个左右 com.docker.* 进程，此时 `open -a Docker` 会卡在 GUI 起、VM 不起的状态；正确做法是 quit 后逐个 pkill `Docker Desktop` / `com.docker.backend` / `com.docker.build` / `docker-api-proxy` / `com.docker.vpnkit` / `com.docker.virtualization`，确认残留进程数降到 1 以内再 `open -a Docker`。(9) 修改 Docker Desktop 资源配置属破坏性操作，会停掉所有在跑容器（含其他 Compose 项目），执行前须向用户确认并列出受影响容器，事后主动 `docker start` 还原。

来源：环境排障 260908 browser 镜像构建失败

### P048: 单测 aclose() 的 GeneratorExit 不等于生产 ASGI 断连的 CancelledError，修复异步取消语义必须用真实断连路径做 E2E

现象：Dashboard 插件（或任意工具）执行后页面不打印最终 Chat 消息。DB 中只有 3 条消息（user/assistant tool_call/tool 结果），缺最终 assistant 消息，sessions.api_call_count=1；日志显示第二次 LLM 调用 reserve 后 5ms 内 release，随后完全静默，紧接着是 GET /chat 整页刷新。首轮修复只处理 `except GeneratorExit` 分支，单测全绿，但 Docker 真实断连 E2E 仍复现消息丢失。

根因：SSE 客户端断连（页面刷新/导航）在生产中由 Starlette 取消 consumer task，取消以 CancelledError 形式经内层 generator 的 `__anext__()` await 链抛入 `stream_events` 的悬挂点（fan-in 的 `asyncio.wait`，永远不是 run_task）；而单测里的 `agen.aclose()` 投递的是 GeneratorExit，两条路径不同。`stream_events` 旧实现不区分"consumer 被取消"和"run 自己被取消"，任何取消都在 finally 里 `run_task.cancel()`，正在进行的第二次 LLM 调用被中止，最终消息永不生成。另外循环退出后的 `result = await run_task` 会把 consumer 取消转发进 run_task（awaited-task cancellation forwarding）。修复：`stream_events` 对 GeneratorExit 与"run 未完成时的 CancelledError"均 detach（`_detach_run` 后台 waiter 收尾：幂等关 budget、registry 仅当仍指向本 run 才清理、interrupt() 仍生效），run_task 自身被 cancel 才产出 ERROR cancelled 事件。

教训：(1) 异步生成器的取消语义至少有两条投递路径（aclose 的 GeneratorExit、外层 task 取消经 `__anext__` 的 CancelledError），只测 aclose 无法覆盖生产断连；涉及 SSE 断连行为的修复，E2E 必须用真实 TCP 断连（kill curl），不能只用 TestClient/aclose。(2) consumer 与 producer 是不同 task 时，finally 里无条件 cancel producer 等于把"没人看了"放大成"工作作废"；应区分取消来源，consumer 消失默认让 producer 跑完并持久化结果。(3) `await task` 会把当前 task 的取消转发给被 await 的 task，循环退出后再 await run_task 的写法本身就是一条隐藏取消通道。(4) 本次定位靠三条独立证据链交叉（DB 状态、日志时间线含 title 生成 httpx 请求的甄别、live repro），日志里的 httpx 200 不一定是 Agent run 的 LLM 调用，须用 usage_service 日志区分 ensure_title 的 fire-and-forget 调用。

来源：bug fix 260913 Dashboard 插件执行后未打印 Chat 消息（dashboard-d7a6aa86）

### P049: acp SDK spawn_stdio_transport 用 default_environment() 白名单重建子进程 env，不继承 os.environ，配置类环境变量必须显式传 env

现象：E2E Runner 经 acp SDK 起 `n-agent acp` 子进程后，session/new 始终失败报 "cannot map host cwd to container"；同一命令用 `docker exec` 手动执行（继承 compose env）却正常。ACP 通道三轮全量运行（6/12、8/12）无法建立会话。

根因：acp SDK 的 `spawn_stdio_transport` 内部 `merged_env = dict(default_environment())`，只保留 PATH/HOME 等最小白名单变量，不合并父进程 os.environ；compose 注入的 N_AGENT_ACP_CONTAINER_WORKSPACE_ROOT / N_AGENT_ACP_HOST_WORKSPACE_ROOT / N_AGENT_WORKSPACE_ROOT / N_AGENT_SQLITE_PATH 全部丢失，子进程回落默认 Settings，`map_cwd`（app/interfaces/cli/commands/acp/path_mapping.py）拿不到 container root 无法映射。定位需跨 SDK 源码与 path_mapping 两个文件。修复：Runner 侧新增 `_acp_subprocess_env`（只透传 N_AGENT_* 且排除 N_AGENT_E2E_* 密钥），spawn 时显式 `env=` 传入。

教训：(1) "子进程会继承父进程 env" 对 SDK 封装的 spawn 不成立，SDK 可能用最小白名单重建环境；依赖环境变量配置链路的子进程调用，先在容器内用相同 spawn 路径做探针验证，再跑全量。(2) docker exec 直跑能成功不代表 SDK 路径能成功，两条链路的 env 来源不同（exec 继承 compose 注入，SDK spawn 被白名单 scrub）。(3) 透传 env 时按前缀白名单并显式排除密钥前缀（N_AGENT_E2E_*），避免密钥落子进程命令行/环境泄漏面。

来源：功能迭代 260913 会话 E2E 数据集 Runner（plan-260913-e2e-conversation-dataset, T10 修复点）

### P050: external_memory_enabled 会话锁在首条消息发送时才生效，create 后立即回读配置类 options 会得到 null

现象：E2E Runner 在 session create 成功后立即回读 session detail 校验 `external_memory_enabled`，恒为 null，导致 memory-file-chat 用例误判 FAIL；改为在消息循环内首条消息发送后回读则拿到锁定值 true。

根因：锁应用点在 app/application/chat_service.py:165-167（首条消息发送路径），而非 session create 路径；create 接口只暂存请求值。Runner 最初假设"create 后配置即生效可回读"，与实际落锁时机不符，属实现假设偏差导致的测试代码返工（读回逻辑从 pre-loop 移入消息循环，并按 driver.calls 顺序补断言测试）。

教训：校验"会话级开关是否生效"类证据时，证据采集点必须落在该开关的真实生效点之后（对配置锁类语义，是首次使用而非创建）；对任何"create 写入、send 生效"的两段式语义，回读时序本身就是被测契约的一部分，应固定为测试断言而非调试假设。

来源：功能迭代 260913 会话 E2E 数据集 Runner（plan-260913-e2e-conversation-dataset, T10 修复点）

### P051: 级联删除的领域阻断异常未在路由映射，FastAPI 默认 500 纯文本让前端 JSON.parse 报错掩盖真实原因

现象：Dashboard 删除会话失败，前端仅显示 `Unexpected token 'I', "Internal S"... is not valid JSON`，真实原因（关联 RUNNING task 阻断删除）完全不可见。

根因：删除会话的级联链 dashboard.py DELETE 路由 -> session_service.delete_session -> _delete_session_tasks -> task_service.delete_task 对 RUNNING task 故意抛 TaskStateError（by design 阻断，见 delete_tasks_by_session docstring），但路由只捕获 SessionNotFoundError，TaskStateError 逃逸到 Starlette 默认异常处理返回 500 纯文本 "Internal Server Error"；前端 fetchJson 对任何非 204 响应一律 response.json()，解析失败抛出掩盖真实 message。根因定位需跨 3 个源文件 + Interfaces/Application/Domain 三层，只有容器日志 traceback 能给出答案。

教训：HTTP 路由调用 Application 级联链时，必须把该链可能抛出的领域异常逐一映射到统一 `{"error":{"code","message"}}` JSON 契约（冲突类用 409，对齐 task_routes task_state_invalid），不能只映射 NotFound；"by design 的传播异常"同样是路由的公开契约，漏映射就是把内部异常类型泄漏成 500。排查"前端 JSON.parse 报错"类问题时直接查服务端 traceback，不要在前端猜。相关：P030 Content-Disposition 编码异常逃逸 try/except 变 500 裸响应。

来源：Bug修复 260915 会话删除 500（TaskStateError 未映射 -> session_delete_conflict 409）

### P052: 派生资源（无持久化 ID 的确定性回退）必须在级联删除与中断恢复两条路径上对称覆盖

现象：会话 E2E 后残留四类脏会话：`task-<uuid5>` worker 会话（任务已删会话还在）、cli/acp/dashboard 渠道会话（运行被 SIGKILL 后 manifest 兜底清理未执行），其中 cli 会话连 manifest 都只有无 id 的 intent，cleanup-only 也救不回。

根因：两处"派生/窗口"不对称。(1) `task_execution_session_id` 三级选择器里，kanban/CLI/API 任务的 worker 会话是确定性派生值 `task-{uuid5(task.id)}`（不持久化），而 `delete_task` 只按持久化的显式 `execution_session_id` 级联删会话——选择器覆盖的路径比删除路径宽，派生会话永久泄漏（本例 task t_8f59df9cc5fc4f1f 已删，task-2bce7436 残留）。(2) cli 渠道登记顺序 intent -> prepare（第一条子进程命令已在服务端建会话，第二条才解析真实 ID）-> upsert，进程在 prepare 窗口内被 kill 后 manifest 只剩无 id intent，_delete_session 直接 failed "缺少 session id"，而恢复所需的 conversation_id（e2e-<run_id>-<case_id>，确定性）当时未登记。根因定位跨 task_session.py / task_service.py / conversations_runner.py 3 个文件 + 线上 DB 时间线比对。

教训：凡"运行时派生、不持久化"的资源标识（选择器/回退值），审查时对照两张清单：读取侧（谁能推出这个标识）与删除侧（级联是否覆盖所有派生分支），二者必须一一对应；凡"先建资源、后知 ID"的登记窗口，intent 必须携带可只读重解析真实 ID 的确定性键（如 conversation_id），否则中断残留不可恢复。排查脏数据时先用 DB created_at 对齐 run 时间线，再按 ID 前缀规则（task- 派生 / cli- / acp- gateway 生成）反推来源渠道，避免把"任务已删"误判为"未曾登记"。

来源：Bug修复 260915 会话 E2E 脏会话（delete_task 派生会话级联 + runner intent conversation_id 恢复）

### P053: E2E 清理 RUNNING 任务的三层叠加失效——CLI 进程边界、响应包装路径、容器重启孤儿

现象：artifacts E2E 每轮泄漏一个 e2e 任务及其派生 worker 会话（task-{uuid5}），cleanup 连修两版仍漏：v1（CLI cancel+wait+delete）delete 仍撞 RUNNING 守卫；v2（改 HTTP cancel/delete）delete 409，且轮询 helper 秒回（从未真正等待）。

根因：三层独立失效叠加，只修任一层都会继续漏。(1) 进程边界：`docker exec n-agent task cancel` 是独立 CLI 进程，其 run_service 无 in-process worker handle，`_cancel_worker_if_active` 返回 False 只写 terminate_requested 事件等待租约回收，而 `cancel_task` 对任何非异常结果都返回 `{"status":"cancelled"}`——CLI 输出"成功"但 DB 里任务仍 running（实证：terminate_requested 到租约回收标记 crashed 间隔 ~90s）。(2) 响应包装：GET /chat/tasks/{id} 返回 `{"task": {...}}`，轮询 helper 用裸 `.status` 提取恒为 null，`!= "running"` 恒真，等待逻辑形同虚设，delete 在任务仍 running 时发出撞 409。(3) 重启孤儿：Section 2b `docker restart` 杀死 in-process worker 后，孤儿 RUNNING 任务只能等 lease（900s）过期才被 `_recover_stale_executions` 回收（无 in-process worker 时不查心跳只查租约），cleanup 窗口内无解——必须在 restart 前把任务收敛到终态。

教训：涉及"异步 worker + 状态机 + 跨进程"的清理逻辑，验证时不能只跑通 happy path 看 PASS，要直接查 DB 确认目标资源计数为 0（WARN 被 `|| true` 类吞掉时输出看上去很干净）；任何"轮询状态等待"helper，先断言它真的能等到——用一次必不成立的条件验证它会超时，否则提取路径错了永远发现不了；容器重启类测试步骤会杀死全部 in-process 状态，凡 restart 前必须显式枚举"哪些运行中资源会变孤儿"并先收敛。相关：P052（派生资源级联对称）、D069（孤儿 RUNNING 任务无自动回收）。

来源：Bug修复 260915 会话 E2E 脏数据（artifacts.sh cleanup 三层修复 + 合同测试锁定）

### P054: macOS Docker Desktop bind mount 上 SQLite WAL 的 -shm mmap 会以 SIGBUS 杀进程，无任何 Python traceback

- 现象：n-agent 容器在 e2e 并发写入约 60 秒后崩溃退出，docker events 显示 `die exitCode=135`（128+7=SIGBUS），`OOMKilled=false`，死亡前无 kill 事件，日志无 traceback；概率性触发，同配置前一天全量通过
- 根因：三个 Registry（task/artifact/delegation）对共享的 `locals/sessions.db` 设置 `journal_mode=WAL`；WAL 强制 mmap `-shm` 共享内存索引，而 `locals/` 是 macOS 宿主 bind mount（virtiofs），mmap 语义不完整，并发写入文件大小变化时 mmap 越界即 SIGBUS。`PRAGMA mmap_size=0` 无法关闭 WAL 的 shm mmap（只控制主库文件）
- 教训：存储引擎选型要核查其对文件系统语义的要求（WAL=mmap）与部署挂载形态的交集；exit 135/139 无 traceback 时优先怀疑 mmap 类信号而非 OOM（OOM 是 137 且 OOMKilled=true）；docker events 的 `die exitCode` + 无前置 kill 是区分"自杀式信号崩溃"与"外部 kill"的关键证据链。修复：全局统一 `journal_mode=DELETE`（`sqlite_support.apply_journal_mode`），代价是写期间全库互斥，busy_timeout 兜底
- 来源：2026-09-16 会话 e2e 容器 SIGBUS 修复（spec-260916-sqlite-journal-bind-mount）

### P055: 加载态重建 select options 会被浏览器 value 回落语义吞掉当前选中值

- 现象：定时任务观测页选择任务过滤后，请求永远按"全部任务"发出；Node harness 全绿，真实浏览器必现——`startLoad` 先置 loading 重建 options（仅"全部任务"），浏览器对无匹配 option 的 `select.value` 赋值会回落 `selectedIndex=-1`（value 读回 ''），随后的同步块把空值写回过滤状态
- 根因：HTML 规范中 select 的 value 不是自由属性，赋值无匹配 option 时静默失效；而 Node DOM 桩把 value 当自由属性，测试无法暴露。修复：loading 期间保留既有 option DOM、不同步 value；非 loading 才全量重建（错误/恢复路径先清空过滤状态再重建）
- 教训：凡涉及原生表单控件选中态的异步重建，harness 桩必须模拟浏览器 value 语义（赋值无匹配 option 得 ''、options 变更时重校验回落首项），否则"桩上绿、浏览器红"；实现侧先捕获当前选中值再触发任何 options 重建
- 来源：2026-09-16 定时任务顶导标准化 T6 代码质量审查（spec-260916-scheduled-topnav）

### P056: 语音工具报参数无效时先核对运行安装目录的宿主策略

- 现象：飞书会话调用 `/usr/bin/say` 播放中文，返回 `host_arguments_invalid`。
- 根因：运行容器挂载的是安装目录的策略，而非 checkout 的 locals；该策略仅允许无参数拍照且 `max_args=0`。任意语音文本还需要显式文本规则，原 exact/one_of 规则及通用 Shell 字符过滤无法表达自然语言。
- 教训：先通过 docker inspect 确定实际数据和策略路径，再读取会话工具原参数与结果并复现校验；同时检查目标授权、参数数量和文本字符规则。自然语言规则必须限定到固定可执行文件和单个 argv，不能全局放开宿主参数。Domain 规则更新要同时部署容器与宿主常驻桥接。
- 来源：2026-10-19 修复语音播放，feishu-de413dea-a5c7-483d-a6ba-fe8e4f1f361c。

### P057: OTel 埋点在真实 Provider 下"静默死亡"——start_as_current_span 用于调用方持有语义时上下文全错

- 现象：单测（fake/in-memory provider）全绿的 trace 埋点，切换到真实 OTLP BatchSpanProcessor 后 Jaeger 里几乎无业务 span 或层级混乱；Docker 冒烟才发现
- 根因：`start_as_current_span` 是"进入即激活、退出即结束"的自包含语义；N-Agent 的 span 协议是调用方持有（caller-owns-end，跨 stream/工具迭代/预算路径控制结束时机），误用它导致 span 在错误的上下文窗口内结束、父级关系丢失。修复为 `start_span` + `trace.use_span` 显式包裹使用窗口。附带多个真实 API 陷阱：histogram 桶参数是 `explicit_bucket_boundaries_advisory` 而非直觉的 explicit_bucket_boundaries；PrometheusRemoteWriteExporter 经 `__getattr__` 委托改 temporality；其有界队列配置 key 是 `remote_write_queue` 而非通例 sending_queue
- 教训：OTel SDK 的"门面 API"与"显式生命周期 API"不可互换；异步/流式/多阶段用例一律 start_span + use_span。凡依赖 SDK 内部 kwargs/嵌套配置的封装，必须对着运行安装目录里的包源码核验参数名与结构（本任务 T2/T3 均由"要求实现者读取已安装包源码"的审查环拦下）
- 来源：2026-10-26 OTel 观测补全 T2/T3 审查修复（plan-261024-otel-observability）

### P058: 敏感属性过滤用前缀匹配会被命名空间"免费搭车"——枚举白名单 + 全出口哨兵才是正解

- 现象：自检快照 API 中出现 gen_ai.input.messages 等 Opt-in 敏感属性原文；按 GenAI 规范这些属性根本不应采集，但 ring buffer 属性过滤按 `gen_ai.`/`nagent.` 前缀放行，凡是规范命名空间的键都自动通过
- 根因：前缀过滤的本意是"放行自家命名空间"，但 GenAI semconv 的命名空间下同时存在必须采集的常规属性和 Opt-in 敏感属性，前缀无法区分采集政策；tracer 级预过滤白名单只挡了导出路径，快照 ring buffer 是第二个独立出口，两个出口规则不同步
- 教训：敏感数据出口的过滤规则必须是精确枚举键集合（与语义常量同源生成），且每个出口（导出 span、ring buffer 快照、日志桥、自检 API 序列化）都要有独立的秘密哨兵测试注入全部敏感键逐项断言缺席；审查中该哨兵测试抓到真实漏洞。命名空间信任不能替代键级白名单
- 来源：2026-10-26 OTel 观测补全 T10 哨兵测试（plan-261024-otel-observability）

### P059: 可观测组件的重复 configure 会泄漏全局 Provider——可重入装配必须有发布缓存

- 现象：profiling 与 otel 两开关先后触发 `configure_observability` 时，旧 TracerProvider/导出线程不被回收；多次 restart/重配置后句柄累积，degraded 但"已发布"状态被误报为健康
- 根因：全局 TraceProvider/MeterProvider 只在首次设置时生效，后续 set 无效但新组装的对象（线程、导出器、sampler 句柄）仍被创建并存活；无发布缓存时每次 configure 都重建全量组件
- 教训：凡涉及不可逆全局单例的装配函数（OTel Provider、全局 logging handler），必须实现 `_published` 式发布缓存：已发布则复用既有句柄、只更新可变状态；组合根的生命周期 contextmanager（configure→build→yield→shutdown）要与该缓存配合，保证 shutdown 一次性、幂等
- 来源：2026-10-26 OTel 观测补全 T3 质量复审（plan-261024-otel-observability）

### P060: 关联字段扩展后，搜索等待条件也必须随之收紧

- 现象：为 LLM 和工具 Span 传播会话 ID 后，旧冒烟按任意会话匹配返回了尚无根 Span 的局部 Trace。
- 根因：旧查询假设只有 Agent 根 Span 携带会话 ID；采集和查询之间的隐含合同没有显式表达。
- 教训：按会话搜索执行结果时同时要求根操作名，日志必须在对应 Span 结束前生成；出口验证要比较 stderr、Jaeger、Loki 的实际摘要与标识。
- 来源：2026-10-26 执行摘要改进。

### P061: Span 代理必须继承 OTel API 类型才能传播父级

- 现象：HTTP 和 invoke_agent 分属不同 Trace；代理看似暴露 get_span_context，但 Agent 仍另起根。
- 根因：get_current_span 检查 isinstance(Span)，普通包装类被替换为 INVALID_SPAN；仅使用假 Span 的单测没有发现 SDK 类型约束。
- 教训：安全属性代理实现 API Span，显式代理 is_recording/update_name；用真实 SDK 验证 HTTP、SSE 子任务和手动 Agent Span 的 trace_id 与 parent_span_id。搜索和计数必须按 Agent 子树，不能假设 Agent 永远是 Trace 根。
- 来源：2026-10-26 HTTP/Agent 链路 Bug 修复。


### P062: Exemplar 必须在对应操作的 span 退出前记录

- 现象：真实 SDK 测试发现工具耗时 exemplar 的 Trace ID 正确，Span ID 却指向父 Agent。
- 根因：tool_execution 的 record_execute_tool_duration 放在外层 finally，执行时工具 span 已退出，current span 回退为 Agent。
- 教训：需要关联具体操作时，把 histogram 记录放在对应 span 的 finally 内；使用真实 SDK 验证 Agent/LLM/工具 exemplar 的 Trace ID 和 Span ID，不能只验证同 Trace。
- 来源：plan-261027-tempo-correlation，tests/infrastructure/observability/test_exemplars.py（RED→GREEN）。

### P066: 观测契约测试须隔离日志级别缓存

- 现象：新增 N-KB Trace 测试独立通过，先于既有 HTTP 观测测试运行时，后者 11 个完成日志断言失败。
- 根因：新测试在默认级别调用 logger.info，缓存 INFO 未启用；旧测试用 monkeypatch 直接修改 logger.level，不会触发 logging 的缓存失效机制。
- 教训：观测测试除恢复全局传输包装、provider 绑定和注册标志外，也要隔离会被调用路径更新的日志缓存。新 fixture 临时替换目标 logger 的缓存并恢复原对象，合跑完整观测组确认顺序隔离；修改测试日志级别时优先使用 setLevel。
- 来源：plan-261029-link-nkb-traces，相关合跑 RED 11 failed/89 passed，隔离后 GREEN 100 passed；完整观测组 224 passed/1 skipped。

### P069: 后台关联必须绑定业务归属而非领取时的上下文

- 现象：后台 review/Curator 可能继承触发对话；委派被前台或后台全局 tick 领取时父链不同；跨组回归还出现 HTTP 正文被提前截断。
- 根因：asyncio 派生任务复制 OTel 上下文，清理业务 ContextVars 不等于断开 Trace；全局 tick 会领取不同委派的成员；旧测试注入4字节预算后仅恢复详情配置，遗漏 HTTP 缓冲和日志预算。
- 教训：先定义同步父子与后台独立 Trace+Link 的边界。队列/委派在创建事务保存仅含 traceparent 的元数据，执行按所属记录恢复，缺失时独立成根而非使用领取者；真实 SDK 验证双父并发、恢复、重连、取消和错误返回。修改跨模块配置的测试必须恢复所有消费者，不能只恢复单个配置对象。
- 来源：plan-261031-fix-agent-trace-ingress；首次入口RED 14项，状态补充RED，预算隔离最小复现RED 9项；扩大回归3996 passed/1 skipped。

### P068: Agent Trace 存在不代表后台业务入口完整

- 现象：定时拍照任务有 Agent Trace 和 exemplar，但根节点直接是 invoke_agent，缺少定时任务入口及后续投递。
- 根因：只有 Agent 执行创建 Span，ScheduleRunService 未在共享 claim 入口建立覆盖整个生命周期的父 Span。
- 教训：后台任务在业务执行入口创建 Span，跨 await 保持上下文并覆盖结果投递；同时验证自动与手动路径的真实 SDK 父子关系，不能只凭 exemplar 存在判断完整性。
- 来源：Trace 071740bf92e0c90e32fef86b800b1e5b；test_schedule_span_contains_agent_and_delivery 两入口 RED 缺少入口 Span，修复后通过。
- 同类入口：ACP 的 acp.request 由 SDK 自动创建，CLI 只有 gateway.message，不能假定不同协议具有相同自动埋点。对比真实根 Span 与 scope 后，在 CliChatAdapter 单次消息边界补 cli.request，覆盖流式和非流式；证据见 verify-261031-fix-cli-entry.md。

### P070: 补入口 Span 必须复用已有详情能力并验证实际载荷

- 现象：chat 已支持脱敏输入输出，后续 gateway.message、schedule.execute、task.run 等入口仍只有根 Span、状态和完成摘要。
- 根因：入口作用域没有将 details 传给 _complete，调用方也未采集载荷；新增真实 SDK 测试仅验证父子关系、生命周期和状态，没有请求/结果断言。规范同时残留定时任务“不记录任务 prompt”，与默认保留脱敏有效信息的权威原则冲突。实现与验收遗漏是主要原因，错误的局部约束是共同原因，不能归咎于缺少现有详情能力。
- 教训：修复可观测问题须按全部业务入口列出请求、实际结果、异常和流式关闭路径，复用 project_details 与有界流累积；先看 payload 断言失败，再验证同 Span 的完成日志、安全限长与故障隔离。补层级不能视为入口验收完成；局部禁正文规则不得覆盖统一脱敏详情通道。审查发现流式 finish 和异常字符串化也可能抛错，须故障注入证明原业务异常与取消不变。
- 来源：2026-10-31 修复入口 payload；第一轮 RED 12 failed/30 passed，同类入口 RED 4 failed/23 passed；故障隔离 RED 2 failed；飞书图片/卡片 RED 2 failed；证据见 verify-261031-fix-entry-payloads.md。
- 再次复核：Curator 只将 summary_so_far 写入 output，旧测试仅断言字段存在，未验证候选、迁移与模型结果，导致同类遗漏再次被错误验收。补实际内容断言先RED 2项；另复现后续失败/取消丢失已完成迁移RED 2项。修复后140项通过。新增短/长输出分开验证，防止截断先移除敏感字段使脱敏测试假绿；投影故障与取消组合验证原取消不变。见 verify-261031-fix-curator-payloads.md。
- 外部记忆复核：HTTPX 自动埋点不能覆盖共享 urllib 客户端，mem0 的 threading.Thread 也不自动继承 ContextVars；仅有 execute_tool 无法覆盖自动召回与回合同步。沿共享传输层补 CLIENT、在启动线程处复制上下文，并在公共管理层区分 provider 操作；对内部捕获异常、返回 success=false、等待超时后后台继续等分别保留真实状态与原 Trace。证据见 verify-261031-fix-memory-tracing.md。

### P067: 保留卷映射不能替代历史样本与有效配置验收

- 现象：共享观测迁移复用了全部八卷，Trace/Log/Metric/Grafana固定样本一致，但Pyroscope最早61个分钟桶减少。
- 根因：原Pyroscope为local-only；168h compactor配置未覆盖本地4h低磁盘清理。v1.21.1磁盘比例单位偏差结合不足10GiB空间，使启动清理成为高置信度原因；实际删除事件缺少旧Debug证据，不能伪称直接证明。零阈值修复也无效，因为该版本只接受正数覆盖默认值。
- 教训：切换前保存实际挂载、历史查询及必要原始块备份；新服务就绪不代表历史完整。持久bucket与本地热数据策略分别验证，检查版本真实默认值及覆盖条件。发现不可恢复的历史缺口必须如实保留验收限制，不能用聚合快照伪造原始样本。
- 来源：plan-261029-split-observability-stack、D079；源码核对与双端固定窗口查询。

### P071: Grafana 新导航须覆盖子路径与历史图例

- 现象：AgentRun 来源大盘初版原始指标链接使用 /explore，子路径部署会丢失前缀；历史来源统一显示名还让 p50/p95/p99 与模型/工具均值曲线重名。
- 根因：初版契约只检查链接存在 bucket 名和历史显示名，没有验证导航目标与图例保留的信息。
- 教训：同一大盘的原始指标查看优先使用相对 ?viewPanel 跳转并携带时间/筛选参数；历史来源显示须保留分位数、调用类型和动态标签后缀。配置测试检查目标面板真实存在与后缀，后端查询再验证指标/exemplar/Span 一致，不能用 JSON 字符串存在代替行为语义。
- 来源：plan-261031-observe-agent-run-sources，扫描发现2项并修复，统一241项通过；8来源24 exemplar经Prometheus/Tempo验证。

### P076: 执行账本必须验证跨业务取消与故障收尾

- 现象：AgentRun 已取消但 TaskRun 仍运行；终态写失败被重复收尾覆盖成所有权错误；数据库退出清理失败跳过其他子系统；委派重启后丢失已知父执行。
- 根因：通用执行身份、异步 Task 控制、业务尝试和旧 capability 分属不同生命周期；只测各层成功路径，未定义责任交接及故障分类。
- 教训：显式用户取消、进程退出和所有权丢失分别表达；用真实 Graph/Chat/业务账组合验证状态及租约释放；收尾只由当前责任方执行并保留原始异常，各子系统关闭独立隔离。新账本父身份独立持久化，恢复时不从旧授权标识猜测关联。真实装配测试必须恢复发布到模块的全局观测设置。
- 来源：spec-261101-model-agent-runtime-er 核心规范审查 R1–R9 及红绿修复。

### P072: 后台派生 AgentRun 必须显式声明本次执行来源

- 现象：Trace b99f52a64f534011b9d0c4c1d00b92f6 的 skill.review 根 Span 为 other，内部 invoke_agent 及 exemplar 序列为 api。
- 根因：SkillEvolutionService 默认 ingress_source=None，外层观测回落 other；内部请求省略受信 gateway.source，ChatCompletionService 构造 RunContext 时默认 api。复用用户会话不等于继承该次运行入口。
- 教训：后台派生入口在公开编排边界确定固定来源，同时传给业务入口观测和内部受信请求；显式 curator 等来源保持原值。分别验证原会话来源不变、真实 Chat 快照、SDK exemplar Span 身份及实际后端标签，不通过改名指标或重写历史掩盖上游缺失。
- 来源：verify-261031-fix-skill-review-source；RED 3 failed/23 passed，GREEN 276 passed；Docker 合成真实审查/Chat快照通路验证 skill_review 与 curator 的根Span/Agent/exemplar一致。

### P077: 跨平台测试应验证底层合同并复现真实打包环境

- 现象：SQLite 已切换 DELETE 且数据完整，测试仍因 -shm 路径存在失败；macOS 归档夹具偶发混入 ._. 成员，正式导出器却未产生该问题。
- 根因：把底层侧文件生命周期误当数据库模式合同；测试打包遗漏正式导出器的 COPYFILE_DISABLE 环境约定，未主动制造扩展属性。
- 教训：以底层实际返回值、持久数据和并发保护验证安全，不直接 unlink 侧文件追求通过。归档夹具复制完整环境，并用真实扩展属性构造反例；不能放宽导入清单校验来容忍夹具污染。
- 来源：D086/D087；原失败与真实 macOS 元数据反例均完成红绿闭环，相关282项存储及212项归档回归通过。

### P078: 宿主执行面按严格扫描门控，warning 必须在内容侧修复

- 现象：定时任务 host_terminal skill_script 解析报 `skill_script_not_found`（Trace e293cdb4b8331cf1b9e7c1e9546d2d63 span 24b647be05bb4fa3），而 skill 磁盘与 registry 均在、enabled、readiness=available，仅 `last_scan_status=warning`（format_warning，SKILL.md 缺中文别名括号）。
- 根因：`resolve_script_bytes` 按 `last_scan_status="ok"` 严格门控，扫描 warning（即使扫描层设计为非阻断入册）会静默使已授权定时任务失败；错误码 `skill_script_not_found` 无法区分"不存在"与"格式瑕疵被拦"。
- 教训：宿主执行面比聊天暴露面更严格是设计决策（用户确认，曾试放宽为 format_warning 白名单后改回严格门控）：扫描 warning 必须在 SKILL.md 内容侧修复并重扫（`POST /chat/skills/refresh`）后才能执行脚本，禁止用放宽下游门控的方式绕过内容问题；同时核对策略文件（host-terminal-policy.yaml）规则 sha256 与脚本一致并升 version 触发快照重载。排障时先对比 registry 的 last_scan_status/error 与 skill 可用性展示的差异。
- 来源：fix-bug workflow；内容侧修复后重扫 status=ok，严格门控测试覆盖 format_warning/injection_warning/None 阻断分支。

### P083: 可编辑投递方式不能改成来源级强制默认值

- 现象：用户希望飞书来源定时任务可在 Dashboard 切换为 silent，初版却在创建、迁移及执行层强制禁用所有飞书通知，前端没有新增编辑入口。
- 根因：把一次任务的可编辑投递选择误解成整类来源的默认策略；Dashboard 还按当前 delivery_target=origin 判断来源，切为 silent 后会丢失对来源会话的编辑保护。
- 教训：分别核对创建默认值、显式更新、省略字段及运行消费四个合同；来源身份使用持久 origin，投递类型只表达当前选择。通过 origin→silent→origin 往返校验来源地址和独立会话不变，禁止在执行层按平台覆写用户配置。进一步通用化时将来源与显式接收目标分离，服务端解析会话身份；导入前冻结本机证据，防止同批写入自证，证据故障仍保持条目级失败隔离。
- 来源：2026-11-05 定时任务投递编辑需求澄清；修正 Dashboard API/FE，恢复创建、迁移和执行层原行为，补充应用层与接口回归用例；单测按项目默认策略未执行。

### P084: 飞书群提及夹具必须匹配真实 SDK 消息结构

- 现象：新群已加入机器人并发送提及消息，定时任务接收列表仍无该群。
- 根因：真实消息含 @_user_1 与 mentions 数组，适配器只认 </at>，在 Gateway 创建会话前返回；旧测试仅使用手工 XML 夹具。
- 教训：先沿 API、registry、入站过滤追踪缺失边界，再用飞书真实返回结构建立回归；提及匹配需消费已验证元数据并保护完整 token 边界，不能靠手工写入 registry 掩盖入站问题。
- 来源：2026-11-05 群投递目标缺失排查，修复 app/interfaces/feishu_im_adapter.py 并补 tests/interfaces/test_feishu_im_adapter.py；单测未执行；用户重新提及后已核验真实入站：目标群记录为 chat_id，接收列表 API 返回 delivery_available=true。

### P085: 单一动作跨多份存储时各分支必须对齐真实物理效果

- 现象：技能 photo-and-upload 的 Dashboard 健康状态显示 archived，与注册表 available/ok 不一致；对技能删除单个关联文件后整技能从注册表消失。
- 根因：manage_skill 的 REMOVE_FILE 分支照搬 DELETE 语义（registry.delete_skill + usage.set_state("archived")），而 loader.remove_linked_file 只移走单个关联文件、SKILL.md 仍在；重扫按磁盘恢复注册表，但 scan_now 不更新 usage，两份记录漂移出"注册表可用、usage=archived"残留。
- 教训：一个写动作横跨文件系统/注册表/使用记录多份存储时，每个分支的 registry/usage 更新必须与 loader 的真实物理效果一一对应，不得复用其它动作的存储更新代码；为"扫描后自动恢复"写代码时要同步设计对账的失败语义（本例 fail-fast：任一恢复失败 scan_now 整体失败，不降级 warning、不产出伪成功报告）。排障先对比 usage.state 与 registry last_scan_status 两份独立记录。
- 来源：2026-11-05 iterate-feature（spec-261105-skill-usage-state-reconcile）；修复 manage_skill REMOVE_FILE 分支与 scan_now fail-fast 对账，33 个新测试覆盖；结果验收 3 维度扫描 0 违规。

### P086: HTTP 观测收尾的正则脱敏也会阻塞整个服务

- 现象：制品 E2E 的 inline 超限请求已经返回 413，下一条 21MB 文件上传与 Dashboard、health 一起无响应；两次 py-spy 栈均停在主线程 sanitizer.py 的 pattern.sub。
- 根因：HTTP 中间件在事件循环内同步投影请求详情；凭据和 URL 规则的无边界贪婪前缀对 262145 个连续 a 逐后缀重试。另有 multipart 截断路径在解析文件元信息前对整个原始文件正文脱敏，放大处理成本。
- 教训：先由真实栈和独立进程限时测试区分业务返回与日志收尾；凭据规则从完整词元边界匹配并避免重复回溯，multipart 文件正文不送入文本脱敏器，截断文本字段单独保护。E2E 不能只断言拒绝状态，还要限时检查后续请求可用。
- 来源：2026-11-06 Dashboard E2E 无响应修复；RED 4 failed，另补URL前缀兼容红绿测试4项；针对性 GREEN 55 passed；观测/安全/架构回归341 passed、1 skipped，制品接口等143 passed；Docker 制品 E2E 通过。

### P087: Collector 属性白名单必须逐个核验 Link 出口

- 现象：Langfuse 分流设计预期通过现有 transform 统一清理属性，源码核验发现 Link 不在可遍历上下文内。
- 根因：Collector contrib 0.137.0 的 transform 仅遍历 resource/scope/span/spanevent；redaction 也未处理 Link。span.links 为 ptrace.SpanLinkSlice，String/ParseJSON 不能读出或重建其身份与属性。正常业务 Link(parent) 无属性不能证明出口已封闭。
- 教训：新增平台出口先核对真实版本的数据访问能力；既要保留关联又要清理属性时，在该分支增加声明 MutatesData 的最小 processor，使用恶意 Link 属性与原后端副本对照验证，不以配置成功或正常样本代替安全证据。
- 来源：2026-11-06 接入 Langfuse 计划 T2 实施前核验；固定0.137.0 ocb镜像与Go测试通过，真实双端哨兵证明仅Langfuse副本清理、Tempo原Link属性保留；2026-11-07专用Docker验收16/16最终通过。

### P088: 重启期间的指标增量验收必须绑定当前实例

- 现象：真实模型与 calculator 调用成功，Tempo、Langfuse 和 Loki 均能查到执行，但并发验收仍在 Prometheus 增量阶段超时。
- 根因：测试使用全局 sum(nagent_agent_runs_total) 作为基线；业务容器重建后旧 service_instance_id 时序尚未过期，随后旧时序退出查询结果，使总和下降，不能代表当前实例本次执行的增量。
- 教训：从本次业务自检读取 instance_id，指标前后查询固定 service_instance_id；并发用例各自保留独立 Trace，再串行汇总报告，不把历史实例退出误判为导出失败。
- 来源：2026-11-07 接入 Langfuse 计划 T3，真实双端操作树与用量核验定位假失败；实例过滤的回归及随后并发场景通过。

### P089: 缩小观测内存要同时验证启动与内部预算

- 现象：Langfuse小数据量部署仍占较多内存；直接压ClickHouse到512MiB会拒绝查询，Web384MiB old-space会在启动时触发V8 heap OOM。
- 根因：容器硬上限不等于数据库缓存、诊断缓冲和线程池预算；程序代码映射、运行时原生开销、启动迁移与健康探针也占内存，数据少不意味着基础占用可任意缩小。
- 教训：同时限制堆/缓存/后台池/查询并发，并用真实启动、常规入库查询和历史样本验证下限；给Web/ClickHouse实测余量，不能只把mem_limit数值改小。保留既有数据卷与采集合同，资源预算独立于详情限长和保留期。
- 来源：2026-11-07观测内存精调，总上限10GiB降到4.25GiB；小内存Docker常规验收3/3通过。

### P090: 缓存写的已知零必须与命中率准入同步

- 现象：真实 OpenAI-compatible 请求的 Tempo/Langfuse 四桶用量与 Prometheus 原始 Token Counter 一致，但缓存命中率为空，两个 eligible Counter 未产生。
- 根因：openai_compatible._report_openai_usage 将协议不适用的缓存写明确报告为整数0；telemetry_semantics.record_inference_tokens 仍要求写桶未知，未同步新表示，旧单测只覆盖 None。
- 教训：区分未知、不适用与已知零；跨 Span 和 Metric 的派生准入须覆盖真实 adapter 输出，并对账同一实例的原始 Counter 增量及同一批 Trace。OpenAI 命中率分母 Ti+Tic 兼容显式0和旧调用缺席，不能把无计数器当作零流量或查询误差。
- 来源：2026-11-08 OTel/Langfuse 一致性核验；原始快照见 locals/e2e-reports/metrics-consistency-261108/，4个回归组合先红后绿。

### P092: 模型展示不能被归一化响应别名覆盖

- 现象：Langfuse cost 按模型仅显示 bge-m3 与 other，ark-code-latest 请求的费用落入 other。
- 根因：telemetry_semantics 将未登记响应别名归一为 other；Collector 先写请求模型、再无条件写响应模型，覆盖已识别的请求展示名。费用及受信计价身份本身正确。
- 教训：请求模型、响应模型和计价身份分开保留；展示优先已识别请求名，响应仅兜底，不让占位值覆盖有意义的身份。按实际存储版本查询 events_full，而非仅检查旧 observations 表。
- 来源：2026-11-10 会话 dashboard-dc8379ed-599b-44ef-9524-e4ecd1127ed4；四个真实 GENERATION 与 Collector 回归测试先红后绿。

### P093: bind-mount 配置的容器不会随文件更新重载

- 现象：评估 E2E 三元对账 Loki 腿全 MISSING；Loki 有 gen_ai.evaluation.result 行但为 log_event_unknown 业务形状（message 含事件码、无 result_id 评估信封），otel-collector 容器同时处于 unhealthy。
- 根因：otel-collector.yaml 为 ro bind-mount，collector 仅启动时加载一次；T11 评估投影分支写入配置晚于容器上次启动（34 小时前），运行实例没有评估投影分支。docker/restart.sh 只重建 n-agent 栈，不重启观测栈容器。
- 教训：依赖采集端投影的 E2E 断言（如评估事件信封）执行前必须确认运行中 collector 加载的是当前配置——版本漂移时先重启 collector（docker restart n-observability-otel-collector-1）再断言；"文件已改"不等于"运行中生效"。unhealthy 健康状态可作为配置漂移的旁证但不能替代显式确认。
- 来源：2026-11-11 评估 E2E recon Loki MISSING 排障；重启 collector 后 healthy，教训同步 eval-e2e 重跑验证。

### Dashboard 实验部署：Judge 就绪不等于正确性定义可用

- 现象：配置 Judge 后 capabilities 的 judge_ready=true，但 experiment_item 中没有正确性评分器；启动日志提示旧 agent.answer_correctness@v1 内容冲突。
- 根因：当前数据库保留不可变旧定义，新的 Judge 模型使预设定义内容改变；批量注册在首个版本冲突处中断，后续实验镜像未登记。单元测试的全新数据库无法暴露部署数据差异。
- 教训：启用或更换 Judge 必须同时验证配置预算、实际兼容定义与导入数据；冲突时为新内容生成稳定新版本，不覆盖旧定义、不复活旧在线开关，继续登记后续镜像。保留带旧定义的重启回归，并在部署后只读确认目标评分器可选。
- 来源：2026-11-13 Dashboard 发起实验；先复现 preset 模型变化的版本冲突，再实现内容摘要后缀版本并验证幂等。

### P091: E2E清理须用真实HTTP形状验证中断路径

- 现象：正常calculator对账会话均已删除，运行中断时清理却报ValueError，活动Run未立即取消。
- 根因：清理代码及首版单测夹具把Run列表的身份写成run_id，实际HTTP列表透传账本字段id；成功路径在查询Run之前已删除会话，因此无法暴露此分支。Python finally也不能覆盖默认SIGTERM或强制终止。
- 教训：请求前登记精确会话归属；每次调用finally清理并回读，Shell中断先终止客户端再重放清单，避免会话重建竞争。涉及取消的夹具使用真实协议字段，并以运行中Agent调用的SIGTERM验证兜底，清理失败不得宣称通过。
- 来源：2026-11-08数值对比E2E生命周期精调；错误Run身份先红后绿，真实活动调用SIGTERM后确认会话不存在、探针已移除，证据位于 locals/harness_tmp/compare-session-lifecycle/。

### P094: 数值评分不能用布尔通过数替代展示

- 现象：实验78537dfe15ea498aadda9bab380ebc7a的正确性评分为1.0、任务成功，Dashboard却显示通过0、失败0。
- 根因：experiment_overview只累计passed=true/false，数值结果passed=null；前端仅渲染这两个计数，未展示typed_value对应分数。
- 教训：评分与通过判定是不同语义；数值指标展示评分数、均分、最小/最大值，无明确布尔判定时展示不适用，不擅设阈值。覆盖满分、零分、部分分、布尔及异常结果，并验证API聚合与实际DOM两端。
- 来源：2026-11-14实验汇总修复；后端缺numeric_count和前端满分仍显示0的回归测试均先红后绿。

### P095: 场景证据补齐必须同时闭合评分输入与删除依赖

- 现象：N-KB场景缺版本、mem0测试事实不可检索、Judge看不到工具/协议及Task制品，且场景报告可能从明文缓存继续返回已删答案。
- 根因：知识库工具投影漏身份；mem0预置走异步抽取；quality槽仅有聊天文本；场景检索保存在scenario_evidence却未纳入删除索引；报告正文绕过源快照生命周期。
- 教训：真实观察证据补入评分时同步核对身份投影、反向索引和tombstone准入。独立内容快照哈希不能冒充上游版本，未知版本按文档身份保守撤销；评分合同升级新版本而不覆盖旧定义。测试事实直接写入专用空间，副作用前落intent；报告只存证据引用，按样本采集时间计算TTL，读取前后复核删除与过期。
- 来源：2026-11-14扩展E2E场景收尾修复；真实6题硬断言通过、5题语义复评1.0，受批准预算限制剩余1题未复评；相关新增反例先红后绿。

### P096: 恢复清理与截止测试必须覆盖跨身份、跨租约及双时钟

- 现象：源会话删除不撤销场景样本；恢复收养一条过期资源后可能清理另一条活跃资源，或在writer未停时删文件；Task截止首次修复仍在生产中刷新预算。
- 根因：身份索引只登记末轮run；恢复释放范围扩大为整个execution且未检查未选中writer；测试将Unix时间与monotonic模拟成同一时间基准，掩盖截止换算错误。
- 教训：删除依赖取正式session/AgentRun关系而非TaskRun数字ID；恢复操作显式限定收养集合，并按该执行所有writer状态决定存储清理。截止先算任务年龄再映射单调时钟，测试用现代epoch和独立小值monotonic；不要用会自动前进的假分页掩盖未传cursor。
- 来源：2026-11-14扩展E2E代码审阅，新增反例先红后绿，1906项回归及两组独立复审通过。

### P097: 评分来源展示必须贯通全部实验生产路径

- 现象：线上评分能展示会话，实验评分批量显示未关联；最初只补列表投影仍无效。
- 根因：execute/replay 评分 target 未传 session_id/run_id，实际身份散落于业务执行返回、冻结证据和源样本，展示层无法凭实验项ID还原。
- 教训：增加来源字段时同时验证线上、execute、replay、命令型、CLI/ACP 等生产路径；区分预分配会话、实际会话与 conversation_id，身份对不可混搭。历史恢复只依赖校验后的证据与账本，使用独立审计补充记录保留原始幂等 hash，不直接改写冻结样本。
- 来源：2026-11-19，实验评分会话关联修复及 52 个样本的恢复盘点，执行证据见 locals/harness_tmp/experiment-identities-inventory.json。

### P098: 会话来源推断必须覆盖预创建入口

- 现象：筛选实验时看不到多数真实实验会话，45 条历史会话被标成 dashboard。
- 根因：场景适配器先通过 Dashboard 创建会话，缺省 source=dashboard 已持久化；后续对话入口的实验前缀推断不会覆盖既有来源，历史迁移又只处理 api。
- 教训：来源分类必须在最早持久化入口统一生效，同时核对显式渠道与默认渠道。前端过滤异常先比较真实 source 分布，不只检查筛选控件；迁移覆盖所有默认创建路径且保留明确渠道。
- 来源：2026-11-19，实验会话筛选修复；SessionService 与 SQLite 迁移回归 RED 3 failed，GREEN 113 passed。

### P099: 评估视图上线前必须验证目标类型的生产环存在

- 现象：线上评估-会话评分页（target_kind=session_feedback 锁定视图）恒为空，而运行评分同构查询正常返回 885 条。
- 根因：spec-261119 把会话评分实现为纯前端入口拆分（明确不改业务层），但 target_kind=session_feedback 在部署中没有任何生产路径——人评 UI 只覆盖 agent_run（Run 详情反馈），无 session_feedback 定义、无提交入口，账本 0 条 human 结果；查询层、JOIN、双分支过滤全部正确，空态是生产环缺失而非查询缺陷。
- 教训：新增按目标类型/场景拆分的评估视图时，先核对账本中该目标类型的真实分布（GROUP BY target_json kind、provenance），生产端与消费端必须同批落地或明确声明"数据来源 TBD"；排除查询缺陷的证据链是"存储零行 + API 过滤复现 + 全局 provenance 分布"，不要在确认数据存在性之前先怀疑查询层。
- 来源：2026-11-23，会话评分无数据修复（补 feedback.session_helpful 定义 + session_lookup 核验 + chat.js 会话反馈入口）；回归 12101 passed。

### P100: Langfuse摄取静默失效先查collector exporter与MinIO磁盘

- 现象：会话 dashboard-a2f0d2d5 未上报 Langfuse；实为 Langfuse 摄取对所有会话全部失效——collector `otlphttp/langfuse` exporter 报 langfuse-web 500 并 Dropping data，Tempo 管线正常，应用与 collector 主进程均无异常。
- 根因：Docker Desktop 虚拟磁盘（Docker.raw 128G）内部空间耗尽，MinIO 触发 minimum free drive threshold 对事件 blob 上传返回 507，langfuse-web 转 500，collector 判定 permanent error 直接丢弃；宿主机 df 有余量不反映 VM 内部。次生：otel-collector.yaml 被重新生成（新 inode）使单文件 bind-mount 失效、健康检查崩溃循环，主进程持旧内存配置仍可用（呼应 P093，须 force-recreate）。
- 教训：Langfuse 静默失效的排查入口是 collector exporter 错误日志与 langfuse-web 的 S3/XMinioStorageFull 错误，按"应用采样->collector->langfuse-web->MinIO"逐层取证据；磁盘满只看 Docker VM（`docker system df`、Docker.raw），4.76.0 events_only 合同下 legacy traces/observations 表恒空，验收查 default.events_core；被 500/permanent drop 的数据不可补报，Tempo 副本不受影响。
- 来源：2026-11-24 会话 Langfuse 上报缺失修复；builder prune -a + image prune 回收 76.75GB 构建缓存与 dangling 镜像，实测新会话 trace 恢复入库 events_core。

### P101: 会话模型的请求级路由应覆盖自动压缩

- 现象：对话主调用切换到会话所选 Provider 后，自动上下文压缩仍会把历史发给全局 Provider。
- 根因：聊天 Graph 主节点与上下文压缩器各自持有模型调用入口，只有主节点消费了本轮覆盖。
- 教训：变更会话模型路由时，核对同轮处理中的全部模型调用。用运行级配置把同一 Provider 和模型传给主节点与压缩，并分别验证两条路径。
- 来源：飞书会话 Provider 与模型切换。

### P102: 定时执行取消需要与调度循环隔离

- 现象：宿主休眠后一次定时执行停在 running，后续定时任务全部漏跑，HTTP 健康探测仍通过。
- 根因：Agent 租约过期会取消执行器，取消异常穿过调度用例退出轮询；健康状态只读取配置。
- 教训：区分子执行取消和调度器关闭。子执行取消时写入业务终态，轮询意外失败时记录异常并按已有周期重试。健康探测读取运行状态，并暴露最近一次成功轮询时间。
- 来源：2026-12-13 定时任务停摆修复。

### P103: E2E 批量失败按"观测栈健康->索引滞后->外部fixture漂移"顺序排查

- 现象：全量 E2E 首轮 0/12 对话用例全部 `trace_incomplete`（Trace 采集初始化失败: ValueError）；第二轮单用例 acp-weather-chat 连续 3 次取不到 Trace 而其它用例正常；评估套件三元对账 Langfuse Score 回读恒 0/3。
- 根因：三类环境/数据问题叠加。(1) pyroscope 容器 5 天前 OOMKilled（上限 192MB），profile 信号 upload_failed 使 OTel 自检整体 degraded，trace_report 对自检严格要求 healthy 即初始化失败；traces/metrics/logs 均正常。(2) Tempo 搜索索引滞后超过采集器 30s 超时，Trace 稍后完整可查。(3) 外部 fixture 漂移：用例目标网站下线；mem0 SaaS 账号真实记忆（"西瓜取代樱桃"）覆盖了用例预期，且写入 429 限流；evaluation_e2e 硬编码 score name judge-v1 而指标定义已升 v3（payload 实际 judge-v3）。
- 教训：E2E 批量失败先查 `/chat/observations/otel` 自检与观测栈容器状态（Exited/OOMKilled 优先于查应用）；单用例取不到 Trace 时先手动复现 Tempo TraceQL 再定结论（索引滞后 vs 未上报）；断言外部 SaaS 数据的用例（mem0/memories、Langfuse score name）禁止硬编码版本或账号状态，应从账本冻结 payload 动态提取；工作区文件冲突用重命名保留（沿用 .pre-YYYYMMDD-backup 先例）而非删除。
- 来源：2026-12-15 全量 E2E（保留会话模式）修复；pyroscope 重启恢复 healthy、score name 改动态提取后评估 4/4，最终聚合 18/18。

### P104: 评估核验需调用真实制品端口与远端响应

- 现象：对话功能用例通过，任务交付物评分抛 AttributeError，Langfuse 回读持续标记 unverifiable。
- 根因：终态服务协议与实际 ArtifactService 方法名不一致；聊天创建路径把任务关联交给 LocalEvidenceStore；Langfuse v3 默认返回核心字段，实际评分对象位于需显式请求的 subject 中。
- 教训：装配测试需通过实际制品端口执行注册项查询和提交修订读取，并通过实际账本回读任务关联。远端回读测试使用实际版本的字段分组、对象结构与游标形态。
- 来源：2026-12-19 全量 E2E 回归。

### P105: 任务终态与制品登记是不同的持久化进度

- 现象：双文件任务已成功登记制品，冻结的评估结果却认为两件都缺失。
- 根因：任务状态和完成意图先持久化，终态核验在制品登记回调之前读取了空集合。
- 教训：完成事件记录制品登记待完成，回调结束后按任务运行键写入完成信号。扫描等待该信号，再判断缺件，并从对应工作进程的真实 Trace 绑定评分。
- 来源：2026-12-19 全量 E2E 回归。

### P106: 短生命周期入口需排空采集队列并合并计数增量

- 现象：CLI/ACP 回合可以完成，评估账本没有相应样本或采集计数，ACP Trace 偶发缺少 Agent Span。
- 根因：命令进程没有启动采集消费者，ACP 测试驱动直接终止子进程。多个消费者共用账本时，整行写入还会覆盖其他进程的计数。
- 教训：采集消费者在命令的事件循环中启动并在退出前排空。ACP 驱动先关闭输入流；共享计数用 SQLite 事务合并增量。
- 来源：2026-12-19 CLI/ACP E2E 回归。

### P107: 回执豁免要贯通提示、采集、评估和综合分

- 现象：提示要求返回任务 ID，采集模板未覆盖带 ID 的纯回执。即使新版评估跳过了回执，综合分仍可能因非空回答判为缺证。
- 根因：采集依赖封闭模板，评估按定义版本消费适用性，综合分原先只看回答是否非空。
- 教训：用同一条受信创建记录贯穿验证 ID、适用性、跳过原因和综合分。必须同时测试错 ID、跨快照、额外回答及未覆盖的执行 Run。受理轮分值不能证明制品已交付。
- 来源：2026-12-19 线上会话评分复核与修复。

### P108: 评估器版本收敛不能依赖一次性回填标记

- 现象：测试部署中预设评估器仍启用旧版本，采集快照按新版语义判定回答相关度不适用，旧版评分器却产出 0.0，综合分被拉低。
- 根因：注册默认不启用新版本，启动回填只在迁移标记缺失时执行，已有标记的升级库保留了旧启用状态；单测使用全新库，未覆盖升级部署形态。
- 教训：评估器在线状态必须每次启动与注册都按自然序收敛到最新版本，旧版本同事务停用，管理面拒绝启用非最新版；迁移标记只作历史账本兼容，不能作为跳过收敛的条件。升级路径需以带历史标记与旧 usage 的库验证。
- 来源：2026-12-19 线上会话评分异常排查与评估器版本策略调整。

### P109: 评估跳过原因要与能力门和数据事实同源

- 现象：含图会话的综合分长期显示证据不足，结果细分码却是 price_unknown；普通聊天本应不适用忠实度的指标全部记 intent_unknown。
- 根因：worker 只接了价格上界端口，在 Judge 侧视觉四条件门之前就以价格未知跳过；采集端声明了检索意图参数却无调用方传入，意图恒未知。
- 教训：能力门与价格门共用同一授权闭包并在价格门之前消费，能力关闭落固定码而非预算原因；请求事实在采集入口从本轮请求文本派生后再进入判定，显式检索信号保持可追查，证据完整性和调用状态优先于意图推断。
- 来源：2026-12-19 AgentRun d238b5ce 证据不足排查修复。

### P110: 评估器升版要同步扩展历史消费版本集合

- 现象：answer_relevance v5 升 v6 后，历史任务受理回执 run（not_applicable 收据）综合分在 run-scores 读路径退化为证据不足；升版前这些 run 正常显示 value。
- 根因：worker 派发与读时收据校验共用同一个"最新消费版本"单值表，升版改表值后 weighted_score._verified_receipt 按 equality 只认 v6，历史 v5/v4 产出的 not_applicable 收据被拒，相关性不再移出分母。
- 教训：单值"最新版"表只能服务派发与升版，任何读时校验按版本判等的地方在升版时都会追溯作废历史数据；读路径用 APPLICABILITY_CONSUMED_VERSIONS 历史集合按成员判定，升版时把新版本追加进集合（只增不改），并用合同测试锁定"集合包含最新版"与生产历史版本。
- 来源：2026-12-20 AgentRun ab2783c5 综合分证据不足排查修复。

### P111: 会话清理必须走 manifest 权威入口，禁止按标题模式批量删除

- 现象：2026-12-20 10:21 harness_tmp 自建脚本 clean-history-e2e-sessions.sh 按"id 前缀 + 标题 标准:* "批量删除会话，把用户的 标准验收会话（dashboard/schedule/feishu/delegation/curator/cli/acp/api 前缀共 30+ 个）连同级联资源全部误删；sessions.db freelist 元数据同步损坏（integrity_check 多处 freelist leaf count too big）。
- 根因：绕开了 manifest 唯一删除权威约定，改用标题模式匹配兜底删除；"标准:"前缀是用户标准验收会话的命名，不是 E2E 数据集会话的命名，前缀+标题的组合条件与"历史 E2E 残留"的真实边界不重合。
- 教训：会话删除只走 conversations.sh --cleanup-only / manifest 权威入口（e2e- 前缀逻辑隔离 + sha256 误删守卫）；任何清理脚本删除非 e2e- 前缀的真实产品会话前，必须逐个人工确认清单；harness_tmp 一次性脚本的删除动作要在运行日志中留下完整 id 清单供回溯。
- 来源：2026-12-20 标准会话误删事件（用户于 22:40 发现）。

### P112: 修订分组的混合判定以有值运行为界，静态合同要锁函数体级语义

- 现象：会话评分列表中带任务终态评估的会话综合分显示"未评分（覆盖率未知）"加修订分组备注行，而该会话实际有 v1 评分 1.0。
- 根因：两处叠加——后端 _session_composite 按全部样本输入行归属修订，无值运行（evidence_missing 跳过）也进 distinct，幽灵修订分组把有值会话误判为混合修订，顶层 unscored 且不带 total_runs；前端 compositeScoreCell 的 isSession 分支在列表渲染修订分组备注，与同一提交合同测试"列表保持精简"的文档意图相悖，而测试只锁调用点形态（showNotices），未锁函数体渲染路径。
- 教训：修订分组只描述实际产出分值的归属，无值运行不构成分组证据，混合判定以有值修订为界；静态合同测试声明渲染边界时必须断言函数体级语义（如 helper 在函数体内的调用次数），不能只锁调用点参数形态。
- 来源：2026-12-27 会话"用task 调研博客网站"综合分备注排查修复。

### P113: 报告渲染新增展示内容必须严格以 PROJECT.md 展示约定为边界

- 现象：result.md 结果汇总出现多行判定结论块（依赖清单、必需缺失、槽位计数、覆盖、宏平均）与"### 检查明细"节，用户驳回并要求回退。
- 根因：判定单层化改造时超出 PROJECT.md "E2E 结果展示约定"自行扩展渲染内容——约定只定义单一判定结论块（判定 + 必需/通过/失败/阻断计数一行），检查/失败原因明细的权威载体是终端输出与 report.json，result.md 从未被授权承载。
- 教训：给约定产物（result.md 等）新增任何展示元素前，先核对 PROJECT.md 对应展示约定的逐字边界；约定未定义的展示内容默认不进产物，扩展必须先修订约定再实现；渲染边界用测试负向断言锁死（扩展行与明细节 not in markdown）。
- 来源：2026-12-28 会话"E2E 结果展示约定回退"（result_report.py 检查明细/扩展判定行移除）。

### P114: E2E 评估链大面积失败先排查环境级联，再怀疑代码回归

- 现象：评估 E2E recon 链同时出现 Langfuse Score 500/422、Loki 事件缺失、窗口 Gauge 缺失、kb-isolated-recall TimeoutError 等多域失败；部分失败随运行轮次漂移。
- 根因：环境级联故障单点扩散——Docker VM 磁盘 100% 满（MinIO blob 写失败→Langfuse Score 500）→ 清理镜像后重建撞上宿主 TUN 代理 fake-IP 劫持 aliyun apt（404）→ 观测栈三组件各自带病（collector bind-mount 配置漂移管线拥塞、Prometheus TSDB compaction 磁盘满后僵死 19 小时、ClickHouse 内存超限致 scores 查询 422）。另外 kb-isolated-recall 的 routing 阻断与超时是 N-KB 侧既有契约缺口（响应未回带 routed_index_id，D173），自 2026-12-23 起从未通过，与磁盘/内存故障无关。
- 教训：评估链多域同时失败时按"磁盘空间 → 镜像源可达性 → collector/prometheus/clickhouse 健康度"顺序排查环境，逐组件容器内探针实证后再看代码；每个组件的病是独立的（bind-mount 漂移要重启容器、TSDB 僵死要重启、内存超限要重启），修好一个不等于全链恢复；历史报告的检查结论要按时间线对比归因（检查从未通过 = 既有缺口，检查曾通过后失败 = 回归或环境劣化）。
- 来源：2026-12-29 会话"E2E 评估 2 用例持续失败修复"（recon 链环境级联排查）。

### P115: 跨进程边界的 worker 句柄 token 必须单源权威，fake 形态巧合匹配会掩盖生产缺陷

- 现象：artifacts E2E 1f 任务 cancel 后 60s 未到终态，任务停在 waiting_approval；事件流显示 terminate_requested/cancelled 事件在 claim 后 0.15s 写入，而 worker 在 15s 后以 waiting_approval 收尾覆盖取消意图。
- 根因：三层独立缺陷叠加（P053 同族第四层）——(1) registry claim 事务自造并持久化 worker_token（uuid4），TaskDispatcher.spawn 又自造第二枚 `wt-{run_id}-*`，cancel_task 用 DB token 找 dispatcher 句柄永远 miss，in-process cancel 是死代码、全部 cancel 退化为 terminate_requested；(2) cancel_task RUNNING 分支把 terminate 的任何非异常返回（含 terminate_requested/conflict）当成功返回 cancelled，不落库不复验；(3) registry finish_run 只 CAS claim_lock+version，无终态守卫，迟到 worker 收尾覆盖 CANCELLED。两层 fake（FakeRegistry/FakeDispatcher）各自独立选择同一 `wt_{run_id}` 约定使 token 巧合匹配，单测全绿掩盖生产缺陷。
- 教训：跨边界句柄标识必须单源权威——以持久化侧（DB）签发的 token 为准，消费方（dispatcher）采纳传入值而非自造；服务方法"返回成功"前必须对账 DB 权威状态（状态机服务不能只信下游返回值，CAS 收敛+有界重试是竞态窗口的标准收口）；终态机要有迟到写守卫（终态后任何 finish 只收敛 run 行+审计事件，不改任务状态不触发通知）；fake 不得与真实实现独立选择会巧合对齐的约定，fake 必须镜像真实权威分配（本次把 FakeRegistry token 改为 claimtok- 风格消除巧合）。
- 来源：2026-12-31 会话"E2E artifacts-workbench 失败修复"（cancel 收敛三层缺陷）。

### P117: 身份修复会暴露被身份缺陷掩盖的语义分支冲突，修复后必须复测下游语义分支
现象：任务终态评估样本修复 run 身份（task_runs.id 解析为 agent_runs.id）后，运行评分综合分从误判的 value 变为 unscored/task_internal，终态链权威判分（综合分=终态判分值）在所有评分视图中不可见。
根因：身份缺陷（终态样本 run_id 写成 task_runs.id）使评分投影查不到 run 行（run=None），偶然绕过 weighted_score.score_run 的 task_worker 早退分支，终态快照分支得以执行；身份修复后 run 行可查，早退分支无条件先于终态快照分支返回，把终态权威判分遮蔽为 task_internal——文档契约（终态快照：综合分=终态判分值）成为死代码，且被身份缺陷掩盖了整段时间。
教训：修复身份类缺陷（ID 写错/解析失败）不能只验证身份本身归位，必须复测依赖该身份做分支判定的下游语义（此例：评分投影按 execution_kind 分类）。领域分支契约存在多形态证据优先级时（专用证据形态 vs 运行类别判定），分支顺序要显式声明优先级并用绑定真实运行形态的测试锁定（test_terminal_evidence_snapshot_beats_task_internal_round），不能只用 run={} 的理想形态测试。
来源：fix-bug 2027-01-01"任务终态评估样本 run_id 任务域 ID 错挂"复测发现。

### P116: 采集与计分两层的适用性裁决必须同源对齐，task_bound 正向改判遇恒跳过指标会永久"证据不足"

- 现象：dashboard 会话内任务引擎 run（execution_kind=task_worker/task_judge）线上评估综合分全部显示"证据不足"，且 capture 适用性块已判 not_applicable、结果行为 skipped not_applicable，形态自洽却互斥。同日第二批现象：任务终态快照样本（subject task:{task_id}，仅承载 task_success+副作用证据，无回答/检索/工具调用）综合分同样"证据不足"——计分推理按普通快照形状把"无回答证据"判成 relevance/faithfulness/tool_contract 缺证。
- 根因：两层裁决未同源——capture 侧 applicability 判定对常规采样硬编码 task_success=not_applicable（任务质量权威评估在任务终态链，目标是任务本身，不经本采集路径）；计分侧 _task_applicability 对 task_run_id 绑定 run 以正向证据先行改判 applicable=True，要求存在任务指标值，而该值在任何采样子样本中永远不存在，task_worker/task_judge run 综合分必然 insufficient。
- 教训：同一指标的"是否适用"裁决在采集层与计分层必须同源或显式声明覆盖关系；计分侧的正向证据改判只能用于"本应有值但缺失"的场景，不能用于"权威评估在别处"的场景——后者按用途分流：内部机制轮判 unscored/task_internal 排除均值，专用证据形态（终态快照）按唯一权威口径计值、其余指标显式 not_applicable，均不得落入通用缺证推理；计分侧识别专用证据形态用内容键（task_facts/verification_scope）而非 target 元数据；新增投影期口径（reason 码）要同步前端 SCORE_REASON_LABELS 与 04-data-boundaries 契约条目。
- 来源：2027-01-01 会话"task-run/task-judge 综合分证据不足修复"（task_internal 投影口径）。

### P118: 设计声明的恢复端口必须随主链路接线，"等待回查收敛"无回查端口即永久死锁

- 现象：评估实验执行单评分全部完成后 phase=failed（resource_release_failed），且连续两单同因失败；账本中 unknown 资源（acp_process/cli_conversation/memory_binding）与 owned workspace_file 永不收敛，跨重启由停滞恢复循环反复处理仍失败。
- 根因：场景资源账本按 spec 6.1 设计了"副作用结果未知 -> 登记 unknown -> 幂等键回查收敛"的恢复端口（ResourceProber），CLI/ACP 适配器也按此契约把失败标 unknown 并注释"等待回查收敛"，但组合根组装 ScenarioResourceLedger 时从未注入 prober——resolve_unknown 无 prober 时只能保持 unknown 并计 cleanup_failed，release 阶段 fail-closed 判 resource_release_failed，执行单永久 failed。叠加缺陷：store._transition 同态重放守卫把 unknown->unknown（补记 manual_attention）的 error_code 更新当幂等重放吞掉，人工介入标记也写不进去。
- 教训：设计里声明"等待 X 收敛"的链路，上线前必须核对 X 是否真实接线（端口存在 ≠ 端口已注入组合根）；fail-closed 语义会让未接线的恢复端口表现为"永久失败"而非显式报错，验收要覆盖"副作用未知后能否终态收敛"的完整闭环而非只看单步标记；同态状态迁移若靠 error_code 区分语义，幂等重放守卫必须允许同态 error_code 更新；fake 注入 prober 的单测与生产无 prober 的组装可以同时全绿，组装接线要有断言端口非 None 的装配级测试。
- 来源：2027-01-02 会话"评估执行 0b8c3a0d 执行失败修复"（resource_release_failed 根因）。

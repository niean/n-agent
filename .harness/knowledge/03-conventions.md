<!-- SUMMARY: N-Agent 的实现约定，包括 Python/DDD 分层、测试、错误处理、安全、Docker Compose、文件管理规则、Dashboard 前端（modal/alert/按钮/菜单/下拉列表/时间渲染）和 OTel 可观测（B 类 env-only 配置、DDD 分层边界、敏感属性三重封口、metric-name-mapping 权威表）；模型成本计价 B 类 env-only 配置（定价目录路径/预期哈希/计价身份映射）；1024000 字节观测详情 -->
# 约定与约束（实现细节）

本文件是项目实现规范约定的权威来源，`.harness/PROJECT.md` "项目规范"各节为摘要引用，以本文件为准。

---

# 一、编码约定

## Python 与包结构

- Python 版本：3.11+
- 应用包：`app/`
- 测试包：`tests/`
- 源码按 DDD 分层目录组织：`domain/`、`application/`、`infrastructure/`、`interfaces/`
- `app/main.py` 是容器内应用服务唯一负责组装 Infrastructure 具体实现的位置。独立宿主进程 `app.infrastructure.host_terminal.bridge_server` 以自身 `main()` 为启动入口，可在其内部装配 Policy loader、宿主私有授权存储等基础设施组件；这些组件不经容器应用组装，也不允许 Application/Interfaces 直接构造或导入。
- 新增业务能力时优先在 Domain 定义模型/端口，再由 Application 编排，最后由 Infrastructure/Interfaces 实现外部细节
- 面向用户/LLM/调试输出的 JSON 序列化必须用 `ensure_ascii=False`，保证中文等非 ASCII 字符以原文存储与展示；仅审计日志等需要字节级哈希稳定的场景用 `ensure_ascii=True`（见 `host_terminal_tool_executor.py` 的 safe_reason）

## DDD 依赖方向

- Domain 层禁止 import FastAPI、LangGraph、SQLite、OpenAI SDK 或 `app.infrastructure`
- Application 层禁止 import `app.infrastructure`
- Interfaces 层禁止 import SQLite 和任何 `app.infrastructure` 模块
- Infrastructure 可以 import Domain 端口并实现它们
- Interfaces 只调用 Application services，不直接执行工具 handler，不直接访问 SQLite
- DDD 边界由 `tests/test_architecture_boundaries.py` 静态测试守护

## OpenAI-compatible API

- `/v1/chat/completions` 只作为外部协议适配，不作为内部领域模型
- 请求字段可接受 OpenAI Chat Completions 常见字段；未知字段可忽略或进入 provider options
- 流式输出必须为 `text/event-stream`，使用 `data: {...}` chunk，并以 `data: [DONE]` 结束
- 文本增量输出到 `choices[0].delta.content`
- 工具调用增量输出到 `choices[0].delta.tool_calls`
- 工具执行结果不通过 OpenAI SSE side-channel 暴露，写入内部消息和 tool_calls 后进入下一轮 LLM 输入

## LangGraph

- LangGraph 只存在于 Application 层 `app/application/agent_graph.py`
- 图节点至少包含：`prepare_context`、`call_llm`、`execute_tools`、`update_memory`、`finalize`
- Application 层将运行结果转换为 `ChatEvent`，Interfaces 层只负责 SSE/JSON 编码
- Domain 模型不得暴露 LangGraph 类型

## 工具体系

- Agent 实际可执行工具只来自服务端 Tool Registry
- `ToolDefinition` 只描述能力，不包含 handler；`ToolExecutor` 是执行 SPI，具体实现属于对应支撑子域或 Infrastructure
- 公共 `Policy` 是 Domain Shared Kernel，只统一 `Policy` Protocol、`PolicyOutcome`、`PolicyDecision`；工具规则归 Tool Domain 的 `ToolPolicy`
- `ToolPolicy` 统一治理定义校验、模型暴露、执行允许/拒绝/需审批和一次授权；`RiskLevel` 保留为 `ToolDefinition` 属性，不在 Runner、Interfaces 或 executor 中复制决策规则
- `ToolService` 是强制执行边界：执行前按当前定义复判，不允许调用方绕过；`AgentGraphRunner` 只按 `PolicyDecision` 编排审批
- 工具必须同时注册 `ToolDefinition` 和 `ToolExecutor` 执行路由；只有定义会导致模型可见但调用无法落到实现
- `safe` 默认允许；`confirm` 无授权时要求审批，缺少审批器或审批拒绝时返回 `permission_denied`；`dangerous` 不暴露且拒绝执行
- 内置 safe 工具：`get_current_time`、`calculator`、`list_directory`、`read_text_file`、`web_fetch`
- 文件工具必须通过真实路径解析限制在 workspace 根目录内，拒绝路径穿越和软链接逃逸
- calculator 使用 AST 白名单，只允许安全算术表达式

---

# 二、配置约定

## 环境变量

配置模型位于 `app/config.py`，使用 `N_AGENT_` 前缀：

- `N_AGENT_PROVIDER_BASE_URL`
- `N_AGENT_PROVIDER_API_KEY`
- `N_AGENT_PROVIDER_MODEL`
- `N_AGENT_SESSION_TITLE_LLM_ENABLED`：默认 `false`，本地提取会话标题；设为 `true` 时异步调用 LLM。启动期读取，修改需重启；自动标题维持最多 16 字，手动重命名上限仍为 60 字。
- `N_AGENT_SQLITE_PATH`
- `N_AGENT_WORKSPACE_ROOT`
- `N_AGENT_AGENT_ITERATION_LIMIT`
- `N_AGENT_WEB_FETCH_ENABLED`
- `N_AGENT_WEB_FETCH_TIMEOUT_SECONDS`
- `N_AGENT_WEB_FETCH_MAX_BYTES`
- `N_AGENT_WEB_FETCH_ALLOW_PRIVATE_URLS`

Docker Compose 项目隔离使用：

- `COMPOSE_PROJECT_NAME=n-agent`

OTel 可观测（B 类 env-only，不进 Dashboard 编辑白名单；endpoint 类 URL 禁 userinfo/query/fragment，空 endpoint = local-only 不建网络 exporter）：

观测行为的统一规范见 [07-observability.md](07-observability.md)，包括根 Span 完成日志、默认上下文与脱敏详情、Trace 降噪和信号关联；本文件保留配置与实现约束。

- `N_AGENT_OTEL_ENABLED`、`N_AGENT_OTEL_EXPORTER_OTLP_ENDPOINT`、`N_AGENT_OTEL_TRACES_SAMPLE_RATIO`、`N_AGENT_OTEL_GRAFANA_METRICS_BASE_URL`、`N_AGENT_OTEL_GRAFANA_LOGS_BASE_URL`、`N_AGENT_OTEL_GRAFANA_PROFILE_BASE_URL`、`N_AGENT_OTEL_GRAFANA_TRACES_BASE_URL`（Grafana Explore；旧 `N_AGENT_OTEL_JAEGER_BASE_URL` 仅作新字段为空时的显式兼容回退）
- `N_AGENT_PROFILING_ENABLED`、`N_AGENT_PROFILING_PYROSCOPE_ENDPOINT`、`N_AGENT_PROFILING_INTERVAL_SECONDS`（profiling 独立于 otel_enabled，启用须提供合法 http/https 上传地址）

OTel 实现约定：Domain 零 OTel 依赖；Application 只允许 opentelemetry-api（唯一消费点 `app/application/telemetry_semantics.py`）；SDK/exporter/instrumentation 只允许出现在 `app/infrastructure/observability/`；Interfaces 只消费注入的 snapshot callable。原始敏感属性仍由白名单封口；消息、提示词和工具输入输出仅经固定字段、共享脱敏与 UTF-8 限长后进入详情通道，由 `tests/architecture/test_observability_secret_sentinels.py` 哨兵验证可读正文和凭据遮盖，HTTP 自动 Span 可携带统一投影后的详情；ring buffer/指标/Profile 仍无正文。Prometheus 指标名翻译以 `docker/observability/metric-name-mapping.md` 为权威表，新增 instrument 必须同步。详见 05-key-patterns.md 模式四十六、四十七。

模型成本计价配置（B 类 env-only，不进 Dashboard 编辑白名单，启动期绑定；行为语义见 07-observability.md 成本语义章节）：

- `N_AGENT_PRICING_CATALOG_PATH`：版本化价格目录 JSON 文件路径；Docker 部署以只读挂载提供（默认 `/etc/n-agent/model-pricing.json`，对应 `docker/observability/model-pricing.json`）。
- `N_AGENT_PRICING_CATALOG_EXPECTED_SHA256`：目录内容的预期 JCS（RFC 8785）规范化 SHA-256；缺失按目录不可用处理，不符时目录失效（成本 unknown），业务继续。
- `N_AGENT_MODEL_BILLING_IDENTITY_MAP`：受信计价身份映射 JSON 数组（provider_id + 请求模型 -> billing_provider/billing_model），启动期精确映射注入组合根，不信任请求 options、URL 或响应模型覆盖；默认空表示全部 identity_unresolved。

## Docker Compose 默认值

执行摘要：对象、操作、事件与结果遵守 07-observability.md 的统一契约；自定义属性为 nagent.<object>.<attribute>，完成时记录所属对象的 summary/outcome/duration_ms 与 nagent.<object>.completed。AgentRun、TaskRun、请求和会话身份分开，channel 不等于 agent.source。日志只消费组装根注入的安全快照，不信任原始 LogRecord.extra。未知 usage 分量保持未知；八种操作结果、策略决定与业务状态分别表达。Collector 仅投影精确枚举的安全字段到 context.execution，不整体复制任意 attributes。

Trace 降噪：FastAPI 仅采集 `/chat/completions`、`/v1/chat/completions` 两个对话入口（兼容查询参数和尾斜杠），页面、静态资源、管理接口和轮询不生成入站 Span。关闭 ASGI receive/send Span，HTTPX/SQLite 自动 CLIENT Span 仅在有效父操作下采集。HTTP SERVER -> invoke_agent -> LLM/工具/出站 HTTP 继承同一 Trace；CLI 等入口由 request.handle/gateway.handle_message 覆盖准入与收尾，无有效上游时入口为根。`_FilteringSpan` 必须实现 OTel API Span 类型，不能仅依赖 duck typing，否则 get_current_span 会返回无效上下文。规则在 `app/infrastructure/observability/instrumentors.py` 维护。

只考虑 Docker Compose 运行时，推荐容器内路径：

- `N_AGENT_SQLITE_PATH=/app/locals/sessions.db`
- `N_AGENT_WORKSPACE_ROOT=/workspace`

宿主机目录通过 `docker/docker-compose.yml` volume 映射到容器路径，避免容器内状态丢失。
本项目面向 Docker Desktop 本地访问时使用端口映射 `8201:8201`，不使用 `network_mode: host`。

## 密钥

- `.env` 可存放本地真实 Provider API Key，但不得提交
- `.env.example` 只保留占位值或空值，不写真实密钥
- 任何日志、测试和文档都不得输出真实 API Key

## 任务安全策略分类（A/B/C）

任务子域安全策略与配置按可配置性分三类，新增策略须先归类后再决定存储与展示方式：

- A 类 安全不变量：代码级安全合同，放宽会破坏安全边界。只读展示，禁止进入配置表、禁止 Dashboard 编辑。包括任务状态机/claim 契约/断路条件逻辑、Worker 安全（工具剥离、Judge 只读、token 不透明、入口来源、执行模式）、审批安全（会话隔离、存在性不泄漏、revise 必填、未知字段拒绝）
- B 类 启动期绑定：在 main.py 装配期注入构造器或控制 lifespan，运行时热改代价高或语义危险。env-only（`N_AGENT_TASK_*`），Dashboard 只读展示，不纳入编辑白名单。包括 task_enabled、task_dispatch_interval_seconds、task_shutdown_grace_seconds
- C 类 运行时可配：运行时调参旋钮，非安全边界。Dashboard 可编辑 + 热重载，经 `TaskConfigProvider.current()` 在使用点查询。包括 task_max_concurrency、task_lease_seconds、task_heartbeat_timeout_seconds、task_max_runtime_seconds、task_goal_max_turns、task_attachment_max_bytes、task_attachment_task_max_bytes、task_failure_limit、note_max_codepoints

分类规则：
- A 类判定标准：放宽该项会削弱防递归自审批、存在性不泄漏、断路器等安全保证；一律不进配置表
- B 类判定标准：消费点在装配期/lifespan，或仅关停时生效；改 env 需重启，不热重载
- C 类判定标准：运行时 per-claim/per-task/per-request 读取，热重载有意义且不触及安全边界
- 跨字段校验（heartbeat<lease、dispatch_interval<lease、attachment_task>=attachment_max、各 int 边界）在 Domain `validate_task_config` 单一来源；DB 覆盖层与 env 启动校验复用同一规则
- 存储采用 SQLite `task_config` 单行逐字段 JSON 覆盖（只存被编辑字段，未编辑字段继续跟随 env），CAS 乐观锁；分层解析 代码默认 -> env -> DB 覆盖 -> per-task 字段

---

# 三、质量约定

## 测试

SQLite 模式迁移测试以 SQLite 返回的 journal_mode、提交数据完整性、重开连接后的模式、主库独立读取和活跃读事务保护为合同；不把 -shm 路径存在当作仍在使用 WAL，也不手工删除侧文件掩盖失败。归档夹具须复制正式导出器的打包环境（包括 COPYFILE_DISABLE=1），并用真实扩展属性验证 macOS AppleDouble 元数据不会混入清单。

- 标准化单元测试允许直接在宿主开发环境执行，测试命令：`python -m pytest`
- 所有端到端测试必须在 Docker 环境进行，禁止在宿主机直接执行
- E2E 默认关闭 Skill 自进化后台审查与 Curator 周期维护：各 shell 入口通过 `tests/e2e/environment.sh` 的临时 Compose override 设置，子套件和 OTel 容器重建继承，结束恢复原部署。只有专门验证 Skill 自进化的独立用例可调用 `e2e_environment skill-evolution "$0" "$@"` 显式开启后台审查；普通用例固定使用 `default`，不提供全局开启开关。
- 除标准化单元测试 `python -m pytest` 外，禁止在宿主机直接执行 N-Agent Python 代码
- 禁止在宿主机直接启动 N-Agent 服务
- 端到端测试前必须执行 `cd docker && ./restart.sh` 重建并启动服务，后续直接通过 `docker exec n-agent-n-agent-1 n-agent <子命令及参数>` 调用容器内 N-Agent
- 端到端测试禁止依赖宿主 `n-agent` alias，禁止为 `docker exec` 增加 `-i` 或 `-t`
- 前端渲染/布局改动（styles.css、*.js、index.html）的浏览器实测前必须先执行 `sh docker/restart.sh` 重建镜像：`docker/Dockerfile` 用 `COPY app ./app` 烘焙静态资源、`app/` 无 volume 挂载，未重建时容器提供的是旧副本且无任何报错，RED/GREEN 都在测旧代码。实测脚本应先用 `curl -fsS http://localhost:8201/static/<file>` 断言新声明已在容器侧生效，再读取几何值
- 当前全量测试覆盖 7717 项（2026-09-16 `python -m pytest` 收集口径）
- 新增 Domain、Application、Infrastructure、Interfaces 能力时必须补对应测试
- 涉及 DDD 边界变更时必须运行 `tests/test_architecture_boundaries.py`
- 涉及 Docker Compose 变更时必须运行 `tests/test_docker_compose_config.py` 和 `docker compose config`

## 错误处理

- Provider 调用失败：非流式返回 OpenAI-compatible error payload；流式输出 error chunk 后发送 `[DONE]`
- 工具不存在：返回 tool error 结果，允许 Agent 尝试恢复
- 权限拒绝：返回 `permission_denied`，不执行 handler
- 迭代上限：Agent finalize，并写入 task_state last_error
- SQLite 写入失败：当前请求失败，不静默丢状态

## Dashboard 前端

- Dashboard 的提示、错误反馈统一调用共享 `NAGENT.modal.alert(message, options)`，禁止使用浏览器原生 `alert`、`window.alert` 或 `globalThis.alert`；共享实现仅位于 `app/interfaces/http/static/management-ui.js`。
- 需要用户确认的操作统一调用 `NAGENT.modal.confirm(message, options)`，以保持与 Dashboard 其它弹窗一致的样式和交互。
- Dashboard 操作按钮复用共享 `.btn` / `.btn--primary` / `.btn--danger` 外观；若按钮不在 `13px` 面板标题内，必须显式设为 `var(--font-size-md)`，与任务看板“新增”按钮保持相同文字尺寸，避免依赖正文继承导致视觉偏大。
- 空态、加载、错误等辅助性文字统一使用共享 `.empty-state` / `.loading-state` / `.error-state` 类；共享类必须显式声明 `font-size: var(--font-size-sm)`（12px），禁止依赖 `body` 继承——`body` 无字号声明时浏览器回落 16px，相对 12-13px 面板正文明显偏大（同类问题曾在对话框右边栏与评测工作台两次出现，见 lessons/project.md P094）。修复字号偏大问题时先判断根因是否在共享类，能上收到共享类就不只补当前消费容器，并在 `tests/interfaces/test_static_assets.py` 补静态合同锁定。
- 操作入口（按钮/菜单）规范：除左侧导航、顶部导航外，禁止使用 pop 二级菜单（`<details>`/`<summary>` 下拉、hover/click popover、右键菜单等悬浮二级面板）承载操作。操作入口统一用共享 `.btn` 标准按钮直接触发；需要用户确认额外信息（如格式、参数）时，用项目标准 Modal（`modal-backdrop`/`modal-dialog`/`providers-form`，见 `app/interfaces/http/static/management-ui.js` `buildModalFrame`）承载。除非用户明确要求使用二级菜单，否则一律不引入。反例：制品导出曾用 `<details>` 下拉列出格式，已改为标准按钮 + 导出确认 Modal（`app/interfaces/http/static/artifacts.js` `openExportModal`）。
- 表格行内的按钮组容器统一用共享 `.row-actions`（`styles.css`：`display:flex; gap:10px; flex-wrap:wrap`），写法 `el('div', 'row-actions')`，禁止无 class 裸 div——裸 div 为 `display:block`、`gap:normal`，按钮实测零间距贴合；单元格容器需要 td 语义时用 `.row-actions-cell` 外壳内嵌 `.row-actions`（见 external-memory）。评估页三处操作列（数据集主表、数据集历史 Modal、评估器列表）已由静态合同 `test_evaluation_table_action_cells_use_row_actions` 锁定。
- 复选框/单选项与文本行内对齐规范：`styles.css` 全局 `label { display:flex; flex-direction:column }` 且 `.providers-form label` 以更高特异性（类+元素，0,1,1）重复声明 column，裸 `label` 内放 `input[type=checkbox] + span` 会被压成上下两行（实测中心偏差 20px+）。需要行内对齐时 label 必须挂专用类并显式声明 `display:flex; flex-direction:row; align-items:center; gap:6px; margin:0`，选择器特异性必须压过 `.providers-form label`（评估工作台用 `.providers-form .evaluations-checkbox-label`，双类 0,2,0；external-memory 既有 `.external-memory__checkbox-label` 同语义），禁止只写单类选择器或依赖 `vertical-align`。评估白名单复选框组的固定布局约定（2026-11-25 起）：名称在左、checkbox 在右，DOM 按 `span.evaluations-filter__label` 在前、`input[type=checkbox]` 在后排列；名称 span 声明 `flex:1 1 auto; min-width:0` 撑满，checkbox 声明 `flex:0 0 auto; width:auto`（必须显式覆盖全局 `input { width:100% }`，否则控件被拉伸），配合 grid 两列等宽（`repeat(2,minmax(0,1fr))`）使同列名称左缘与 checkbox 右缘各自垂直成线。合同：`evaluation_workbench_harness.js` K2 断言 label 挂对齐类、DOM 顺序与两条 flex/width CSS 规则。
- 外链字号与 Langfuse 会话直达规范：共享外链类 `.otel-link` 必须显式声明 `font-size: var(--font-size-md)`（13px，与普通正文一致），禁止依赖 body 继承的 16px——无字号容器（如裸 div）内的链接曾因此比正文大一圈（与 P094 同类）；`.otel-links` 容器本就声明 md，链接类显式化后两处口径统一。Langfuse 会话 URL 单源在 `management-ui.js`：List 常量 `NAGENT.ui.LANGFUSE_SESSIONS_URL` 与详情 helper `NAGENT.ui.langfuseSessionUrl(sessionId)`（拼接 `常量 + '/' + encodeURIComponent(id)`，空白 id 返回空串），各模块禁止复制 `langfuse.localhost` 字面量。凡有具体会话上下文的入口一律走 helper 直达会话详情：评分详情 modal 用 `target.session_id`（与 langfuse_sink 写入的 sessionId 同源），对话-执行详情（chat.js `renderRunDetailFeedback`）由 `openRunDetail` 透传当前 `sessionId` 构造；无有效 id（run 粒度评分、无选中会话）时不渲染入口，禁止回落 List 制造误导。仅聚合视图（评估概览投递状态表、OTel 自检页固定入口）无具体会话上下文，才允许使用 List 常量。合同：`test_static_assets.py::test_langfuse_session_link_single_source_and_otel_link_font_contract` + evaluation harness G8c-2 与 chat harness `testRunDetailSessionFeedbackAllowlist` 正反向断言。评估筛选区控件（`.evaluations-filter__item > input/select`，含 placeholder 与 select-control）同理必须在共享筛选规则显式声明 `font-size: var(--font-size-md)`：全局 `button,input,textarea,select { font: inherit }` 使表单控件默认继承 body 16px，placeholder 随 input 字号一并归一；六个评估视图的 filterBar/filterItem/filterControl 共用该规则，禁止逐视图补字号。合同：`test_static_assets.py::test_evaluation_filter_controls_use_normal_font_size`。Langfuse 会话 URL 单源在 `management-ui.js`：List 常量 `NAGENT.ui.LANGFUSE_SESSIONS_URL` 与详情 helper `NAGENT.ui.langfuseSessionUrl(sessionId)`（拼接 `常量 + '/' + encodeURIComponent(id)`，空白 id 返回空串），各模块禁止复制 `langfuse.localhost` 字面量。评分详情 modal 以 `target.session_id`（与 langfuse_sink 写入的 sessionId 同源）构造会话详情直达，无 session_id（如 run 粒度评分）时不渲染入口，禁止回落 List 制造误导；概览等聚合视图无具体会话上下文，仍用 List 常量。合同：`test_static_assets.py::test_langfuse_session_link_single_source_and_otel_link_font_contract` + evaluation harness G8c-2 正反向断言。
- 下拉列表统一原生 `<select>` + 共享 `.select-control` 类（`styles.css` Forms 区），禁止裸用浏览器原生箭头——原生箭头位置随浏览器且贴右边框，全局 `padding:8px 10px` 下视觉挤边。共享类合同：`appearance:none`（含 `-webkit-`/`-moz-` 前缀）隐藏原生箭头；chevron 走 SVG data URI 背景图，`background-position: right var(--space-5) center`（图标距右边 10px）、`background-size:12px`；`padding: 8px 32px 8px 10px`，右侧 32px = 10px 边距 + 12px 图标 + 10px 文字间隙，防止文字压住图标；chevron 色值 `#909399` 对齐 `--color-fg-subtle`（data URI 无法引用 CSS 变量，换 token 时同步改）。`.providers-form select` 的 `background` 简写会清掉背景图，共享规则用同组 `.providers-form select.select-control` 高优先级选择器补回。新增 select 必须带 `.select-control`，禁止子域另写箭头样式；评估子域已全量接入（`evaluation.js` 的 `selectControl` helper 与评估器动态区 3 处裸创建、`evaluation-executions.js` 数据集下拉），由静态合同 `test_select_control_shared_dropdown_contract` 与两个 evaluation harness 锁定。
- 详情/信息展示类 Modal 不响应空白处（backdrop）点击，仅经 `modal-close`（×）显式退出（全局 ESC 经 `management-navigation.js` `closeTopModal` 走同一头部 × 路径）；基准实现见 `app/interfaces/http/static/scheduled-tasks-observations.js` `showDetailModal`。
- Modal 底部（`providers-form__actions`）禁用「关闭」按钮：右上角 `.modal-close`（×）与全局 ESC（`management-navigation.js` `closeTopModal`）已覆盖全部关闭路径，底部「关闭」与之重复。底部动作区只保留业务动作（提交/保存/基于此版本新建等）；表单需要取消语义时用「取消」标签，不得用「关闭」。历史背景：详情类 Modal 曾在底部提供「关闭」按钮，已全部移除（详情类 Modal 不再渲染 `providers-form__actions`）。合同：`test_static_assets.py::test_modal_bottom_close_button_forbidden`。
- Modal 关闭按钮（`.modal-close` ×）固定在弹窗右上角，不随弹窗纵向滚动移动：滚动容器是 `.modal-dialog`（`max-height` + `overflow-y: auto`），`.modal-header` 必须 sticky 置顶（`styles.css`：`position: sticky; top: 0; z-index: 1`，负外边距 `-20px` 抵消 `.providers-form`/`.tools-schema-content` 的 20px 内边距实现通栏白色背景，遮挡滚过内容），内边距不同的容器（如移动端 session-search 表单 16px）须同步抵消负外边距。新增 Modal 一律复用共享 `.modal-header`/`.modal-close` 结构（`management-ui.js` `buildModalFrame` 或等价结构），禁止让头部随内容滚出视口。固定头部型 modal（`revisions-modal`、`session-search-modal`，`overflow: hidden` + 内部滚动区）天然满足该规范。合同：`test_static_assets.py::test_modal_header_sticky_close_button_contract`。
- 新增或修改静态前端模块时，必须保持 `tests/interfaces/test_static_assets.py` 的原生 alert 扫描通过。
- 前端时间展示统一按 UTC+8（Asia/Shanghai）渲染，不依赖浏览器本地时区。服务端时间统一 UTC 存储（ISO 8601 / RFC 3339，如 `2026-07-28T12:00:00Z`），展示层一律用 `new Date(ms + 8 * 3600 * 1000)` 偏移后取 `getUTCFullYear/getUTCMonth/getUTCDate/getUTCHours/getUTCMinutes/getUTCSeconds` 分量格式化；各静态模块（chat/sandbox/host/observations/browser/tasks/scheduled-tasks/platforms）共用此 `formatTime`/`formatDate` 模式。新增时间渲染必须遵循，禁止用 `getHours()` 等本地时区方法或 `toLocaleString()` 渲染时间戳（`toLocaleString()` 仅用于数字 `formatNumber`）。
- 多入口模式下，相同页面必须使用独立的 `routeConfig` entry（独立 `path`）与独立的左导/顶导菜单配置；只允许共享 renderer 代码，禁止复用路由和菜单。默认禁止单页面多路由别名模式（如 `path-alias` 把 `A/foo` 透明重定向到既有路径 `B/bar`），如需复用须用户明确说明。`topnavParent` / `scope` / `sidebarTab` 按 entry 各自所属左导入口语义独立归类；`path` 必须全局唯一；entry 之间共享 `tab` 与 `renderTab` 仅用于 activeTab 匹配与 renderer 复用，不豁免路由/菜单独立性。**顶导是左导的子域**：顶导 items 归属左导父菜单的子域（每个左导父菜单项对应一份统一顶导），左导入口菜单的对应页面统一增加顶导菜单（已有则不调整），避免顶导脱离左导语义独立存在。典型用例：`/sessions/observations` 与 `/observations/sessions` 共享 observations.js renderer，但分别归 `sessions` / `observations` 子域，顶导与左导按各自 entry 所属子域渲染（详见 `knowledge/05-key-patterns.md` 模式三十九）。
- 左导落地规则（项目 FE 规范，无例外）：从左导进入带顶导的子域页面时，默认选中并落在该子域顶导最左侧第一个菜单项（左导 `href` 与 SPA 跳转都以顶导首项 `path` 为落地地址）；深链直达、顶导菜单点击和页面内跳转不受影响，仍可直达同子域其他 entry。实现统一收敛在 `management-navigation.js` 的 `sidebarLandingPath(name)`：`topnavConfig[name]` 为非空数组时取 `items[0].path`，否则回落 `pathByTab[name]`；`navigateTo` 禁止再直接读 `pathByTab`。`index.html` 左导 `href` 必须与该落地 path 保持一致，保证新标签页打开/无 JS 场景语义相同（`data-tab` 保持子域 tab 不变，侧栏高亮由 routeConfig 的 `sidebarTab` 决定）。多 entry 子域用例：评估器子域顶导为 `能力目录 | 评估器 | 模型`，左导"评估器"落地 `/evaluations/capabilities`（能力目录）；实验子域顶导为 `执行任务 | 实验汇总 | 评分明细`，左导"实验评估"落地 `/evaluations/executions`（执行任务）；线上评估子域顶导为 `会话评分 | 运行评分 | 评分明细`，左导"线上评估"落地 `/evaluations/session-scores`（会话评分）。无例外机制：原 `SIDEBAR_LANDING_PATH_OVERRIDES` 落点例外映射已随 20261124 规范统一删除（spec-261119 的"线上评估落评分明细"例外不再保留），禁止引入左导落点特判或例外映射。合同：`tests/interfaces/test_static_assets.py` 侧栏 href 精确回归、`tests/interfaces/evaluation_navigation_harness.js` `sidebarLandingPath` 断言（含相邻子域对照）、`tests/interfaces/test_evaluation_dashboard.py` 静态契约（含禁用例外映射）共同锁定。
- 列表分页规范：评估域所有数据列表统一使用共享翻页组件 `pagerBar(options)`（`evaluation.js`，输出 `div.evaluations-pager` + `span.evaluations-pager__info` + 上一页/下一页）与统一每页常量 `LIST_PAGE_SIZE = 20`，禁止各视图散落分页字面量或自造翻页 UI。info 按后端能力选择：后端接口支持 cursor 的列表走 cursor 模式（请求携带不透明 cursor 字符串，禁止前端推算/解码/拼接；接口返回当前完整筛选集的 `total_count` / `total_pages`，前端传 `totalPages=data.total_pages` 显「第 N/M 页」；旧接口未返回总数时只显「第 N 页」，不得把已知页数下界当作总页数）；全量返回或固定窗口接口走 slice 模式（传 `totalPages = max(1, ceil(len/20))`，info 显「第 N/M 页」，内存切片翻页不重新取数）。固定窗口大小（如待复核 `REVIEW_WINDOW_LIMIT = 50`）是窗口常量而非每页大小，必须独立命名、禁止引用 `LIST_PAGE_SIZE`，并向用户明示窗口边界。行为合同：翻页按钮始终占位，边界态用 `disabledButton` 禁用而不隐藏；空列表后端 `total_count=0`、`total_pages=1`，显示「第 1/1 页」，两按钮禁用；pager 先于空态构建，保证第 2+ 页空响应仍有返回出口；视图间分页状态相互隔离，首次进入、离开后重进、显式刷新与写操作成功刷新均回第 1 页，详情开合不重置。
- 筛选下拉规范：单值查询参数的筛选组统一使用原生 `<select>` 下拉（`selectControl` helper，共享 `.select-control` 外观），同组筛选项放进同一个 `filterBar()` 的 `filterItem` 行内一行排布（窄屏按 flex-wrap 换行），多视图共用同一筛选行形态时共有筛选项固定靠左、视图特化项靠右（20261220：线上评估三视图前三位固定为 开始时间/结束时间/会话；评分明细在 目标类型 后、运行评分在 评分筛选 后依次排 状态、来源，DefinitionKey 靠右收尾，实验深链项最右），查询参数仍为后端现有单值字段、协议零变更。是否提供「全部」项以后端枚举为准：后端枚举含 all 语义（如标注状态 `_ANNOTATION_STATES` 含 all）才放「全部」项；后端枚举无 all（如标注原因 `_ANNOTATION_REASONS`，传 all 会 422、缺省回落 low_score）时禁止前端造 all 值，下拉始终保持一项选中。不暴露给用户配置的参数（如人工标注低分阈值固定 0.5）以前端常量随查询参数发送，禁止保留失效输入框或阈值说明文案；多值参数场景待真实需求出现再设计，禁止提前引入。旧的 `aria-pressed` 按钮组（`focusableChoiceGroup`）保留给待复核兼容页，不做全量替换。评估域筛选下拉必须允许输入文字搜索选项，严禁仅选择（用户明确要求，20261220）：所有筛选下拉（含选项静态的枚举筛选）一律为单控件可搜索下拉 combobox，原生 select 仅保留给表单类提交值输入（评估开关/基线实验/评估器方法与目标选择/发起实验数据集等，非筛选用途）。combobox 交互合同（20261220 会话筛选首次落地，其余筛选统一复用）：输入框 + 过滤菜单合一，复用 select 边框/圆角与同源 chevron 外观，输入按选项文案/值子串大小写不敏感过滤菜单选项；空值项（「全部 X」）常驻菜单首位（无 all 语义的枚举如标注原因不提供空值项），选项经 mousedown 提交（preventDefault 防失焦先于提交）、触发与原 select change 等价的查询回调；change 等价原 select change：输入词与某选项值或文案全等时提交该选项、清空输入时提交空值项（有「全部 X」时），未命中恢复当前值显示不触发查询；未选择失焦恢复当前值显示，未提交值时输入框经 placeholder 显示空值项文案（如 全部来源/全部分数，等价原 select 默认项展示；无空值项的枚举恒有选中值、placeholder 不可见），无匹配渲染占位提示（无提交入口），当前值不在目录时输入框显示原始值不丢值；菜单内容始终渲染、可见性由 `--open` 类切换；输入框携带 `data-value` 记录已提交值（测试与无障碍锚点），菜单当前选中选项加 `--selected` 类；目录型筛选（会话）目录请求在列表请求发起后触发（评分调用先于目录请求）。实现单源在 `evaluation.js`：通用筛选 `searchSelectControl`（静态选项）+ 会话目录 `sessionSearchControl`/`fillSessionCatalog`，核心 `createCombobox`/`renderComboboxMenu` 共享，样式 `.evaluations-combobox*`（选项显式正文字号、占位提示辅助字号，P094），合同由 evaluation harness M4c/M5/C2/G9/J8/M4e 与 `test_evaluation_filter_controls_use_normal_font_size`、静态合同 `test_evaluation_pagination_and_annotation_filter_static_contract` 锁定。
- Sector Header 操作区规范：视图级操作按钮统一挂载到 Sector Header 右上角的 `body.evaluationsHeaderActions`（`span.panel-actions`，由 `sectionPanel` helper 生成），禁止放在表格下方的 wrap 区；表格行内操作仍走 `.row-actions`，两者不混。空数据或加载/错误态下不可用的视图级动作用 `disabledButton` 表达禁用（不可点、无 click handler），不隐藏按钮；纯导航类动作（如跳转数据集列表）不受数据态影响、始终可用。导出类动作的输入必须是当前已成功展示页的 items（最多 `LIST_PAGE_SIZE` 条），禁止跨页闭包收集，操作区不追加「导出当前页」类说明备注，新请求发出前清除旧页导出闭包。

## 验收命令

```bash
python -m pytest
docker compose -f docker/docker-compose.yml config >/dev/null
cd docker && ./restart.sh
docker exec n-agent-n-agent-1 n-agent <验收子命令及参数>
```

---

# 四、文件管理约定

- 不主动创建 README，除非用户明确要求
- 不自主删除项目文件
- `locals/`、`logs/`、`data/`、`.pytest_cache/`、`*.pyc`、`*.egg-info/` 是本地运行、测试或构建产物，应由 `.gitignore` 忽略，不需要提交
- `docker/restart.sh` 是本地 Docker Compose 重建辅助脚本
- `docker/docker-compose.yml` 当前在 `.gitignore` 中，修改部署配置前需确认提交边界
- `.harness/prd/` 是 AI-READONLY，不能自动修改
- `.harness/knowledge/` 是实现后知识回填目标，可按 Harness 流程更新

---

# 五、安全约定

- 文件工具默认只能访问配置的 workspace 根目录
- `web_fetch` 是唯一默认内置网络读取工具，仅支持受控 HTTP/HTTPS GET，并阻断 localhost、private IP、link-local、CGNAT、reserved、metadata hostname/IP；公开域名解析到 198.18.0.0/15 benchmark/proxy 网段时允许通过，但直接访问该网段 IP 仍拒绝；不提供 `curl` 或通用 Shell 能力
- Shell、写文件、patch 等工具不属于默认工具集
- Docker Compose 挂载的 workspace 是文件工具边界，不应挂载过大的敏感目录
- Provider API Key 只通过环境变量注入，不写入镜像
- Docker build 可使用国内 PyPI 镜像加速，但不得在镜像层写入密钥

## 观测详情限长与出口约定

观测共性规范和验收口径以 `07-observability.md` 的“共性规范”“验收清单”为权威。本文件保留开发约束摘要：业务入口覆盖全生命周期，同步父子与独立后台 Link 分别表达；完成日志及 histogram 在对应 Span 活跃时记录；失败、拒绝、取消、超时和错误返回如实区分。观测故障不得影响业务 IO 或异常传播，装配幂等且退出统一收尾。新增打点同步核对采集、投影、Collector、存储及查询契约，并用真实 SDK 与后端证据验证；测试修改的所有全局配置消费者须恢复。

`N_AGENT_OTEL_CONTENT_MAX_BYTES` 为 B 类启动期 env-only 正整数，默认 1024000，重启生效；不纳入 Dashboard/DB 热改配置。上限按每个命名详情项 content 的 UTF-8 字节计算，元数据不计入正文预算，整条日志可大于该值。结构化敏感键/媒体先遮盖，字符串键和值在 JSON 转义前通过共享 sanitizer，最后按 UTF-8 安全截断。未安装或脱敏失败时关闭详情。已投影内容仅验证，不重复脱敏。未知 original_bytes 在 stderr 为 null，在 OTel/Loki 可省略，禁止伪造为 0。

Tempo 配置必须显式关闭默认的单属性二次截断（`distributor.max_attribute_bytes: 0`），保留应用正文与截断元数据的一致性；部署后核对实际 `/status/config`，用超过 2048 字节的内容回读 Span 和 Event，而非只检查属性存在。整批/整条 Trace 的独立容量与历史缺口边界见 `07-observability.md`。

默认详情预算的下游传输合同：OTLP gRPC 接收和 Tempo 内部 Trace 收发/单 Trace 上限为 32MiB，Collector OTLP HTTP 接收为 160MiB；按 12 个字段在 Span/Event 各一份和 JSON 最坏转义计算并留信封余量。调整字段数或正文预算时同步审查接收、存储、查询发送预算，并做实际满载回读；不将分批成功当作原失败合批已修复。

Tempo ingestion burst 同为 32MiB，持续 rate 保持默认；令牌桶 burst 必须至少容纳单次合法信封，不能把默认 20MB burst 拒绝误判成瞬时负载或靠等待恢复。

流式临时预算为正文上限四倍，超限/错误/取消保留脱敏限长前缀并标记 truncated/incomplete；无法确定完整长度时 original_bytes 为未知。observed_bytes 表示实际观察字节，HTTP 为传输字节，LLM 为字符串增量；先合并有界原始内容再统一脱敏。Anthropic 非空初始结构化 tool input 增量编码后保留。semantics 静态边界仅精确允许纯 stdlib telemetry_details 依赖，其他业务/SDK 依赖继续拒绝。


## 关联指标、Trace 与日志
业务耗时 histogram 必须在对应 span 仍为 current 时记录，SDK 默认 trace-based exemplar filter 仅关联 sampled span；不得把 trace_id/span_id 加入普通 Metric label 或 Loki 索引 label。Collector 使用 OTLP→Tempo 与 prometheusremotewrite 管线，Prometheus 启用 exemplar-storage；Grafana Tempo 固定 UID nagent-tempo，Loki 保留既有 UID，配置三向关联。Trace 入口为 Grafana Explore，保留反向代理子路径并生成 TraceQL 服务过滤；其他外链保持既有语义。

exemplar 是代表性关联样本，不覆盖全部执行；有无 exemplar 不能单独判定 Trace 是否存在或入口是否完整。排障须核对查询窗口、筛选、采样及实际后端，不能为补关联而增加高基数标签；历史缺口保持原状并如实记录。

## 共享观测部署约定

观测栈生命周期脚本仅放 `docker/observability/`，使用独立 Compose 项目 n-observability，清除继承的 COMPOSE_* 并固定文件/项目目录。业务不依赖观测服务启动成功；跨项目经 external n-telemetry 连接，Collector/Pyroscope保留稳定别名。旧栈迁移前核对真实卷及标签，保留Pyroscope匿名卷映射，失败先停止新写入者再恢复旧服务，禁止删除卷。停止入口不操作业务。Config Bundle拒绝旧内嵌观测Compose，需先更新部署配置后重新导出。

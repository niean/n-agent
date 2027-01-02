# PROJECT.md -- N-Agent

N-Agent 是一款类 Hermes 的本地 Agent 产品，让个人开发者以低成本运行、观察和逐步扩展具备工具调用、记忆与可演进 DDD 架构边界的 Agent 服务。

---

# Harness 框架适配

本节为 Harness 框架提供项目级配置，框架文件通过 `.harness/PROJECT.md` 直接引用。

## 运行配置

机器可读的 Harness 运行配置统一位于 `.harness/harness.json`，消费者通过 `sh .harness/framework/scripts/get-config.sh <config-key>` 读取。当前管理 Third Review、端到端测试与 after-finish Hook；本文件只保留项目说明、知识索引和人工规则，不重复维护运行值或默认值。

## 知识库目录

执行极简任务时跳过 SUMMARY 索引和任务类型加载矩阵，仅按需读取相关文件。转入其他 Workflow 时按首次加载规则执行。

首次加载时需建立 SUMMARY 索引的目录：
- `.harness/knowledge/`
- `.harness/prd/`（除 .harness/prd/03-prd-specs.md）
- `.harness/lessons/`

## 任务类型加载矩阵

适用本矩阵的任务首次加载时，根据任务类型选择性读取知识库文件（所有文件首行 SUMMARY 始终必读）：

| 任务类型 | 必读（完整读取） | 按需读取 |
|---------|----------------|---------|
| 功能需求 | .harness/knowledge/01-overview.md, .harness/knowledge/02-architecture.md, .harness/knowledge/22-file-map.md, .harness/prd/01-prd-sense.md, .harness/prd/02-prd-baseline.md | .harness/knowledge/03-conventions.md, .harness/knowledge/04-data-boundaries.md, .harness/knowledge/05-key-patterns.md, .harness/knowledge/21-glossary.md |
| 功能精调 | .harness/knowledge/01-overview.md, .harness/knowledge/22-file-map.md | .harness/knowledge/02-architecture.md, .harness/knowledge/03-conventions.md, .harness/knowledge/04-data-boundaries.md, .harness/knowledge/05-key-patterns.md, .harness/knowledge/21-glossary.md |
| Bug修复 | .harness/knowledge/01-overview.md, .harness/knowledge/03-conventions.md, .harness/knowledge/22-file-map.md | .harness/knowledge/02-architecture.md, .harness/knowledge/04-data-boundaries.md, .harness/knowledge/05-key-patterns.md, .harness/knowledge/21-glossary.md |
| 治理/扫描 | .harness/knowledge/01-overview.md, .harness/knowledge/03-conventions.md, .harness/knowledge/22-file-map.md | .harness/knowledge/02-architecture.md, .harness/knowledge/05-key-patterns.md |
| 文档维护 | .harness/knowledge/01-overview.md, .harness/knowledge/22-file-map.md | 读取目标文件引用链上的 knowledge/ 和 prd/ 文件 |

## 知识回填文件映射

知识回填的回填目标：
- 架构变化 -> .harness/knowledge/02-architecture.md
- 新术语 -> .harness/knowledge/21-glossary.md
- 数据结构/存储变化 -> .harness/knowledge/04-data-boundaries.md
- 新源文件 -> .harness/knowledge/22-file-map.md
- 新跨文件模式 -> .harness/knowledge/05-key-patterns.md
- 可观测规范 -> .harness/knowledge/07-observability.md
- 产品方向调整 -> 提示用户，人工更新 .harness/prd/01-prd-sense.md

## 教训库加载路径

本项目教训库分布在两个位置：
- `.harness/framework/lessons/general.md`（Harness 通用教训）
- `.harness/lessons/project.md`（项目教训）

## 构建与测试

### 构建
```bash
# N-Agent 为 Python 应用，无独立构建步骤；开发态从 pyproject.toml 安装依赖
python -m pip install -e .[dev]
# 服务构建/启动由 Docker Compose 一键完成
sh docker/restart.sh
```

### 单元测试
单元测试执行策略：
- 用户明确要求时：必须执行
- 标准化单元测试允许直接在宿主开发环境执行
- 其他场景：跳过

```bash
cd /Users/niean/code/github.com/niean/n-agent
python -m pytest
```

### 端到端测试
端到端测试执行策略：
- 每次通过 `tests/e2e/run.sh` 启动 E2E（包括单套件），服务重建和隔离复核通过后、首个套件执行前，统一执行一次 `tests/e2e/cleanup_test_data.sh`。仅保留标题以 `标准:` 开头的会话，删除其余会话（含历史 E2E 和评估实验），清理关联资源及未关联评分。清理失败则停止本轮测试。子套件之间不重复清理。
- 本轮 E2E 执行期间及结束后默认保留本轮测试会话及其关联资源（包括任务、制品和工作区文件），无论测试通过、失败、中断或重试。仅在用户明确要求删除时，按指定范围使用 `N_AGENT_E2E_KEEP=0` 或对应的 `--cleanup-only`。临时测试环境仍须还原。
- 用户明确要求执行 E2E 时，用户指令优先于 `tests.e2e.enabled` 等本地启停配置，必须执行；该开关只控制工作流自动触发，不得据此跳过人工明确要求的测试。
- 所有端到端测试必须在 Docker 环境进行，禁止在宿主机直接执行
- 除标准化单元测试 `python -m pytest` 外，禁止在宿主机直接执行 N-Agent Python 代码
- 禁止在宿主机直接启动 N-Agent 服务
- 端到端测试前必须通过 `docker/restart.sh` 重建并启动服务，后续直接通过 `tests/e2e/run.sh` 执行 CLI 端到端测试；`run.sh` 默认 `all` 依次执行对话、制品、OTel，默认不测评估（评估经 `evaluation-e2e` 显式执行，线上评估对账经 `evaluation-reconciliation` 或 `all-with-evaluation` 显式执行）

```bash
cd /Users/niean/code/github.com/niean/n-agent 
# 重建并启动服务
sh docker/restart.sh
# 默认 CLI 端到端测试（对话/制品/OTel，不含评估）
sh tests/e2e/run.sh
# 评估 E2E（可单独执行）
sh tests/e2e/run.sh evaluation-e2e
# 线上评估对账 E2E（独立触发）
sh tests/e2e/run.sh evaluation-reconciliation
# 默认套件 + 线上评估对账
sh tests/e2e/run.sh all-with-evaluation
```

### OTel/Langfuse 数值一致性（仅人工显式调用）

- 不纳入常规 E2E、OTel 套件及工作流自动验收；“运行全部 E2E”不包含此项。仅人工明确要求“运行 OTel/Langfuse 数值一致性测试”时执行。
- 保留现有探针、成本测试环境部署/还原、会话清理及对比报告能力。执行前仍须重建服务；探针在 Docker 内运行。使用独立报告目录：

```bash
sh docker/restart.sh
run_id="otel-langfuse-manual-$(bash tests/e2e/new_run_id.sh)"
app_container="$(cd docker && docker compose ps -q n-agent)"
bash tests/e2e/otel_langfuse_comparison.sh "$PWD/locals/e2e-reports/$run_id" "$run_id" "$app_container"
```

### E2E 结果展示约定

- 测试结果列表写入 `locals/e2e-reports/${测试ID}/result.md`：每次 E2E 测试的内容全部收敛在一个运行目录，目录名形如 `20261218-235617-d4aceb`（20261218-235617 为记录发起的时刻，UTC+8、精确到秒；后缀为 6 位随机十六进制，由 `tests/e2e/new_run_id.sh` 统一生成），套件日志与各套件子报告均嵌套在该目录下。顶部“结果汇总”表列为 `- | 总计 | 对话 | 制品 | OTel`（默认 all 不含评估；存在评估套件时追加“评估”列，存在线上评估对账时再追加在“评估”之后），行为 `用例个数 | 通过个数 | 重试次数`，并在用例统计表之后另列单一判定结论块（判定：PASS / BLOCKED / FAIL，不附任何计数——结果展示只使用测试用例一个口径，禁止渲染检查项计数（必需/通过/失败/阻断）、检查明细、依赖清单、必需缺失、槽位计数、覆盖、宏平均等扩展行，检查/失败原因明细只进终端输出与 report.json，不进 result.md）；“结果详情”节展示每个用例最后一次尝试，“重试记录”节展示此前尝试；结果详情与重试记录两节使用相同表格，列为 `分类 | 用例 | 结果 | OTel Trace | Langfuse Session`。分类为对话、制品、OTel、评估；结果使用 PASS / FAIL / SKIP（FAIL 用红色字体）。没有重试时保留空表并说明无重试记录。
- 报告以任务为唯一粒度，不以 run.sh 调用为粒度：同一任务的套件级重跑不产生第二份任务报告，重跑子报告与套件日志合并回任务运行目录（重跑用例的尝试编号必须高于此前尝试，此前尝试进“重试记录”），汇总重算后任务运行目录仍只有一份 result.md；消息框只给这一份 result.md 链接，禁止按首轮/重跑分列多份报告或多个链接。
- 普通 Trace 用例有实际 Trace ID 时，OTel Trace 列使用 `[Trace](完整URL)`，必须携带该次用例的真实 32 位十六进制 Trace ID，直接进入 Grafana Explore 的 Tempo 查询；Langfuse Session 列优先使用 Sessions 直达链接 `[Langfuse](http://langfuse.localhost/project/n-agent-local-project/sessions/<SessionID>)`（多会话用例逐个列出，如评估对账用例的 3 个 recon 会话），行无会话 id 时回退 `[Langfuse](http://langfuse.localhost/project/n-agent-local-project/traces/<TraceID>)`；无链接时两列统一显示 `无`；禁止只给 Explore 首页、用例名或 exemplar 链接。OTel 与 Langfuse 数值一致性用例只展示一行，OTel Trace 列使用 `[查看对比结果](相对路径)` 指向包含指标数值对比与 Agent 调用 Trace 列表的 comparison.md；真实 Trace 直达链接保存在该对比报告中。汇总报告须重定位相对路径，不丢失子报告链接。
- 链接沿用应用自检接口 `links.Trace` 的配置地址，保留域名、子路径和 orgId；使用 Tempo 数据源 `nagent-tempo`，编码 Explore panes，queryType=traceql、query=实际 Trace ID。不得把 session_id / tool_call_id 当作 Trace ID。
- 普通 Trace 用例有多条 Trace 时按消息、尝试或运行分别列出；数值一致性用例的多条 Trace 在对比报告中列出。失败时保留已取得的 Trace。未执行、OTel 未启用、未采集到 Trace 或不产生 Trace 的检查原因保留在 report.json，表格中无链接时统一显示 `无`，不生成空链接或借用其他用例链接。
- 消息框只给简短概述和本地可点击的 `[result.md](绝对路径)` 链接，不展开结果列表；先说最终结果（如“全部通过（18/18）”或“通过17/18”），再说“其中1/18个用例进行了重试”。统计按分类和用例身份分组，只计最后一次尝试，同一用例的消息和多条 Trace 不重复计数；重试用例只计一次，清理失败作为独立失败检查计入，不能显示为全部通过。跳过、未完成或未知结果不得算通过。
- OTel E2E 由 `tests/e2e/result_report.py` 生成 `locals/e2e-reports/<run-id>/result.md` 和 `report.json`（兼容保留 `report.md`）；JSON 保留所有尝试和 Trace 证据，会话投影行额外记录 case_id/attempt/attempt_result，供分节与汇总使用，不从展示名称反推身份。`tests/e2e/run.sh` 将本次参与套件的子报告（默认对话、制品、OTel；评估入口时含评估）汇总为同一份三节报告（结果汇总/结果详情/重试记录；判定为单一结论 PASS / BLOCKED / FAIL，退出码由该结论推导：0=PASS/3=BLOCKED/2=FAIL）及 JSON，终端只输出概述和结果路径；失败保留报告与日志。报告持久化不依赖测试会话保留，也不等待 exemplar。
- Config Bundle 属于 migrate 测试，独立入口 `bash tests/migrate/config-bundle.sh`，仍在 Docker 内执行；不纳入 `tests/e2e/run.sh`。

## 扫描维度

代码扫描使用的维度及规则来源。下表路径均相对于 `.harness/knowledge/` 目录：

| # | 维度 | 规则来源 |
|---|------|---------|
| 1 | DDD 依赖方向（application/domain/infrastructure/interfaces/utils 严格单向） | .harness/knowledge/03-conventions.md "DDD 依赖方向" |
| 2 | 任务安全策略分类（A/B/C 三类） | .harness/knowledge/03-conventions.md "任务安全策略分类" |
| 3 | 测试规范（TDD 严格 S1-S5、单测/E2E 边界、覆盖率） | .harness/knowledge/03-conventions.md "测试" |
| 4 | Dashboard 前端（modal/alert/按钮/菜单/时间渲染） | .harness/knowledge/03-conventions.md "Dashboard 前端" |
| 5 | 错误处理（业务/系统/校验三类异常、统一响应格式） | .harness/knowledge/03-conventions.md "错误处理" |

可选（涉及文件删除时）：

| # | 维度 | 规则来源 |
|---|------|---------|
| 1 | 文件删除治理（禁止自主删除，治理/升级场景需用户确认） | .harness/framework/FRAMEWORK.md "文件与文档" |

## 项目知识索引

| 文件 | 何时查阅 |
|------|---------|
| .harness/prd/01-prd-sense.md | 功能迭代前，确认产品定位和判断准则 |
| .harness/knowledge/01-overview.md | 任务开始时，了解项目概览（技术栈/入口/核心流程） |
| .harness/knowledge/02-architecture.md | 修改/扩展 DDD 子域、添加新工具/策略或新增委派/Artifact/Browser 等子域时 |
| .harness/knowledge/03-conventions.md | 代码风格、任务安全分类、测试/错误处理约定、Dashboard 前端规范不清楚时 |
| .harness/knowledge/04-data-boundaries.md | 新增/修改 SQLite schema、配置项、协议字段、localStorage 键、Delegation 7 表结构时 |
| .harness/knowledge/05-key-patterns.md | 复用既有跨文件模式（DDD 边界、ToolPolicy 审批、Skill 自进化、Artifact 写穿/发布/删除、Activated Skills 三层过滤、多 Agent 委派）时 |
| .harness/knowledge/06-domain-model.md | 需要快速了解 DDD 业务架构、子域、核心流程、关键模型和外部边界时 |
| .harness/knowledge/07-observability.md | 理解 N-Agent 观测统一语义设计，或新增修改对象、操作、属性、事件、指标、信号关联、Policy 与 Langfuse 映射、详情及采集边界时 |
| .harness/knowledge/21-glossary.md | 对术语不清楚时 |
| .harness/knowledge/22-file-map.md | 确定功能对应源文件时 |
| .harness/prd/02-prd-baseline.md | 确认功能需求与产品约束时 |
| .harness/lessons/project.md | 用户指令或当前根因与 SUMMARY 高度相关时按需读取 |

---

# 项目规范

## 代码生成

以下各节（代码生成、架构边界、质量守护、安全规范）为快速参考摘要，权威定义见 .harness/knowledge/03-conventions.md。

- Python 分层：application/domain/infrastructure/interfaces/utils 严格单向依赖，详见 02-architecture
- 错误处理：异常分业务/系统/校验三类，统一错误响应格式
- 测试：TDD 严格顺序 S1→S5（spec/红/实现/绿/重构），单测宿主机、E2E 必须在 Docker
- 文件管理：禁止创建 docs/ 目录；新建文档放 .harness/knowledge/ 或 specs/plans
- Dashboard 前端：禁止原生 alert/confirm；modal/按钮/菜单/时间渲染统一规范；多入口模式下禁止复用路由和菜单（相同页面必须用独立 routeConfig entry 与独立左导/顶导菜单，顶导是左导的子域）

## 架构边界

- DDD 边界与依赖方向（17 个领域 Policy）：application 编排用例、domain 模型、infrastructure 适配、interfaces 协议，详见 02-architecture "DDD 依赖方向"
- ToolPolicy 审批：飞书/CLI 等工具必须经过 Policy 评估才能暴露给 LLM
- Host Terminal 宿主执行边界：宿主侧密钥与只读权威文件由 Host Terminal 子域隔离
- Skill 自进化写入治理：provenance 记录每次写入的来源，避免无审计变更
- Activated Skills 选择流：前端按会话持久化 + chat_service 归一 + context_service 实时求交 + prompt_builder 注入 ## Activated Skills + _INTERNAL_OPTION_KEYS 隔离 Provider
- 多 Agent 委派：禁止递归、单一层级；capability 防伪造 + delegation- 前缀 child 会话隔离 + 父级预算 reserve/ledger 恢复权威
- Artifact 制品工作台：write-through 持久化 + publish 封口 + 公私路由隔离 + delete 双向级联 task_attachment

## 质量守护

- TDD 严格 S1-S5 顺序，红绿重构闭环，RED 证据必须保留在 plan/verify
- 三方审阅：默认关闭；启用后 spec/plan Review Loop 必须执行 Third Review，失败不得自动跳过
- 任务安全策略 A/B/C：A 类不变量只读禁配、B 类启动期 env-only、C 类运行时 Dashboard 可编辑+热重载
- 教训库沉淀：跨 2+ 源文件根因或实现与原假设偏离时自动写 .harness/lessons/project.md
- 技术债闭环：新引入技术债必须当场解决或登记 plans/debt-tracker.md，禁止拖延
- 知识回填：架构/术语/数据/文件/模式变化必须回填到 knowledge/ 对应章节

## Blog 写作

- Blog 只讲现状，直接说明现有设计、行为和适用边界；禁止写项目级演进过程、历史对比、接入前后变化或开发流水账。
- 表达简洁、说人话，与既有文章风格保持一致。

## 安全规范

- 任务安全策略按 A/B/C 三类管理：A 类安全不变量只读禁止配置、B 类启动期绑定 env-only、C 类运行时可配 Dashboard 编辑+热重载（权威定义见 .harness/knowledge/03-conventions.md "任务安全策略分类"）

---

# 项目附录

## 仓库结构

```
AGENTS.md              -- AI 入口（纯路由）
CLAUDE.md              -- Claude Code 入口
.harness/
  PROJECT.md           -- 项目规范入口（本文件）
  harness.json         -- Harness 机器可读运行配置
  framework/           -- 通用能力（详见 FRAMEWORK.md "Framework 目录结构"）
  knowledge/           -- AI 知识库（01~05 认知约束类, 21~22 工具索引类）
  prd/                 -- 产品文档（AI只读：01-prd-sense、02-prd-baseline、03-prd-specs）
  lessons/
    project.md         -- 项目教训（AI自主维护）
  specs/               -- 设计文档
    active/
    completed/
    verify/            -- 人工端到端验收文件
  plans/               -- 实现计划
    active/
    completed/
    debt-tracker.md    -- 技术债追踪
app/                          -- Python 应用代码
  main.py                     -- FastAPI 入口
  config.py                   -- 全局配置（Pydantic Settings）
  browser_host_runtime.py     -- 浏览器宿主运行时
  application/                -- 应用服务层（用例编排）
  domain/                     -- 领域模型（DDD 聚合/实体/值对象/事件）
  infrastructure/             -- 基础设施适配
    artifact/                 -- Artifact 制品存储
    browser/                  -- 浏览器工具
    context/                  -- Context 装配
    feishu/                   -- 飞书适配
    host_terminal/            -- 宿主终端
    knowledge/                -- 知识库客户端（SPI）
    llm/                      -- LLM Provider（OpenAI/Anthropic/...）
    mcp/                      -- MCP 适配
    memory/                   -- 记忆（外部）
    plugin/                   -- 插件
    policy/                   -- 策略引擎（17 个领域 Policy）
    registry/                 -- 注册表
    sandbox/                  -- 沙箱
    schedule/                 -- 调度
    session/                  -- 会话
    skill/                    -- 技能（含 seeds）
    task/                     -- Task 引擎
    tools/                    -- 工具
    usage/                    -- 用量统计
  interfaces/                 -- 协议适配
    http/                     -- FastAPI 路由 + 静态资源（Dashboard）
    cli/                      -- CLI 命令
  utils/                      -- 通用工具
```

## 知识层级关系

```
Layer 0   AGENTS.md -> FRAMEWORK.md（通用规范+注册表） + PROJECT.md（项目配置+规则摘要）
Layer 1   framework/agents/（5个角色: Orchestrator/Designer/Planner/Coder/Reviewer）
Layer 1.5 framework/workflows/（执行极简任务/迭代功能/精调功能/修复Bug/迭代文档 + harness-ops/治理类）
Layer 2   framework/skills/（harness/ 核心Skill + harness-ops/ 运维Skill + superpowers/ 方法论）
Layer 3   framework/skills/harness/subskills/（扫描模板）
数据层    knowledge/（权威知识） + prd/（产品文档，AI只读） + guides/（方法论） + lessons/（教训）
辅助层    specs/（设计文档） + plans/（执行计划+技术债）
```

引用方向：Layer 0 -> Layer 1/1.5 -> Layer 2 -> Layer 3 -> 数据层。PROJECT.md 摘要引用 knowledge/03-conventions.md（权威源）。

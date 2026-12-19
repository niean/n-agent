<!-- SUMMARY: N-Agent 的迭代需求池，禁止 AI/Agent 读取或修改 -->
# 产品需求 - 迭代演进

## 约束
本文仅供自然人使用，禁止AI阅读或修改。

## 需求列表
无论何时，你都必须遵循DDD分层规范。

[20260611]
- FR
    - Agent：参考Hermes，写一个智能体Agent，本次先做一个MVP、之后会逐步扩展。明确要求使用流行的代码框架
        - 框架：Python语言，DDD规范，DockerCompose部署，FastAPI、LangGraph，SQLite
        - 功能：Agent Loop，LLM Adapter，Tool Registry，Memory/Context，Chat Dashboard
        - 接口：支持OpenAI-Compatible协议的HttpAPI，兼容Open-WebUI，流式优先、支持工具调用；支持OpenAI tool-calling协议
        - 模型：LLM Adapter，支持多Provider
        - 工具：支持可插拔工具框架，留好权限和风险控制的接口
        - 记忆：持久化会话记录，支持长任务上下文续跑
    - Chat：Issue，点击Send按钮，没有任何反应
    - LLM：System，参考Hermes、设置system提示词，特别的：你的名字叫 N-Agent(Niean's Agent MVP)
    - LLM：Model，对外的OpenAI-Compatible接口不暴露底层真实模型名，所有模型统一展示为N-Agent
    - Chat：参考Open-WebUI的对话功能，完善下`/chat`页面和交互

[20260612]
- NFR
    - 源码：整理DDD文档
    - 治理：部署相关的文件，移动到目录 docker/

[20260614]
- FR
    - 知识：[KF]新增知识检索功能，接入方式http api，能被Chat、任务等使用。本次新增1个知识站点`N-KB`，定位`通用知识`，接口定义参见代码 /Users/niean/code/github.com/niean/n-kb/app/interfaces/http
        - 审阅：Spec spec-260614-kb-tool.md，发现其中的严重问题
        - 功测：错误，提示 knowledge search failed
    - 前端：重构前端页面，左导按照领域功能分菜单。前端规范，参见 .harness/framework/guides/10-guidelines-fe.md；真实样例，参考 /Users/niean/code/github.com/niean/n-kb/app/interfaces/http/static
    - 模型：页面需要展示真实Provider(管理员视角)，而当前展示N-Agent为脱敏后的信息(系普通用户视角)，需要提供两套接口
    - 模型：Dash支持编辑模型Provider
    - 会话：Dash支持编辑会话Title和删除
    - 会话：调试信息，默认收起到右侧，支持点击展开，留下的空间给到对话区

[20260615]
- NFR
    - 源码：LangGraph实现的AgentLoop
- FR
    - 模型：Active状态使用绿色对号图标
    - 模型：新增、修改模型，改为弹出框页面
    - 工具：[KF]完善Tool抽象，除运行时外的其它能力
    - 工具：工具列表，Schema查看改为弹出框
    - 交互：[KF]支持飞书Bot入口。除了Dashboard还应该支持CLI等方式，Gateway。参考HermesAgent，设计并实现
        - 迭代：飞书接入，使用长连接，会话列表也应包含飞书Session
    - 工具：[KF]新增MCP站点管理，前端系管理页面，后端按照DDD分层实现
        - 迭代：管理页面，MCP站点管理独立为左导二级菜单
    - 工具：MCP支持stdio类型
    - 对话：对话框中，调试信息默认收起不展开，可点击展开
    - 对话：调试信息展开时，会话会变宽，期望的效果是会话宽度不变

[20260616]
- Issue
    - 交互：飞书，收不到飞书IM发来的消息了，新建session能成功
- FR
    - 任务：[KF]新增任务功能。要求：①严格遵循DDD分层架构，②优先使用流行代码库，③借鉴Hermes-Agent的实现/Users/niean/code/github.com/niean/hermes-agent
        - 审阅：Spec spec-260615-scheduled-tasks.md，发现其中的严重问题
        - 审阅：Plan plan-260615-scheduled-tasks.md，发现其中的严重问题
        - 迭代：Dashboard，任务页面无法加载页面，概览页面有没任务
    - 交互：飞书接入，补全功能，如支持卡片审批，/new、/rename、/delete 等破坏性Gateway 命令，等。参考HermesAgent的实现/Users/niean/code/github.com/niean/hermes-agent
        - 审阅：Spec spec-260616-feishu-gateway-safety.md
    - 交互：飞书，N-Agent收到消息后、给一个提示，比如给用户的飞书消息加一个表情(参考HermesAgent的飞书交互)
    - 工具：[KF]实现Skill子系统。参考HermesAgent的实现/Users/niean/code/github.com/niean/hermes-agent
        - 待办：Skill Hub / 远程拉取 / GitHub 同步、plugin namespace、prerequisites/collect_secrets、skill_run 子进程或 docker 沙盒、飞书 Gateway 直接调起、watcher 自动同步
        - 审阅：发现其中的严重问题，Spec spec-260616-skill-subsystem.md
        - 审阅：发现其中的严重问题，Plan plan-260616-skill-subsystem.md
        - 迭代：Dashboard，左导`工具`下二级菜单 知识、MCP、Skill、Plugin
        - 知识：页面调整，只保留知识检索、去掉N-KB依赖，知识检索采用`工具列表`一样的组件构成
        - MCP：页面调整，自上而下依次为 MCP站点、MCP工具，MCP工具采用`工具列表`一样的组件构成、筛选其中类型为mcp的工具
        - 内置：页面调整，工具列表只展示类型为builtin的工具；skills_list、skill_view建议调整类型为builtin
    - 工具：通过自然语言(来源如飞书IM消息)、管理定时任务，补全对应的Agent工具
        - 审阅：Spec spec-260616-feishu-natural-schedule.md，发现其中的严重问题

[20260617]
- Issue
    - 交互：飞书消息投递失败
    - 任务：定时任务sched-a406eae127164f3a970f63dbfab24c5d，只有第1个周期执行了，之后都是skipped_missed，且调度周期是15分钟(不是预期的5分钟)
- NFR
    - 源码：AgentCore，整理DDD文档
- FR
    - 工具：manage_schedule，agent管理工具，需要暴露到Dashboard上
    - 知识：[KF]检索支持多KB。抽象知识库SPI，支持多种KB类型，包括N-KB、Ragflow；Dashboard支持KB的增删改查
    - 平台：[KF]抽象平台功能，纳管飞书IM，后续还要支持钉钉、微信等IM；Dashboard上，左导增加一级菜单`平台`，展示平台信息(如platform、session id、thread等) 
        - 审阅：发现严重问题，Spec spec-260617-platform-aggregate.md
    - 前端：Dashboard，左导一级菜单，平台放到模型之下、健康之上，健康改名为观测
    - 前端：弹出框支持ESC键退出
    - 模型：[KF]支持Anthropic的API协议，按照DDD规范、做好领域抽象。参考DDD文档`## AgentCore`章节，也参考HermesAgent的实现/Users/niean/code/github.com/niean/hermes-agent
        - 审阅：发现严重问题，spec-260617-anthropic-provider.md
    - 对话：一轮对话、多次调用工具时，结果放到一个`工具调用调试信息`气泡中（当前是每个工具调用 一个气泡）
    - 工具：新增内置工具web_fetch => 天气查看Skill冒烟成功

[20260624]
- Issue
    - 任务：sched-a406eae127164f3a970f63dbfab24c5d，session_missing
        - 参考Hermes的做法：飞书Chat支持设置sethome，定时任务通知自动锁定home chat。HermesAgent源码 /Users/niean/code/github.com/niean/hermes-agent

[20260626]
- FR
    - 记忆：[KF]支持外置Memory。分为全局(1个)、外置(多个)两级，支持通过Dashboard做CRUD。参考HermesAgent的实现/Users/niean/code/github.com/niean/hermes-agent
    - 记忆：修改Agent系统提示词，去掉MVP相关表述（当前N-Agent已经是正式产品）
        - 记忆：外置记忆，查看操作 使用弹出框
        - 记忆：外置记忆，编辑操作 使用弹出框
        - 记忆：外置记忆，启用列只展示启用状态(和知识库管理列表的启用保持一致)，启停操作放到编辑弹出框
        - 记忆：外置记忆，删除按钮 去除危险提示（下划线）
        - 记忆：外置记忆，新增`详情`字段、放到`类型`后，展示记忆内容（设置最大字符数256，超出后展示...）
        - 记忆：系统提供者，`启用`列只展示启用状态，跟外置记忆保持一致；新增操作列，编辑按钮支持启停设置等；新增`详情`字段，放到`类型`后，要求跟外置记忆保持一致
        - 记忆：外置记忆，新增外部记忆时，要囊括编辑能力，如编辑内容、允许开启等
        - 记忆：外置记忆，编辑框要支持编辑内容
        - 记忆：外置记忆，查看、编辑的弹出框，页面要素要保持一致，唯一区别系是否可编辑和保存
    - 对话：Chat支持外置记忆管理。默认开启全局(builtin)，不开启外置记忆，每个Session使用独立的记忆配置，每个Session只允许设置一个外置记忆、且首轮后不允许修改(影响前缀缓存命中)
    - 对话：停用状态的外置记忆，也会被展示出来，不符合预期
    - 对话：对话框，外置记忆默认收起，点击展开图标后可编辑，再点击收起图标后恢复到默认的收起

[20260627]
- NFR
    - 源码：整理Memory体系，输出到DDD文档的`## Memory`章节，要求言简意赅
    - 源码：Context Frame 的真实样例

[20260628]
- FR
    - 记忆：实现G1 retrieved memory 实际召回。创建新的spec文件，原始需求来自spec-260628-memory-context-gaps-vs-hermes.md
        - 审阅：发现严重问题，spec-260628-retrieved-memory-prefetch.md。外部 provider如mem0（服务端事实库）、holographic（HRR 向量库）、honcho（用户建模 dialectic 库），数据不是 Markdown 文本、无法做"静态快照字符串"，只能通过 query 走向量/语义检索拿回相关片段。类似情况，本次spec要能优雅支持
    - 记忆：修复G2 流式 SSE 路径的 `<memory-context>` scrubber 缺失，原始需求来自spec-260628-memory-context-gaps-vs-hermes.md
    - 记忆：修复G3 `on_pre_compress` 钩子缺失，原始需求来自spec-260628-memory-context-gaps-vs-hermes.md
    - 记忆：修复G4 sync_turn真实落地，原始需求来自spec-260628-memory-context-gaps-vs-hermes.md
    - 记忆：修复G5`on_session_switch` / `on_session_end` 钩子缺失，原始需求来自spec-260628-memory-context-gaps-vs-hermes.md
    - 记忆：修复G6：trust 评分 / 时间衰减 / 矛盾检测缺失，原始需求来自spec-260628-memory-context-gaps-vs-hermes.md
        - 审阅：发现严重问题，spec-260628-memory-g6-trust-decay-contradiction.md
    - 记忆：修复G7`on_delegation` + subagent skip_memory 缺失
    - 记忆：修复G8 provider 失败熔断缺失
    - 记忆：修复G10 单外部 provider 互斥约束未明确，原始需求来自spec-260628-memory-context-gaps-vs-hermes.md

[20260629]
- NFR
    - 治理：外置记忆，更名为系统、文件、检索记忆(从载体出发)，检索记忆Provider互斥、只能有1个Active
- FR
    - 记忆：支持非本地Markdown文本的外部provider，如holographic（HRR 向量库）、mem0（服务端事实库）、honcho（用户建模 dialectic 库），只能通过query走向量/语义检索拿回相关片段。参考HermesAgent的实现/Users/niean/code/github.com/niean/hermes-agent
        - 审阅：发现严重问题，spec-260628-external-query-providers.md
        - 修复：Dashboard，记忆页面的系统提供者、外置记忆被改没了
    - 记忆：完善和验收HoloGraphic记忆功能
        - 迭代：记忆管理，检索记忆Dashboard支持CRUD，样式要跟`文件记忆`完全对齐
        - 迭代：对话页勾选区，纳管检索记忆，默认不勾、用户可主动勾选，跟文件记忆保持一致；纳管检索、文件记忆可同时选中不冲突，但同类Provider只允许选择1个(类型如系统记忆、文件记忆、holographic)
        - 迭代：我的对话框勾选了holographic，对话过程中没用上，首轮对话后holographic的勾选被去掉了
    - 对话：对话框，外置记忆在UI上做分组，如系统、文件、检索，分组效果可以是一个简洁的、不突兀的圆角矩形
    - 对话：历史对话框忠实展示当时的外置记忆Provider，不受active筛选条件影响，检索Provider不正确
    - 记忆：完善和验收mem0记忆功能
        - 检索记忆 Dashboard 是否支持 mem0 的 CRUD、样式与"文件记忆"对齐
        - 对话页勾选区是否纳管 mem0、默认不勾、同类 provider 互斥
        - 实际对话中首轮后 mem0 勾选是否被去掉 / 是否真正生效（这是 holographic 已暴露的 bug，mem0 很可能同样存在）

[20260630]
- FR
    - 记忆：外置记忆描述改为标题Tips
    - 记忆：完善和验收honcho记忆
        - 补充：使用云端honcho，workspace、apikey、peer已经申请好
        - 迭代：记忆管理页，检索记忆列表增加列`召回模式`，放到详情后、列宽10%(从详情出)，每行Provider正确展示列取值，同时列名称添加Tips、展示三种模式的含义
    - 记忆：优化holographic召回模式，同时支持上下文注入、tools安全调用
        - 审阅：发现严重问题，spec-260630-holographic-recall-mode.md
        - 已交付 2026-06-30：recall_mode 三模式（hybrid默认/context/tools）+ 拆出 fact_search 只读检索工具收敛信任边界 + 修复 active provider 编辑静默不生效
    - 记忆：检索记忆，编辑时无法修改名称，需要支持改名
    - 沙盒：[KF]实现执行沙盒Sandbox，至少包括Local和Docker
        - 要求：参照HermesAgent，源码/Users/niean/code/github.com/niean/hermes-agent
        - 审阅：发现严重问题(20个)，spec-260630-tool-sandbox.md
        - 审阅：发现严重问题(20个)，plan-260630-tool-sandbox.md
        - 约束：相比HermesAgent，spec做了哪些裁剪、折中，明确List出来、写到spec文件
        - 迭代：沙盒Dashboard，活跃沙盒、待确认、已确认代码、执行历史改用List表格，页面元素遵从HE
        - 迭代：沙盒Dashboard，配置sector改用表格，docker类型为一行、local类型也可为一行，公共列
        - 验收：①飞书IM端到端测试，发一条让LLM调execute_code的消息，验证confirmation card → 用户点确认 → execute_confirmed 的完整链路；
        - 验收：②飞书里连续两次发同样的代码请求，第二次应直接执行（无确认卡），fast-path免再确认；
        - 验收：③Dashboard管控操作，如释放沙盒；
        - 验收：④回调工具在沙盒内真实可用；
        - 验收：⑤沙盒内network隔离；
        - 验证：⑥workspace只读保护；
        - 验证：⑦执行超时强杀；
        - 验证：⑧空闲回收；
        - 验证：⑨Session沙盒生命周期跟随Session；

[20260701]
- FR
    - 沙盒：实现执行沙盒Sandbox，验收和收尾
        - 前端：概述，补全沙盒Sandbox信息
        - 沙盒：待确认、已确认、执行历史的代码，操作列新增代码按钮、点击后弹框展示代码，弹框风格要跟`记忆`页的弹框保持一致
        - 飞书：执行一次，点击后Disable、防止错误点两次
        - 沙盒：执行历史，操作列支持查看详情
        - 沙盒：配置，docker干掉最长存活、保留空闲回收
        - 沙盒：活跃沙盒，要展示pod唯一标志如name；新增废弃沙盒列表，放在活跃沙盒下方，展示已经废弃的沙盒，列表风格跟活跃沙盒一致
        - 沙盒：废弃沙盒，标注废弃的原因，如手动释放、空闲到期
        - 沙盒：沙盒列表，类型列放到Pod名称列之前，包括活跃、废弃
        - 沙盒：执行历史，操作支持删除
        - 沙盒：废弃沙盒，历史数据会被删除，希望长期保存
        - 沙盒：沙盒，Pod名称列改名为`沙盒标识`，解除对docker类型的耦合
        - 沙盒：执行历史，代码合并到详情弹出框展示，干掉代码按钮、详情放到删除右侧
        - 沙盒：Dashboard，刷新按钮只刷新UI容器、不要刷新整个页面
    - 沙盒：记忆、沙盒调整为一级菜单，跟工具并列
    - 沙盒：沙盒execute_code抽象为通用领域能力，支持从Chat、Http、CLI、IM等`所有通道`；核心哲学是execute_code不需要确认，沙盒即安全边界。要求参照HermesAgent，源码/Users/niean/code/github.com/niean/hermes-agent。
        - 审阅：发现并修复严重问题(20个)，spec-260701-execute-code-direct.md
        - 验证：Chat、CLI、飞书IM、OpenWebUI，execute_code执行验证通过

[20260702]
- FR
    - 会话：会话列表，来源格式明确为`{一级}[/{二级}]`，其中一级包括dashboard、api、cli、gw、schedule，二级有gw/feishu；会话ID的前缀，应该体现出且对应第一级
    - 会话：会话列表，查看按钮改为弹出框，风格跟`记忆`弹出框保持一致
    - 前端：左导菜单折叠状态控制，刷新浏览器时默认使用上次状态、没有上次状态则默认展开，一级、二级均如此；一级菜单展开时，二级菜单应使用上次状态
        - 工具：二次菜单展开后，`工具`持续是选中样式，如果此时选中其它一级菜单、造成困扰。请修复`工具`样式
    - 沙盒：execute_code支持定时任务入口。看下HermesAgent是怎么做的，源码/Users/niean/code/github.com/niean/hermes-agent(结论：定时任务走ChatCompletion能触发execute_code)
    - 文档：按照DDD原则，整理Sandbox模型、执行链路等到DDD文档的 ##Sandbox章节
    - 任务：修复模型占位符问题
    - 任务：补全任务详情页(URL可达)，任务列表点`立即执行`后弹框、告知触发成功，弹框上详情按钮跳转任务详情页

[20260703]
- FR
    - 前端：左导，任务下、会话上增加分割符，隔离业务和平台大类(能力呈现要分类)
    - 工具：Skill走"目录扫描 + SQLite元数据"，跟MCP等未对齐(SQLite 做CRUD)，对齐之
    - 工具：[KF]实现Plugin功能。Follow Hermes plugins生态、可零成本移植。
        - 要求：参照HermesAgent，源码/Users/niean/code/github.com/niean/hermes-agent
        - 审阅：发现并修复严重问题(20个)，spec-260703-plugin-subsystem.md
        - 审阅：发现并修复严重问题(20个)，plan-260703-plugin-subsystem.md(需求spec-260703-plugin-subsystem.md)
        - 迭代：Plugins，详情、配置使用弹出框交互，风格跟记忆弹出框保持一致
        - 迭代：飞书IM，tool_call_id为空、导致无结果
        - 验证：CLI，python -m app.interfaces.cli plugin list
        - 验证：Dashboard UI，Http API
        - 验证：Chat、飞书IM，端到端测试
        - 验证：HermesAgent插件平移，零改造

[20260704]
- NFR
    - 知识：Dashboard，知识工具干掉按钮`刷新描述`
    - 网关：Dashboard，平台改名为网关(Gateway)，Dashboard、代码、文档等所有地方彻底修改
    - 知识：ragflow-kb，probe失败，帮修复(原因：Ragflow资源被限制、无法启动)
- FR
    - TUI：[KF]实现生产级TUI功能，对标Hermes
        - 要求：参照HermesAgent实现，源码/Users/niean/code/github.com/niean/hermes-agent
        - 审阅：发现并修复严重问题(20个)，spec-260704-cli-experience.md
        - 验收：我应该如何验收TUI(CLI)？给出功能验收的列表
    - TUI：TUI补全领域命令。包括领域能力管理子命令（provider/knowledge/mcp/schedule/sandbox/memory/platform CRUD CLI）、运维子命令（doctor/config/logs）、sessions browse picker
        - 要求：参照HermesAgent实现，源码/Users/niean/code/github.com/niean/hermes-agent
        - 审阅：发现并修复严重问题(20个)，spec-260704-cli-commands.md
            - < spec文件已修改，请审阅
            - < 确认。plan写好后，需要我再次确认
            - < Write file(特别是plan) 已经出错N次了，请记录`项目教训`避免再犯
        - 审阅：发现并修复严重问题(20个)，plan-260704-cli-commands.md(需求spec-260704-cli-commands.md)
            - < plan文件已修改，请审阅
        - 验收：生成验收事项和文件，spec/verify/verify-260704-cli-commands.md，要求 ①只包含端到端的人工、半人工验收项 ②分组List ③去掉视觉效果格式如加粗强调emoji表情
        - 迭代：新增的cmd，大部分只能单次执行；要求所有命令必须支持chat REPL slash cmd
        - 迭代：cmd输出结果格式，默认json，可通过flag指定 --json(no-op) --form --yaml
        - 迭代：chat slash cmd输入第一个字母后就没有动态提示了，二级子命令则能多单次补全
        - 文档：README.md，声明`单次执行cmd`都有对应的`chat slash cmd`，只介绍chat slash cmd
    - ACP：[KF]支持ACP服务端(Agent Client Protocol)，注意 N-Agent在Pod部署、访问发起方VsCode插件在宿主
        - 要求：参照HermesAgent实现，源码/Users/niean/code/github.com/niean/hermes-agent
        - 配置：vscode配置 docker exec -i n-agent-n-agent-1 n-agent acp
        - 审阅：发现并修复严重问题(20+个)，spec-260704-acp-server.md
            - < spec文件已修改，请审阅
            - < 确认。plan写好后，需要我再次确认
        - 审阅：发现并修复严重问题(20+个)，plan-260704-acp-server.md(需求spec-260704-acp-server.md)
            - < plan文件已修改，请审阅
        - 验收：生成验收事项和文件，spec/verify/verify-260704-acp-server.md，要求 ①只包含端到端的人工验收项，禁止已自动验收项 ②分组List ③禁用视觉效果格式如加粗强调emoji表情
        - 迭代：acp的session id 25e0b02ecf8c46daa7c7bf4baca34dbd，违反命名规范、修正之

[20260705]
- NFR
    - 入口：入口适配器抽象和改名，对齐DDD规范
    - 平台：Dashboard平台，全面干掉CLI(Local)、不要这个概念/抽闲了，混淆太严重
    - 会话：来源gw/feishu改为feishu，代码、文档、数据库都要修改
    - 对话：Chat，默认关闭系统builtin记忆
    - 前端：所有确认框、提示框，垂直方向从顶部对齐、改为居中
        - 迭代：所有的删除确认框，右下角按钮顺序修改为先取消后确认，默认选中取消
    - 前端：列表，操作按钮命名和顺序调整，①命名标准化，Probe->探活、立即执行->执行、激活->启用、配置->编辑、查看->详情；然后，②顺序调整，从左到右先变更类再查询类，典型顺序如 `启用|停用、探活、刷新，执行，编辑、删除、详情`
    - 前端：列表，删除非必要的刷新按钮，新建按钮改名为新增
    - 沙盒：废弃沙盒，新增操作列，支持删除按钮
    - 任务：刷新、新建任务按钮，放到任务列表上，同时`新建任务`改名为`新增`
- FR
    - 会话：Dashboard，会话列表操作支持删除、放到查看前，风格跟沙盒保持一致
    - ACP：验收和迭代
        - 迭代：ACP，用户消息session/prompt等走GatewayService → ChatCompletionService链路，ACP协议生命周期保留在ACP适配器，对齐飞书IM、TUI

[20260706]
- FR
    - 文档：TUI，整理一次会话的完整执行链路，简洁输出
    - ACP：相比Hermes，ACP还缺少哪些功能？明确List出来

[20260707]
- HE
    - HE：修改Harness Workflow，①Phase2 spec生成后，引入Third模型、审阅修改spec文件，然后交回给主流程模型加载和审阅；②Phase3 plan生成后，引入Third模型、审阅修改plan文件，然后交回给主流程模型加载和审阅。我希望在现有的 .harness框架上做修改，Third Review 使用 ChatGPT Mac 应用内置执行器、不使用 VSCode 扩展；Third Review 不可用或失败时，需经人工确认后才能跳过
    - HE：修改Harness Workflow iterate-feature、refine-feature，任务最后一个Phase结束后，允许执行自定义hook命令、未定义hook则跳过；hook放在 .harness/framework/hooks/after-finish.sh
- FR
    - 对话：[KF]多模态支持图片输入，vision_analyze，覆盖入口包括 API、飞书IM、ACP等
        - 参照：HermesAgent源码/Users/niean/code/github.com/niean/hermes-agent
        - 审阅：发现并修复严重问题(20+个)，spec-260706-multimodal-vision.md
            - < spec文件已修改，请审阅
            - < 确认。plan写好后，需要我再次确认
        - 审阅：发现并修复严重问题(20+个)，plan-260706-multimodal-vision.md(需求spec-260706-multimodal-vision.md)
            - < plan文件已修改，请审阅
        - 验收：生成验收事项和文件，spec/verify/verify-260706-multimodal-vision.md，要求 ①只包含端到端的人工验收项，禁止已自动验收项 ②分组List ③禁用视觉效果格式如加粗强调emoji表情
    - 对话：多模态支持图片输入，验收、优化
        - 对话：Chat，我发送的照片，AI回复后就看不到了；发送按钮，去掉蓝底色、改为普通底色
        - 对话：Chat，外部记忆改名为记忆，点击记忆按钮后弹出Popover气泡卡片、选择记忆类型
        - 对话：Chat，图片在对话框的渲染，小蓝边太宽了、很难看
        - 对话：Chat，图片在对话框中，支持点击后弹出框预览
    - 会话：会话列表，来源字段大多hardcode，请修改为公共枚举、方便治理
    - 沙盒：支持Terminal命令执行，危险命令确认(对标Hermes)
        - 参照：HermesAgent源码/Users/niean/code/github.com/niean/hermes-agent
        - 验收：生成验收事项和文件，spec/verify/verify-260707-terminal-in-sandbox.md，要求 ①只包含端到端的人工验收项，禁止已自动验收项 ②分组List ③禁用视觉效果格式如加粗强调emoji表情

[20260708]
- HE
    - HE：补充`人工验收`到plan落盘后，独立旁路、不影响自动化流程
- FR
    - 沙盒：支持Terminal命令执行，验收、优化
        - 沙盒：Dashboard执行历史，区分`工具名称`execute_code|terminal，放在code_hash列之后、状态列之前
        - 沙盒：Dashboard执行历史，授权工具放到详情、表格删除该列，同时`耗时(ms)`列修正为右对齐、状态列修正为左对齐
    - 插件：支持多分类目录，对标Hermes功能
        - 参照：HermesAgent源码/Users/niean/code/github.com/niean/hermes-agent
    - 对话：Chat框，记忆popover按钮 图标改为`大脑`形状
    - 左导：记忆，一级菜单图标、改为和Chat记忆popover按钮一致的`大脑`形状，大小控制遵循左导菜单规范

[20260709]
- HE
    - HE：修改Third Review，总结时要给出具体的修改数量，现状是笼统的20+
    - 文档：短期记忆上下文，压缩原理
- FR
    - 记忆：上下文实现短期记忆压缩，从而节省Token消耗
        - 参照：HermesAgent源码/Users/niean/code/github.com/niean/hermes-agent
        - 迭代：改造N-Agent上下文压缩，对齐HermesAgent增量压缩方法；N-Agent中，摘要信息也可以持久化，只要做好标签/逻辑隔离。增量压缩：本次摘要 = llm_summary(上次摘要 + 新增消息)
    - 记忆：上下文实现短期记忆压缩，验收、优化
        - 对话：支持通过 ①slash命令 ②对话时的要求，这两种方式触发消息压缩
        - 会话：持久化messages表保留所有摘要记录，上下文只使用最新的摘要，Dashboard Chat渲染所有历史摘要、方便用户观测压缩行为
        - 对话：Dashboard Chat，摘要渲染改用`工具调用调试信息`的样式，默认折叠可展开、黄底色等，标题`对话摘要`

[20260711]
- HE
    - HE：参考iterate-feature P7，给fix-bug工作流P5、补齐after-hook
- NFR
    - 需求：对比N-Agent和Hermes-Agent，看下N-Agent还有哪些功能完全缺失、功能不完备，分析结果就到spec/active/文档即可。Hermes-Agent源码/Users/niean/code/github.com/niean/hermes-agent
- FR
    - 技能：将skill索引主动注入到system prompt，避免高频发生的skill_list
    - 记忆：mem0支持自动预取+工具调用双轨制，自动预取又分静态(放入system prompt)、动态(放入user msg前缀)
    - 左导：点击一级菜单后，URL要切换到对应的新路径上，现在有问题的至少有对话、观测
    - 观测：[KF]实现Token、上下文等统计信息，对标Hermes-Agent
        - 参照：HermesAgent源码/Users/niean/code/github.com/niean/hermes-agent
        - 观测：重构观测页面，页面布局自上而下是整体概览卡片(所有会话总和)、会话表格(翻页、每页20条)，会话列表操作列支持`详情`按钮，点击跳转会话观测详情页面
        - 观测：会话详情，上下文分布并未正常展示分类条形图
        - 观测：会话列表，点击详情后跳转到一个新开的Tab、而不是在原页面
        - 观测：会话详情，API调用历史的模型使用率N-Agent，并非真实调用的模型名称；观测页面暂定对管理员开放，展示真实模型名称、而不是归一化后的N-Agent，你可以记录两个名称、分场景展示不同名称
        - 观测：会话详情，API调用历史，在模型列后新增一列`调起类型`，取值如 user、tool、消息压缩；取值可以探讨下
       - 观测：会话详情，API调用历史，增加操作列、支持详情按钮，点击后弹框，内容包括输入、输出，Json格式展示
       - 观测：会话详情，API调用历史，详情展示工具定义字段
       - 观测：会话详情，API调用历史-详情，除了工具定义、输入消息、输出消息 上下文还包括其它哪些内容？展示在详情弹出框
       - 观测：会话详情，API调用历史-详情，取值去掉加粗等特殊效果，如`记录ID: #57`中的`#57`、`输入: 5,583`中的`5,583`、`估算成本: $0.000000`中的`$0.000000`
       - 观测：会话详情，API调用历史-详情，Token 用量 (Usage)、成本 (Cost)，两部分合并为一项，放到第一位置；调用元信息 (Meta)、生成参数 (Generation Params)，两部分合并为一项、放到第二位置，`生成参数`作为一项、加入到调用元信息下

[20260712]
- FR
    - 记忆：消息压缩Bugfix，修复summary位置错误，tail保护从20调整为10、默认关闭tail_budget
    - 会话：会话列表，在ID列后增加`对话轮数`列
    - 观测：新增缓存命中率指标，覆盖到整体概览卡片(放到缓存Token之后)、会话详情卡片(放到缓存Token之后)、会话详情之API调用历史(放到缓存列之后)
    - 观测：缓存指标拆分为缓存读、缓存写，涉及整体概览卡片、会话详情卡片、会话详情列表
    - 观测：新增指标`归一化Token总量`，归一化到标注输入维度，`Tn = Ti + Tic*0.2 + To*5`，其中Ti系标准输入、Tic输入缓存单价1-2折(选2)、To输出单价4-6倍(选5)
    - 观测：FE样式优化和功能完善
        - 迭代：会话详情，API调用历史-详情，工具定义 (Capability Context)默认收起、点击展开，收起/展开图标不要太显眼
        - 迭代：修改会话详情卡片，使跟整体概览卡片保持一致
        - 迭代：会话详情，API调用历史-详情，文本框右上角支持悬浮复制按钮
        - 迭代：上下文压缩记录，跟`API调用历史`的样式做成一致
        - 迭代：FE不展示`成本`项(数据结构上不删除)，包括整体概览卡片、会话列表、会话详情卡片、API调用历史列表
        - 迭代：会话详情-API调用历史列表，延迟列标题改为`延迟(ms)`，列取值去掉ms单位、变为纯数字(千分位展示法)
        - 迭代：会话列表的上一页、下一页改为左右图标符号
        - 迭代：会话详情，修改API调用历史、上下文压缩记录的表格翻页样式，使跟整体页的会话列表保持一致
        - 迭代：应用日志，完整打印LLM API调用的输入、输出；日志中的汉字被unicode编码、看不懂，希望日志展示的是汉字原文
        - 迭代：观测-会话列表，数据列头也采用右对齐、跟数据取值的对齐方式保持一致，包括API 调用、归一化 Token两列。进一步规范，FE列表数字列，列头名称、数据取值均右对齐，数据取值采用千分位法展示
        - 迭代：观测-会话-会话详情，上下文压缩记录列表增加操作列、支持详情(弹框)，展示压缩后、压缩前的消息对比
    - 前端：左导菜单&弹出框样式调优
        - 弹框：跳出弹出框后，焦点只允许在弹出框，背后的页面不能再操作(当前还可以滚动)
        - 左导：左导菜单，选中二级菜单时，去除对应一级菜单的选中效果，二级菜单选中效果去掉左侧边深色强调
        - 观测：观测菜单二级化调整，增加左导二级菜单`会话`、`组件`；会话，路径/observations/sessions，承接现有的`观测`页面；组件，路径系/observations/modules，承接现有的`健康`页面。修改后，观测一级菜单不再承接路由(类似工具)

[20260713]
- FR
    - 上下文：[KF]Context拆分子域，并独立Graph节点
    - 工具：拆分ToolPolicy，先做ACP。集中式Policy改为领域自治，保留共性抽象、放到Shared Kernel
        - 飞书：支持 ToolPolicy 工具审批，审批方式跟`破坏性 Slash Command`保持一致
        - TUI：支持 ToolPolicy 工具审批，审批方式跟`破坏性 Slash Command`保持一致(如果有)；实现方式，参考ACP和飞书支持ToolPolicy

[20260714]
- FR
    - 任务：执行弹框，风格调整为一致(如对齐编辑弹框)
    - 任务：执行按钮，弹框确认后再触发执行
    - 任务：详情页面，使用本Tab、不再新建Tab
    - 任务：任务详情，干掉右上角的按钮(刷新 执行)，返回按钮样式、改为`会话详情`页样式
    - 任务：任务页面，整体概览修改样式、参考`会话`页，主要是标题、Sector风格，卡片风格维持现状
    - 平台：健康状态，参照`安全-策略`的页面样式修改，特别是各Sector的数据展示样式
    - 左导：平台、观测间，增加分隔符
    - 安全：[KF]Policy领域自治，包括Turn、Context、LLM、Tool、Memory、Sandbox、Gateway、Schedule、Budget、InformationFlow 十类 Policy
        - Spec：spec-260714-policy-governance.md
        - Plan：plan-260714-policy-governance.md
        - 待办：配置暂由代码默认值和 Settings 提供，不新增 Dashboard 策略管理或 SQLite Policy 表，但保留未来按团队、项目、个人租户解析独立 Policy 的稳定接入点
    - 安全：新增安全一级菜单页面展示Policy，放到`观测`下方，分Sector、表格展示领域Policy策略

[20260715]
- FR
    - 安全：Schedule，Policy未展示 工具source_type!=agent的默认约束
    - 沙盒：删除local类型的Sandbox(结论：不删除，local是docker的降级、在Sandbox子域，host_terminal在宿主子域、不在Sandbox子域)
    - 工具：[KF]新增宿主执行器host_terminal，terminal维持Sandbox执行
    - 工具：迁移`拍照上传`Skill到N-Agent
        - 迭代：Skill拍照上传，照片命名格式 改为 `photo_${电脑名称}_${yymmddHHMMSS}.${照片格式}`，如 photo_nieans-macbook-airm5_260715100016.jpg
        - 迭代：拍照上传成功后，Chat框 ①OSS链接 渲染为Link(不要展示url地址)，②Chat框展示照片预览
        - 迭代：新增飞书IM定时任务，每天10:00和18:00执行`Skill拍照上传`，并把任务执行结果、图片链接、图片预览投递到飞书聊天框

[20260716]
- NFR
    - 文档：Skill自进化原理，整理到DDD文档
- FR
    - 对话：工具调用信息，正确展示中文
    - 对话：在Dashboard Chat上，无法`飞书类型的会话`发消息
    - 工具：[KF]Skill支持自进化
        - 要求：参照HermesAgent实现/Users/niean/code/github.com/niean/hermes-agent
        - 前端：skills列表，干掉左上角两个按钮Skill列表、待审批，去掉左上角的新增按钮，列表不展示列平台、置顶、调用次数，详情弹框去掉置顶按钮、使用统计
        - 前端：skills列表，排序按 先来源(seed/user/agent)、后ASC(名称)
        - Skill：Skill定义，严格遵循Anthropic规范，此外要求英文命名+中文alias

[20260717]
- NFR
    - 需求：调研Manus(https://manus.im/)产品功能，对比N-Agent、产出可能的产品/功能扩展事项。结果放到 .harness/specs/active/ 目录下
- FR
    - 工具：Skill自进化，补全Curator周期维护
        - 要求：参照HermesAgent实现/Users/niean/code/github.com/niean/hermes-agent
    - 会话：新增curator类型，用于Skill周期维护curator-xxx
    - 对话：Chat框，鼠标Hover展示消息时间，样式、格式参考飞书消息
    - 对话：Chat框，飞书IM裂图，图片先显示后变裂图
    - 插件：对标Hermes，缺少lifecycle hooks、CLI subcommand、plugin override builtin、plugin依赖声明，待完善pip entry points，请补全实现
        - 要求：参照HermesAgent实现/Users/niean/code/github.com/niean/hermes-agent

[20260718]
- FR
    - 任务：[KF]实现任务入口（跟对话、定时任务同等地位），类似Hermes Kanban、Manus Task，要求复用 AgentRunner。如需，咱们要重新定义`任务`概念
        - 要求：参照HermesAgent实现/Users/niean/code/github.com/niean/hermes-agent
        - 裁剪：tenant 隔离、多 board UI、worktree workspace、独立 daemon、subprocess worker（用进程内 async 对齐 ScheduledAgentExecutor）

[20260719]
- HE
    - HE：所有E2E测试，都应该在docker环境进行，禁止在本地执行python代码、启动N-Agent服务；`cd docker && ./restart; n-gent xx`，zsh/bash环境已经映射`n-gent`为`docker exec -it n-agent-n-agent-1 n-agent`
    - HE：基于CLI，建立E2E功能测试集，基本是各个功能的`创建、查看、删除(仅限删除测试创建的实例)`，先覆盖 Task任务（注意：E2E功能测试的命令是`n-agent xx`）
- FR
    - 任务：实现任务入口，验收和迭代
        - 前端：n-agent task ls 能看到2个任务，但Dashboard 任务看板上没有
        - 前端：新增任务，改用标准弹出框modal，输入至少包括标题、目标等
        - 前端：任务看板，干掉刷新按钮、干掉显示已归档；新增按钮，放到panel右上角，样式跟定时任务保持一致
        - 前端：任务看板，垂直高度默认适配全屏，如果任务太多不够用、再自动扩展；水平方向禁止滑动，单个泳道设置最大宽度(最大宽度*泳道数不大于水平宽度)，要考虑到左导展开/收缩之影响
        - 前端：任务看板，点击泳道中的任务、展示详情时，改用项目标准modal；修正、补全任务详情的关键字段
        - 前端：任务看板，泳道中的任务改为创建时间倒序排列；所有时间渲染改用UTC+8
        - 前端：任务看板，任务删除按钮从泳道移出，仅在modal中保留
        - 前端：任务看板，泳道中已完成的任务支持删除，包括失败/过期、成功/取消；删除按钮在modal上，不在泳道
        - 前端：任务看板，泳道中拖拽的提示、改用标准modal

[20260720]
- FR
    - 执行：新增一级菜单`执行器`，`沙盒`改为其二级菜单；同时新增二级菜单`本机`、用于纳管host_terminal类型的执行器，页面内容帮我简单设计下
        - 前端：本机，页面字体大小太违和了。比如，执行器状态键的字体过大(比标题`执行器状态`还大)；授权策略，也应参照安全页面(相似功能采用相同FE样式)
    - 对话：任务驱动的迭代优化
        - 会话：task-t_ef55165d8f52472c，这样的ID不符合规范，在SessionID上、屡次犯错了
        - 对话：命令记录、系统消息都要保存起来，下次刷新Chat框后能正常展示，如 /cmd命令、/task任务创建系统消息
        - 对话：对话激活态消息自动刷新，当前未自动刷新、需要人手动刷
        - 对话：任务指令、任务状态消息默认折叠；合并相邻的任务指令，如任务指令发送和回执
        - 对话：会话列表，标题也要自动刷新、展示最新命名，特别是`New Session`
    - 任务：任务Agent自动化去人化，参照Manus简化任务流程、去除`针对人的项目管理`功能，如assign分派、审阅、排期；保留`Agent自动控制`，如自动执行的排期、意图识别(提出修改 → 用户审阅 → 批准)
        - 任务：待批准状态的任务，需支持用户输入信息、确定意图，现状只允许审批动作
        - 任务：生命周期用Chat交互，看板维持现状、主做观测（Manus任务形态，体验好于Hermes）
        - 任务：Chat框，`系统消息`也应该遵循消息渲染规范，给人聊天的感觉，就像工具调用调试信息一样
        - 任务：Chat交互，不只限于任务创建，生命周期的后续状态、也应该体现在同一个会话Chat框中，任务会话应复用任务创建时的Chat会话ID、不要自己再新建；请参考Manus
        - 任务：t_2a913349cfe74c5c，任务已明确失败，但还在执行work task t_2a913349cfe74c5c、直到耗尽10轮后才认为失败；改为快速失败
        - 任务：t_a742046a521d46eb，Result: Failed (cancelled)，算作失败、还是取消？worker快速失败要算作失败，只有用户发出取消命令的才算取消
        - 任务：Chat交互，过程中改动system提示词、注入Task Worker Guidance，导致LLM输出Cache失效；我希望，Task Worker Guidance改为固定system提示词(看做N-Agent功能引导)，从而避免中途修改system提示词
        - 任务：任务相关的描述从中文改为英文，包括但不限于system提示词、builtin工具描述

[20260721]
- NFR
    - 上下文：system提示词，治理各拼接块格式、使更结构化，异构如Task Guidance、Skills等。统一格式，按你的推进即可
- FR
    - 前端：左导，超出高度后、支持垂直滚动
    - 任务：Chat支持自然语言交互，在`/task`命令之外、再支持用户自然语言命令，要共用任务引擎。按照你的推荐设计、参照Manus产品功能，先产出一版(无需我确认Spec)，Harness流程免用户确认
        - 对话：任务指令、任务状态，文字样式要跟`工具调用调试信息`保持一致，包括字体、大小等
        - 对话：任务状态，等待用户交互的消息要默认展开如`等待批准`，其它任务状态维持默认折叠
        - 任务：任务结果，用普通消息、打印在Chat框，覆盖所有任务终止状态
        - 任务：任务消息去掉抬头。任务指令，去掉消息抬头 `[任务指令]`；任务状态，去掉消息抬头 `[任务状态]`
        - 任务：Chat自然语言交互，覆盖审批+补充意图
    - 对话：对于task、schdule等非真实用户发出的role=user消息(系统消息)，区分来源source，气泡底色跟卡片对齐；严格相邻的task消息卡片，合并为一个卡片

[20260722]
- FR
    - 对话：卡片消息支持交互，如task支持输入信息(补充意图)、审批操作
        - 迭代：任务状态干掉泄露出来的推理消息，形如`{"achieved": true, "reason": ""}`
        - 迭代：role=user的系统消息，从右对齐气泡、改为左对齐的任务状态卡片，展示内容增加冒号前缀，如`work task t_130c401fb35d49ae`(查询状态: )、`judge task t_130c401fb35d49ae: has the goal been achieved?`(判断完成: )
        - 迭代：Chat对话框的消息刷新，采用部分刷新方式、已展示的老消息不受影响。如，老的已展开的工具调用、任务状态不会被刷新回默认折叠(从而避免Chat框闪动)
        - 迭代：任务待审批卡片，记录审批、意图补充的状态，以浅灰色文字附加在末行，替代掉`任务状态已变更，操作不可用`的提示
        - 对话：任务已失败、过期卡片，去掉重试、取消等操作按钮
        - 对话：任务卡片操作后，末行状态文字调整，批准=>已批准、拒绝=>已拒绝，补充意图=>`补充: xxx`(当前是`操作已提交`)
        - 对话：任务指令卡片，改为默认展开
        - 对话：Chat框，输入框下边缘，在`记忆`后面新增`设置`按钮、齿轮图标，点击`设置`按钮弹出popOver弹框(跟`记忆`弹框保持一致)，新增调试选项，勾选框包括工具调试、任务状态，任务状态默认选中，工具调试默认不选中、对应的隐藏Chat框中的工具调用卡片
        - 对话：Chat框，输入框下边缘`设置`，只针对一个会话生效、而不是对所有会话

[20260723]
- HE
    - 文档：DDD文档补全任务功能，包括系统核心模块、XUI等。遵循既有文档风格，极简输出
- FR
    - 前端：左导，二级菜单展开时、一级菜单的分割符丢失
    - 前端：新增顶导菜单组件，左导主领域、顶导生命周期，用户入口路径`左导->顶导->具体页面`；支持同一页面多个路由，同时左导、顶导双路由入口。以任务为例
        - 顶导字体大小，跟左导保持一致
        - 会话页，干掉顶部的`全部`、`任务`按钮，保留筛选功能；观测页，干掉顶部的`全部观测|任务 · 观测`按钮
        - 顶部标题，跟顶导菜单文字左对齐；顶导菜单样式保持不变
    - 任务：观测页，样式完全对齐 http://nagent.localhost/observations/sessions，数据内容只包含任务所对应的会话

[20260724]
- FR
    - 管理：调研Project、Tenant隔离，技术方案参考HermesAgent /Users/niean/code/github.com/niean/hermes-agent、Manus。先帮我画一下 子域资源(如LLM、知识库、MCP站点、Plugin、Skill)、Project、Tenant的E-R图

[20260725]
- FR
    - 任务：顶导，新增`安全`菜单，把任务安全相关的策略和配置、放到这个页面
        - 任务-安全，`编辑`改用项目标准modal
        - 任务-安全，A/B类配置 取值字体使用灰色(跟键的字体一致)，用以区分C类
        - 任务-安全，策略项 单附件上限、任务附件总上限单位改为MB
    - 模型：Provider列表，按名称ASC排序

[20260726]
- FR
    - 定时任务：Dashboard Chat，看不到定时任务的投递记录了

[20260727]
- FR
    - 工具：支持Browser/Computer User，从网页抓取升级为可登录、可操作、可接管的浏览器执行。要求：产品功能参考Hermes、Manus
        - 对话：触发Browser工具后，在对话框中展示浏览器页面链接，点击后跳转Tab页面

[20260728]
- FR
    - 工具：支持Browser/Computer Use，验收和迭代
        - 待办：host_cdp 宿主浏览器执行环境 未完整实现
        - 执行器：执行器，新增左导二级菜单`浏览器`，展示浏览器工具的执行历史
        - 浏览器：执行历史，按照对话Session、浏览器Session汇聚行，新增操作个数列，去掉操作列(已放到详情页)
        - 浏览器：详情页，操作历史 改用项目标准表格
        - 浏览器：执行历史，`对话Session`改名为`Session`
        - 浏览器：详情页，实时视图刷新时整个页面扇动，我希望只有`实时视图`sector刷新，且要保持光标位置
        - 浏览器：详情页，控制与历史sector，Header右上角新增刷新按钮，点击后增量刷新sector；按钮风格跟任务-管理-任务看板的`新增`按钮保持一致
        - 浏览器：对话框，工具调用卡片移除`浏览器视图`链接，改放到对话框标题；如果会话承接了浏览器工具调用、则在会话ID后缀 `(浏览器视图)`链接，链接放到`浏览器视图`几个字上
        - 浏览器：详情页，Session已关闭后、实时视图前端还在定时刷新
        - 浏览器：click、type，报错element_ref找不到
        - 浏览器：控制与历史-操作，暂停、接管、关闭均报错 browser_cross_origin_forbidden
    - 对话：对话框支持通用CONFIRM工具，需求来源是浏览器执行确认
        - 卡片，刷新对话框后、希望卡片信息仍能正常展示；如已审批，则操作按钮置灰
        - 会话 dashboard-f40216ce-310f-4ec2-b8d5-04f4bd9a6141，达到用量上限后、非预期打印 ## Identity系统提示词(系统提示词泄露)

[20260731]
- FR
    - 工具：Browser/Computer Use补齐 Host CDP 执行环境
        - 代理：浏览器本机代理，启停脚本标准化、放到host目录下
        - 授权：宿主授予浏览器导航权限，使用Chat框的通用CONFIRM卡片，支持用户在Chat框点击完成授权
        - 浏览器：执行历史，新增BACKEND类型列
    - 对话：工具操作确认卡片，事后只展示已批准，希望展示完整信息(仅信任本次|信任本会话)
    - 对话：设置-调试，新增`对话压缩`显示控制，默认选中(即开启展示)
    - 任务：任务-管理-任务看板，任务详情从弹出框modal、改为独立页面，URL风格对齐定时任务的详情页
    - 对话：Chat框顶部Session ID，参看`浏览器对话`做法、在ID后缀视图链接，包括任务、定时任务。任务详情页链接形如/tasks/{task_id}(正在并行实现)


[20260801]
- FR
    - 前端：按钮，调整项目中的所有按钮FE样式，使对齐`对话-会话-新增`按钮的样式
    - 对话：Dashboard Chat框，role=user且非用户发送的消息，从Chat框左侧、改到右侧(其它样式保持不变)
    - 对话：Dashboard Chat框，role=user且非用户发送的消息，消息气泡水平最大宽度、跟用户发送的消息保持一致
    - 对话：工具操作确认，时间渲染改用项目规范要求的UTC+8时区；同时查漏补缺，看看其它地方是否有不遵循UTC+8的情况，也修复了
    - 任务：管理-任务详情，底部的按钮(如删除、重试等)移动到Panel Header的右上角
    - 工具：Browser自动化，E2E验收和迭代
        - 容器：接管释放后，交给Agent自动化操作后，实时视图没有更新、刷新一次Dashboard后才能恢复自动更新
        - Host：Host CDP，接管释放后，实时视图显示`截图暂不可用`；Chat框交互一轮后，实时视图恢复可用，但显示元素引用过期失败（container貌似遇到过类似问题）
        - 浏览器：视图页面布局调整，实时视图、控制与历史调整为水平两列，宽度分别80%、20%，设置最小高度占满屏幕；操作历史从表格改为合适的展示形式(只有20%水平宽度、表格不再合适)
        - 浏览器：控制与历史，干掉右上角刷新按钮，改为根据浏览器任务状态自动驱动，只有状态更新时才刷新、且容器内局部刷新避免闪屏。可以复用实时视图的定时器
        - 浏览器：实时视图的状态(如已关闭)、后端(如本机)，放到标题`实时视图`后，形如`实时视图(已关闭|本机)`
        - 浏览器：用户对话要求截图后，支持在对话框中展示图片(结果：在工具卡片展示，会话结束后会消失)

[20260802]
- NFR
    - 文档：Browser Use，容器/本地CDP 工作原理
- FR
    - 制品：[KF]Artifact 制品工作台，将附件和 Artifact 升级为可预览、编辑、导出和发布的结果交付体系。产品功能参考Hermes、Manus、Workbuddy

[20260803]
- FR
    - 制品：Artifact 制品工作台，验收和迭代
        - 左导，定时任务 调整到 任务上方
        - 制品详情Panel，原始文件(Origin)下拉按钮的FE样式非常差，导出按钮干掉下拉、只支持导出原始文件(Origin)格式
        - 制品详情Panel，按钮字号调整为项目标准，补齐.btn字号13px默认配置
        - 制品详情Panel，任务附件 链接地址改为任务详情页(带taskid)，改名为任务、放到产出物名称后面形如`产出物名称(任务)`，链接只放到任务两个字上、不放到括号上
        - 制品详情Panel，属性信息(如`大小: 28 B · 更新: 2026-08-03 08:31:52`)左对齐下方文本区，Padding Top 5px，字号改为13px
        - 制品详情，要能被直接链接访问，访问来源可以是 任务型对话、任务详情页
        - 制品详情，在编辑按钮右侧、新增删除按钮，支持删除制品实例
        - 制品，筛选条件来源、类型、状态放到一行
        - 制品，搜索名称、筛选条件的字号调小到13px
        - 任务详情页，增加制品详情链接
        - 对话框，给产出制品消息、增加详情链接
    - 对话：右侧边栏在`调试信息`之外再增加制品信息，调试信息改名为工具调用，新增的制品信息复用`制品`页左侧Pannel内容、弹出样式跟`调试信息`保持一致
        - 右侧边栏，展开/收起控制，从右侧边自定义按钮、改为对话框右上角的`展开/收起`按钮(使用分栏切换图标)，样式可参考workbuddy
        - 右侧边栏，高度跟对话框对齐；右侧边距，可以干掉；`展开/收起`按钮，视作右侧边栏的一部分，展开状态时按钮在右侧边栏的右上角
        - 会话，干掉`新增`按钮；会话、对话框、右侧边栏，Pannel Head高度调整为一致
        - 对话：右侧边栏，多Tab切换时、被选中Tab去掉蓝色下划线
        - 对话：会话、对话框、右侧边栏，三区底色调整、使逐渐变浅，右侧边栏底色维持现状，会话要调深一点
        - 对话：右侧边栏，干掉顶部文字`更多信息`，但要保留独立Head、保留右上角的`展开/收起`按钮
        - 对话：对话框，去除输入框本身的底色
        - 对话：会话、对话框、右侧边栏，距离底部Gap太大了，调小到10px

[20260804]
- FR
    - 对话：集成优化
        - 对话：对话页面，禁止垂直方向滚动
        - 对话：右侧边栏未展开时，对话框右侧Padding是多少？右侧边栏展开时，右侧边栏右侧Padding也要这个取值
        - 对话：对话关联制品，展示不对，会话task-d1d97cd7-36b8-5001-8c24-fb62bee639da，任务e2e-art-1785716605-86486-task

[20260808]
- FR
    - 制品：Artifact 制品工作台，验收和迭代
        - 任务：默认授予 execute_code 权限
        - 会话 dashboard-31fea229-1bec-4989-9146-8596d2cbd21f，出现卡片 `查询状态: work task t_b50f753f89204439`，这个卡片标题不对，期望是`任务状态`
        - 会话 dashboard-53f61ffa-21b2-4cbc-b625-f348197bb8da，①制品信息未正确关联 ② task-output-a.txt、 task-output-b.md被错误标记为`其它`类型 从而无法渲染
        - 会话 dashboard-53f61ffa-21b2-4cbc-b625-f348197bb8da，制品气泡 `产出制品: task-output-a.txt 详情`、`产出制品: task-output-b.md 详情` 合并到气泡 `任务已完成：测试：任务制品 xxx`中
        - 对话：工具调用、制品信息，需要手动刷新浏览器、才能加载最新，要求自动加载最新
        - 任务：任务详情页，附件的上传按钮，风格不符合项目规范
        - 制品：已删除的任务，其制品还展示在列表，如e2e-art-1785716569-85752-att2.txt，期望不展示
        - 制品：任务t_d214a4e52c64494e，附件`横向-邮箱归属.md`，任务详情页没有制品链接、附件也没有展示在制品列表，文件名不支持Unicode？
        - 制品：预览内容，最大高度应达到预览Pannel的底部，现状占据了50%左右
        - 制品：制品列表、预览两个Pannel，最大高度不超过屏幕底部，最好Padding Bottum 10px；制品列表超出高度后，支持垂直方向滚动
        - 任务：管理-任务看板，底部Padding 也向对话框页对齐
        - 制品：附件从制品页删除后，任务附件没有同步删除，这种问题太Low了

[20260809]
- FR
    - 对话：产出物，如果无法以 Chat 消息呈现，则必须以标准制品呈现
    - 制品：Artifact 制品工作台，验收和迭代
        - 验收：1.4 手动制品：对于1.3已创建的任务，手动创建一个 Artifact，工作台列表恰显示五个制品。手动创建Artifact没有必要
        - 制品：预览，py、json，最大高度未达到预览Pannel的底部(这还能异构?!)；pdf，无法预览
        - 制品：预览，编辑状态下、`编辑框+保存按钮`最大高度未达到预览Pannel的底部，修改所有附件类型
        - 制品：导出，使用制品名称、作为默认的文件名，当前恒为export
        - 制品：发布，制品发布状态展示在头部状态栏，形如 `大小: 3703 B · 更新: 2026-08-09 15:59:27；已发布: [链接](link)`，同时`发布`按钮更名为`撤回`；编辑并保存、形成新制品后，发布状态恢复为默认的未发布，同时撤销已发布的老快照
        - 制品：发布，删除源 Artifact 后，不但同步清理发布快照、公开链接失效不再返回制品内容，还要把数据库 published_artifacts.artifact_id 变为 NULL，快照记录与文件也同步删除
        - 制品：预览，bill-qwen-26-4.csv的列太紧凑了、查阅不方便
    - 治理：修正测试用例，使全量通过
    - 概览：左导干掉`概览`菜单，保留域名默认页(仍使用`概览`页面)、概览路由
    - 概览：功能入口，补全制品、浏览器等缺失项，调整功能左右排序、使跟左导菜单上下顺序一致
    - 文档：制品，介绍生成原理
 
[20260810]
- FR
    - 制品：支持对话原生制品，包括普通Chat生成和修改制品、制品支持Revision版本，导出能力DOCX/PPTX/XLSX
        - 导出：FE样式优化，导出使用项目标准按钮，点击后跳出modal(项目标准样式)、让用户确认额外信息(如格式)。同时，新增FE按钮/菜单规范，除左导、顶导外，禁用pop二级菜单(如修改前的导出)、除非用户明确要求
        - 导出：优化modal内容布局，Sector 1命名为格式，取值内容为单选、每行2个取值
        - 导出：制品attachment-b.md，选择docx格式，导出文件仍以.md后缀、应该是.docx；html、pptx我没测试，你一并检查下导出文件后缀
        - 版本：版本历史，触发方式为右上角`版本`按钮、放到发布右侧，形式改用项目标准弹出框modal，modal内容样式要对人友好

[20260811]
- HE
    - 文档：根据代码现状，更新DDD文档`## Artifact`章节。文档要求 ①说人话、②极简
- FR
    - 制品：支持对话原生制品，验收和迭代
        - 任务：通过命令或Chat创建task失败，修复之
        - 任务：任务完成后，无法通过自然语言、修改制品，不符合设计预期、修复之
        - 制品：编辑后，预览不自动更新、手动刷新浏览器才更新，版本也有类似不自动刷新的问题
        - 制品：发布/撤销跟随版本，对应的操作按钮也移到版本modal
        - 制品：预览，状态栏增加版本信息，格式如：`大小: 17 B，更新: 2026-08-11 14:26:08；版本: v1，已发布: 链接`

[20260812]
- HE
    - HE：新增人工E2E验收文档
        - 提示词：根据.harness/harness-third-review-codex.diff，将.harness中的 `verify人工E2E验收` 相关的所有变更、更新到harness模板项目：/Users/niean/code/github.com/niean/harness-tpl。注意：①不要遗漏 ②不要连带其它diff(如after hook、third review等)
    - HE：项目.harness中的Third Review，耦合Codex、不通用。评估下，是否可抽象为third-review Hook(就像after-finish Hook一样)
    - HE：重构，Third Review放到通用框架，Hooks移到项目私有
- FR
    - 调度：[KF]支持多Agent委派与并行，入口无关(不限于Task)

[20260823]
- HE
    - HE：harness，修复Skill三方审阅
    - HE：三方审阅spec/plan，相比08.11的版本、08.24的执行耗时增加了非常多，分析原因并优化
    - HE：locals/harness_tmp/run-third-review-background.sh 这是一次性的临时文件，还是harness 三方审阅的正式脚本？
    - HE：三方审阅spec/plan，降低要求，审阅期间仓库 HEAD、Index及目标外文件发生变化时抛出警告(继续执行)而非错误(阻塞执行)
- FR
    - 调度：支持多Agent委派与并行，验收和迭代
        - 会话：delegation-cf976103-e1cd-4250-9947-5cf5d5aa313d，系委派子Agent产生的隔离会话，没有被正确命名、跟既有的会话记录风格不一致
        - 对话：delegation委派会话，默认不应该出现在`对话`页的`会话`列表中，除非用户刻意筛选；也就是说，`对话`页的`会话`列表要支持类型设置、筛选会话类型，使用项目表准的modal
            - 会话类型，从按钮改为筛选图标，图标大小跟本页其它图标保持一致；modal框中的checkbox，改为4个/行，check图标和文字放到同一行
            - 会话：会话列表，也增加筛选图标、modal，功能和样式跟对话页的会话筛选modal保持一致
        - 会话：会话列表，delegation类型的会话详情，消息数量为0、是否符合预期？符合预期，delegation不做持久化
        - 会话：父会话删除后，delegation委派会话应该同步删除，避免出现野delegation会话
        - 会话：会话删除时，同步删除关联的任务、以及任务关联的制品，等
    - 对话：会话Sector，支持左侧隐藏/展开操作，使用按钮图标，隐藏后对话框同步扩展，同时要考虑好右边栏展开的情况
        - 收起状态时，图标也要同步修改；右侧边栏展开时，左侧边栏展开/收缩时、右侧边栏水平宽度保持不变
        - 对话框右侧Padding取值，在右侧边栏收起/展开时不一致
    - 对话：会话Sector，支持搜索、使用图标按钮，放在筛选按钮左侧；点击搜索图标后，在modal框支持按会话名称搜索。产品形态/FE样式 参考workbuddy

[20260824]
- HE
    - HE：三方审阅，移除全仓库保护，包括全仓快照、HEAD/Index/未跟踪文件检查与目标实时监控，只保留spec/plan目标文件管理
    - 文档：多Agent委派
- FR
    - 前端：左导按钮位置调整，`任务`移到`会话`下方，`制品`移到`执行器`下方
    - 对话：FE样式优化
        - 会话Sector，搜索modal使用固定高度、不要动态调整高度
        - 会话Sector，展开状态时、图标按钮的左侧底色要深一点，大概率有现成的图标可用
        - 对话框，左右侧边栏展开/收缩时，输入框、对话内容的水平宽度要类似workbuddy的自适应变化，而不是占满水平最大宽度或固定宽度
    - 对话：输入框支持设置技能。参考豆包工作任务，给出对话框-输入框增加`技能`设置，放到`记忆`之后。`技能`设置采用类似`记忆`的弹出框，开视觉伴侣来确认
        - Skills：Skills列表，新增设置项、控制Skill是否出现在对话框-输入框的`技能`设置中；默认可见，可通过`编辑`modal来修改

[20260825]
- HE
    - HE：提取项目Harness Diff，去除项目特化后、更新到模板。Diff至少包括：三方审阅集成到framework、hook标准化。Harness模板仓库：/Users/niean/code/github.com/niean/harness-tpl
    - HE：配置化，引入`harness.json`配置文件，及配置读取脚本(禁止AI自己解析json配置)
- FR
    - 技能：运动数据分析Skill(放弃，不适合用Agent做)
    - 对话：会话，内容区底色调整，跟对话框内容区底色保持一致
    - 对话：会话、对话框、右侧边栏，三者的水平间距过大、缩小20%

[20260829]
- HE
    - HE：清理diff、spec.md等临时文件
    - HE：三方审阅，新增provider claude code(禁止使用vscode插件)
- FR
    - 会话：顶导，设置管理、观测两个菜单。管理对应当前默认页面；观测则将`观测-会话`路由过来，禁止复制(单页面多路由模式)。Spec spec-260830-chat-topnav.md尚未三方审阅，请按照`迭代功能`工作流、继续执行过

[20260830]
- FR
    - 观测：左导二级菜单`观测-会话`，顶导不应该有`管理`，只应有观测（管理都属于 左导一级菜单`会话`的顶导）
    - 会话：左导一级菜单`会话`，新增顶导`观测`、放到`管理`右侧，把`观测-会话`的顶导`观测`页面同步路由过来。注意，不要`观测-会话`顶导菜单不要增加`管理`
    - 观测：左导二级菜单`会话`，顶导默认菜单改名为`会话`；组件，类似操作下
    - 观测：左导二级菜单`观测-组件`，顶导默认菜单有Bug，点击后会进入`观测-会话`主页

[20260831]
- FR
    - 观测：左导二级菜单观测-组件，顶导默认菜单有Bug，点击后会进入观测-会话主页。plan-260830-observations-components-topnav.md, 尚未完成三方审阅，请帮我继续迭代功能流程(要求三方审阅使用claude-code)
    - 观测：左导二级菜单观测-会话，顶导默认菜单改名为`会话`
    - 规范：多入口模式路由与菜单规范，多入口模式下顶导是左导的子域，相同页面、使用独立的路由和左导&顶导菜单，默认禁止复用路由和菜单
    - 前端：左导父菜单拥有一份统一顶导。左导入口菜单，对应的页面统一增加顶导菜单，已有的则无需调整
    - 安全：安全页面加载失败，帮修复下


[20260901]
- HE
    - HE：提取项目Harness Diff，去除项目特化后、更新到模板。Diff至少包括：三方审阅新增provider claude-code。Harness模板仓库：/Users/niean/code/github.com/niean/harness-tpl
- FR
    - 安全：参考观测、将安全拆分为左导二级菜单，至少包括会话、记忆、沙盒
    - 会话：会话，新增顶导菜单`安全`、放到`观测`右侧，页面复用`左导安全/会话-顶导会话`，独立路由、顶导（遵循同页面多入口规范）

[20260905]
- FR
    - 概览：任务数，显示0、不符合预期
    - 定时任务：任务列表，第一列改名为`任务名称`，并按第一列正序排序。三方审阅用 claude-code

[20260907]
- HE
    - HE：Multica，WF 迭代功能，未展示P3-P6的消息、只展示了P7结果
- FR
    - 定时任务：任务列表，第二列改名、从`调度`改为`调度表达式`
    - 会话：左导会话-顶导安全，去掉sector`整体概览`
    - 左导：定时任务菜单位置调整，放到`会话`后、`任务`前。使用Workflow:迭代功能
    - 左导：分割线调整，将定时任务-任务间的分割线、调整到对话-会话之间。使用Workflow:精调功能

[20260909]
- FR
    - 安装：我正在新Mac上安装N-Agent，希望能够将本机N-Agent的配置数据、一键导入到新机器(支持多台多次导入)。你帮我出一个配置初始化的解决方案，然后给出配置信息列表，等我Check没问题后、落地实施。

[20260910]
- HE
    - HE：调度者检查Agent声明，包括角色、能力、约束

[20260912]
- FR
    - 安装：拍照上传执行失败

[20260913]
- NFR
    - 测试：将现存 12 个非委派会话固化为用户视角 E2E 回归数据集，重大变更后一键全量回归，由 LLM Judge 自动判定；测试数据逻辑隔离、一键准确删除（不漏删、不误删）。除委派类型的会话外，还需剔除掉 Feishu机器人chat、Sandbox执行feishu、Schedule定点报时、Schedule拍照上传 这几个对话
- FR
    - 记忆：文件记忆，编辑modal风格和项目规范的不一致，如点击空白处会导致modal退出，请按项目标准规范、修改modal
    - 插件：插件执行后，未打印Chat消息
    - 对话：对话框，第一条消息太靠上，导致时间hover只能展示出一半
    - 执行：通过对话框，无法关闭浏览器的`实时视图`，我希望能够主动关闭浏览器使用

[20260914]
- NFR
    - 测试：对话E2E测试
        - 优化：会话E2E测试，失败后支持重试、最多重试2次，只要1次通过、就算通过；据此，修改代码逻辑
        - 问题：对话E2E测试 task-aec1ab40-b7ce-54af-9f4f-9c993b6e0714 未被清理，找出原因、彻底修复

[20260915]
- NFR
    - 测试：对话E2E测试优化，支持会话并行跑、并行度设置为3
    - 测试：对话E2E测试优化，隔离测试数据、定期安全删除
    - 测试：E2E测试，清除掉Task任务 相关的测试，主要在task.sh?

[20260916]
- HE
    - HE：E2E测试标准化，抽象为Skill，加入到迭代功能、精调功能、修复Bug工作流中，并支持配置化（如是否开启、执行命令、超时时间等），失败后重试和阻塞
    - HE：如无明确命令要求，AI不做浏览器视觉测试或结果验收（由人来做更快）
- FR
    - 定时任务：顶导标准化，改造为管理、观测、安全（类似`会话`顶导）
    - 定时任务：观测页，干掉任务过滤，表格采用项目标准样式
    - 定时任务：观测页面组件样式优化。干掉列表头上的`刷新`按钮；干掉列`错误`；新增列`操作`，支持`详情`按钮，点击弹出modal、modal使用项目标准样式，将执行时间、状态、输出、投递、错误等信息放到详情modal中；`投递`列不再展示成功或失败的详情，`输出`列不再展示`查看`按钮(已在详情modal中)

[20260917]
- HE
    - HE：知识库、流程分离，知识库存储在模块Git，流程给多个Git使用、存储在流程平台，流程要耦合知识库结构规范。按照这个思路，prd、spec、plan、lesson属于知识库还是流程呢？一个项目涉及多模块Git协同开发时，prd、spec、plan跟项目走(一个)还是分解到各个模块Git？

[20260923]
- NFR
    - 测试：修复所有的测试失败

[20261019]
- FR
    - 任务：支持语音播放say。语音播放`XX，你在学习呢`，提示 host_arguments_invalid，会话ID feishu-de413dea-a5c7-483d-a6ba-fe8e4f1f361c

[20261024]
- FR
    - 观测：[KF]补全OTel可观测。按照业界规范，给N-Agent补全内部观测，要求遵循OTel规范。你需要设计好各种观测信号的用法、暴露方式，包括Log、Trace、Metric、Profile，我也希望借助这次任务、完整认识Agent观测
        - 观测：OTel，页面FE样式规范化，修改页面样式，使全方面遵循项目的FE样式&组件规范
        - 观测：Log，Grafana Logs大盘没数据
        - 观测：Profile，用Grafana大盘代替Pyroscope，后端存储继续使用Pyroscope
        - 观测：Trace，链路日志数据存在Jaeger内存，未使用外部持久化存储如ES/CK
        - 观测：OTel，外部链接名称改为Metric、Log、Trace、Profile，Metric、Log、Profile地址对应到Grafana大盘
        - 观测：Trace，/static http的日志很多、扰乱了Agent执行逻辑信息，看下如何优化
        - 观测：Trace/Log，增加执行摘要信息，方便对齐对话
        - 观测：Trace，大部分http请求只有1个span，不涉及Agent执行过程、可干掉；疑似Bug，对话页面的http请求和`invoke_agent n-agent`没有串上
        - 其它：Nginx，增加本地域名和路由，grafana.localhost => Grafana，jaeger.localhost => Jaeger，pyroscope.localhost => Pyroscope，注意ws等特殊情况。Nginx配置地址 /Users/niean/install/nginx
        - 观测：OTel，Metric、Log、Trace、Profile的外部链接，支持用弹出框自定义配置，要遵循项目FE规范
        - 观测：Log，关联的Jaeger地址不对
        - 观测：Grafana，默认主题色改为Light，时段改为-30m
        - 观测：Log，每行日志的信息太少、只有少数结构化字段，我希望每条日志都要有上下文现场(先不要考虑性能、存储成本等问题)
        - 观测：Trace，组件从Jaeger更换到Grafana Tempo，进而实现metric 用 exemplar 串 trace、trace 串 Loki 日志。评估是否可行
        - 观测：Log/Trace中，`xx other`如chat other、execute_tool other，为什么展示other、而不是真实的取值
        - HE：抽象N-Agent的观测规范，至少包括信号承载组件(如Jaeger)、打点位置(如Trace覆盖Agent执行过程)、信号和标准字段等。对于OTel规范已涵盖的，简洁介绍、同时说明出自OTel。要求必须说人话，保持极简
        - 观测：Trace，Http根Span补全Log
        - 观测：Trace/Log，补全Http的请求和回执信息，不能以安全+白名单之名、阉割关键信息，全面检查并修复、不要casebycase

[20261027]
- FR
    - 会话：Graph，移除执行前的模型列表请求list_models，Provider配置由配管来保障

[20261029]
- FR
    - 观测：访问nkb实现Trace串联。背景是，N-KB正在按照N-Agent的规范，接入OTel观测能力
        - 蒸馏：Httpx的Trace传递规范，核心是Header traceparent和tracestate

[20261031]
- FR
    - 观测：定时任务，补全定时任务应用层根Span；全面检查，补全AgentRun的入口层根Span
        - 迭代：定时任务、任务、GW等入口，补全请求和结果payload。chat已出过类似问题，你要找出原因(规范错误、还是模型不长记性)、加上教训，避免OTel Trace再犯相似问题
    - 观测：Grafana，examplar当前只关联LLM指标上，我希望examplar能体现出AgentRun入口差异，如Chat、GW、定时任务、任务等。如何增加metric及examplar、以及如何修改Grafana大盘？请实施
    - 测试：E2E，结果关联Trace，方便人工审阅
        - 观测：mem0，调用路径存在Trace埋点缺口，请修复；其它外置memory，也要查漏补缺
        - 任务：对于有明确上游的任务，任务的首次执行、自动重试、进程恢复 都应该复用上游TraceID；上游包括 对话、CMD、API、人工点击、定时触发等。只有缺少上下文的任务，才允许创建根 Trace（且要显式标注为异类）
        - 测试：E2E，Config Bundle移出E2E测试，可归类为install或migrate测试；测试结果打平展示在消息框，列`分类|用例|结果|TraceID|链接`，分类有对话、制品、OTel => 结果可以放到 locals/e2e-reports/${测试ID}/result.md
        - 对话：会话，筛选是否缺少类型 `Skill自进化`、是否跟`Curator`地位相似？答：否，Skill自进化没有独立会话、复用sessionid
        - 对话：标题生成，是否能从LLM、改为本地算法生成？答：是。标题改为本地算法生成，LLM异步生成需在.env中开启配置

[20261101]
- FR
    - 执行：[KF]新增持久化AgentRun执行账本，关联业务，和Session一起、承载执行记录
        - 背景：对话，如何关联Trace信号？比如，记录对话和Trace对应关系，业界有没有成熟产品实践？结论是缺少AgentRun概念、无法稳定承载Trace关联
        - 概念：对齐AgentRun概念，对话Turn -> AgentRun，对话只是Agent的一种业务场景；任务、定时任务、技能维护也有AgentRun
    - 对话：Turn底部增加Run详情。回复消息的底部放一个轻量入口，形如`${结果，如已完成} · ${耗时，如18秒} · ${工具，如调用 3 个工具}     [详情](打开侧栏、展示Run详情) [Trace](链接到Trace查看Grafana大盘)`
        - 迭代：①footer默认隐藏，鼠标hover到消息卡片时展示；②Run详情页面再视觉结构化一点，spec-261101-add-turn-run-footer.md
        - 迭代：参考Codex的风格，footer和气泡分离，放到气泡下方、默认隐藏+鼠标hover到消息卡片时展示，只保留详情、Trace两个带悬浮提示的图标按钮
        - 迭代：气泡的时间信息，从左上/右上角、移动到footer右侧(参考Codex)；原非Turn回复消息没有footer，需要补一个相同样式的。
            - 澄清：左侧消息的时间放在 footer 最后一项并左对齐(当前是右对齐)，右侧消息保持现状

[20261102]
- FR
    - 对话：对话框泄露了2条过程消息，不符合预期(之前做过约束、默认不展示过程消息)。会话 dashboard-f381858e-9bf8- gb 49c7-94e0-e4173d6d49ff，过程消息 `我来帮您查询天气。先看看是否有您之前保存的常用地点，同时加载天气查询技能。`，`已确认您的偏好：未指定城市时默认查询**北京**。正在获取实时天气。`
    - 对话：traceid=ca0df63a6f12466ccfac9fd35629e757、spanid=320f35438eec33fd，记忆加载`memory.prefetch mem0`多次超时报错，修复下
    - 对话：对话框，第一条消息和顶部挨得太近了，需要流出Gap

[20261103]
- NFR
    - 观测：统一观测语义，以OTel标准为主，明确自定义规范
    - 对话：修复首轮后mem0记忆丢失问题。现象是，第1轮user msg少了mem0记忆，导致llm重新做了一次mem0检索

[20261104]
- FR
    - 观测：长度限制，调整到1024000，当前有太多有效信息被截断了
    - 对话：执行详情，当没有选中执行时，按时间正序、展示会话的所有执行列表，每一项都对应链接，点击链接可加载对应的执行详情
        - 迭代：对话的执行详情，执行列表样式优化、链接只加在最后一列，同时干掉首列编号；干掉按钮返回执行列表，改用Trace下方、放`返回列表`的文字链接
    - 对话：修复定时任务user消息重复组装


[20261105]
- FR
    - 定时任务：结果投递，默认只投递到定时任务对话框、不投递飞书IM信道，同时支持在FE上修改、放开飞书IM投递(可能需要修改接口)
        - 飞书：支持群聊模式。包括投递定时任务的结果到飞书群，群里@机器人后N-Agent自动发现群ID、并放到飞书IM信道的选择列表中（FE布局较差，记录TODO将来修复）
    - 定时任务：通过自带对话框信道、增删改定时任，当前只支持飞书IM信道、未支持自带对话框
    - 技能：修复健康状态。photo-and-upload，健康状态显示archived，不符合预期
    - 观测：Metric补全缓存Token，包括读/写缓存Token、缓存命中率、归一化Token等指标。先按照业界规范、定义观测语义，然后再补全埋点统计，最后加到Grafana大盘。归一化Token是本项目特有的定义，应该有一个计算规则，提取出来、做成观测语义契约
        - 迭代：新增的Token指标契约，更新到 locals/blog/design-agent-observability.md

[20261106]
- FR
    - 技能：新增wake-codex技能操作不便，先遇到skill注册不自动问题(需在Dashboard手动触发扫描)，后遇到本机执行脚本注册/更新不自动问题(需要改配置文件host-terminal-policy.yaml、没有Dashboard操作入口)
    - 任务：spanid=96337564aa1678d7，任务失败原因 `judge returned unparseable result`，但有效工作是达成的。帮优化judge result，避免这种低级错误
    - 观测：Profile，当前按服务和进程采样，使用 py-spy → Pyroscope；尚未接入 OTel Profiles
        - 结论：OTel Profiles尚处于Alpha阶段，暂不修改当前Profile信号链路
    - 评测：如何增加 evaluate 能力？当前的E2E测试中Agent相关的，是否能转为evaluate的一部分
        - 结论：E2E测试可以作为smoke eval
    - 观测：[KF]引入Langfuse组件，尽量复用OTel组件(如Collector)；现有的OTel能力全部保留，跟Langfuse并存
        - 迭代：Langfuse组件的内存设置太大了、容易打爆宿主，帮缩小、满足N-Agent常规使用即可(数据量不大)
        - 迭代：Langfuse 原生接收 OTLP/HTTP，但现有字段仍需映射，才能正确展示 Agent、模型、工具及其输入输出 => 将字段映射、更新到观测语义
        - 迭代：OTel页增加Langfuse链接，Dashboard 观测-OTel页/外部，增加 Langfuse链接(http://langfuse.localhost/project/n-agent-local-project/sessions)
        - 迭代：OTel到Langfuse语义字段映射，缺少rag吗？按照Langfuse的能力，对N-Agent已具备的功能做映射

[20261108]
- FR
    - 观测：E2E测试，增加OTel/Langfuse对比校验，包括指标数值、Trace链路等
    - 前端：左导收起时hover提示，一级菜单图标要有hover，告知用户这是什么菜单

[20261109]
- FR
    - 成本：补全Langfuse中的cost分析。补全N-Agent/N-KB在Langfuse中的cost分析，服务端统一计价，经OTel同源分发到Langfuse和现有观测栈。
        - spec: spec-261109-model-cost-observability.md
        - 迭代：Dashboard 会话-观测页，增加费用cost统计，包括整体概览、会话列表(在`归一化 Token`后新增`费用`列)；观测-会话页，也新增费用cost统计，包括会话总览、API 调用历史(在`归一化`后新增`费用`列)。FE样式，要严格遵循项目规范，相同组件Follow现有样式


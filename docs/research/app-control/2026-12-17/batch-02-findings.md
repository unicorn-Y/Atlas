# Atlas 应用控制研究：第二批源码深入核验（2026-12-17）

## 本批统计与证据
- 第一批：82 条研究记录、12 份源文件/文档证据，保持原编号。
- 本批：新增 11 条文档级候选（AC-083 起），对 OpenCLI / ATP / Catbus 实际读取 22 个文件区间，共 21 个不同文件，返回 2975 行（含空行和文档；不是完整仓库审计）。
- 累计候选记录：93 条（含子模块、索引、标准，不等同于独立项目数量）。
- 本批证据见 [batch-02-source-evidence.tsv](batch-02-source-evidence.tsv)，新增候选见 [batch-02-new-candidates.tsv](batch-02-new-candidates.tsv)。
- ATP 的旧猜测路径 platform.rs 返回 404，后续实际读取 platform/mod.rs 成功；不计失败路径为证据。
- 所有本批结果为公开文档/静态源码研究，未安装项目或实机发送消息、发布内容，尚未与当前本地 Atlas 源码逐项做差集。

## 一、OpenCLI：通用浏览器原生能力的可复用组织方式

仓库：https://github.com/jackwener/opencli

实际源码支持 PUBLIC、LOCAL、COOKIE、INTERCEPT、UI 等策略，命令注册描述来源、读写模式、浏览器需要与否及会话设置。capabilityRouting 根据能力依赖决定是否需要浏览器，避免每次执行均启动或操控 GUI。adapter-loader 延迟加载，site-slots 以 contextId/site 组织站点槽位和执行租约，执行模块管理独占会话、超时和 trace。

建议 Atlas 吸收：能力描述、按实际能力选择 transport、站点/账号分区、热会话与独占租约、命令错误和执行状态。不复制整个 CLI，不继续增加大量冷门 adapter。注意 base-page.ts 中的原生输入可见性限制，浏览器后台模式不能推导所有原生输入均可在隐藏或最小化窗口完成。执行超时也不能断言未发生写操作。

纠正初步资料：当前 upstream 的 docs/developer/yaml-adapter.md 明确标为 deprecated，推荐 TypeScript cli() API；不以旧 fork 文档作为上游当前 adapter 设计。

## 二、ATP：压缩面向 Agent 的工具数量

仓库：https://github.com/WindustH/atp

具体源码 crates/atp-core/src/mcp/tools.rs 注册 platforms / help / read / run。只读模式不注册 run；read 工具在解析命令后检查访问分类。平台适配采用统一 Platform trait，未支持方法默认返回 unsupported，并声明额外只读操作；数据模型统一并允许额外字段。

mcp/mod.rs 确认当前服务按单线程顺序处理请求（包括 batch），并非现成多 Agent 高并发引擎。四工具设计很适合参考，但不要照搬为 Atlas 新的四个额外外部工具；先与当前 UCCE 已有四工具比对，保持原对外面。

建议 Atlas 吸收：能力发现、帮助/输入 schema、标准命令结果、读写声明、超时与未知结果区分；底层由 Atlas 调度器按 session/资源独立排队，实现不同站点或应用并行。

## 三、Catbus：按平台、终端、能力精确声明

仓库：https://github.com/cv-cat/catbus

vocab.ts 为统一词汇，platforms.ts 输出平台、终端、操作及支持状态；dispatch.ts 集中分发与输出。Bilibili 与小红书索引均可见具体能力声明，不能将平台能运行等同所有操作都支持。小红书 web 有发布、消息等映射，部分点赞、评论、收藏操作为 none；其他端有计划状态。Bilibili 同样存在未支持操作。

建议 Atlas 以 platform / endpoint / action / status / transport / evidence 作为能力目录的基本维度，将 available、planned、unsupported、verified 分开；实际验收通过后才记录已实机验证。优先合并通用组件与协议，具体软件通过现有能力发现和独立 adapter 按需接入。

## 四、继续扩大搜索后的优先线索

- Backdesk：Windows 定向窗口控制，资料宣称不使用 SendInput 并拒绝前台目标，符合现有 UCCE 方向；仍需读实际捕获、输入、焦点和隐藏桌面实现，不视为新技术已证实。
- anomalyco/browse 与 agent-browser：真实浏览器扩展桥接、技能与 WebMCP；优先对照 Atlas 现有 BrowserGuestManager、UnifiedBrowserView、CDP Bridge 等。
- MicrosoftEdge/webmcp-labs、WebMCP bridges：关注站点正式提供结构化工具时的意义；早期 navigator.modelContext 与后续讨论的 document.modelContext 不应混同，按版本核实。
- Linux compositor 桌面控制项目：只作为通用 session/capture/input 抽象参考，不纳入 Windows 实机验收主线。
- 微信开发者工具 MCP 并不等于个人微信控制。

## 五、下一步
1. 对 Atlas 当前 UCCE 与浏览器相关代码做能力差集；GitHub 搜索未命中不能证明没有实现。
2. 对 Backdesk、trope-cua、browse 按实际源码核验输入路径、窗口焦点、捕获、会话互斥及失败分类。
3. 研究 QQ/微信/抖音/B 站已有适配的实际能力范围和维护成本，官方 API/浏览器/授权客户端接口优先，独立可选运行组件，不把各平台实现散落进统一 router。
4. 在本机 Chrome/Edge、Electron、资源管理器、Office 与用户授权的社交应用上做真实验收；不使用 mock 充当整机覆盖率，不切换会导致 UU 掉线的 Windows 登录会话。
5. 保留现有 UCCE 对外四工具和 Atlas 主界面，吸收成熟机制而不是重建另一个总控系统。

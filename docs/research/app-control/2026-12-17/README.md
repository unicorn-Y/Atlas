# Atlas 应用级后台操控 / Agent-native 操控研究 — 2026-12-17 初始归档

本目录归档两轮公开项目调查结果，供 Atlas 后续源码差异对照与施工参考。**这是研究基线，不是已实现功能清单、实机验收或第三方代码导入。**

## 文件

- [projects.tsv](projects.tsv)：82 条去重研究记录（含同一仓库的命名独立子模块、协议/目录，不把它们算作 82 个独立源码仓库）。
- [source-evidence.tsv](source-evidence.tsv)：12 个已实际读取的源码、清单及技术文档片段；保留上游路径、blob SHA、请求行号区间和观察结论。
- [integration-plan.md](integration-plan.md)：Atlas 接入方向、优先级、实机判据及下一轮调查队列。

## 证据分层

| 等级 | 数量 | 含义 |
|---|---:|---|
| SOURCE | 6 | 已读到源码/配置或具体技术文档（其中部分仅子模块文档、实验报告），不等于完成源码审计 |
| DOC | 68 | 阅读/检索到项目公开仓库或项目文档的明确声明 |
| INDEX | 5 | 目录或二手报告线索，未直接完整核对主仓 |
| LINK | 1 | 其他项目提供的接续仓库线索 |
| STANDARD | 2 | 公开协议/规范文档 |

总计 82 条。P0 22 / P1 39 / P2 21 是研究排序，不是施工承诺或项目质量评分。GitHub 星数会变化，本文件只在重要结论中保留约数和日期。

## 当前核心判断

应用级后台控制与通用 GUI 后台控制是互补关系：前者将特定软件的业务动作抽象为结构化工具，后者处理未提供接口的任务。通过原生授权接口/CLI/MCP、浏览器结构化接口、桌面系统语义接口、隔离手机屏幕及最后的视觉兜底，可以覆盖不同类型的应用，但不能由任何单个项目保证全部软件均可后台操控。

### 优先复核的发现

1. [ATP](https://github.com/WindustH/atp)（MIT，检索时约 3 stars）：Rust workspace、公共 Platform trait、平台 feature、CLI/MCP/库；夸克网盘文件/目录、上传、下载、分享、任务模块真实可见。平台注册与实际可用程度须逐项验收。
2. [Catbus](https://github.com/cv-cat/catbus)（MIT，检索时约 715 stars）：16 个平台注册；resource/action 通用词表、Web/App/PC 端和 implemented/planned 支持度、统一执行器。抖音和闲鱼的 App/PC 端明确 planned；抖音部分读写可见，闲鱼搜索仍 none。不能把平台总数当完整覆盖率。
3. [OpenCLI](https://github.com/jackwener/opencli)（约 33.5k stars）：官方 README 声明 170+ 网站适配器、通用浏览器原语与适配器生成工作流。后续核可能与 Atlas 浏览器/Agent 控制中心重叠的实现。
4. [ApiTap](https://github.com/n1byn1kt/apitap)：实际源文件包含 replay 参数、响应限制、契约差异、身份注入及传输层；可借鉴可复用能力/接口变化检测。仅用于已授权且经实测的调用。
5. [CLI-Anything](https://github.com/HKUDS/CLI-Anything) / [MacroCLI](https://github.com/HKUDS/CLI-Anything/tree/main/macrocli)：CLI harness 生成及路由/宏复用机制，对照现有 UCCE 而非重复建设；通常需要源码、已有 API 或可语义操作的 UI。
6. [agent-desktop](https://github.com/vercel-labs/agent-desktop)：其 Windows 实验报告明确基于 UIA3 COM，包含特定测试环境的窗口、Electron、最小化和遮挡问题；不是证明存在通用独立后台控制协议。
7. [Tulpa](https://github.com/fumingyang2004/Tulpa)：QQ/微信资料/B站统一 MCP，当前文档明确微信模块不发消息；不能宣传为三平台完全读写。
8. [bili-cli](https://github.com/kukemc/bili-cli)、[douyin-agent](https://github.com/DavidBlon/douyin-agent)：专用接口/浏览器操作与内容理解、业务事件及真实账号动作，更适合当可插拔能力提供方，而不是扩张 UCCE 固定路由。
9. [Agent-VScreen](https://github.com/kilolonion/agent-vscreen)、[PUA Android](https://github.com/jbaehova/pua-android)：独立安卓虚拟屏路线，前者需要对应设备权限，后者是早期项目；不把手机上的独立显示器能力直接套用为 Windows 结论。
10. [WebMCP](https://developer.chrome.com/docs/ai/webmcp)：新兴网页结构化工具标准，未来优先兼容网站主动提供的工具；当前标准仍有演进，不保证现有网站均支持。

## 研究范围边界

- 数据来自 2026-12-17 两轮公开仓库、网页和 GitHub 文件读取；其中 12 个源文件是按行区间读取，不声称逐行读完全部仓库或完整文件。
- 当前没有开展第三方账号实际操作、Windows/Android 端到端验收、Atlas 源码修改、第三方代码合并。
- 优先复用成熟开源机制和官方授权接口；适配器、目录和 fork 去重，保留功能差异；导入代码前核对许可。记录公开项目，不包含账号、密钥、对话数据或其他私人信息。
- 不把 mock、声明、导入成功或开发者演示算作 Atlas 已具备的能力。研究完成后按真实 target、operation、backend、验证证据记账。

## 持续更新：第二批

- [batch-02-findings.md](batch-02-findings.md)：OpenCLI、ATP、Catbus 的深入源码核验与 Atlas 吸收建议。
- [batch-02-source-evidence.tsv](batch-02-source-evidence.tsv)：22 个读取区间、21 个文件、2975 行返回内容。
- [batch-02-new-candidates.tsv](batch-02-new-candidates.tsv)：新增 11 条候选（AC-083—AC-093）。

截至第二批累计 93 条研究记录。初始归档的 82 条统计保持不变，第二批另附，避免混淆文档级线索与源码证据。

## 第三、四批：转向原生吸收与广泛收集

**最新方向：先把外部技术路线、项目和软件目标收集齐，再研究源码；Atlas 当前代码差集由接手 Agent 基于本机最新 HEAD 做。**

- [第四批总览](batch-04-overview.md)：最新研究范围和文件索引。
- [816 项软件/服务候选目录](batch-04-software-catalog.tsv)：23 类，按证据等级区分候选与已有接口线索。
- [38 种技术机制族](batch-04-control-methods.tsv)：原生 API、浏览器协议、Windows 语义/输入/捕获、隔离会话、移动端等。
- [186 个新仓元数据](batch-04-priority-repositories.tsv)：仅证明上游记录和描述，非源码或实机验证。
- [89 次搜索日志](batch-04-search-log.tsv)、[目录来源](batch-04-directory-sources.tsv)：原始检索和目录发现分卷保留；合并 4,457 条名称/线索，含重复谱系、非相关或未验证候选。
- [第三批源码研究](batch-03-findings.md)、[源码账本](batch-03-source-evidence.tsv)、[32 项原生吸收候选](batch-03-native-absorption-matrix.tsv)：保留历史取证，Atlas 本机最新版可能已变化，不用于直接裁定缺口。

## 第五批：常用软件优先，边查边归档

- [第五批总览](batch-05-overview.md)：169 项软件、272 条来源路线记录，77 份源码/文档区间（10,002 返回文本行）。
- [常用软件接入路线表](batch-05-common-app-routes.tsv)：按软件 ID 连接实际源文件、上游项目、官方文档，52 条源码区间关联、2 条项目文档、30 条官方文档、188 条文件树线索。
- [816 项优先队列](batch-05-priority-queue.tsv)：258 个常用优先目标，其中 125 个已有本批路线记录；其余继续查。
- [源码证据](batch-05-source-evidence.tsv)、[仓库清单](batch-05-repository-inventory.tsv)。候选来源与真实运行支持严格区分；后续使用 Atlas 最新代码判断原生吸收方式。

## 第六批：补充日常办公、邮件、媒体、文件与浏览器

- [第六批总览](batch-06-overview.md)；[常用软件缺口表](batch-06-common-app-gap-fill.tsv)；[源码证据](batch-06-source-evidence.tsv)；[仓库核验](batch-06-repository-inventory.tsv)。
- 64 条记录、46 项软件，新增 33 个第五批未定位来源的目标；第五、六批软件 ID 并集 202（含待核线索），258 个常用优先目标中 150 个已有两批记录。
- 33 份实际读取区间、5,843 返回行；补充 WPS 桌面、腾讯会议、QQ/网易邮箱、剪映、Everything、WinSCP、VLC、Photoshop、Firefox BiDi 等。证据仍非实机可用率。

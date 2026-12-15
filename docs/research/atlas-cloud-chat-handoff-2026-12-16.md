# Atlas Cloud Chat — 原生云端 Chat 集成研究与开发交接书

日期：2026-12-16  
状态：调研交接 / 待实现与真机验收  
适用：Atlas Windows 桌面控制中心  
执行对象：Codex、反重力或其他能够访问 Atlas 本地源码的开发 Agent

> 本文汇总本轮对话中第 1–5 批研究及此前技术路线讨论。候选仓库、路径、能力和作者报告来自历史调研记录；并非全部在本次提交时重新访问或锁定 commit。未验证项目不得作为已完成能力。本文不包含第三方源码镜像、用户账号数据、凭据或真实登录测试结果。

## 1. 用户原始目标与范围（必须先读）

Atlas 已经完成本地 Agent 控制中心，本次只增加云端 Chat 产品：ChatGPT（https://chatgpt.com/）和 Gemini（https://gemini.google.com/）。这里的 ChatGPT 是用户正在使用的官方云端会话，不是 Codex、本地 Agent 或普通 OpenAI API；Gemini 是官方 Chat 产品，不是 Gemini CLI 或 AI Studio API。

用户最终明确的目标是：**在现有控制中心里内嵌两个真实、可手动操作、独立持久化的浏览器窗口，分别专用于 ChatGPT 和 Gemini，同时最大程度开放真正的 CDP 级程序化控制。**

- 原生网页由官方提供，不自行仿制聊天 UI，不删减原生功能。官方网页发布的新功能应自然呈现在同一浏览器环境，仍受账号、地区、产品发布范围和浏览器兼容性约束。
- 用户能够像现有桌面 Agent 一样，在 Atlas 控制中心点击进入、直接聊天、使用原生工具、查看任务；支持切换、缩放、隐藏、恢复，尽量支持分离窗口。
- 两个产品各自拥有独立的持久登录环境；正常手动登录，不迁移认证密钥、不伪造身份或绕过登录限制。
- 保留官方云端会话身份、历史、订阅及账号权益。用户随后在手机或普通网页打开同一个云端会话，应能看到官方服务已保存的内容。
- Atlas 和其他 Agent 能通过现有控制中心进行后台操作、监视和协作。不要抢占系统鼠标键盘，不要求用户反复切换前台窗口。
- 重点是能够快速读取整段用户可见云端会话，而不是只读取当前屏幕上的最后几条消息。能够获得多少内容必须实测并明确范围，不能把未加载内容、隐藏模型思维、内部系统数据当作已取得的会话。
- 需要通用浏览器能力与云端 Chat 专用能力两级接口。CLI/MCP 可以作为程序调用通道，但绝不是用户操作的主入口。
- 保持简单，优先吸收成熟实现、复用 Atlas 现有代码；禁止另起一套控制中心、无关重构、重复造轮子和过度防御性编程。

非目标：本地 Agent 再盘点、API 聊天替代品、独立 CLI 聊天产品、全新浏览器引擎、无限期采集全部互联网项目、规避服务限制。原生产品可用不代表自动化或提取行为已获授权；对不允许自动读取的数据使用官方导出、用户主动提供或正式授权途径。

## 2. 已有 Atlas 基础与技术结论

用户反馈 Dot 已确认 Atlas 吸收了 ZCode 的浏览器相关模块。历史讨论列出的名称如下（以实际代码定位为准，不假定名称即功能完备）：

| 模块线索 | 本次复用目标 |
|---|---|
| BrowserGuestManager | 浏览器 guest 生命周期、实例定位 |
| UnifiedBrowserView | 统一浏览器展示 |
| EmbeddedBrowserPane | 控制中心中的可操作页面 |
| ControlledView | 用户与 Agent 操作同一页面 |
| BrowserCommand | 通用浏览器指令 |
| Browser Use Plugin | Agent 调用浏览器能力 |
| CDP Bridge | 统一协议命令与事件 |

本次未读 Atlas 当前源码，也未独立复核 Dot 的结果。实施者首先找出真实路径、调用入口、已有测试、持久化方式、CDP 权限与事件分发；现有组件能复用就直接复用。不要仅通过搜索名称判断实现完整。

### 最终建议架构

    Atlas Control Center（现有）
      ├─ Local Agent（已有，保持原样）
      └─ Cloud Chat（新增）
          ├─ ChatGPT 原生可操作浏览器 guest
          ├─ Gemini 原生可操作浏览器 guest
          ├─ 现有 Browser Guest / View / CDP Bridge
          ├─ ChatGPT Adapter / Gemini Adapter
          └─ 现有任务管理、事件、Agent 调度与本地历史索引

浏览器渲染与控制解耦，手动操作和 Agent 操作同一真实网页。保留两种调用级别：

- L1：通用浏览器操作。真实 CDP 命令/事件、DOM、AX tree、截图、页面生命周期、网络诊断、文件操作、标签页管理。通过现有本地可信控制接口暴露，不能把拥有完整浏览器权限的接口开放到公网。
- L2：Cloud Chat 专用操作。针对用户可见会话进行导航、搜索、已获授权的数据导入/读取、任务状态管理、发送、停止、模式选择、附件等；对缺失或变化的专用能力仍允许用户使用原生页面。不要把专用适配器作为唯一入口。

### 宿主选型

| 方案 | 定位 | 关键约束 |
|---|---|---|
| Atlas 已有 Electron WebView / WebContentsView（实际宿主待核实） | P0：直接复用 | Gemini/Google 登录、权限、后台行为及真实网页兼容性需测试 |
| 官方 Chrome + 独立 user data dir + CDP | 兼容性基准与必要时备选 | 完整 Chrome 不等于可轻易真内嵌；调试仅本地 |
| Chrome + 扩展桥接 | 可选外部宿主 | 不直接满足内嵌，适合已有浏览器授权连接 |
| Electron WebContentsView | 真实内嵌备选 | 布局、原生视图层级、弹窗、权限、登录限制 |
| Electron webview guest | 若 Atlas 已采用则优先复用 | Electron 官方有长期维护与安全建议；不要盲目迁移 |
| WebView2 | Windows 宿主备选 | Google 嵌入登录限制、产品能力验证 |
| CEF Chrome Runtime | 低优先级备选 | 并非 Google Chrome 产品，体积与维护成本较高 |
| Win32 HWND SetParent / 窗口停靠 | 仅现有 guest 不可用时评估 | 跨进程焦点、DPI、弹窗、窗口生命周期 |
| iframe / 自研 Chat UI | 排除主路线 | 无法确保原生功能和 CDP 级控制 |

不需要两份 Chrome 安装；完整 Chrome 路线可共享可执行文件、分离数据目录。Chrome 136 起默认用户数据目录的调试参数受到限制。Google 不支持某些嵌入式登录环境，应以实际正常登录结果决定，不采用 UA 伪装、认证绕过或提取登录凭据。

## 3. 能力需求与验收口径

P0 为第一版能真实使用所必需，P1 为后续增强；未开放/不允许的功能标记 UNSUPPORTED，不伪造成功。以下接口名仅为语义示例，优先贴合 Atlas 现有接口。

| 编号 | 优先级 | 能力 | 验收 |
|---|---|---|---|
| H01 | P0 | ChatGPT/Gemini 双入口 | 控制中心各自打开真实官网，可手动输入和点击 |
| H02 | P0 | 独立持久化浏览器环境 | 手动登录后重启 Atlas，正常保留各自会话（服务端过期除外） |
| H03 | P0 | 切换、缩放、隐藏恢复 | 不丢页面、输入框内容或当前任务 |
| H04 | P1 | 分离与停靠、独立窗口 | 在宿主支持的范围内保留原会话和操作状态 |
| H05 | P0 | 多标签页/会话定位 | 能稳定绑定实际 guest、标签页、产品会话；不串会话 |
| H06 | P0 | 浏览器导航、弹窗、下载上传 | 正常原生交互、文件选择、打开链接 |
| H07 | P1 | 摄像头、麦克风、屏幕共享 | 真实功能可用、用户权限明确；区分网页和 App 独有能力 |
| C01 | P0 | 原始 CDP 指令和事件 | 使用现有桥对指定 guest 执行安全测试命令并收事件 |
| C02 | P0 | DOM/AX tree/JS/截图 | 在本地测试网页和允许操作的原生页面验证 |
| C03 | P0 | 后台页面交互 | 不移动 OS 鼠标、不夺取正在使用窗口焦点；不把隐藏等同于可靠运行 |
| C04 | P0 | 调试器连接管理 | 单一 broker 或已有等效机制；检测 detach、恢复目标，不重复发送有副作用的操作 |
| C05 | P0 | 页面生命周期 | 导航、重载、关闭、崩溃、休眠、后台冻结及恢复可观察 |
| C06 | P1 | 网络与流式诊断 | 正常授权范围内监听事件；不持久化认证信息或敏感请求头 |
| S01 | P0 | 发现/绑定云端会话 | 区分本地 task id、guest id、云端 conversation id |
| S02 | P0 | 新建、打开、继续原生会话 | 官方网页与其他设备上确认同一会话 |
| S03 | P0 | 快速读取完整历史 | 通过允许的数据来源取得用户可见历史；与官方导出或用户提供基准比对；报告覆盖范围和耗时 |
| S04 | P0 | 长会话、分页、分支 | 明确当前分支与全部可获得分支，去重、顺序、缺失标记 |
| S05 | P0 | 实时生成状态 | 区分 idle、提交中、生成中、完成、停止、错误、未知，不将短暂静默当完成 |
| S06 | P0 | 发送/停止/结果关联 | 通过允许的原生操作验证；不重复提交、不串回复 |
| S07 | P1 | 编辑、重新生成、归档、搜索 | 对实际网页有的功能逐项验证 |
| S08 | P1 | 增量同步与跨端更新 | 手机发新消息后 Atlas 刷新/恢复可见状态；区分主动刷新与实时推送 |
| S09 | P1 | 引用、代码块、公式、图片、附件、工具输出 | 保留可获得的原始格式与关联，标注无法导入部分 |
| S10 | P1 | 模型、思考等级、工具模式 | 从官方可见状态获取，不硬编码账号权益或模型列表 |
| S11 | P1 | ChatGPT Projects/GPTs/Canvas/Work/Dots | 各模式独立验证；通用原生 UI 优先 |
| S12 | P1 | Gemini Gems/Canvas/Deep Research/图片视频 | 各模式独立验证；尊重原生账号权益 |
| S13 | P1 | 订阅/配额 | 只报告官方可见数据；未暴露时返回未知，不推断真实剩余配额 |
| A01 | P0 | 复用现有 Agent 任务调度 | Agent 可定位 Cloud Chat 目标并调用允许的控制能力 |
| A02 | P0 | 多会话任务关联 | 两个产品并行操作，互不抢焦点、互不串任务 |
| A03 | P0 | 用户手动操作共存 | 用户可查看及接管；避免 Agent 与用户在同一个输入框同时写入 |
| A04 | P1 | 重启后恢复任务绑定 | 仅恢复可观察状态，不盲目重发；不承诺云端任务必然继续 |
| A05 | P1 | 本地全文索引与交接 | 官方导出或授权数据导入后检索、生成交接材料；与云端真实内容区分 |
| A06 | P1 | 专用适配器维护 | 官方 UI 更新后，通用浏览器仍可手动操作；专用能力单独修复 |

## 4. 关键技术与实现依据

### 4.1 原生可操作浏览器（不是 iframe 或截图）

ZCode/VS Code 的内置浏览器是最贴近用户视觉与交互要求的参照。历史研究记录称 ZCode 曾从 WebContentsView 切换到 webview + guest CDP，以解决布局、覆盖层与缩放问题；日期和路径需按当前仓库验证。Electron 推荐 WebContentsView 等替代方案，不能仅凭其他项目选型推断 Atlas 应迁移。

Electron 的 webContents.debugger.attach/sendCommand、message/detach 事件可用于真正的 CDP；session.fromPartition 与 persist 分区用于独立持久化环境；backgroundThrottling 与 Page Lifecycle 相关行为决定后台渲染和事件是否正常。调试器可能因 DevTools 打开等情况断开。不同 guest 的 CDP 连接和事件归属必须清晰。

完整 Chrome 本身支持原生 CDP：Target（页面发现/选择）、Runtime（执行与事件）、DOM/DOMSnapshot、Accessibility、Page（截图/导航）、Input、Network（网络诊断）。协议的实验性命令和 Chromium 版本差异必须按实际 runtime 探测。无需另造 CDP；直接复用当前 Atlas bridge。

### 4.2 完整会话读取

需要把网页承载、云端已保存历史、当前流式输出、历史分支、本地缓存分开。CDP 能读取浏览器暴露的数据，不等于无条件读取云端数据库或任何内部状态。单纯 DOM 读取可能遗漏虚拟化、折叠和分页消息；官方导出是历史基准和可授权导入来源，不代表实时接口。第三方非公开协议/扩展存在变动及条款限制，调研价值主要在数据结构、分页、分支、引用、恢复和完整性验证，不默认实施私有接口调用或自动提取。

建议标准化：provider、conversationId、messageId、parentId、role、content parts、visible branch、created/updated、attachments、citations、status、source、coverage、observedAt。以真实提供的数据为准，未知字段不要补造。完整性指标应包括已知总数、已导入数量、缺失范围、分支覆盖、来源与耗时；无法知道总数则标记未知而不是宣称完整。

历史发现：
- ChatGPT 存在第三方会话树导出、结构化历史导入和 DOM 回退实现，Work 新界面更新会影响旧选择器。
- Gemini-API 的历史调研记录指出 read_chat 默认取 10 个 turn，近期会话默认 13；list_chats 可能是缓存而非全量账号列表。不得将默认调用等同于完整历史。
- ChatGPT Tools 报告区分原始历史数据和页面渲染数量，可参考长会话性能设计；不能突破云端模型上下文上限。
- Hansard 的覆盖说明涉及 Chat、Work、Dots、Gemini Canvas 等；其覆盖范围与版本需重新核查。
- 官方导出：ChatGPT 与 Google Takeout/Gemini 活动提供用户自己的历史数据来源，但实时性、覆盖范围和导出格式不同。

### 4.3 状态与任务恢复

Multi-AI Chat Desktop 历史调研记录涉及 provider adapter、request ID、boot ID、outbox、peek/ack、消息桥接、任务快照。作者曾报告 Windows 11/WebView2 传输约 192 KB 数据时，导航事件约 300 ms、Eval Callback 30–72 ms（12/12）；这是作者报告的本地桥接测试，不是 Atlas 真实性能，也不是云端历史下载速度，日期及具体数值待原文复核。

Gemini-API 的恢复方法及相关 issue 提示：连接中断不一定代表云端停止，多个请求的最终结果可能与历史展示不同步。OpenCLI 历史记录提示：Gemini 后台标签页可能要激活才能恢复渲染；ChatGPT 页面更新也可能让 DOM 检测失效。应以用户可见、允许获取的状态判定完成，而非猜测；后台挂起应标记状态未知，恢复后校准。使用现有事件总线即可，不建立过度复杂的通用事件平台。

### 4.4 同步与原生功能边界

- UI 同步：直接打开官网，官网前端更新自然可见。账号分批开放、平台差异、浏览器权限和登录限制仍存在。
- 数据同步：同一个官方账号、同一个云端会话；不能用第三方本地对话冒充原生会话。
- 控制同步：通用浏览器能力长期存在，但专用选择器/解析器不会因官网升级而自动更新。
- Cloud task：关闭浏览器是否继续执行取决于产品本身；不能保证 Work、Dots、Deep Research 都有同一生命周期。
- 无法取得模型私有内部思维、服务端内部状态、隐藏额度；不尝试绕过平台访问控制。
- 用户拥有账号/订阅不等于平台授权任意自动化或提取。ChatGPT 消费者条款限制自动/程序化提取数据或输出；Gemini 同样需要核对适用条款。未经授权的能力使用官方导出、用户主动操作、正式 API/授权等适用路径，不把 API 聊天当作云端原生会话替代品。

## 5. 全部历史调研候选与链接（去重）

以下为本次对话中提及的项目/技术汇总，包括早期低优先级路线；不是独立完整的 GitHub 全网索引。优先级是建议；每个仓库实际存在性、默认分支、源码路径、许可、最近维护状态及能力均以开发者现场复核为准。不要盲目复制未核实来源。

### A. 既有浏览器架构、原生窗口与底层协议

| 项目/文档 | 链接 | 吸收方向 |
|---|---|---|
| ZCode | https://github.com/zai-org/ZCode | P0，已有 Atlas 对标来源 |
| VS Code | https://github.com/microsoft/vscode | P0，内置浏览器管理、GUI |
| TypeAgent | https://github.com/microsoft/TypeAgent | P1，浏览器 Agent |
| open-browser-use | https://github.com/iFurySt/open-browser-use | P1，Codex 架构第三方研究，非官方 |
| Chrome DevTools Protocol | https://chromedevtools.github.io/devtools-protocol/ | P0，协议规范 |
| Chrome DevTools MCP | https://github.com/ChromeDevTools/chrome-devtools-mcp | P0，通用控制与工具接口 |
| Playwright MCP | https://github.com/microsoft/playwright-mcp | P0，后台标签页操作 |
| Playwright | https://github.com/microsoft/playwright | P0，浏览器控制/扩展 |
| Playwright CLI | https://github.com/microsoft/playwright-cli | P2，辅助程序接口，不是用户入口 |
| Browser Harness | https://github.com/browser-use/browser-harness | P2，连接和调度 |
| CDP Browser MCP | https://github.com/Tushar49/cdp-browser-mcp | P2，多连接参考 |
| Chrome Remote Debugging MCP | https://github.com/danilin-em/chrome-remote-debugging-mcp | P2，调试连接 |
| Playwright MCP Background | https://github.com/manuvamp/playwright-mcp-background | P2，后台操作 |
| Agent Lanes | https://github.com/ZipLyne-Agency/agent-lanes | P2，后台多 Agent 标签页；macOS 参考 |
| CEF | https://github.com/chromiumembedded/cef | 备选，不优先 |
| Qt Embed Window | https://github.com/wangxi19/qt-embed-window | 备选，外部原生窗口嵌入 |

### B. 云端网页容器与程序化操作

| 项目 | 链接 | 研究方向 |
|---|---|---|
| OpenCLI | https://github.com/jackwener/opencli | P0，ChatGPT/Gemini 专用操作及浏览器适配 |
| Multi-AI Chat Desktop | https://github.com/TED-H-com/multi-ai-chat-desktop | P0，真实网页、任务桥接、Provider |
| Multi-AI Chat Extension | https://github.com/TED-H-com/multi-ai-chat | P1，扩展、请求归属和取消 |
| ALLAI-CHAT | https://github.com/sotger/allai-chat | P1，原生页面、多环境、文件与媒体 |
| Agentify Desktop | https://github.com/InertiaOS/agentify-desktop | P1，CDP/Electron、多窗口 |
| AI MCP Extension | https://github.com/sahol3/ai-mcp-extension | P1，能力目录与适配参考 |
| Browser AI Bridge | https://github.com/jeffrey-nz/browser-ai-bridge | P1，后台浏览器、任务通信 |
| MCP-ChatBridge | https://github.com/halochamp/MCP-ChatBridge | P1，会话绑定、状态与取消 |
| Harness | https://github.com/nintang/harness | P1，Tauri 多 WebView |
| Web LLM Bridge | https://github.com/Tzufucius/web-llm-bridge | P2，Broker 与扩展通信 |
| Multi-AI-Wrapper | https://github.com/Wandering-Wampa/Multi-AI-Wrapper | P2，原生页面封装 |
| Gemini for Windows | https://github.com/GyaneshSamanta/Gemini-for-Windows | P2，桌面封装 |
| ChatGPT-Tauri | https://github.com/pr0xii/ChatGPT-Tauri | P2，桌面封装 |
| ReOpenAI | https://github.com/jackwener/reopenai | P2，桌面端控制；本次主范围之外 |

### C. 云端会话、归档、完整性和特殊产品研究

| 项目 | 链接 | 研究价值/限制 |
|---|---|---|
| Gemini-API | https://github.com/HanaokaYuzu/Gemini-API | P0，历史模型、分页与恢复研究；非官方协议 |
| ChatGPT Conversation Export | https://github.com/yesooner/chatgpt-conversation-export-extension | P0，历史调研中报告使用 Chromium debugger；完整性/授权待验证 |
| ChatGPT Thread Exporter | https://github.com/lrq3000/chatgpt-thread-exporter | P0，新旧 UI/Work 结构适配 |
| ChatGPT Tools | https://github.com/galetaa/chat-gpt-tools | P0，长会话渲染与完整性 |
| Hansard | https://www.hansard.dev/imports/browser-capture/ | P0，特殊产品归档覆盖，非官方 |
| ChatGPT Session CLI | https://github.com/paakjong/chatgpt-session-cli | P1，会话数据与控制研究，非用户入口 |
| txcript | https://github.com/skillsynchq/txcript | P1，只读结构参考；不复用认证提取方案 |
| chatgpt-web | https://github.com/tritao/chatgpt-web | P2，历史/流式模型参考 |
| Mirror | https://github.com/defcron/mirror | P2，私有代理研究；不采用认证代理方案 |
| Gemini Web API | https://github.com/FarisHijazi/gemini-web-api | P2，双路径研究；非官方 |
| chatgpt-history | https://github.com/xavierdpt/chatgpt-history | P1，消息树 |
| chatgpt-export | https://github.com/joningi/chatgpt-export | P1，结构化导出 |
| chatgpt-conversation-export | https://github.com/ThierryAbalea/chatgpt-conversation-export | P1，分支和消息树 |
| ChatGPT Export | https://github.com/thekester/chatgpt-export | P1，历史、引用、增量 |
| AI Chat Exporter | https://github.com/nikolaylosev/ai-chat-exporter | P1，多产品归档 |
| AI Conversation History Exporter | https://github.com/yanglinfang/AI_conversation_chat_history_exporter | P1，批量历史及存储 |
| AI Chat Exporter | https://github.com/rc2barrington/ai-chat-exporter | P1，分页/消息链 |
| ChatSave | https://github.com/kaid/ChatSave | P2，轻量导出 |
| AI Exporter | https://github.com/sisodiabhumca/ai-exporter | P2，项目与附件 |
| Gemini Vault Exporter | https://github.com/crytomato529/gemini-vault-exporter | P1，增量与去重 |
| ChatGPT Shadow | https://github.com/dialoguesai/chatgpt-shadow-extension | P2，用户可见内容归档 |
| Chat Export Extension | https://github.com/stevemayne/chat-export-extension | P2，DOM 兼容与测试 |
| ChatGPT Export | https://github.com/world-wide-dev/chatgpt-export | P2，标准化数据 |
| Chat Exporter | https://github.com/dmcslab/chat-exporter | P1，CDP 与导出参考 |
| ChatDump | https://github.com/mauriziofonte/chat-dump-bookmarklet | P2，多平台归档 |
| ChatArchive | https://github.com/Weiykong/ChatArchive | P2，历史结构 |
| Browser AI Chat Exporter | https://github.com/TomSchmidtDev/browser-ai-chat-exporter | P2，长历史导出 |

### D. 源码入口、问题记录与官方文档

历史调研定位的源码入口（分支与路径可能变化，先检查存在性；不要因 404 认定功能不存在）：

| 来源 | 链接 |
|---|---|
| ZCode guest CDP 路线 | https://github.com/zai-org/ZCode/blob/main/docs/browser-use/2026-07-08-webview-cdp-on-guest-pivot-spec.md |
| ZCode CDP REPL 设计 | https://github.com/zai-org/ZCode/blob/main/docs/browser-use/2026-07-07-browser-use-cdp-node-repl-spec.md |
| ZCode IAB E2E | https://github.com/zai-org/ZCode/blob/main/docs/browser-use/2026-07-19-desktop-iab-e2e-spec.md |
| ZCode browser-use-plugin | https://github.com/zai-org/ZCode/tree/main/apps/zcode-cli/packages/browser-use-plugin |
| VS Code browserView | https://github.com/microsoft/vscode/tree/main/src/vs/platform/browserView |
| VS Code workbench browserView | https://github.com/microsoft/vscode/tree/main/src/vs/workbench/contrib/browserView |
| VS Code integrated browser skill | https://github.com/microsoft/vscode/blob/main/.github/skills/integrated-browser/SKILL.md |
| TypeAgent 浏览器架构 | https://github.com/microsoft/TypeAgent/blob/main/ts/docs/architecture/browser/browserAgent.md |
| Codex IAB 第三方拆解 | https://github.com/iFurySt/open-browser-use/blob/main/docs/wiki/browser-client/runtime/iab-architecture.md |
| Multi-AI Chat Desktop 架构 | https://github.com/TED-H-com/multi-ai-chat-desktop/blob/main/docs/ARCHITECTURE.md |
| Multi-AI Chat Desktop 规范 | https://github.com/TED-H-com/multi-ai-chat-desktop/blob/main/docs/SPEC.md |
| Multi-AI Chat Desktop 路径线索 | src/host、src/bridge、src/workflow、src-tauri；需检查实际树 |
| ChatGPT Tools 路径线索 | Extension/content、Extension/scripts、platforms/chromium、tests；需检查实际树 |
| Gemini-API 源码 | https://github.com/HanaokaYuzu/Gemini-API/tree/master/src/gemini_webapi |
| Gemini-API 会话管理 | https://github.com/HanaokaYuzu/Gemini-API/blob/master/src/gemini_webapi/components/chat_mixin.py |
| Gemini-API 其余线索 | components/research_mixin.py、client.py、types/；需核实实际树 |
| Gemini-API 历史保存问题 | https://github.com/HanaokaYuzu/Gemini-API/issues/266 |
| Gemini-API Deep Research 问题 | https://github.com/HanaokaYuzu/Gemini-API/issues/359 |
| Hansard 覆盖范围 | https://www.hansard.dev/reference/import-coverage/ |
| Electron debugger | https://www.electronjs.org/docs/latest/api/debugger/ |
| Electron session | https://www.electronjs.org/docs/latest/api/session |
| Electron webContents | https://www.electronjs.org/docs/latest/api/web-contents |
| Electron WebContentsView | https://www.electronjs.org/docs/latest/api/web-contents-view |
| Electron webview | https://www.electronjs.org/docs/latest/api/webview-tag |
| Electron security | https://www.electronjs.org/docs/latest/tutorial/security |
| Chrome remote debugging 变化 | https://developer.chrome.com/blog/remote-debugging-port |
| Chrome Page Lifecycle | https://developer.chrome.com/docs/web-platform/page-lifecycle-api |
| Chrome debugger 扩展 API | https://developer.chrome.com/docs/extensions/reference/api/debugger |
| Chrome Native Messaging | https://developer.chrome.com/docs/extensions/develop/concepts/native-messaging |
| Playwright 扩展 | https://github.com/microsoft/playwright/tree/main/packages/extension |
| WebView2 API | https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/overview-features-apis |
| WebView2 多 Profile | https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/multi-profile-support |
| Windows SetParent | https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-setparent |
| CEF architecture | https://chromiumembedded.github.io/cef/architecture |
| Google OAuth 嵌入登录限制 | https://developers.google.com/identity/protocols/oauth2/policies |
| OpenAI 消费者条款 | https://openai.com/policies/terms-of-use/ |
| Google 服务条款 | https://policies.google.com/terms |
| ChatGPT 官方导出 | https://help.openai.com/en/articles/7260999-how-do-i-export-my-chatgpt-history-and-data |
| Google Takeout | https://takeout.google.com/ |

### 优先读取顺序（控制研究规模）

1. Atlas 当前 browser guest / CDP / control center 真实代码及测试。
2. ZCode 与 VS Code 对应模块，重点补齐 Atlas 缺失的能力，不重复移植。
3. OpenCLI、Multi-AI Chat Desktop：原生产品操作、状态和消息桥接设计。
4. ChatGPT Conversation Export、ChatGPT Thread Exporter、ChatGPT Tools、Gemini-API：在合规前提下参考数据模型、完整性与恢复思路。
5. Hansard：特殊模式覆盖和已知缺口。
6. 其他候选仅按具体问题补充，不要求把所有项目逐行扫完。

## 6. 开发任务书（直接交给执行 Agent）

### Wave 0：定位与最小验证
- 固定 Atlas 当前 commit，检查上述已有模块实际路径、类型、调用链和测试。输出简短复用清单：直接复用/补齐/缺失。
- 在本地 Windows 真机使用现有 guest 打开两家官网。用户手动登录，验证输入、网页路由、文件上传下载、切换/隐藏/恢复、原生权限提示、重启后会话。
- 对本地测试页验证真实 CDP 命令和事件，包括多 guest、后台控制、不抢鼠标、detach 恢复。正常授权的网页操作按产品规则执行。
- 若 Gemini 正常登录失败，记录真实错误；优先验证官方 Chrome 独立环境，不使用认证绕过。不要先重写整个宿主。
- 交付：源码映射、运行截图、验证矩阵、明确选型。

### Wave 1：集成控制中心与通用控制
- 在现有控制中心增加 ChatGPT/Gemini 两个正式入口，复用 guest 管理、布局、持久化、任务控制机制。
- 将产品/guest/会话与已有 task 绑定，保持真实原生 UI、浏览器历史和用户接管。
- 复用现有 CDP bridge；对 Agent 提供允许的通用操作与状态事件。保持局部修改、遵守已有代码风格。
- 两个环境之间隔离登录数据，不泄露令牌，不开放公网调试。仅收集必要运行证据。
- 交付：可操作 GUI、P0 测试、具体代码与测试文件位置。

### Wave 2：Cloud Chat 专用适配
- 先实现允许的常用会话操作和状态监控；以原生页面/官方授权状态为事实来源。
- 对历史读取使用平台允许的来源；导入官方导出、用户提供文件或正式授权能力，建立标准化消息、分支、附件、引用和覆盖记录。不得为了达到“完整”而绕过认证/平台限制。
- 对流式状态处理、关联与取消、长会话恢复、用户接管进行实测；不要伪造产品端没有暴露的数据。
- 性能记录：测试 20、100、500、1000 条合成消息（必要时使用本地 fixture）；对真实授权会话单独报告范围、耗时、完整性。不存在真实数据时不要给虚假性能指标。
- 交付：适配器、fixture、真实验证结果、能力状态表。

### Wave 3：专项增强与回归
- Projects/GPTs/Gems、Deep Research、Canvas、Work、Dots、媒体功能、可见模型与配额、并行会话和跨端变化。
- 普通聊天与特殊任务采用明确的状态/能力识别；不支持的模式保留原生操作，不为每个按钮做无意义封装。
- 原生 GUI 不缩水；进行现有控制中心回归，确保本地 Agent 不受影响。
- 交付：用户操作说明、维护入口、真实限制及剩余缺口。无需无限审查或无关重构。

可并行分工（建议，不强制）：总控负责已有架构和最终集成；子 Agent A 负责 guest/GUI、B 负责 CDP/任务事件、C 负责 ChatGPT 适配、D 负责 Gemini 适配、E 负责跨端及真机验收。Wave 0 明确公共接口后并行，避免多人修改同一底层模块。每完成一项由总控复核真实运行证据，立即派发剩余具体任务。优先实际可用，减少空泛规划和反复汇报。

### Definition of Done

- 两个真实可操作的原生网页能在 Atlas 控制中心打开、切换并正常手动使用。
- 真实 CDP 已复用，通用操作在两个独立 guest 上验证；后台操作不抢系统输入。
- 持久登录、同一云端会话跨端一致、任务关联均有实际证据；账号不支持/产品不开放的功能明确标注。
- 有明确、合法的数据导入/读取路径和完整性记录；若授权/技术条件不足，诚实标注部分能力未完成，不宣称能够无限制读取全部云端内容。
- 原生功能、官方更新与专用适配分别验证，专用适配故障不能使用户失去原生页面。
- 不破坏已有本地 Agent 控制中心；提供实际 commit、变更列表、运行方法、验证结果与剩余事项。

## 7. 证据状态与未解决项

本次整理包含此前对话可见的全部主要候选、链接、阶段性技术发现及最终修正后的用户目标。没有逐一复核历史所有 URL、许可或提交 SHA，没有下载候选仓库完整源码，没有运行用户真实账号和 Atlas Windows 环境，也没有独立验证 Dot 的模块检查。此前批次的主观进度百分比不是可量化完成率，本文不沿用。

当前可确定的是架构方向，而不是已实现结果：通用浏览器/CDP 能力已有成熟官方技术；Atlas 现有模块由用户报告存在；原生双 guest 兼容性、特殊产品模式、完整历史的授权和范围、跨端实时性、后台渲染及配额仍须真机核验。若项目或源码路径不存在，记录为失效并从实际仓库重定位，不得虚构替代证据。第三方代码按实际许可证使用。

**最终执行原则：先复用现有浏览器系统做出两个真正能用的官方 Chat 窗口，再完善可授权的程序化控制与会话能力。不要把这个组件演变为另一个大型浏览器项目。**

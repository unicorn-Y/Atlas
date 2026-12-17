# 大模型社交自动化原理

正文按时间顺序保留，链接和富内容标记仅为可读性转写。空记录明确标注。

## 1. 用户 · 2026-12-17T06:56:00.407587Z

最近别人做的很热门的，让ds大肥鱼或者别的大模型，去使用QQ，微信，抖音，B站，他们能自己刷视频，发布东西，评论，对话，自由度非常高，是怎么做到的，别人开发了什么，

## 2. ChatGPT · 2026-12-17T06:56:14.695958Z

你说的最近很火的 DeepSeek「蓝色大肥鱼」，我已经找到了对应的开源项目，甚至有些项目就是专门为这波养鱼热潮开发的。

**它们并不是单纯依靠 Computer Use 模拟鼠标和键盘，而是给大模型接入了各个平台的专用操控接口。** 很多操作完全可以在后台完成，不需要占用鼠标，也不需要不断截图识别。

而且这些能力并不局限于 DeepSeek，Codex、Claude Code、Hermes 等 Agent 也可以接入。

## 一、目前主要采用的技术

| 平台 | 主要实现方式 | 能实现的功能 |
|--------|--------|--------|
| QQ | OneBot、NapCat、SnowLuma | 私聊、群聊、表情包、语音、部分空间操作 |
| 微信 | 官方机器人通道、客户端自动化 | 收发消息、读取会话、自动回复 |
| B站 | 专用 API、CLI、MCP | 刷视频、弹幕、评论、私信、投稿、动态 |
| 抖音 | CDP、浏览器自动化、网页接口 | 刷推荐、点赞、评论、私信、分享、发布 |
| 小红书 | API、MCP、浏览器自动化 | 搜索、浏览笔记、评论、发布 |
| 其他安卓软件 | ADB、无障碍接口、虚拟显示器 | 通用 App 操控 |

其中，QQ、B站和抖音已经有较完整的专用开源方案。〔原引用：turn416232006search1、turn416232006search11、turn416232006search12、turn416232006search3〕

## 二、专门为「大肥鱼」开发的项目

| 开源项目（点击进入 GitHub） | 已实现的功能 |
|--------|--------|
| [dsh-aurabot](https://github.com/aureth-labs/dsh-aurabot) | AI 人格、QQ 聊天、语音、记忆、社交互动 |
| [Aurabot QQ 扩展版](https://github.com/yupotian/dsh-aurabot-qq-fork) | QQ空间、刷抖音、刷B站、主动聊天、唱歌 |
| [feiyu](https://github.com/AgelessGlitch/feiyu) | QQ、微信、B站、日记、独立生活安排 |
| [dsh-fish-soul](https://github.com/Britneycode/dsh-fish-soul) | 主动社交、长期记忆、群聊学习、自主日程 |
| [鱼社](https://github.com/yuna78/dsh-plugin-yushe) | 可视化配置 AI 伙伴、B站互动 |
| [dsh-bili-workbench](https://github.com/Userluckytian/dsh-bili-workbench) | 刷B站、收集素材、AI制作视频、投稿、互动 |
| [dsh\_douyin\_tools](https://github.com/kdcadmin/dsh_douyin_tools) | 刷抖音、读评论、点赞、发布视频 |
| [dsh-livestream](https://github.com/luckui/dsh-livestream) | B站直播、OBS推流、实时弹幕互动、语音回复 |
| [dsh-live-studio](https://github.com/XiaoZheBrother/dsh-live-studio) | Live2D虚拟主播、弹幕互动、直播收益与消耗统计 |

这些项目已经不只是简单的聊天机器人，而是逐渐向具备自主行动能力的 AI 角色发展。〔原引用：turn514199730view0、turn514199730view1、turn495999038search3、turn416232006search0、turn243943781search0、turn243943781search2、turn243943781search7〕

## 三、真正值得研究的底层操控项目

相比上面那些养鱼插件，以下项目对你的 Atlas 更有价值。

## Agent-Reach

约 12.1 万 Stars

统一搜索和读取 B站、小红书、YouTube、X、Reddit 等互联网平台的信息。主要解决读取问题，而非发布和互动。
[GitHub 源码](https://github.com/Panniantong/Agent-Reach) 〔原引用：turn334526886search0〕

---

## AstrBot

约 4.85 万 Stars

成熟的多平台消息接入、模型调用、插件与机器人开发框架。
[GitHub 源码](https://github.com/AstrBotDevs/AstrBot) 〔原引用：turn422448346view0〕

---

## OpenCLI

约 3.35 万 Stars

将网页转换成 Agent 可以直接调用的命令，已经内置 170 多个站点适配器，同时具备通用浏览器控制和开发新适配器的能力。
[GitHub 源码](https://github.com/jackwener/opencli) 〔原引用：turn215045421search0〕

---

## xiaohongshu-mcp

约 1.77 万 Stars

将小红书搜索、图文和视频发布、评论、点赞、收藏等功能封装为 MCP 工具。
[GitHub 源码](https://github.com/xpzouying/xiaohongshu-mcp) 〔原引用：turn215045421search5、turn215045421search10〕

---

## wxauto

约 7500 Stars

针对 Windows 原生微信客户端的自动化操作库，不依赖网页版微信。
[GitHub 源码](https://github.com/cluic/wxauto) 〔原引用：turn334526886search2〕

---

## Tulpa

约 558 Stars

通过统一 MCP 接口，让 Codex、Claude Code、DeepSeek Harness、反重力等 Agent 获得 QQ、微信资料读取和 B站浏览能力。当前微信模块不支持发送消息。
[GitHub 源码](https://github.com/fumingyang2004/Tulpa) 〔原引用：turn514199730view2〕

---

## bili-cli

约 449 Stars

为 AI 专门开发的 B站命令行工具，拥有 80 多条命令、17 个 MCP 工具，甚至能让 AI 成为 UP 主。
[GitHub 源码](https://github.com/kukemc/bili-cli) 〔原引用：turn514199730view4〕

还有以下值得研究的底层项目：

| 项目 | 主要价值 |
|--------|--------|
| [NapCatQQ](https://github.com/NapNeko/NapCatQQ) | QQ 协议层接入 |
| [SnowLuma](https://github.com/SnowLuma/SnowLuma) | QQ 与 OneBot 接入 |
| [MaiBot](https://github.com/Mai-with-u/MaiBot) | 拟人化社交、聊天行为 |
| [bb-browser](https://github.com/epiral/bb-browser) | 36个平台、103条预设命令 |
| [douyin-agent](https://github.com/DavidBlon/douyin-agent) | 后台抖音操控、私信、内容运营 |
| [OpenBiliClaw](https://github.com/whiteguo233/OpenBiliClaw) | 跨14个平台自主发现内容 |
| [social-auto-upload](https://github.com/dreammis/social-auto-upload) | 多平台视频及图文自动发布 |
| [dsh-im](https://github.com/xmanrui/dsh-im) | 多平台即时通信接入 |

## 四、AI 为什么真的能够自己刷视频？

以 B 站为例，它不一定需要像人类一样坐在屏幕前看完三分钟的视频。

**获取推荐视频列表**

字幕与简介

视频关键帧

弹幕与评论

**大模型理解视频内容**

结合人格、兴趣、记忆进行自主判断

点赞

评论

分享

下一个

bili-cli 已经支持视频抽帧、字幕提取、语音转写、弹幕密度分析等功能。一个有视觉能力的大模型可以结合这些数据理解视频，而不是逐秒盯着播放器。〔原引用：turn514199730view4〕

抖音也有采用独立 Chrome、CDP 和网页接口的项目，把浏览器放在后台运行，不占用用户的鼠标。〔原引用：turn514199730view0〕

## 五、还有人开发了通用的安卓后台操控

这两个项目尤其符合你之前提出的“不抢鼠标、不影响正常使用”的要求。


> 〔原图组占位，未取得原图：{"query":["Agent VScreen kilolonion Android AI background virtual screen floating window demo"],"aspect_ratio":"3:4","layout":"carousel","num_per_query":1}〕


**[Agent-VScreen](https://github.com/kilolonion/agent-vscreen)**

在安卓手机内部创建独立的虚拟屏幕，让任何支持 CLI、MCP 或 HTTP 的 Agent 在后台操作 App，用户仍然可以正常使用主屏幕。支持无障碍信息与 OCR。〔原引用：turn422448346view5〕

---


> 〔原图组占位，未取得原图：{"query":["pcedison Mika Android AI agent app background screen GitHub interface"],"aspect_ratio":"3:4","layout":"carousel","num_per_query":1}〕


**[Mika](https://github.com/pcedison/mika)**

安卓端通用 Agent，支持后台虚拟屏操作应用、内置浏览器和本地 Linux 沙箱，可以自行配置大模型。〔原引用：turn334526886search1〕

相比逐个开发软件专用适配器，这种技术覆盖面更广，但遇到复杂界面时仍然可能需要视觉辅助。

## 六、为什么这些东西应该纳入你的 Atlas

你之前想做的是一个类似 Windows 版 CDP 的通用操控系统。我认为这些项目应该作为一个新的重点研究方向，而不只是作为社交机器人插件来看待。

## Atlas 统一操控中心

Codex · Claude · DeepSeek · Hermes · 其他 Agent

**统一 MCP / CLI / HTTP 操控接口**

**应用专用协议**

QQ、微信、消息服务

**平台专用工具**

B站、抖音、小红书

**浏览器操控**

CDP、OpenCLI、Playwright

**Windows 操控**

原生接口、UIA、后台窗口

**安卓后台操控**

虚拟显示器、无障碍、ADB

**视觉兜底**

处理没有专用接口的应用

优先使用成熟的专用接口，其次使用通用结构化操控，最后才使用视觉和鼠标模拟。

这样才能同时兼顾操控速度、后台运行和软件覆盖率。

**我尤其建议你的 Atlas 研究子代理深入研究 OpenCLI、Tulpa、bili-cli、Aurabot、Agent-VScreen 这几个项目的源码。** 它们体现的不是传统的 GUI 自动化思路，而是如何把一个应用的功能直接变成 Agent 可调用的能力。

以上是本轮根据公开仓库和项目文档查到的结果，并非全量检索或实际运行验收。部分非官方接口仍可能因平台更新而失效，也存在账号使用限制，不能直接视为永久稳定的官方能力。

## 3. 用户 · 2026-12-17T07:00:35.181760Z

这也是变相的后台操控吧，而且可以接入操控的东西也很多，能把他们这些项目都做进atlas里面，做成自己的吗

## 4. ChatGPT · 2026-12-17T07:00:40.643320Z

对，而且这实际上是**比传统 GUI 后台操控更高效的一条技术路线。** 完全可以将这些开源项目的能力整合进 Atlas，形成自己的原生操控系统。

但不应该简单地把几十个项目作为独立 MCP 插件挂进去，而是吸收它们的底层实现，统一管理。

## Atlas 可以形成四层操控体系

## Atlas 通用操控引擎

统一向所有 Agent 提供操控能力

**第一层：应用协议操控**

吸收 QQ、微信、B站、抖音等成熟项目的专用接口

优先使用，速度最快

**第二层：浏览器操控**

吸收 OpenCLI、bb-browser 等项目的站点适配能力

大规模覆盖网页应用

**第三层：系统后台操控**

Windows 窗口定向输入、UIA、安卓虚拟屏

覆盖没有专用接口的软件

**第四层：通用视觉操控**

视觉识别、OCR、坐标操作

处理剩余无法结构化操控的场景

## 应该从这些项目吸收什么

| 项目 | Atlas 应吸收的能力 |
|--------|--------|
| OpenCLI | 170 多个网站适配器、通用网页操控、新适配器开发机制 |
| Agent-Reach | 多平台结构化信息读取 |
| NapCat / SnowLuma | QQ 协议操控 |
| wxauto | 原生微信客户端操控 |
| bili-cli | B站完整读写与运营能力 |
| douyin-agent | 抖音后台操控 |
| AstrBot | 多平台通信和插件管理 |
| Tulpa | 多平台统一接口 |
| social-auto-upload | 多平台内容发布 |
| Agent-VScreen | 安卓独立后台屏幕 |
| Mika | 通用安卓应用操控 |
| Aurabot | 主动行动、事件监听和自主任务调度 |

## 最重要的是统一，而不是堆插件

Atlas 应该实现：

- **统一工具接口**：兼容现有 UCCE，避免对外暴露几百个零散工具。
- **统一能力注册**：自动识别软件支持哪些操作。
- **统一智能路由**：根据任务选择最快、最稳定的操控方式。
- **统一账号管理**：集中管理登录状态和授权。
- **统一后台运行**：尽可能不抢占用户的鼠标、键盘和窗口焦点。
- **统一适配器更新**：某个平台更新导致接口失效时，单独修复，不影响整个系统。
- **统一模型支持**：任何接入 Atlas 的 Agent 都可以使用这些能力。

当然，吸收源码需要遵守各项目的开源许可证。对于不适合直接合并的组件，可以作为独立服务集成，用户侧仍然表现为 Atlas 的原生能力。

**我认为之前对 UCCE 的研究范围确实可以再扩大。** 不应该只盯着 Windows UIA、PostMessage、虚拟桌面这些系统级操控技术，也应该全面研究那些已经把软件功能协议化、API 化、CLI 化的成熟开源项目。

两条路线并不冲突：一条解决通用性，另一条解决效率和操控深度。两者结合，才更接近你真正想做的通用 Agent 操控系统。

## 5. 用户 · 2026-12-17T07:01:21.586674Z

继续搜索研究

## 6. ChatGPT · 2026-12-17T07:02:44.105978Z

这轮继续查下来，我发现了一个比上一轮更值得关注的方向：**已经有人在做通用应用操控接口，甚至尝试让 Agent 自动学习一个陌生网站的接口，而不是人工给每个软件编写适配器。**

## 一、已经有跨几十个平台的统一操控项目

### 1\. ATP（All The Platforms）

[GitHub：WindustH/atp](https://github.com/WindustH/atp)

这是本轮发现的一个很值得研究的 Rust 项目。它把社交、网盘、购物、音乐、出行等平台做成统一 CLI、MCP 和 Rust 库。

| 类别 | 项目列出的平台 |
|--------|--------|
| 社交通信 | QQ、微信、飞书、钉钉、Telegram、Discord、WhatsApp |
| 视频 | B站、抖音、快手、YouTube、TikTok |
| 内容社区 | 小红书、知乎、贴吧、微博、豆瓣、虎扑 |
| 网盘 | 夸克网盘、百度网盘 |
| 购物 | 淘宝、闲鱼、京东、拼多多、得物 |
| 生活服务 | 美团、大众点评、携程、高德地图 |
| 音乐 | 网易云音乐、QQ音乐、Spotify |

更重要的是，我实际读取了它的 `Cargo.toml`，里面已经存在众多平台对应的独立 Rust crate 声明，不只是 README 上的一张宣传表。

它甚至提供了你之前关心的夸克网盘上传、下载和文件管理接口。〔原引用：turn988206067view1、turn988206067view2、turn647452295view1〕

**目前只有约 3 Stars，不能直接认定为成熟项目，但源码结构非常值得考察。** 各模块的真实可用程度还需验证。

### 2\. Catbus

[GitHub：cv-cat/catbus](https://github.com/cv-cat/catbus) · 约 715 Stars

我读取了这个项目的注册表和执行器源码，发现它的设计和 Atlas 的目标确实很接近。

它将不同平台上的视频、帖子、商品抽象成统一资源，使用统一的操作命令、参数和 JSON 返回格式。

源码当前注册了 16 个平台，包括小红书、B站、抖音、闲鱼、淘宝、京东、即梦、猫眼、12306 等。

特别值得吸收的地方：

- Web、App、PC 三种接入端统一注册。
- 区分完整支持、部分支持和不支持的功能。
- 区分已经实现与计划实现的命令。
- 按需加载各个平台的执行器。
- 支持统一身份、分页、事件流和返回结果。
- CLI 和图形界面共用底层执行逻辑。

这已经非常接近 Atlas 所需要的统一应用能力注册机制，而不是简单的脚本集合。〔原引用：turn647452295view0〕

实际读到的核心文件：

- [平台注册表 registry.ts](https://github.com/cv-cat/catbus/blob/master/src/core/registry.ts)
- [平台总入口 index.ts](https://github.com/cv-cat/catbus/blob/master/src/platforms/index.ts)
- [统一执行器 exec.ts](https://github.com/cv-cat/catbus/blob/master/src/cli/exec.ts)

## 二、自动把网站转换成 Agent 操控接口的项目

这类项目才有可能解决你之前担心的“难道每个软件都要单独开发适配器”的问题。

| 项目 | 核心能力 |
|--------|--------|
| [Reverse API Engineer](https://github.com/kalil0321/reverse-api-engineer) | 分析网页请求，自动生成多种语言的 API 客户端，约 5800 Stars。〔原引用：turn647452295view3〕 |
| [Unbrowse](https://github.com/unbrowse-ai/unbrowse) | 从浏览过程学习可复用接口，后续直接调用。〔原引用：turn988206067view4〕 |
| [ApiTap](https://github.com/n1byn1kt/apitap) | 自动生成接口技能文件，支持接口变化检测、MCP 与 CLI。〔原引用：turn647452295view4〕 |
| [Site2CLI](https://github.com/lonexreb/site2cli) | 将网页操作转换为 CLI、API、OpenAPI 和 MCP 工具。〔原引用：turn812582561search2〕 |
| [Neo](https://github.com/4ier/neo) | 通过 Chrome 扩展发现网页接口，生成结构化调用定义。〔原引用：turn812582561search21〕 |
| [Peek API](https://github.com/alexknowshtml/peek-api) | 自动发现网页数据接口，形成结构化目录。〔原引用：turn812582561search4〕 |
| [Browserbase Skills](https://github.com/browserbase/skills) | 分析浏览器操作记录、生成 OpenAPI 规范与客户端。〔原引用：turn189057246search0〕 |
| [CLI-Anything](https://github.com/HKUDS/CLI-Anything) | 根据软件源码构建 Agent 原生 CLI 接口，约 7.4 万 Stars。〔原引用：turn189057246search12〕 |

## Atlas 可以借鉴的自动能力学习机制

这意味着 Atlas 不仅可以拥有现成的操控能力，还可以逐步积累新的操控能力。但这种方式不能保证所有网站都可以自动转换，也不能直接推广至所有闭源 Windows 软件。

## 三、操作一次，以后自动执行

我又发现一批专门研究操作经验复用的项目。

| 项目 | 值得吸收的技术 |
|--------|--------|
| [OpenDesk](https://github.com/vitalops/opendesk) | 把成功的桌面操作编译成可重复执行的流程，失败时交给模型修复。〔原引用：turn362767429search0〕 |
| [Workflow Use](https://github.com/browser-use/workflow-use) | 浏览器操作录制、参数化、确定性回放与模型兜底。〔原引用：turn245610539search12〕 |
| [FreeComputerUse](https://github.com/OthmaneBlial/FreeComputerUse) | 学习人工操作，重复执行时无需再次调用模型。〔原引用：turn245610539search15〕 |
| [Step by Step](https://github.com/builtbystef/step-by-step) | 语义化操作录制、隔离运行、定时任务、人工接管。〔原引用：turn245610539search5〕 |
| [OpenSkills Recorder](https://github.com/V-rider/openskills-recorder) | 将用户操作保存为可编辑、可重复使用的技能。〔原引用：turn245610539search14〕 |
| [MacroCLI](https://github.com/HKUDS/CLI-Anything/tree/main/macrocli) | 自动选择原生接口、文件操作、语义化 GUI 或视觉操作等执行后端。〔原引用：turn189057246search14〕 |

其中 MacroCLI 的多后端路由设计与你正在开发的 UCCE 十分相似，值得直接做源码级差异对比，而不是另起一个新的路由系统。

## 四、更多通用桌面和手机操控项目

| 项目 | 实现方式 |
|--------|--------|
| [agent-desktop](https://github.com/vercel-labs/agent-desktop) | Windows、macOS、Linux 原生无障碍树操控，约 2.91 万 Stars |
| [electron-agent-tools](https://github.com/0xpolarzero/electron-agent-tools) | Electron 应用 CDP 操控 |
| [BeatBrowser](https://github.com/BeatAPI/BeatBrowser) | 原生 Chrome 会话接入与远程 Agent 操控 |
| [native-devtools-mcp](https://github.com/vectora-foundry/native-devtools-mcp) | 桌面、Android、Chrome、Electron 的统一操控 |
| [MobileRun](https://github.com/droidrun/mobilerun) | Android 和 iOS 通用操控框架 |
| [PUA Android](https://github.com/jbaehova/pua-android) | 无需 Root、无需安装 APK 的安卓独立后台屏幕操控 |
| [Tapium](https://github.com/alesav/tapium) | Android 结构化 JSON 操控接口 |
| [Trope CUA](https://github.com/tropeai/trope-cua) | Windows 和 macOS 后台桌面操控 |

〔原引用：turn812582561search8、turn812582561search6、turn812582561search5、turn289352158search4、turn189057246search18、turn988206067view5、turn812582561search16、turn189057246search13〕

我还实际读取了 agent-desktop 的 Windows 技术实验报告。其中有关于最小化窗口、Electron 无障碍树加载、窗口遮挡、坐标异常等测试记录。

不过它的 Windows 底层依然主要基于 UIA3，**不能把它误认为突破了 Windows 后台操控限制的新协议**。其价值在于成熟的接口封装和实际实验结果。

[Windows 技术实验报告源码](https://github.com/vercel-labs/agent-desktop/blob/main/probes/windows/FINDINGS.md)

## 五、其他类型的软件也有成熟的接入体系

| 项目 | 覆盖范围 |
|--------|--------|
| [OpenList](https://github.com/OpenListTeam/OpenList) | 各类国内外网盘统一文件管理 |
| [Koishi](https://github.com/koishijs/koishi) | 跨平台即时通信框架 |
| [NoneBot2](https://github.com/nonebot/nonebot2) | 多平台机器人与协议适配生态 |
| [Satori](https://satori.chat/) | 跨聊天平台统一通信协议 |
| [Postiz](https://github.com/gitroomhq/postiz-app) | 多平台社交媒体发布与运营 |
| [Social Hub](https://github.com/dengyie/social-hub) | 13个国内内容平台的发布适配代码 |
| [Nango](https://github.com/NangoHQ/nango) | 大量第三方 API 的授权与统一接入 |
| [Goosio](https://github.com/GooeyAI/goosio) | 数百个 SaaS 软件的开源接口集成 |
| [Awesome China MCP](https://github.com/zackchewa/awesome-china-mcp) | 国内应用 MCP 项目索引 |
| [MCP Gateway Registry](https://github.com/agentic-community/mcp-gateway-registry) | 工具注册、动态搜索、统一调用及 OpenAPI 转 MCP |

〔原引用：turn289352158search19、turn362767429search7、turn289352158search10、turn245610539search0、turn289352158search15、turn812582561search12、turn245610539search8、turn245610539search18、turn245610539search1、turn362767429search2〕

## 六、还有一个官方技术方向：WebMCP

Google 正在推进 WebMCP 网页标准，允许网站主动向 AI Agent 提供结构化工具，而不是让 Agent 像人一样点击网页。〔原引用：turn289352158search0〕

[Google 官方 WebMCP 文档](https://developer.chrome.com/docs/ai/webmcp)

Atlas 应当提前兼容这种能力。将来如果更多网站原生支持 WebMCP，就可以进一步降低手动开发适配器的成本。

## 七、目前建议 Atlas 优先研究的顺序

| 优先级 | 项目 | 研究目标 |
|--------|--------|--------|
| P0 | ATP、Catbus、OpenCLI | 吸收已有的大规模平台能力 |
| P0 | ApiTap、Unbrowse、Reverse API Engineer | 自动发现和生成操控接口 |
| P0 | MacroCLI、OpenDesk | 通用路由与操作经验复用 |
| P1 | agent-desktop、Trope CUA | 补充 Windows 后台操控 |
| P1 | Agent-VScreen、PUA Android | 安卓独立后台操控 |
| P1 | MCP Gateway Registry | 统一管理全部操控能力 |
| P2 | OpenList、Koishi、Postiz 等 | 按实际使用需求扩展覆盖范围 |

**本轮已进一步筛查数十个项目，实际读取了其中 12 份源码、配置和技术文档。** 尚未完成全部源码审查，也未在你的 Windows 实机验证这些接口，更没有把仓库声明的功能直接算作 Atlas 已实现的能力。

后续最值得深挖的，不是继续堆砌针对单个软件的插件，而是研究这些项目如何实现**自动能力发现、统一接口转换、操作经验复用，以及应用级后台操控**。

## 7. 用户 · 2026-12-17T07:06:33.391258Z

继续研究吧，你先把你收集到的那些整理好信息先上传到仓库，

## 8. ChatGPT · 2026-12-17T07:10:57.124362Z

已经整理并成功上传到你的 GitHub 仓库 `unicorn-Y/Atlas` 的 `main` 分支，而且四份文件均已回读验证，内容一致。

**[打开 Atlas 后台操控研究总目录](https://github.com/unicorn-Y/Atlas/tree/main/docs/research/app-control/2026-12-17)**

累计研究记录

# 82 条

已读取源码及技术文件

# 12 份

P0 优先研究项

# 22 项

GitHub 上传

# 4/4 成功

| 已上传文件 | 内容 |
|--------|--------|
| [README.md](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/README.md) | 研究总览与核心发现 |
| [projects.tsv](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/projects.tsv) | 82 条研究记录、能力、限制、源码地址及优先级 |
| [source-evidence.tsv](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/source-evidence.tsv) | 已读取文件、Blob SHA、证据位置 |
| [integration-plan.md](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/integration-plan.md) | Atlas 吸收方向、技术路线及验收要求 |

本次仅新增研究档案，未修改 Atlas 现有业务代码。82 条包含源码仓库、子模块、协议及项目索引，不代表 82 个已实机验证的独立项目。

## 第二批研究也已上传

在初始归档基础上，继续深入读取了 OpenCLI、ATP、Catbus 的核心实现。

| 研究指标 | 本批新增 |
|--------|--------|
| 候选项目记录 | 11 条 |
| 源码及技术文档 | 21 份 |
| 实际读取内容 | 2,975 行 |
| 上传并回读验证 | 3/3 通过 |

**累计已整理 93 条研究记录。**

- [第二批研究结论](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-02-findings.md)
- [第二批源码证据](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-02-source-evidence.tsv)
- [第二批新增项目](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-02-new-candidates.tsv)

## 后续重点研究方向

| 研究方向 | 目标 |
|--------|--------|
| 大肥鱼及其插件生态 | 吸收自主交互、消息监听、主动行为机制 |
| ATP、Catbus | 统一不同软件的结构化操作协议 |
| OpenCLI | 复用浏览器后台操作及会话管理 |
| Backdesk、Trope CUA | 强化 Windows 无焦点后台操控 |
| Android 独立虚拟屏 | 多应用独立运行及并行操控 |
| WebMCP | 直接调用网站提供的结构化能力 |

最终目标不是给 Atlas 堆积几百个独立软件插件，而是让 Atlas 拥有一套**统一的应用操控引擎，同时能够发现、加载和复用第三方已有的成熟操控能力**。

目前完成的是公开项目研究与源码级核验，尚未进行 Atlas 本地源码差异比对和实机测试。所有资料都已归档至 `main` 分支，不会因会话上下文丢失而需要重新搜索。

## 9. 用户 · 2026-12-17T07:30:06.289948Z

研究完了是吧

## 10. ChatGPT · 2026-12-17T07:30:11.335139Z

**还没有全部研究完。** 目前完成了第一阶段的项目收集，以及部分核心源码的深入研究。

| 研究阶段 | 状态 |
|--------|--------|
| 搜集相关开源项目 | 已收集93条记录 |
| 研究大肥鱼及其插件生态 | 部分完成 |
| 研究通用应用操控框架 | 部分完成 |
| 深入分析核心源码 | 仍需继续 |
| 与 Atlas 现有功能去重对比 | 未完成 |
| 制定最终吸收施工方案 | 未完成 |
| 研究资料上传仓库 | 已完成 |

现在只是确定了值得吸收的技术方向，还没有达到可以直接交给 Codex 全面施工的程度。

接下来应该扩大批次、深入读取源码，最终明确哪些模块可以直接吸收、哪些需要改造、哪些 Atlas 已经具备，避免重复造轮子。

## 11. 用户 · 2026-12-17T07:31:43.059523Z

接着去研究，到时候我会去交给agent让他把能用的都给做成atlas自己的，而不是做成像插件一样需要依靠外部

## 12. 用户 · 2026-12-17T07:41:11.729308Z

atlas源码变动的很快的，你去收集齐全各种方式先，然后再研究，

## 13. 用户 · 2026-12-17T07:45:37.855720Z

不光这些，给我搞个能接入的软件的清单，越多越好

## 14. ChatGPT · 2026-12-17T07:53:06.368190Z

已经单独建立了一份 **Atlas 软件接入候选总清单，涵盖 23 大类、816 个软件、应用及服务**。

**[查看完整816项软件清单（GitHub）](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-04-software-catalog.tsv)**

## 软件覆盖范围

| 类别 | 数量 | 代表软件 |
|--------|--------|--------|
| 即时通信 | 33 | QQ、微信、飞书、Discord、Telegram |
| 社交社区 | 40 | 小红书、微博、知乎、贴吧、X |
| 视频与直播 | 35 | 抖音、B站、快手、YouTube、虎牙 |
| 网盘与文件 | 40 | 夸克、百度、阿里云盘、115、OneDrive |
| 邮箱 | 20 | QQ邮箱、网易邮箱、Gmail、Outlook |
| 办公文档 | 35 | Word、Excel、PPT、WPS、腾讯文档 |
| 笔记与知识库 | 38 | Obsidian、Notion、语雀、思源 |
| 任务与日程 | 36 | 滴答清单、Linear、Jira、Todoist |
| AI 与 Agent | 53 | ChatGPT、Claude、Gemini、DeepSeek、Codex |
| 开发工具 | 57 | VS Code、GitHub、Docker、Visual Studio |
| 浏览器 | 20 | Chrome、Edge、Firefox、夸克 |
| 设计与内容创作 | 54 | PS、PR、剪映、Blender、ComfyUI |
| 音乐与播放器 | 30 | 网易云、QQ音乐、Spotify、VLC |
| 电商与生活服务 | 44 | 淘宝、京东、闲鱼、美团 |
| 地图与出行 | 32 | 高德、12306、携程 |
| 系统与远程控制 | 46 | 资源管理器、UU远程、ToDesk、RustDesk |
| 游戏平台管理 | 25 | Steam、Xbox、Epic、WeGame |
| 学习与教育 | 27 | 中国大学MOOC、Anki、Coursera |
| 企业管理 | 43 | Salesforce、金蝶、用友、Power BI |
| 智能家居与设备 | 25 | 米家、群晖、Home Assistant |
| 金融与记账 | 29 | 支付宝、同花顺、东方财富 |
| 云服务器 | 30 | 阿里云、腾讯云、AWS、Cloudflare |
| 新闻与阅读 | 24 | 澎湃新闻、财新、36氪 |
| **合计** | **816** |  |

这是一份接入目标池，不代表816个软件已经验证可用。其中24项已有官方接口文档证据，另有83项存在相关项目、目录或通用技术参考，其余709项待逐一核实。

## 配套技术研究也已扩充

操控技术机制

# 38 种

累计项目与原始研究线索

# 4,457 条

本轮新核实仓库元数据

# 186 个

本次新增归档文件

# 22/22

全部上传并回读验证

- [研究总目录](https://github.com/unicorn-Y/Atlas/tree/main/docs/research/app-control/2026-12-17)
- [38种操控技术路线](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-04-control-methods.tsv)
- [186个新增重点候选仓库](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-04-priority-repositories.tsv)

后续不再跟踪快速变动的 Atlas 源码，优先把外部项目、技术实现和软件接入方式收集充分，再统一深入研究。

**最终不是开发816个插件，而是尽可能通过 Atlas 自己的通用操控引擎覆盖这些软件。** 当前仍处于收集阶段，不能将候选数量视为实际软件覆盖率。

## 15. 用户 · 2026-12-17T07:55:41.354899Z

这些软件接入方式都收集了吗

## 16. ChatGPT · 2026-12-17T07:56:27.609371Z

**还没有全部收集完。** 目前是软件候选名单的覆盖面比较广，但具体接入方式还没有逐个核实。

截至目前：

| 研究内容 | 进度 |
|--------|--------|
| 候选软件 | 816 个 |
| 软件分类 | 23 类 |
| 通用操控技术路线 | 38 种 |
| 开源项目及相关线索 | 4,457 条 |
| 新核实的 GitHub 仓库 | 186 个 |
| 已阅读的源码及文档文件 | 124 份 |

816 个软件的接入证据分布：

## 接下来需要研究的内容

对每一个软件，尽可能收集它的全部可用接入方式，而不是找到一种就结束：

- 官方 API、SDK、开放平台
- 已有开源操控项目
- CLI 命令行接口
- 网页端 CDP、DOM 操控
- Electron 调试接口
- Windows UIA、Win32 后台操控
- Android ADB、无障碍操控
- 本地服务与应用通信接口
- 无焦点窗口操控
- 视觉识别与通用 GUI 操控
- 已有 MCP、Skill 项目的底层实现

还需要记录每种方式能够执行哪些操作、能否后台运行、是否抢占鼠标、是否支持并发、源码位置、开源许可证，以及能否原生吸收进 Atlas。

**最终要整理成“软件 × 接入方式 × 操控能力 × 开源源码”的完整对应表。**

先不对照频繁变动的 Atlas 源码，也不急着制定施工方案。等收集和研究充分之后，再交给你的 Agent 去重、吸收和原生实现。

现阶段还远没有达到研究结束的标准。

## 17. 用户 · 2026-12-17T07:57:29.335045Z

先把已经收集的清单上传到仓库，剩下的继续，边做边收集，优先常用的软件

## 18. ChatGPT · 2026-12-17T08:07:59.910911Z

已经将收集到的清单和本次第五、六批研究成果上传至 `unicorn-Y/Atlas` 的 main 分支，新增 9 份文件，全部通过回读核对。

## 一、仓库资料

| 资料 | 链接 |
|--------|--------|
| 816 项软件总清单 | [查看](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-04-software-catalog.tsv) |
| 38 种通用操控技术路线 | [查看](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-04-control-methods.tsv) |
| 常用软件接入方式明细 | [第五批](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-05-common-app-routes.tsv) · [第六批](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-06-common-app-gap-fill.tsv) |
| 软件研究优先级清单 | [查看](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-05-priority-queue.tsv) |
| 全部研究资料 | [仓库目录](https://github.com/unicorn-Y/Atlas/tree/main/docs/research/app-control/2026-12-17) |

## 二、最新研究进度

软件候选总数

# 816

已定位具体接入来源的软件

# 202

本次接入路线记录

# 336

本次读取源码及文档行数

# 15,845

常用软件来源收集进度

## 58.1%

已收集 150 / 258 项常用优先软件，剩余 108 项待补充

---

全部软件来源收集进度

## 24.8%

202 / 816 项，包含待深入核验的项目线索

以上是接入来源的收集进度，并非实际可操控率。

## 三、本轮值得吸收的技术

| 软件或类别 | 已发现的接入方向 |
|--------|--------|
| QQ、微信 | 机器人通信接口、桌面语义操控 |
| 抖音、B站、小红书、快手 | 开放平台、网页结构化操控、业务接口 |
| 夸克、百度、阿里、115网盘 | 统一存储驱动及文件操作接口 |
| ChatGPT、Gemini、Claude、DeepSeek、豆包 | 网页会话读取、历史查询、消息发送 |
| Word、Excel、PowerPoint | COM 对象模型、离线文档编辑 |
| WPS | 桌面 JS API、COM 扩展、WebOffice |
| 剪映 | 草稿文件生成编辑、客户端导出控制 |
| Photoshop、Premiere | UXP、应用对象模型 |
| QQ邮箱、网易邮箱 | IMAP、SMTP 通信协议 |
| Everything | 原生 IPC 与命令行搜索 |
| Chrome、Edge、Firefox | CDP、WebDriver BiDi |
| VLC、Spotify | 播放控制接口 |
| Codex | App Server 协议、CLI |

## 四、后续研究顺序

- **P0：** 剩余常用国产软件、社交平台、网盘、办公软件、AI 客户端。
- **P1：** 已收集项目的具体操控实现、能力范围和后台运行机制。
- **P2：** 其他长尾软件及新增项目，继续扩大清单。

不追着 Atlas 频繁变化的源码做对比，也不提前开发大量单软件插件。研究阶段专注收集成熟实现、源码位置、技术原理和能力边界，供后续 Agent 原生吸收。

**目前还没研究完，但每批成果都会独立归档到仓库，避免后续重复收集。**

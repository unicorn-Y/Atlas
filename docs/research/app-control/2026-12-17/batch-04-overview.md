# Atlas 外部操控生态收集（第四批）与软件候选总清单

日期：2026-12-17。用户更新要求：**先收集齐全各类技术、项目和能接入的软件，再深入研究；不追着变化迅速的 Atlas 源码跑。最终由后续 Agent 以本机最新代码为基线，将有价值且许可适用的机制原生吸收，不能要求用户自己启动一堆第三方插件/MCP。**

本批是 discovery/inventory，非完整技术实现审计、非已支持功能清单。第三批源码研究为历史快照，不用于判当前 Atlas 缺口。

## 规模

- 89 个 GitHub 查询（各第一页最多 40 项），2,164 原始命中，按 owner/name 去重 2,052；空查询 6 个，不代表技术不存在。
- 6 个公开目录 README 全文，抽取 2,350 个不同 GitHub 仓库样式链接，目录与搜索交集 42；其中 534 个按关键词命中本方向。目录链接仅为线索，可能包含上下游、fork、非相关项目、资源引用或失效链接。
- 单独核验 193 次仓库元数据，186 个新仓成功，7 个未解决，历史 93 条记录保留。成功只证明仓库元数据可访问，不代表代码可用或独立实现。合并 search/index/元数据/历史候选以大小写无关 owner/name（或历史标准名称）去重 4,457 条名称/线索；**不是 4,457 个合格项目**。后续需要进一步做 rename/fork/同实现谱系去重。
- **软件目录：816 个不同名称的候选软件、服务、应用、软件套件子产品及工具，23 类；不是 816 个已安装软件/已支持连接器。** 分类候选端用于后续核对，不断言每个服务都同时拥有各端。
- 38 种可研究的控制、捕获、隔离、能力注册和调度机制族（R01—R38）；捕获/输入/会话/业务 API 是互补层，而非 38 个相互独立的通用控制方案。

## 软件候选清单（优先看）

[batch-04-software-catalog.tsv](batch-04-software-catalog.tsv) 逐行记账：名称、类别、候选端族、路径、任务、证据等级、来源链接、限定。按软件和产品名称去重；产品家族的不同客户端或独立用途服务可能单列。

| 类别 | 条目 | 示例 |
|---|---:|---|
| 即时通信与群组 | 33 | QQ、微信、企业微信、飞书、钉钉、TIM、腾讯会议、Discord、Slack、Telegram |
| 社交、图文社区与论坛 | 40 | 小红书、微博、知乎、豆瓣、百度贴吧、即刻、酷安、微信公众号、微信视频号、今日头条 |
| 短视频、视频、直播与内容管理 | 35 | 抖音、哔哩哔哩 (B站)、快手、西瓜视频、好看视频、腾讯视频、爱奇艺、优酷、芒果TV、AcFun |
| 网盘、文件、下载与相册 | 40 | 夸克网盘、百度网盘、阿里云盘、115网盘、迅雷云盘、天翼云盘、和彩云（中国移动云盘）、微云、坚果云、蓝奏云 |
| 邮箱 | 20 | QQ邮箱、163网易邮箱、126邮箱、新浪邮箱、搜狐邮箱、阿里邮箱、Gmail、Outlook.com、Microsoft Outlook、Thunderbird |
| 办公、文件编辑与文档协作 | 35 | Microsoft Word、Microsoft Excel、Microsoft PowerPoint、Microsoft Access、Microsoft Visio、Microsoft Publisher、微软 OneNote、WPS Office、腾讯文档、石墨文档 |
| 笔记、知识管理、阅读与研究 | 38 | Obsidian、Notion、Logseq、Joplin、Evernote、印象笔记、有道云笔记、语雀、思源笔记、幕布 |
| 日程、待办、项目与协作 | 36 | 滴答清单 (TickTick)、Microsoft To Do、Todoist、Things 3、OmniFocus、Google Calendar、Apple Calendar、Outlook Calendar、Calendly、TimeTree |
| AI 对话、模型、Agent 与本地推理 | 53 | ChatGPT、Claude、Gemini、DeepSeek、豆包、Kimi、通义千问 (Qwen)、腾讯元宝、文心一言、讯飞星火 |
| 开发工具、代码、终端与基础设施 | 57 | GitHub、GitLab、Gitee、Bitbucket、Azure DevOps、VS Code、Visual Studio、JetBrains IntelliJ IDEA、PyCharm、WebStorm |
| 浏览器及网页环境 | 20 | Google Chrome、Microsoft Edge、Firefox、Brave、Opera、Vivaldi、Safari、Arc、Chromium、LibreWolf |
| 设计、图像、视频、音频创作 | 54 | Adobe Photoshop、Adobe Illustrator、Adobe InDesign、Adobe Premiere Pro、Adobe After Effects、Adobe Lightroom、Adobe Audition、DaVinci Resolve、Final Cut Pro、剪映 (CapCut) |
| 音乐、播客与播放器 | 30 | 网易云音乐、QQ音乐、酷狗音乐、酷我音乐、汽水音乐、千千音乐、咪咕音乐、Spotify、Apple Music、YouTube Music |
| 电商、二手、外卖与本地生活 | 44 | 淘宝、天猫、京东、拼多多、闲鱼、转转、得物、唯品会、苏宁易购、当当 |
| 地图、出行、酒店与票务 | 32 | 高德地图、百度地图、腾讯地图、Google Maps、Apple Maps、HERE WeGo、Waze、OpenStreetMap、滴滴出行、曹操出行 |
| 系统、文件管理、远程控制与设备 | 46 | Windows 文件资源管理器、Windows 设置、Windows 任务管理器、Windows 记事本、Windows 计算器、Windows 截图工具、Windows 照片、Windows 媒体播放器、Windows 资源监视器、Windows 设备管理器 |
| 游戏平台、游戏库与非游戏内管理 | 25 | Steam、Epic Games Launcher、Xbox App、EA app、Ubisoft Connect、Battle.net、GOG Galaxy、itch.io、WeGame、米哈游启动器 (HoYoPlay) |
| 学习、教育、语言与在线课程 | 27 | 中国大学MOOC、学堂在线、智慧树、超星学习通、雨课堂、Coursera、edX、Udemy、Khan Academy、FutureLearn |
| 企业服务、CRM、客服、数据与营销 | 43 | Salesforce、HubSpot、Zendesk、Intercom、Freshdesk、Freshsales、Zoho CRM、Dynamics 365、ServiceNow、SAP |
| 智能家居、NAS、IoT 与设备管理 | 25 | Home Assistant、米家、Apple Home、Google Home、Amazon Alexa、Samsung SmartThings、Tuya Smart、Philips Hue、Aqara Home、华为智慧生活 |
| 金融、行情、记账与支付 | 29 | 支付宝、微信支付、云闪付、招商银行App、工商银行App、建设银行App、中国银行App、农业银行App、交通银行App、同花顺 |
| 服务器与云端工作台 | 30 | 阿里云、腾讯云、华为云、百度智能云、火山引擎、七牛云、又拍云、UCloud、AWS Management Console、Microsoft Azure Portal |
| 书籍、新闻与信息聚合 | 24 | 人民日报客户端、新华社客户端、澎湃新闻、界面新闻、财新、虎嗅、36氪、钛媒体、新浪新闻、腾讯新闻 |

证据分层（所有条目都尚未由本轮实机验收）：
- OFFICIAL_DOC: 24 条。检索到真实产品官方 API/技术文档，具体权限和动作仍待逐项核实。
- PROJECT_REFERENCE: 23 条。有对应的先前项目研究或仓库元数据线索；具体可用端仍待验证。
- TARGET_CANDIDATE: 709 条。基于实际常见软件/服务名称列入，当前未逐个核验接入行为、版本或服务存续。
- DIRECTORY_LEAD: 50 条。公开目录将此名称/服务作为入口；仅候选链接。
- GENERIC_ROUTE_REFERENCE: 10 条。仅有通用技术参考，不证明针对该软件已有实现。

软件目录是覆盖目标池，不给每个软件增加一个插件。先统一机制，再决定是否需要原生业务连接器（例如消息、网盘、正式开放平台）。冷门未安装软件不应纳入当前 UCCE 施工或声称实测。支付、交易、订单、账号设置、内容发布等独立授权，无自动付款/交易。游戏库条目仅用于库与启动器管理，不做游戏内作弊或绕过访问限制。

## 公开技术收集与原始项目总账

- [batch-04-control-methods.tsv](batch-04-control-methods.tsv)：机制族，独立后台能力假设、限制和来源。
- [batch-04-priority-repositories.tsv](batch-04-priority-repositories.tsv)：186 个新仓元数据，初期候选优先级、许可、描述、branch、归档/谱系状态；明确不选取隐蔽输入/反检测等内容作为 Atlas 主线。这里的优先级仅研究排序。
- [batch-04-search-log.tsv](batch-04-search-log.tsv)：每个 query 命中统计；raw repo 依次在 batch-04-github-discovery-01.tsv 至 05.tsv。
- [batch-04-directory-sources.tsv](batch-04-directory-sources.tsv)：目录原始 blob SHA 和抽取数；目录链接依次在 batch-04-directory-discovery-01.tsv 至 06.tsv。
- [batch-04-retry.tsv](batch-04-retry.tsv)：元数据请求失败/无响应，保留，不假装已验证。

优先留给深入阶段：腾讯 BrowserSkill、Yu-tao-Li/dsh-computer-use-win、helloHub1212/dsh-windows-mcp、nothing-to-say-oh/dsh-winbg、kezi000/dsh-plugin-win-control、rui08984-dot/dafeiyu-control、UmbraFlow、Windows Graphics Capture/Rust 相关源仓、Droidance/ShadowAuto/Operator-on-Android、Alterssss/dsh-bili-whale、腾讯 QQ 官方 bot 与微信 iLink 生态。元数据描述是公开自述，不证明底层功能真实可用或不抢焦点。

## 下一阶段明确顺序

1. 继续拓宽搜集，补充 GitHub topic、官方 SDK/API、技术主库、社区索引及未命中机制。分类后记录哪些重复查询收益下降；绝对搜尽整个互联网无法证明。
2. 按机制、上游依赖、fork/谱系去重，优先选实际有通用实现、许可证条件清楚且适合 Windows、Chrome、Android、常见国内应用的项目。目录/描述/声明不算读源码。
3. 对高价值项目读取文件树与核心源码，形成可移植模块/接口/依赖/许可证/验证清单；此阶段不追新版 Atlas。
4. 最终由接手 Agent 基于本机最新 HEAD 对照差集，尽可能吸收为 Atlas 自己配置、调度、更新、打包和操作的原生组件。只对真实可用能力做好端到端验收，不靠外部项目和插件，不重复造轮子、不破坏 UU 远程。

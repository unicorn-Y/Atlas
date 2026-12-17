# Atlas 常用软件接入路线补充（第五批）

2026-12-17。沿用第四批 816 项软件 ID，优先日常通信、视频社区、网盘、办公、浏览器、AI 对话、邮箱、开发、Windows、音乐等。只写研究资料，不改 Atlas 实现、不冻结 Atlas 当前 HEAD。

## 规模与判据

- 272 条软件×上游来源×候选路线记录，覆盖 169 项不同软件（不是 272 个不同机制，不是已支持软件）。其中 52 条关联实际源码区间、2 条关联项目文档、30 条是明确官方文档、188 条只定位源码树路径。相同路线在不同上游出现仍分开记录，便于接手时选择与谱系去重。
- 77 份源码/文档读取区间，共 10002 个返回文本行计数（包含末尾空行；不是代码行数）。40 项软件已有本批源码区间关联，不意味着整库读完或软件实测。README 和源码类别分开。
- 62 个上游仓库记录，54 个返回可用树，其余未取得树或元数据；保存 SHA、路径、许可元数据。源码区间 SHA 与树 SHA 分别保留。源树中的文件名不是动作执行证据。
- 816 项重新排序，258 个常用优先目标（按中国个人 Windows 日常使用与 Atlas 需求主观划分，非用户安装清单或市场份额），其中 125 项已附本批路线来源。剩余继续扩展，而非将候选端等同于接入。
- 所有账号功能尚未登录实测；实际后台、并发、最小化与权限分别验收。无真实软件覆盖率声明。

## 本批重要发现

| 软件 | 具体来源与结论 |
|---|---|
| QQ | tencent-connect/dsh-qqbot README，ATP qq lib.rs：官方 Bot/WebSocket 机器人消息能力；个人 QQ 完整历史/联系人不是同一接口。 |
| 微信 | ATP wechat lib.rs 明确 iLink 接入是 bot 与收到的消息记录，不提供全部历史、通讯录或群聊；corespeed SDK 有轮询、发送、事件模块；LAVARONG 提供 Windows UIA 控制已登录客户端的发信路线，后台性未证实。 |
| 抖音 | 官方 OpenAPI 支持授权内容发布；OpenCLI search 文件是网页 DOM 提取；douyin-agent feed/inbox 读当前作品、评论、下一视频、会话；Catbus 声明 Web 部分读写、PC/App planned，消息列表与历史 none。 |
| B站 | 官方开放平台有授权、稿件与直播接口；Bili-CLI 已读搜索、video 命令；OpenCLI search 和 Catbus 声明互补，后者部分评论能力有限；dsh-bili-whale README 宣称后台观看/日记/直播，需查任务执行源码。 |
| 小红书/快手 | Catbus 源码注册中两者均有部分或完整发布、读取项，但评论新增为 none，快手私信为 none；快手另有正式视频发布 API。OpenCLI 小红书搜索 DOM 片段已读。 |
| 淘宝/京东/闲鱼 | Catbus 淘宝、闲鱼商品搜索 none，但有私信或商品发布相关声明；京东搜索 full、评论 partial；OpenCLI 淘宝和京东网页搜索源码可作为互补。仅保留查询与用户授权操作，不进行自动支付。 |
| 网盘 | ATP 夸克、百度网盘平台实现；OpenList 的 quark_open/aliyundrive_open/115_open/123_open/baidu_netdisk 等 Go driver 真实源码区间可见 List/Link 等方法；rclone Google Drive/OneDrive/Dropbox backend 也读到，适合研究文件系统抽象，不能把同一产品所有 driver 都算成不同原理。 |
| AI网页 | OpenCLI 已读 ChatGPT/Gemini/Claude/DeepSeek/豆包的会话读取命令及部分历史/发送；通义千问历史亦已读。仅网页已授权会话，不等于模型 API 或能导出所有历史。 |
| 办公/笔记 | Office VBA、Graph、WPS WebOffice 官方文档；python-docx/python-pptx 文件 SDK 真实入口；Notion SDK、Obsidian 示例、思源块 API 源码；Google 服务 discovery schema 已定位。文件编辑与活动窗口操控不同。 |
| 浏览器/Windows/手机 | Tencent BrowserSkill 实际存在按 tab 的后台所有权、附着状态与串行协调代码，Chromium CDP 与 Firefox BiDi 适配；Windows UIA/Explorer Shell 是独立层；uiautomator2 文档说明 Android HTTP 自动化，不能据此称手机/Windows所有应用都不抢焦点。 |

## 文件

- [常用软件路线表](batch-05-common-app-routes.tsv)：源路径、样例 blob SHA、证据等级、上游许可元数据。
- [源码证据账本](batch-05-source-evidence.tsv)：实际读取区间与观察，包含通用机制。
- [仓库核验](batch-05-repository-inventory.tsv)：树或失败状态。
- [816 项研究队列](batch-05-priority-queue.tsv)：沿原 ID 排序，不覆盖第四批目录。

## 下一轮

优先补足 P0 中零来源的目标（例如 TIM、腾讯会议、QQ邮箱/网易邮箱、WPS 桌面、腾讯文档、剪映、各国内播放器、浏览器、常用 Windows 客户端），然后对有源码路径但尚未读到操作实现的目录进行逐文件核验。使用稳定开放接口优先，UI/浏览器/移动端共用机制按需要补充。禁止以产品数量代替覆盖率。后续由实现 Agent 对照 Atlas 最新代码、许可证和真实设备决定吸收、重写或保留通用路由。历史研究批次有重叠，本批计数不机械加到旧源码总数。

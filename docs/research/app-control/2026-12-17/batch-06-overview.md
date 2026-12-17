# 第六批 — 常用软件缺口补齐

继续第五批，不读取/修改 Atlas 当前实现。原816个ID不改，针对最常用目标补原生接口、文件格式、桌面命令行、媒体和办公等。

本批 64 条记录，涉及 46 个软件，其中 33 个是第五批没有来源记录的目标；两批并集 202/816 个软件出现至少一条研究来源，包含未确认的线索。258个常用优先目标中 150 个有至少一条本两批记录。33 个读取区间、5843 返回文本行；另有 web 文档检索/阅读结果。证据明细 {"SOURCE_INTERVAL":22,"DOC_INTERVAL":12,"OFFICIAL_DOC":19,"OFFICIAL_PRODUCT_LEAD":2,"VENDOR_DOC":3,"THIRD_PARTY_DOC":3,"PROJECT_DOC":1,"TARGET_LEAD":1,"HISTORICAL_LEAD":1}。源码路径及 SHA 保留；部分项目树未取得，仍独立读取 README；不等于验收。

**重要技术**
- 剪映/CapCut：pyJianYingDraft ScriptFile 的轨道、片段、模板与序列化提供文件级编辑候选。Windows 自动导出另有 UI 控制器，必须实际确认版本和焦点；国际版草稿不同。
- Everything：官方 ES 是 IPC CLI，不必通过图形鼠标来搜文件。7-Zip、WinRAR、WinSCP 有命令行路线。VLC 播放和播放列表 CLI 真实文件。OBS WebSocket 请求处理器是本地服务式接口参考，不要求现在为冷门软件写新插件。
- WPS：正式桌面 JS API/COM 加载项与 WebOffice 在线编辑是两类；腾讯文档官方产品页声明企业 API，但未读具体接口。Office COM 的 Word/Excel 示例已读，独立于文件 SDK。
- QQ邮箱/163邮箱：第三方设备厂商文档确认 IMAP/SMTP 支持；CPython 通用协议库实际读取；邮箱客户端与个人 QQ/微信不同。126 仍是第三方文档来源。腾讯会议有明确创建会议官方 API，TIM 专用接口仍未找到。
- Photoshop/Premiere：原厂 UXP/DOM 文档与文档仓库，版本差异与扩展环境要确认。
- Firefox：原厂远程协议文档指出当前为 WebDriver BiDi，旧 CDP 支持已结束；不要硬把 Chromium 的 CDP 套到 Firefox。
- Codex：app-server 协议和 exec CLI 源码/文档区间；Claude Code/Hermes/OpenClaw/OpenCode/VS Code 仅 README 证据，不代表全量原生控制或最新 Atlas 差集。
- Apple Music、YouTube Music、Deezer、Tidal：仅取得 provider 初始化/部分模块，不宣称播放等动作完整，不研究绕过 DRM。Spotify 正式 API 与 SDK 已读。知乎官方数据开放平台为新增正式接口线索。

[路线与文档表](batch-06-common-app-gap-fill.tsv)；[源码区间](batch-06-source-evidence.tsv)；[仓库记录](batch-06-repository-inventory.tsv)。

后续依照用户日常软件继续补齐 P0，先核专用与通用机制，再确定是否需要原生业务能力。当前无实机验证。不同批次存在复查与重叠，不能机械加到历史总仓数或代码总行数。

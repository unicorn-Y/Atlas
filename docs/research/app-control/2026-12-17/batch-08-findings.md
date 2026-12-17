# 第8批｜常用缺口复查与跨类别扩展（2026-12-17）

## 本批完成

基于第7批冻结结果：816 个候选、288 个已定位具体接入来源；258 个 P0 中 236 个已有来源、22 个待补。本轮逐项查询这22个 P0，再扩展135个尚无具体来源的非P0软件。没有改变 Atlas 业务源码，也没有运行第三方上传器、连接远端或在真实账户进行读写。

| 指标 | 第7批 | 第8批新增 | 累计 |
|---|---:|---:|---:|
| 候选软件 | 816 | 0 | 816 |
| 具体接入来源 | 288 | 125 | 413/816 (50.6%) |
| 常用 P0 具体来源 | 236 | 12 | 248/258 (96.1%) |
| 常用 P0 未定位具体来源 | 22 | -12 | 10 |
| 非P0 尚无具体来源 | 506 | -113 | 393 |

本轮实际开展 183 条查询，覆盖 157 个独立候选。147 条归纳记录（DIRECT 125、ADJACENT 11、LEAD 11）；另有 11 个软件检索后未找到可用的具体来源。DIRECT 的统计是**明确业务功能的文献/项目来源覆盖**，含有限功能、第三方说明、启动层、历史接口等；不是当前运行率、全功能实现率或无焦点后台控制率。保留上一批证据口径，不重复累计同一软件。

GitHub 唯一文件读取成功 33 个，合计 5574 行读取区间：9 源码、1 schema、23 文档；另 5 个指定路径读取失败，未计入成功。读取根许可证文件头 21 个，11 个仓未取到，不能据此认定无许可。文件表保留 blob SHA 和行区间；分支链接可能变化，非固定 commit URL。

## 对 Atlas 原生吸收最有价值的新增路径

- **远控入口**：网易 UU 远程团队的 `uuyc-team/uuremote-integration-guide`（README 与 MIT 许可头实读）给出 Android/iOS 4.42.0+ 调用端到 Windows/macOS 被控端的授权绑定及发起远控协议，支持全屏/画中画。不属于 Windows 原生调用端协议、无焦点窗口控制协议，也不能替代 UCCE。ToDesk 提供官方命令行调用说明，限定授权/已解锁设备；Atlas 适合做连接生命周期命令映射，而非保存明文凭据。
- **浏览器扩展与本地应用通道**：`doxxx/fdm-bridge` README 和 Rust main.rs 实读，体现浏览器 Native Messaging 与本地主机字节流桥接思路。其项目环境是 Linux Flatpak；Windows 的实际 FDM 消息结构与宿主注册机制需另核。可抽象 NativeMessagingTransport，而不是直接搬其 Linux 桥。
- **本地软件启动能力**：`startuga/game-manager` 项目文档说明 Rust/Win32 扫描安装游戏并启动（Xbox、EA 等），配合 WeGame 启动器文档；只验证来源，不证明商店、账号与全量客户端会话控制。后续提取 provider discovery、launch intent 和启动状态。
- **社交及创作者后台**：腾讯视频 Playwright 发布项目列出上传器路径，企鹅号 CDP 独立浏览器流程、CSDN 发布项目、百家号历史 SDK 及西瓜视频正式创作者接口。共用的网页动作应进入 BrowserActionRunner、权限化账号会话与结果状态检查，不给每个平台创建独立全套浏览器。不包含批量骚扰与访问限制规避。
- **AI 云端会话与工作流**：文心历史对话导出扩展、Perplexity/Copilot 导出扩展、海螺网页生成队列项目；M365 Copilot 与消费者 Copilot 分开。海螺项目文档表明使用已登录 Firefox，未定位驱动源码。Roo/Continue/GitHub Copilot CLI、Jan 本地 HTTP、AnythingLLM/Flowise/Langflow/RAGFlow 独立服务. 可以吸收 headless Agent runner、job/event、稳定 API 适配模式，但不能把模型推理接口当作读取原始云端聊天记录。
- **本机与自托管服务**：LocalSend REST、Kodi JSON-RPC、Calibre CLI、Immich/PhotoPrism API、Anytype Local API、PDF-XChange/Foxit 命令行。优先统一协议传输、文件/媒体语义和对象模型，而不是围绕鼠标宏重复造轮子。
- **内容与任务管理**：WordPress/Blogger/Ghost、Miro/Lucid、FlowUs/有道/Heptabase/Readwise、Linear/ClickUp/Asana/TAPD/禅道等正式授权 API/CLI/MCP。保留角色、账号范围、调用端与宿主插件限制。

## 未解决的 P0（10 项）

1. TIM
2. 讯飞星火
3. 360安全浏览器
4. 汽水音乐
5. Windows 计算器
6. Windows 媒体播放器
7. 雨课堂
8. Duolingo
9. 腾讯新闻
10. 网易新闻

其中星火只有脚本列表线索；TIM 的通用 UIA 资料并不证明 TIM 特定后台接口；360 的 Chrome CDP 技能不是 360 浏览器自身能力证据；媒体播放器/汽水需确认真实 GSMTC session；新闻客户端与创作者平台/公司新闻 RSS 区别；Duolingo Test 数据帮助和学习端区别。待下一轮检索或真实软件验证。未找到的来源不会被填成支持。

## 下一批续点

1. 延续 816 项去重 ID，按 `batch-08-coverage-queue.tsv` 优先补上述 P0 10 项及非 P0 的 393 个来源缺口；再深化已定位软件的具体动作、端与底层路由。
2. 优先读腾讯视频上传器的实际实现、FDM Native Messaging 消息契约、Rust 游戏发现/启动代码、YY 弹幕模块与可稳定使用的公开协议；只吸收可移植的合法机制，不自动复制未核许可源码。
3. 分类统一传输：HTTP/OAuth、CLI 子进程、WebSocket/JSON-RPC、Native Messaging、文件格式、系统 URI、MCP、UIA/可视兜底。第三方项目仅作为研究证据；最终 Atlas 使用原生接口、自己的实现与统一能力模型。
4. 从文档覆盖进入实机验收时，记录具体软件/版本、授权账户、操作成功、并发时主桌面是否被打扰；本次全部尚未实机。

## 文件索引

- `batch-08-new-routes.tsv`：本批147条接入/关联/线索记录。
- `batch-08-source-evidence.tsv`：源码、schema、文档及读取失败路径。
- `batch-08-license-evidence.tsv`：根许可文件初读。
- `batch-08-search-log.tsv`：183条真实查询与命中索引（不代表可用）。
- `batch-08-coverage-queue.tsv`：816项全集断点，下一批直接按状态取任务。

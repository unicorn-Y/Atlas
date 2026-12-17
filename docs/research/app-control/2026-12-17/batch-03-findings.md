# Atlas 原生吸收研究 — 第三批（2026-12-17）

## 目标改为源码吸收，而不是外挂

用户明确要求：后续让 Agent 将可用机制做成 Atlas 自有功能，而不是依赖 DSH、大肥鱼插件、第三方 MCP 服务或要求用户自己安装、配置和启动这些来源项目。此次只新增研究文件，不改业务代码。保留 UCCE/Atlas 既有对外工具数量和真正已有的内部实现，不能把一堆单应用适配器堆到 router，也不能重新发明 Atlas 已实现的队列、存储、调度、浏览器桥接等。允许必要的通用库、操作系统 API 和随 Atlas 安装包交付的自有 native helper/worker；目标软件与其受支持账号仍是必要外部对象。原生集成不等于必须把所有 Python、TS、Rust、C# 源码塞进同一个进程。对第三方源码保留许可证/NOTICE 与来源；没有明确授权的实现只能参考行为独立实现，不复制代码、角色、提示词、品牌图像、动画。

## 研究范围与账本

- 第1、2批 93 条候选记录保持不变，本轮不把深入的同项目重新算成新项目。
- 13 个上游项目 + Atlas，共 14 个递归文件树，均未报告截断；完成 128 个源码/文档/报告区间读取，124 个不同文件，17,015 行返回内容（包含空行）。其中 Atlas 26 个文件、3,938 行；上游 102 次区间读取、98 个文件、13,077 行。第1次读取 Atlas weixin_adapter.py 失败，在第二组成功，不计入成功两次。
- 当前 Atlas GitHub main 树响应 SHA：99ca8fe1efe9cd08f1768ec7baca88e3a1bfa20d（取树时的返回标识；本机尚未 push 的 UCCE 或其他工作不在此快照中）。
- [源码证据](batch-03-source-evidence.tsv) 逐区间记录路径、行号、blob SHA（内容身份）、可读来源链接及观察；[仓库盘点](batch-03-repository-inventory.tsv) 保留 branch、树响应 SHA、文件数、许可信息；[原生吸收矩阵](batch-03-native-absorption-matrix.tsv) 列出 32 个能力工作项、已有 Atlas 锚点、上游证据 ID、接入方式、验收，不等于已确定 32 个缺失功能。
- 所有结论为静态源码和文档研究；上游自报结果不当作 Atlas 实机证据；没有登录社交账号、发消息或改变用户桌面；未进行第三方代码移植。

## 1. 原生吸收优先级：已经不适合重复造轮子

Atlas 已有 ChannelAdapter/MessageEvent/SendResult（contract.py）；SQLite ingress（持久去重）、delivery（发送不确定态）、burst_control（合并突发文本、命令屏障和 stop owner）、routing、topic_history；且 scheduler 支持 cron/interval/once/event，workflow journal 已实现 SQLite DAG 快照与恢复。CapabilityBus、模型服务、MemoryOS 集成、原生 CUA 和 browserCdpBridge 应当继续做唯一基础。源仓还存在完整 DSH 对标审计脚本和 2026-11-15 的历史报告；该报告不覆盖本次所有生态插件，更不能把旧数字当现在实机覆盖率。

最明确的现有接缝：个人微信 wechat_personal.py 的 resolve_ilink_transport 明确要求注入配置/工厂/环境，没有时返回 unavailable/stub；而 weixin_qq/weixin_adapter.py 是公众号/客服接口，qqbot_adapter.py 是官方 QQ bot，均不能说明个人微信或个人 QQ 一切已可用。xmanrui/dsh-im 的生产装配、iLink API/runtime/bridge、回执规划、supervisor 是有实际实现的参考。Agent 应在现有个人微信契约内补合法可用的原生传输，先确认本机有无其已完成的实现，并按照实际账号授权与平台能力测试；不同时创建新 IM 网关。官方 bot、个人客户端是两种明确目标。

## 2. 大肥鱼不是一个神秘的 Windows 后台协议

aureth-labs/dsh-aurabot 的机制是真实 channel transport、persona 与 room/session binding，叠加自主行为模块（observe/plan/exec/feedback）、安静时段/预算、工具轮次和 B站业务 service。AgelessGlitch/feiyu 的 daily.mjs 则是按天收集候选、观察内容详情与字幕、模型评分或总结、写日记、草拟动态，并把实际动作记账，也存在自动互动及播放心跳路线。对 Atlas 有价值的是内容发现、真实媒体理解、计划执行、记录反馈和草稿/发布，不是模拟观看、刷量或反平台限制。该项目的微信记忆脚本读取 DSH 会话归档，不能据此推断它能直接控制个人微信。

yuna78/dsh-plugin-yushe 将工具入口、模型自身任务范围、能力声明和草稿发送描述集中在 registry，life-engine 将时间与状态规则与 LLM 表达解耦。YKY0521/dsh-yangyu 体现角色与 IM 会话绑定、连接 generation 和归属分离。Atlas 应以现有 agent 身份、会话、模型选择和 MemoryOS 为源，不照搬鱼的角色、人设、图像或另一套记忆库。

Britneycode/dsh-fish-soul 的离线 outbox、会话健康、抽帧、任务时间与陈旧能力陈述很有参考价值；但本轮树中未发现其根许可证，仅有 vendored 抖音桥许可证，不能把整个项目视为可复制源码。独立实现这些机制，并核对 Atlas 已有能力。luckui/dsh-livestream 根 LICENSE 明确代码 MIT，动画另许可；只考虑事件流、注意力和背压结构，不导入其角色资产。

## 3. 真正通用无焦点 Windows 路线的进一步结论

- Backdesk 的 PostedInput 明确目标窗口 posted messages；UiaTree 采用 FlaUI UIA3；WinSession 用 CreateDesktop/worker/Job object。其 Capturer 是 PrintWindow(full/0) + BitBlt，黑帧/最小化/hung 有明确失败，不能宣传它提供 WGC 或对所有软件均可靠。
- 修正第二批过于概括的观察：最新 VisibleInputGuard/ActionRunner 对用户正在操作的目标有等待和隔离检查；不是所有前景窗口都一律拒绝。Atlas 用户严格不打扰要求更高，必须对动作实际焦点/光标变化作实机判定。
- Trope CUA 的 WgcCaptureSeam 17 行，只有 OS 支持检测和提示，实际 WindowCapture 使用 GDI；不是现成的 WGC 生产捕获后端。ClickTool 的 allow_transient_foreground 当前默认 true，窗口消息模块确有 transient foreground/SendInput 备用路径。其 NoRegressionGuard 检测并可能恢复前台窗口/光标/Z-order；恢复不等价于没抢过。不能照抄默认值到严格后台模式。其 CDP title 匹配可用于诊断但不应用作唯一目标身份。
- ChildSessionBroker 实际包含 WTS child-session 相关原语，不能从单个文件证明未来 child session 在 UU 环境无干扰。保持用户已有硬红线，主线继续使用不切换登录会话的方案。
- Atlas 已有 FrameRegistry（窗口几何、失效坐标检查）、coordinates（DPI/DIP/负坐标）、leases（引用/幂等释放）、action_strategy（a11y/event），不要重建。落地前要基于本机最新 UCCE 路由差集，保留已具备底层能力。

## 4. 浏览器真正独立并行

anomalyco/browse 的 target-registry、visibility 和 client-pool 体现具体 CDP target ownership、client/session 映射和拦截所有权；tab-activity 根据使用者释放；session-manager 管理执行生命周期、接收工作和人工 handoff。这些机制应移入 Atlas 自己的 BrowserHost/CDP 桥和原生 Chrome 控制，不需要用户运行 browse MCP。Atlas 目前读取到的 browserCdpBridge.ts 是自身 Electron WebContents debugger 目标；独立原生 Chrome 多 profile 的访问、会话租约和人工交接须结合本地最新控制中心验证。目标 ID 优先而非窗口标题猜测。

## 5. 媒体理解/生产与实时事件

抖音工具项目的 video-understanding-lab 有只读 CDP 采集实验、时间戳 ASR 和证据引用校验，明确未保证完整语义理解。Fish-soul 的 FFmpeg 抽帧提供输入样本，不代表理解完整视频。Bili-workbench 的 taskstore/production/jobstore/worker/judge 提供长任务、分段生成、恢复和人工审核结构，但 Atlas 已有 workflow journal/scheduler 与媒体 provider；要导入不足项而非再建立外置任务系统。直播项目有 LiveSource/Hub/Attention 的事件源、流式注意力及批量更新设计，可以与 existing channel ingress/burst control 共用。

## 6. Agent 施工交接标准

1. 先以本机最新 git HEAD 和真实运行版为准；将 native-absorption-matrix 的每项标成 PRESENT / PARTIAL / MISSING / UNSUPPORTED / REFERENCE-ONLY，附源码路径和具体符号，已有功能不重写。
2. 源项目取精确 blob/commit 后按许可证决定移植或参考重写。跨语言底层可做随 Atlas 编译安装的 helper，由 Atlas 生命周期、配置、日志、IPC 和状态统一管理。不依赖独立安装的来源项目或外部 MCP daemon。保留必要通用库及第三方 notice。
3. 完成统一 capability descriptor、连接器和现有业务功能差集、定向输入/捕获、CDP target ownership、账号及真实媒体理解，按已授权的常用真实应用验收。先可读/可观察，再写入、回执确认；允许外部软件不支持的能力准确返回 unsupported。
4. 不加重复 registry、消息库、cron、角色记忆库和 router；不为本机没有安装的冷门软件开发；不要把窄平台动作写入 UCCE 通用路由。保留用户主桌面与 UU，未经明确本地模式切换不启动会影响远程的完整 child session。
5. 运行验证：新机器只安装 Atlas 和目标应用，通过 Atlas 原生界面配置/授权、操作、并行执行、人工接管、停止与重启恢复。即使关掉第三方来源项目的后台进程，已吸收能力仍通过 Atlas 自身 runtime 工作。真实软件实机证据优先；mock 仅供局部协议单测。
6. 此文件仅研究交接，不授权直接重构或把源码不经差集全量复制。

下一批：优先核对 Windows 实现（WGC/DXGI 已有具体代码的上游和本机 UCCE）、大肥鱼机器人事件与模型自主计划完整执行链、实际浏览器/平台能力矩阵，以及与 Atlas 本机最新版的差集；不围绕插件界面或品牌做复刻。

## 后续方向更正

用户随后强调 Atlas 本地源码变化非常快。第三批的 Atlas 源码对照仅作为历史证据，不作为当前缺口或施工范围的裁定。后续先广泛且去重收集外部项目与技术路线，不再追踪 Atlas 当前代码；收集阶段收敛后，再深入源码，最终由接手 Agent 基于本机最新 HEAD 复核差集并原生吸收。

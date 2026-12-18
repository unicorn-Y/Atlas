# C｜中文、混合感知和客户端

本轮八个选槽共十三仓；每个子仓分别锁版本、许可和证据，不把一个选槽的成功分给另一个。手机和模拟器均未运行。[行级证据](evidence-22.tsv)。

|选槽|决策|失败时怎么做|
|---|---|---|
|C1 Mobilerun / Portal|从 Portal 的 AccessibilityRootResolver 分别取活跃根/窗口根；根可能为空。InputConnectionTextEditor 区分 Verified、AcceptedUnverified 和 CommitOutcomeUnknown；Typist 对敏感输入拒绝，Android 13+ 非敏感当前输入连接有 commitText 路径。CLI tap 的完成消息没有业务读回。Portal 是 AGPL 而宿主 MIT，优先由机主独立安装，勿直接复制进闭源产品。|普通编辑框校对包、窗口、焦点、全文或目标片段，粘贴板见证值不变。读不到内容，只报未核验；不允许剪贴板兜底。独立安装并非自动解除许可义务。|
|C2 Midscene|结构树欠缺（自绘视频按钮、小程序）时，限已证明属于授权窗口的图像定位。缓存只供提出候选，matchCache 与 markLocateCacheStale 对应命中和失效。|每次动作前在当帧重新匹配；主题、旋转、页面或目标变化清缓存。无法独立验收则只能观察。|
|C3 Phone-MCP|锁定版 0.19.0 文档列 66，生成器核目录数量及唯一性。会话/媒体和通知分别需要权限，四会话是软件上限而非四显示或四账户。|不借云中继，不开放通知或媒体库；单会话也不能保证身份一致。|
|C4 三个 MCP|mobile-mcp 有不同设备后端，保留显式目标参数的设计，不假定默认是 scrcpy。EF 的前台解析适合取包及 Activity，无法辨别时返回空；droid-agent 的设备状态解析不够证明面板真关。|禁止“第一台设备”、全局位置、打开云设备等隐式回落。看到同名画面还须核窗口实例。|
|C5 uiautomator2|只读备用树。当前代码有 IME 文本路径，但 jsonrpc_call 遇错可重启并重放；不把历史 atx-agent 拓扑作为此版本先决条件。|不让此重试写入，也不承诺 Android 15 稳定或固定毫秒数。树速度需与已知页面比对，记录节点数、截断、P95。|
|C6 两种虚拟显示|JMINN0 创建后读取逻辑显示 ID，不证明 app 就在其上；agent-vscreen 已有旋转、输入点和帧矩形之间的变换。|初期只主显示。若选一个虚屏，先用双哨兵排除串屏；主屏出现输入法、通知、覆盖，立刻停。不将物理熄屏等同锁屏可控。|
|C7 两种 Harness|ZSeven 是 DSH 宿主插件，不是即插即用的通用 MCP 服务器；另一项目是带无障碍服务的手机端 App。先在支持 MCP 的客户端按四工具协商；DSH 若仅有插件扩展，薄层只转四工具，不移植整个宿主。|须真实 tools/list→observe→propose→cancel 演练才列兼容；Gemini、DeepSeek、Claude、Codex、Atlas 均未联调。|
|C8 MaaFramework|模板匹配与流程 next/on_error 可在固定、无敏感内容的页面少调用模型；对频繁变化的商业 App 不做全程脚本。|纳入本地候选排序，超时回读而非盲点。OCR 或像素差不是订单、消息等业务成功。|

补充发现：Portal 同一版本已有 skydive/Typist.kt 与 Signaling.kt，后者使用 WebRTC 会话。**存在同名模块不等于兼容 Freefall WS，也不代表可换任意模型。** 无需复刻已有文本编辑器，但其权限、发布许可、能否单独启用和端到端输入仍是上线门槛。

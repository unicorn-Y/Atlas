# B｜选 Freefall 的 Brain，不搬桌面壳

**选择理由：手机和推理之间已有可读的媒体、命令、确认、拒绝协议；但平台枚举没有 Android。** 这比把桌面截屏当作手机后端更好拆。不伪报 Win/mac，不把 dry-run 当成机主确认。九仓源码版本、路径、许可证见[矩阵](../reuse-matrix-22.tsv)和[证据](evidence-22.tsv)。

|候选|现成部分|为何不整套搬|
|---|---|---|
|Freefall|Swift 壳⇄本机 WebSocket⇄Python Brain；短指令可命中 instant 而不走 planner，其余走 provider planner/可选 decider；仍要过权限门。已有九个 MCP 接口，不是本报告的四工具。|现有协议要 JPEG，不接 scrcpy H.264；平台 schema、配置、安全规则和桌面快捷键都须显式替换；双 Esc 是桌面急停，安卓另需机主本地停止。|
|OpenSky|capture.js 的 createScreen 与 platformAccess 分开，确定性动词、Google/Codex/本地 Ollama 已有路径。|Win/Mac/Linux 分支不是 Android；替换捕获与执行两端后还要重新划分授权。|
|Spacedive|Gemini Live 的音频与 JPEG 发送；Mac Screen 与 AX/OCR 提取。|需转码并替换元素来源，又绑定单条模型路线。最小版不收音。|
|Localdive|本地差分、静帧等待、离线模型可选。|wait_until_still 与页面变化不能证明目标值。保留备选，不堆第二个 Brain。|
|三个近邻|Anil 的 Quartz 变换与 Freefall 重叠；ThinkFlowLab 的 Shot/FrameSource 与仲裁可借；DeskDive 的 Driver 边界清楚。|前者属 fork，后者会多引一套桌面 Rust；DeskDive 许可是 MIT OR Apache-2.0。|
|两个 Python 桥|ddlx 可借 PyAV 初始化，不重写解码器；附带服务器标 3.3.4，但不是 wire 互换证明。leng-yue 固定部署 2.4，回调给 BGR24。|绝不能只看主版本拼接协议；同一台设备不并开不同版本服务。|

改动最小面：扩充 freefall-protocol.v1.json 的平台声明及 platforms.py，限制 Android profile 的动词；发送头、JPEG、结构化元信息与命令回执沿用。拟新增桥的四个职责为 session/frames/actions/receipts，不声称仓内已有。ROI 必须在出机前被证明属于同一授权窗口；无法证明时只给本地预览或语义。完整交接见[协议](../skydive-android-bridge-spec.md)。

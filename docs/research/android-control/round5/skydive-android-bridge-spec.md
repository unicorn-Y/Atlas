# Android Bridge 与外部四工具（提案，未实现）

**两层协议不要混写。** Freefall v1 内层介质由[原始 schema](https://github.com/walidboulanouar/freefall/blob/67d375713405aab12cea4bc5eadab121d822af71/protocol/freefall-protocol.v1.json)定义；Android 授权和 MCP 四工具是本设计，不是上游已有字段。

**内层**：一会话一本机 WS /v1/session。Envelope={type,id,session?,ts,data}；session.create→session.created。二进制视频 kind=1，13 字节大端头（uint8 kind、float64 timestamp、uint32 seq）+ JPEG；之后 media.frame.meta 同 seq 配对 width/height/display/scale 及可选 region/windows/changed_rect/captured。孤帧、错配、旧帧不进入决策。kind 2/3 音频不在最小 profile。H.264 不能裸发。可选 ax.elements/ax.result。computer.commands.cmds 含 cmd_id,line,target?,frame_seq?,element?,mode?；只映射明确允许的语义动词，不执行通用命令字符串。computer.command.results 报 cmd_id,ok,at,error?,observed?；也可 computer.input.nack。confirm.request/confirm.reply 以 confirm_id 配对；超时拒绝，绝不默认允许。上游无 Android 平台枚举；扩充 schema、platforms.py、session 能力与安全规则；桌面快捷键一律不继承。

**外层**（MCP 客户端经本地受限传输，模型不接触手机服务、凭据、真实设备标识）：

|工具|输入 → 输出|不变量|
|---|---|---|
|phone.observe|已选设备别名、displayId/windowId/package、epoch，可选 opId、字段白名单 → observationId、采集序号/时钟、界面身份、允许的语义值或 blocked|不读通知/个人内容；无法证明帧范围/排除覆盖，不采给模型。|
|phone.propose|observationId、同一 target/epoch、frameSeq、谓词 expect 与有限动作（普通草稿字段替换、无副作用导航）→ planId、摘要、过期时间、风险决定|禁止任意 shell、URI、反射等；敏感动作永久 deny，无“确认即可解锁”。|
|phone.act|planId、approvalRef、opId → dispatched / rejected / outcome_unknown|本机机主界面独占签发；批准绑定 target/epoch、参数摘要、到期，原子消费 opId 与批准。派发不等于成功。|
|phone.cancel|session/planId、epoch → revoked（已派发则 unknown 待读）|本地急停不依赖 Brain/网络；暂停、清队列、阻断新写、释放给机主；不能撤回已发生行为。|

动作之前两次核实目标（提案与下发），不允许以新窗口替代。动作之后用新 observe 核对**采集时刻**晚于派发、同目标、业务值等于 expect；不同进程时钟须先建立可证顺序/屏障。只看到页面变了不算 verified。未知结果绝不补发。人工操作、重连、旋转、IME/裁剪、授权改变均撤代际；人的意图优先，不追赶输入，不模拟人规避识别。独立显示/窗口身份不明时停，不把裁过的全屏当单应用授权。

**坐标**：维护帧 seq 对应的 T（逻辑显示像素→当时旋转→裁剪矩形→缩放/补边→JPEG）。从模型点用同帧 T⁻¹ 还原；黑边、内容外或其他窗口直接拒绝。帧差可用 ChangeGate，默认阈值/心跳只作为起点；动作后、窗口变化、小弹窗强制关键帧并重新查树。连续视频留本地，只发合规且变化的帧；云处理每会话单独明示同意，默认不外发、不存画面、不录音。

**设计预算，非实测**：USB P95 采集解码≤60 ms、裁剪差分 JPEG≤25 ms、单帧替换队列及本机 WS≤15 ms；三项分别测，端到端另测≤100 ms目标，不把分位数直接相加作证。决策耗时、人工等待、派发到核验分别计时。独立本地急停至不再派发目标≤100 ms。无线另列，不混合统计。

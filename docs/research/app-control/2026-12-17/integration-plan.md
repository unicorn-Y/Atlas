# Atlas 接入研究路线（候选，待实际源码对比）

## 目标

让 Agent 在用户授权范围内通过统一能力接口处理已安装的日常软件和账号服务，优先后台、不抢主桌面输入；同时保留通用 GUI 操控和实时预览/人工接管。保持现有 UCCE 对外工具边界，避免把每种软件的几十条独立命令暴露给模型或硬塞进核心路由。当前文档只提出方向，不变更现有运行时。

## 分层与复用

| 层 | 优先来源 | 具体应研究的机制 | 验收/限制 |
|---|---|---|---|
| 统一能力登记 | Catbus, ATP, OpenCLI | 平台、端、能力、支持状态、参数/结果 schema、动态加载 | 有功能声明还必须验证 handler 和真实执行 |
| 官方/专用应用接口 | bili-cli, Tulpa, NapCat, SnowLuma, AstrBot, OpenList | 用户授权、统一消息和文件/内容操作、独立账号上下文 | 只调用授权能力；读写和通用后台覆盖率分开 |
| 浏览器接口与学习 | OpenCLI, Browserbase Skills, RAE, ApiTap | 站点主动工具、结构化浏览、可验证流程/调用定义 | 不能对未授权业务或登录验证强行调用；必要时手动确认 |
| 桌面结构化与后台 GUI | agent-desktop, Trope CUA, OpenDesk | 结构化 ref、无焦点路由、窗口绑定和确认、重复任务编译 | 主桌面和远程会话不被扰动；不能做无条件支持承诺 |
| Android 后台 | Agent-VScreen, PUA Android, Mika, MobileRun | 虚拟屏、设备身份、屏幕/语义/输入协同与交还控制 | 按真实设备、系统和 App 验证；不等同 Windows |
| 经验复用与工具发现 | MacroCLI, OpenDesk, Workflow Use, MCP Gateway Registry, mcpc | 按需检索工具、确定性回放、执行结果、失效/回退 | 仅在已通过真实效果验证后标记可复用 |

## 建议的能力登记字段

不要求增加现有 UCCE 对外工具数，以下仅为内部能力清单候选字段：
- capability_id / application / target_kind / operation
- provider_id / backend_type / availability (implemented, partial, planned, unsupported)
- input_schema / result_schema / authorization / requires_foreground
- provenance (repository, commit, path, license), live_evidence_id
- last_verified, version_constraints, observed_limitations

在已有 Atlas 模块中寻找等价机制；若有，扩充已有表/注册，不重新造路由。API/CLI/协议提供方不与 GUI 接管路径冲突。不要以搜到一个冷门软件等同于必须开发一个适配器。

## 研究队列

- R1：Catbus — 补齐词表、平台能力矩阵、dispatch、web/app/pc 实际实现，抽查主要实际使用平台；与 OpenCLI、ATP 去重对比。
- R2：ATP — 查看 atp-core 的公共 trait、命令分派与 MCP，夸克/QQ/微信/B站/抖音各选读写操作；确认依赖与实际限制。
- R3：OpenCLI — 分析浏览器桥、适配器加载/发现、生成与验证，查 Atlas 已有浏览器桥和工具注册路径；只保留真正差异。
- R4：授权接口的能力学习 — Browserbase、RAE、ApiTap、WebMCP、Unbrowse；验证公开 API/自有测试站，区分文档推断与实际执行；不要试图规避平台访问限制。
- R5：MacroCLI / OpenDesk / Workflow Use — 追踪操作记录到可复用能力、失效恢复、成功后置条件；与 Atlas skills、automation、UCCE 对比。
- R6：agent-desktop / Trope CUA / PUA Android / Agent-VScreen；验证原生隔离、Windows焦点、实时预览与人工接管，明确各机制差异；传统 UIA/ADB 只标复用，不标新突破。
- R7：通信/内容/网盘 provider — 以本机已有 QQ、微信、常用浏览器、夸克等真实需求为准，先核现有 Atlas channels/工具缺口；对照成熟专用接口，而非新增一堆冷门适配器。
- R8：许可与来源 — 固定来源 commit/blob；MIT/Apache 保留声明、GPL/AGPL遵循相应义务；依赖处置按每仓实际许可，不能把开源 SDK 当服务端已开源。
- R9：接入前验收 — 分类为“已有 Atlas 对应实现/确有差异/待证据/不适用”，输出实机验证矩阵，不写假覆盖率。

## 实机验收口径

至少记录 target（真实软件及版本）、输入动作、前后状态证据、操作是否完成、是否抢焦点/鼠标、错误/回退表现。浏览器、直接协议、GUI、Android 不彼此替代验收；仅目录/静态源码/单元测试不算实机通过。需要账号时使用用户已授权的测试账号，在发送、发布、交易或不可逆操作前由用户明确授权；遇验证不自动绕过。保持主桌面远程连接，不强制切换 Windows 登录会话。仅文档归档不需运行产品测试。

## 后续记录规则

沿用本目录的字段与证据分级；新批次跟进已有 ID，记录新路径和 blob SHA，避免仓库重名/fork/子模块重复统计。数量使用真实读取/验证记录，不将候选数、README 声明的能力数和真实可用数相加。新增候选可按日期存研究目录，最终汇总进入同一去重账本。

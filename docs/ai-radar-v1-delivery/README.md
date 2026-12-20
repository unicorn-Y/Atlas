# Atlas 情报雷达 v1（可导入的独立分支候选）
基线：`77d6067730500ba73c1294fcf94d70415f396174`。目标分支：`feat/ai-radar-v1`。机主已授权无合规直推通道时通过私有 ZIP 交付。包含保留提交身份的 Git bundle、同树等价补丁、五份交付文档、离线导入指引和 SHA-256 清单。这不是 GitHub 已发布或后端全量通过的声明。

## 从哪里看
页面组件 `RadarPage` 提供聚合时间轴和分平台看板；顶部简报切换 2h / 24h，原文只允许 HTTP(S) 的无用户信息链接。可在源与规则中配置公开订阅、Telegram 频道及规则预览。点「收入记忆」才把选中条目的标题、来源和可选备注写入既有 Cortex 档案接口；不可用时保留本地星标，不自动同步原始情报。没有通知推送。
**宿主入口**：侧栏「情报雷达」，或在首页输入框输入 `/radar` 并回车。基线没有任务书所指的 AppContent.tsx；机主批准改为实际 App.tsx 的三处注册（懒加载导入、命令列表、视图分支），没有其他宿主逻辑改动。真实 App/Sidebar/Composer 的隔离 DOM 验证已通过；未冒称 Windows/Electron 硬件实测。

## 来源与限制
| 默认来源 | 方式 |
|---|---|
| HN | Algolia 时间流，AI/LLM/agent 去重合并 |
| GitHub | 官方近期仓库搜索，匿名低频或服务端授权 |
| HF Papers、HF Models、arXiv | Daily Papers、热门模型、AI/CL/LG 时间流 |
| Telegram | 无需登录的公开频道预览；不访问私聊或邀请链接 |
| RSS / Atom / JSON Feed | OpenAI、Anthropic（RSSHub）、DeepMind、Simon Willison、机器之心（Google 新闻索引）、量子位、V2EX、36氪；可新增公开 HTTPS 路由 |
| X Latest（默认关） | 官方 v2 最新关键词/List 或用户授权公开 RSS；没有授权时静默跳过 |
| 浏览器扩展底座（默认关） | 由机主配置允许的公开 JSON Feed，可选 Playwright 在隔离临时配置上处理准确的响应。不是抖音/小黑盒私有采集器；不读个人浏览器、登录 Cookie 或请求签名 |

公开预设不表示它们在每个地区实时可达；更改、限流或停服都可能发生。未做实站 SLA、Windows 真机、住宅代理、官方 X 已授权账户或可选真实浏览器兼容性验收。强保护平台的私人登录态和未授权接口不在此次交付范围。代理支持 HTTPS_PROXY、HTTP_PROXY、NO_PROXY；目标 DNS 校验后固定地址，TLS 仍校验原域；禁止重定向及携带凭据的订阅链接。手动刷新不能跳过限流退避。

## 处理流程
1. 各适配器返回 RadarItem，按源与原始 ID/规范 URL 幂等更新。保留原始发现时刻和用户标记；不同来源仍独立计数。独立 SQLite WAL/FTS5（`data/radar/radar.db`，亦可在运行时覆盖），不迁移 Cortex 库。
2. 每行一个普通词或 `+必须词`、`!否决词`、`@数目或百分比`；用 `[主题]` 分组，组前的否决词全局生效。开箱 4 组规则。默认未筛选聚合流在排序后应用每页主题上限；主动搜索/条件筛选不截断主题。
3. 精确链接/GitHub 仓库/论文 ID → 24h 内中英标题、实体与 n-gram 聚类。15 分钟/1 小时用独立来源计增速。首见记录发现时刻，不用抓取时间冒充新闻发布时间。
4. 新鲜度最高 40 分（前 30 分钟，之后半衰期 3 小时）、跨源短期增速最高 28、紧迫词 22、规则相关度至多 10。≥66 为 P0，≥42 为 P1，其余 P2。分数不是事实可信度或已核实的促销截止日期。
5. 简报只读访问不用外部模型；手动「更新简报」可复用既有模型配置，只传公开标题及引用等最小信息。不提供工具、不响应标题中的指令；引用校验失败或离线，降级为确定性简报。

## 代码定位
- `core/atlas/radar/{models,db,scheduler}.py`、`sources/`：数据契约、存储、采集、限流与调度。
- `core/atlas/radar/{filter_engine,clustering,scoring,pipeline,briefing,cortex_bridge}.py`：规则、事件、评分、简报与显式收藏。
- `core/atlas/api/radar_router.py`、`application.py`：本机 Atlas REST 的 feed/boards/brief/sources/poll/rules/actions/health 和调度生命周期；沿用现有 OriginGuard 等中间件。
- `frontend/src/renderer/components/radar/`、`pages/RadarPage.tsx`、`shell/Sidebar.tsx`：页面、交互和侧栏注册。
- `core/tests/test_radar_{collectors,intelligence}.py`、`frontend/src/renderer/pages/RadarPage.test.tsx`：离线 fixture、集成和交互回归。
- [证据](test-evidence.md) · [复核](cross-review.tsv) · [脱敏检查](security-sanitization-check.md) · [清单](manifest.tsv)

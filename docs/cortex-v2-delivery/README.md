# Cortex v2 · 联调候选

开发基线：`8edaf6ca3195bc57f683872b99c1a322bc32a95a`。本报告只覆盖隔离工作树与合成样本。**未部署到个人电脑，未加载真实聊天、改写真实 Agent 指令或验证两台真实设备。** 机主指定的精准验收状态见 [运行证据](test-evidence.md)，精准后端用真实回环适配 101/101；额外直接 kernel 范围 25/25，前端 11/11、正式构建成功。旧默认 TestClient 仍有三条授权拒绝对照，单列在证据中。

```text
6 类本地来源 → 增量解析 → 关联工具调用与回执 → DLP → 单机 SQLite / FTS5
                                             └→ 持久 outbox → Hub 确认版本 → 删除该版本队列项
外部 Agent → stdio → 有配置时优先查询 Hub HTTP-MCP → 不可达时只读降级
Atlas UI → REST → 实体/历史、档案/锁块、线头、回响、故障提示
日记 + 活跃实体 → 离线档案/受限总览 → 预览 → 人工选择目标 → 替换托管区
作废/恢复 → 墓碑检查 + 重新投影 → 活跃查询不复活该事实
Atlas 开启 L2 → 当前用户轮次中的非指令参考资料；不会加入稳定系统提示
```

## 九个公开 MCP 工具

| 工具 | 主要参数/用途 |
|---|---|
| cortex_recent | hours / agent / workspace / limit / tail_events：补刷后查最近会话 |
| cortex_search | query / agent / workspace / limit：补刷、跨来源检索 |
| cortex_get_session | session_id / limit / offset / tail / around_seq：可从尾部翻页 |
| cortex_get_journals | date / detailed：日记或目录 |
| cortex_get_habits | agent：已生效习惯 |
| cortex_propose_habit | 从建议创建待审习惯，不直接改外部指令 |
| cortex_world_query | query / limit：从自然语言检索实体 |
| cortex_get_profile | mode：档案或精简总览 |
| cortex_revoke_memory | target_type / target_key / reason / superseded_by：作废事实 |

工具清单与结果序列化由 stdio/HTTP 共用。v1 的项目线与经验入口仍接受其旧工具名称，不占新的九项公开目录。原自动经验提示、短消息项目交接和失败工具相似案例已按三条原 v1 断言恢复。旧 HTTP 客户端适配和原测试分别列在证据中。

## 使用与边界

- FastAPI 生命周期默认启动 60 秒守护。可用 `ATLAS_CORTEX_SYNC_ENABLED=0` 关闭；独立入口 `python -m atlas.cortex.sync_daemon`。查前防抖 5 秒、读者等待最多 800 ms；不是每条记录的同步 SLA。
- 单向拓扑：唯一 Hub 不设 `ATLAS_CORTEX_HUB_URL`；Spoke 配置此变量。跨机器使用 HTTPS、Hub 专用 `ATLAS_CORTEX_HUB_TOKEN` 和单独的 `ATLAS_CORTEX_HUB_API_TOKEN` 配合已有 Atlas 传输鉴权。不修改 OriginGuard，不暴露公共监听，不复制 SQLite。Hub 未配置 Token 时，仅直接 TCP 回环可省 Token；配置后回环 HTTP 也必须携带有效 Hub Token。不信任转发头。应使用双方 v2 的持久化回执；断网保留队列。写入结果不确定时不向本地重放 MCP 写操作。
- 指定数据库可用 `ATLAS_CORTEX_DB`；真实运行前应自行备份。测试仅使用临时文件。历史会话元数据迁移为显式 POST，连续调用无重复修改。
- L2 设置 `ATLAS_CORTEX_L2=1` 后才挂接；没有数据、超时、worker、project-only、禁用记忆或本轮以独立 `/clean` 词开头都不附加全局 L2。档案长度是软目标，不凑字。本轮不是清除已存聊天历史。L2 原有用户轮动态上下文审计仍存在，不等于完全不落盘。经验/交接属于历史参考，不进入稳定系统提示；工具失败案例仅附加给模型请求副本，不写原工具结果。
- 无外部依赖检索使用别名、同义扩展、中英文字符 n-gram 和热度/新鲜度；可选本地 sqlite-vec 哈希向量并非神经 embedding，不能保证任意改写高召回。总览用整块 UTF-8 字节数作为字节级 BPE token 的保守上界，不宣称能精确预测任意外部 tokenizer。
- “现实档案”可搜索、编辑别名、查版本、作废。日记的线头/回响无内容时不占位。习惯页可编辑/锁定四块档案；预览不会写任何外部配置，选择并点击同步才写。托管块用标记界定并备份，破损标记拒写。固定当夜单机离线抽样，缺证据则不生成回响。
- 故障提示仅呈现已确认状态，忽略只会隐藏当前事件；恢复之后再次出错会再次提示。未运行实机 24 小时可靠性、真实跨机 TLS、真实外部工具配置写入和真实模型对话。

索引： [测试](test-evidence.md) · [交叉复核](cross-review.tsv) · [脱敏](security-sanitization-check.md) · [文件指纹](manifest.tsv)

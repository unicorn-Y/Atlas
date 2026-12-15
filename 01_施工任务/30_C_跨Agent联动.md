# C 独立施工任务书（文本交接版）

先 X01–02，复用 runtime events、workbench sessions、remote tasks、自动化和项目记忆。与 B 确认原生定位、投递、回执、状态；至少两种真实客户端端到端验证，再 S05–08、X03–05。任务回执不确定不盲目重发；通知与历史提供给 A。

## S05 · P1 · 通知与注意力中心

- 交付：完成/错误/等待通知、未读/已读、静音/暂缓；可聚焦正确原生窗口
- Atlas 历史线索：session_presence.py; AgentChat.tsx（通知服务待定位）
- 首选项目：kaishi00/hermes-conduit-desktop; heardlabs/heard; Juhidx/AgentDeck
- 证据：B114-006;B114-021;B114-050;B114-051;B115-079;B116-055;B116-061;B116-063
- 验收：T10
- 查 `02_执行台账/primary_source_index.tsv` 的路径、锚点、许可；提交实际代码、运行命令与证据，回填台账。

## S06 · P1 · 会话列表、搜索与历史

- 交付：跨 Agent 查找会话、查看原生来源与历史索引，区分活跃和历史
- Atlas 历史线索：workbench/sessions.py; workbench/store.py
- 首选项目：aytzey/showagent; openai/codex
- 证据：A23;B114-001;B114-003;B114-049;B114-052;B115-034
- 验收：T14
- 查 `02_执行台账/primary_source_index.tsv` 的路径、锚点、许可；提交实际代码、运行命令与证据，回填台账。

## S07 · P1 · 任务列表与运行历史

- 交付：列出任务/队列/阻塞/运行结果与上下文，支持定位对应会话
- Atlas 历史线索：workbench/sessions.py; AgentChat.tsx
- 首选项目：b01b02014/agent-limit-monitor; kaishi00/hermes-conduit-desktop
- 证据：B115-080;B116-054
- 验收：T15
- 查 `02_执行台账/primary_source_index.tsv` 的路径、锚点、许可；提交实际代码、运行命令与证据，回填台账。

## S08 · P1 · 恢复与暂停队列

- 交付：保留原会话队列暂停/恢复、避免断线后重复启动，支持可选到期续跑
- Atlas 历史线索：runtime/backends.py; external_process.py
- 首选项目：garunnir/AgentHUD; NousResearch/hermes-agent
- 证据：A47;B115-061;B116-046
- 验收：E02
- 查 `02_执行台账/primary_source_index.tsv` 的路径、锚点、许可；提交实际代码、运行命令与证据，回填台账。

## X01 · P0 · 定向跨 Agent 任务投递

- 交付：从源 Agent/Atlas 向明确的原生会话投递；支持会话归属及项目路由
- Atlas 历史线索：workbench/sessions.py; runtime/backends.py; remote_tasks_router.py
- 首选项目：KeeVeeG/multi-agent-bridge; buidangminh23/codex-mcp-bridge; giuliastro/harness-remote
- 证据：B105-07;B105-08;B105-09;B105-10;B114-015;B114-029;B114-030;B116-026;B116-095
- 验收：T12
- 查 `02_执行台账/primary_source_index.tsv` 的路径、锚点、许可；提交实际代码、运行命令与证据，回填台账。

## X02 · P0 · 投递回执与去重

- 交付：发送、已提交、处理中、完成、失败、不确定分离；不确定不盲目重发
- Atlas 历史线索：runtime_ws_router.py; runtimeEvents.ts; eventBuffer.ts
- 首选项目：KeeVeeG/multi-agent-bridge; buidangminh23/codex-mcp-bridge; NousResearch/hermes-agent
- 证据：A40;B105-06;B114-031;B114-032;B116-021
- 验收：T12;T13
- 查 `02_执行台账/primary_source_index.tsv` 的路径、锚点、许可；提交实际代码、运行命令与证据，回填台账。

## X03 · P1 · 上下文接力与显式迁移

- 交付：发送任务摘要/选定对话或完整上下文到另一个 Agent；不是把新会话伪装成原生续接
- Atlas 历史线索：workbench/sessions.py（跨厂商上下文能力待核查）
- 首选项目：stablyai/orca; aytzey/showagent
- 证据：B114-002;B114-053;B116-039;B116-042
- 验收：T14
- 查 `02_执行台账/primary_source_index.tsv` 的路径、锚点、许可；提交实际代码、运行命令与证据，回填台账。

## X04 · P2 · 跨设备与共享工作区

- 交付：按主机/工作区身份控制，显式授权；沿用 Atlas 已有远程机制
- Atlas 历史线索：pairing.py; remote_tasks_router.py
- 首选项目：stablyai/orca; nabinpkl/coding-agents-desk; giuliastro/harness-remote
- 证据：B114-057;B115-040;B115-042;B116-035;B116-036;B116-037
- 验收：E04
- 查 `02_执行台账/primary_source_index.tsv` 的路径、锚点、许可；提交实际代码、运行命令与证据，回填台账。

## X05 · P1 · 错误与配置边界

- 交付：对目标不可用、接口未支持、权限或额度错误明确显示；配置凭据不泄露
- Atlas 历史线索：runtime/backends.py; backend_host.py
- 首选项目：tizerluo/zcode-open-bridge; KeeVeeG/multi-agent-bridge
- 证据：B114-069;B116-019;B116-031;B116-033;B116-034
- 验收：T16
- 查 `02_执行台账/primary_source_index.tsv` 的路径、锚点、许可；提交实际代码、运行命令与证据，回填台账。

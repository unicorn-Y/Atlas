# Atlas Wave 9 施工任务书（DSH 硬核内功收官波 · 全后端/引擎/协议 · 为新 GUI 与吞并三巨头铺底）

- **基准提交**：`main @ b86d1fd`（R1–R4 里程碑：后端 **4,300 passed / 0 failed / 0 errors**，前端 **188/188 文件 / 1,059 passed**，`test_lint_gate.py` 全绿）
- **战略定位**：下一步将进行 **Atlas 前端与 GUI 全面重构（Phase G）** 以及 **吞并 ZCode / Claude Code / Codex（Phase X）**。因此本波**不折腾旧壳重型 UI**，而是把 DSH 剩余最有价值的 **6 大硬核后端/引擎/协议能力** 一次性吞并落地，对外暴露干净、稳定、文档化的 REST / WS / Tool 契约，供新 GUI 直接消费。
- **交付报告**：完成后将详细报告写入 `tasks/remediation/W9-REPORT-20261122.md`。

---

## 环境与防回归铁律（必读）

1. **工具链**：
   - Python：`C:\Users\youdu\Atlas\core\.venv\Scripts\python.exe`（3.12.10），严禁重装/覆盖纯 Python `sqlalchemy==2.0.58`。
   - Node：Windows 下调用 npm/npx 一律使用 `npm.cmd` / `npx.cmd`。
   - 跑 pytest 前必设：
     ```powershell
     $env:NO_PROXY = "127.0.0.1,localhost,::1"
     $env:no_proxy = "127.0.0.1,localhost,::1"
     $env:HF_HUB_OFFLINE = "1"
     $env:PATH = "C:\Program Files\Git\usr\bin;C:\Program Files\Git\bin;$env:PATH"
     ```
2. **R4 零回归红线**：
   - **Lint Gate**：新增与修改的所有 `core/atlas/**/*.py` 严禁引入新的 `BLE001` / `S110` / `S112`（注意 `test_lint_gate.py` 带 `--ignore-noqa`），严禁 `except BaseException:`，严禁修改 `core/tests/test_lint_gate.py` 或 `core/tests/snapshots/ruff_exceptions_baseline.json`。
   - **路由与事件三真源**：新增路由后必须执行 `python -m tests.test_route_snapshot` 刷新 `core/tests/snapshots/routes.json`，并确保 `atlas.introspect` `routes.shadowed == 0`；新增桌面事件必须同步更新 `core/atlas/api/event_names.py` + `frontend/src/renderer/services/runtimeEvents.ts`（及相关 TS 类型联合），保持 `test_event_contract.py` 全绿。
   - **安全红线**：遵循 R1/R2 全部安全约束——不信任路径严禁拼接 shell、绝不泄露密钥明文、不放开 CORS/Origin 校验、不新增 `skip`/`xfail`/`importorskip`、严禁触碰 `config/atlas.toml` 与 `data/memory/**`。
   - **进程回收红线**：涉及子进程/持久 Shell 的测试统一接入 `core/tests/support/process_cleanup.py`，跑完后宿主机 **0 孤儿进程**。
   - **不要 `git commit` 也不要 `git push`**，留待最终独立复审提交。

---

## Workstream W9-1：Wave 8 遗留 4 个协议与体验尾巴彻底收口

1. **MCP OAuth 2.1/PKCE HTTP 路由与 401 授权流**：
   - 基于已有的 `core/atlas/mcp/oauth_flow.py::authorize_mcp_server`（line 1167），在 MCP 路由层新增：
     - `POST /api/mcp/servers/{name}/oauth/authorize`（触发 PKCE 回环授权流程，返回授权 URL / pending 状态，支持可选 `open_browser: bool`）；
     - `GET /api/mcp/servers/{name}/oauth/status`（查询授权状态、过期时间、是否需要重新认证，**绝不返回 token 明文**）；
     - `DELETE /api/mcp/servers/{name}/oauth/token`（撤销/清除本地凭据）。
   - 当 MCP server 返回 401/需重新授权时，发出结构化运行时事件 `mcp.oauth.required`（同步事件三真源），便于新 GUI 一键弹窗拉起授权。
   - 清理旧 `atlas/tools/mcp_oauth.py` 的明文落盘风险：确保优先走 `LocalCredentialStore` / `secrets_store`（保留仅向后兼容读取，不再新写明文 token JSON）。
2. **模型流式降级 `StreamDegradation` 事件广播**：
   - 将 `core/atlas/models/stream_resilience.py` 中的 `StreamDegradation`（TLS EOF 重试、非流式回退、熔断状态）接入运行时事件三真源（新增事件 `model.stream.degraded`），在回退/熔断发生时发出脱敏的结构化事件（含 `reason`、`attempts`、`fallback_used`、`provider`/`model`）。
3. **实时回复即时附带持久化 `message_id`**：
   - 梳理聊天流式完成链路（`/ws/chat` 与持久化写库路径）：assistant 回复落盘后，在完成帧（如 `done` / 持久化确认事件）中稳定返回 `message_id`（与数据库 `messages` 表一致），使前端无需刷新即可对刚生成的回复调用 `PUT /api/feedback`。
4. **`KeymapDialog` `Esc` 关闭 & 旧 `AtlasScheduler` 残留清理**：
   - 修复 `frontend/src/renderer/components/KeymapDialog.tsx`：弹窗打开时按 `Esc` 可正常关闭（与 `App.tsx` 的全局 `Escape` 逻辑不冲突，补 1 条 vitest 回归测试）。
   - 审计 `integrations_router.py`、`diagnostics_router.py`、`runtime/hub.py` 中对旧 `AtlasScheduler` 的直接读取，统一优先走 `ScheduleEngine`（保留无 engine 时的受控回退）。
   - 审查 `/api/conversations/{id}/goal` 与 `/api/peer-inbox`（或对应 404 路径）的真实存在性：若前端仍会请求而后端缺失，明确裁决补齐最小空响应路由或清理无用请求，并在报告中说明。

---

## Workstream W9-2：交付物系统（`deliverables` + `open-in-app`）

对标 DSH `packages/deliverables/*` + `packages/host/open-in-app`，补齐完整后端底座与契约：

1. **工作区变更与交付物追踪（`core/atlas/deliverables/`）**：
   - 实现 `DeliverableRegistry` / `WorkspaceChangeTracker`：记录每个 `conversation_id` / `run_id` 期间创建、修改、显式呈递的文件产物（含路径、标题、MIME/类型分类 `document|code|image|data|archive|other`、大小、SHA-256、时间戳、来源工具、是否仍存在于磁盘）。
   - 支持从工具执行结果自动登记文件产物，并提供持久化存储（复用 SQLite 或受锁 JSON，WAL/线程安全）。
2. **`present_deliverable` 工具**：
   - 注册模型可调用工具 `present_deliverable(path, title?, summary?, kind?)`：校验路径存在且不越界，登记为本次会话的显式交付物，并发出 `deliverable.presented` 运行时事件（同步事件三真源）。
3. **REST API + 安全 `open-in-app`**：
   - `GET /api/conversations/{conversation_id}/deliverables`（列出会话交付物及文件状态）
   - `POST /api/conversations/{conversation_id}/deliverables`（登记交付物）
   - `DELETE /api/conversations/{conversation_id}/deliverables/{deliverable_id}`
   - `POST /api/deliverables/open`（本机一键打开：`mode = "default" | "reveal" | "vscode"`）
   - **安全硬约束**：`open-in-app` 必须校验规范化真实路径（`Path.resolve()`）位于当前工作区、交付物登记表或已信任目录内，严禁路径穿越、严禁打开可执行脚本/危险扩展（如 `.exe/.bat/.cmd/.ps1/.vbs/.msi` 默认拒绝或仅允许 `reveal` 在资源管理器中定位），严禁 `shell=True` 拼接命令（Windows 用 `os.startfile` / `explorer.exe /select,<path>`，非 Windows 用 `subprocess.run(..., shell=False)`）。

---

## Workstream W9-3：Agent Team 多代理协同底座（为 Phase X 吞并 ZCode/Claude Code 铺底）

对标 DSH `packages/team/agent-team` + `tool-agent-team` 与 Claude Code / ZCode 多代理编排模式：

1. **核心模块 `core/atlas/team/`**：
   - `TeamCoordinator` / `TeamStore`（SQLite 或文件锁持久化）：
     - 创建团队（`team_id`, `name`, `goal`, `workspace`, `members[]`）
     - 共享任务板（`TeamTask`：`id`, `title`, `description`, `owner`, `status=pending|in_progress|blocked|completed|failed`, `depends_on[]`, `result`, `artifacts[]`, `updated_at`），支持依赖 DAG 校验（拒绝循环依赖）与原子认领（claim/complete/fail）。
     - 成员间结构化消息总线（`TeamMessage`：`from_member`, `to_member | "all"`, `kind=brief|update|question|handoff|verdict`, `body`, `timestamp`）。
     - 支持对接 Atlas 现有 `AtlasKernel` / `subagent` / `agents/backends/`（Claude/Codex/本地模型）执行成员任务（并提供可注入 runner 接口，单测无需真实外网 API）。
2. **工具与 REST API**：
   - 注册工具：`team_create`、`team_task_upsert`、`team_task_claim`、`team_send_message`、`team_status`。
   - 挂载 REST 路由（`/api/teams`, `/api/teams/{team_id}`, `/api/teams/{team_id}/tasks`, `/api/teams/{team_id}/messages`）并发出 `team.updated` 运行时事件（同步三真源），供 Phase G 新 GUI 直接画多代理协作面板。

---

## Workstream W9-4：PTC 程序化工具调用（Programmatic Tool Calling）

对标 DSH `packages/core/tool-executor-ptc` + `packages/workflow/workflow-ptc`：

1. **受限编排执行器 `core/atlas/engine/tools/ptc_executor.py`**：
   - 注册工具 `run_tool_program`（或 `ptc_execute`）：允许模型提交一段受限 Python 异步/同步编排脚本，在单轮内批量调用已授权的 Atlas 工具、在沙箱内过滤/聚合结果，仅把精简后的最终输出返回给模型上下文（显著节省 token 和往返轮次）。
   - **安全与资源硬约束**：
     - AST 静态白名单检查：严格禁止 `import`（仅允许白名单内安全内置如 `json`/`re`/`math`/`collections` 通过预设注入对象提供）、禁止 `eval`/`exec`/`compile`/`open`/`__import__`/双下划线属性访问（`__subclasses__`、`__globals__`、`__builtins__` 等逃逸向量）；
     - 严格限额：最大 AST 节点数、最大循环迭代次数、最大工具调用次数（默认如 20）、总执行超时（默认如 30s）、最终返回输出字节上限（超限自动走现有 `spill_store`）；
     - **权限不降级**：脚本中每次 `call_tool(name, args)` 必须经过 Atlas 现有的工具注册表与权限/审批策略检查，绝不能绕过高危工具拦截或沙箱策略，且禁止递归调用 `ptc_execute` 本身。
2. **工作流与测试**：
   - 编写充分的安全逃逸测试（尝试 `__builtins__`、`__subclasses__`、`open`、无限循环、递归调用、未授权高危工具均必须被拦截）+ 正常批量工具编排与过滤聚合测试。

---

## Workstream W9-5：持久化有状态 Shell 会话（`pwsh-persistent` / `bash-persistent`）

对标 DSH `packages/shell/tool-pwsh-persistent` + `tool-bash-persistent`：

1. **核心模块 `core/atlas/tools/persistent_shell.py`**：
   - 实现 `PersistentShellManager`：按 `(session_key, shell_kind="pwsh"|"bash")` 维护可复用的有状态子进程壳，跨多次命令调用保持 `cwd`、环境变量（如激活 `.venv`、导出变量）、shell 函数状态。
   - 使用唯一 sentinel 分隔符精确捕获单次命令的 `stdout`、`stderr`、`exit_code` 与当前 `cwd`；支持单命令超时中断、空闲 TTL 自动回收、显式 reset/close、最大并发会话上限、以及 server shutdown 时通过 Windows 进程树清理彻底回收（0 孤儿进程）。
   - **安全约束**：每条命令执行前必须先经过 Atlas 现有命令安全策略/危险命令检测与工作区边界校验（与一次性 shell 工具同级别防线）。
2. **工具与生命周期接入**：
   - 注册 `persistent_shell_exec`、`persistent_shell_reset`、`persistent_shell_list`（或在现有工具注册入口统一暴露）并在 `app_lifespan` shutdown 钩子中关闭所有存活会话。
   - 补齐 Windows 实测单测（验证跨调用 `cd` 与 `$env:` / `export` 持久生效、超时恢复、reset 清状态、关闭后 0 进程残留）。

---

## Workstream W9-6：上下文/会话增强 + Notion 连接器

1. **防死循环重复工具调用守卫（`core/atlas/engine/kernel/repeat_tool_guard.py`）**：
   - 追踪同一轮/连续轮次内相同 `(tool_name, canonical_args_hash)` 或连续同类失败调用；达到阈值（如连续 3 次相同调用或连续 4 次同类失败）时自动向模型上下文注入结构化提醒（`repeat-tool-reminder`），督促换思路或向用户求助，避免白烧 token。接入 `AtlasKernel` 主循环。
2. **上下文压缩大图卸载（`core/atlas/engine/agent/compaction_image_offload.py`）**：
   - 在历史消息压缩/裁剪阶段，将旧轮次中的大型 base64 `image_url` / 图像块卸载到本地临时/附件存储，替换为轻量文本占位（保留路径、尺寸、摘要引用，必要时可再读取），显著降低长会话 token 占用。
3. **会话大纲、消息引用与日志导出（`core/atlas/api/session_extras_router.py` 或并入会话路由）**：
   - `GET /api/conversations/{id}/outline`：返回按轮次聚合的会话目录大纲（turn index、时间、用户摘要、调用工具列表、产物数、错误标记）。
   - `GET /api/conversations/{id}/export?format=markdown|json`：一键导出完整脱敏会话与工具轨迹日志（经 `secrets_store.scrub` 脱敏，绝不导出明文密钥）。
   - `message-quotes`：支持在发送消息/上下文组装中携带 `quoted_message_ids`（或引用结构），后端自动按会话归属校验并安全注入被引用消息上下文（防跨会话越权引用）。
4. **Notion 连接器（`core/atlas/api/notion_integration_router.py` + 工具）**：
   - 参考 `core/atlas/api/linear_integration_router.py` 风格，补齐 Notion 连接器后端：安全配置/凭据存储（走 `secrets_store`，脱敏返回状态）、页面/数据库搜索、读取页面块转 Markdown、追加/创建页面、连接健康探活（单测使用 mock HTTP，不依赖外网真实 token）。

---

## 最终必过门禁（全部实测通过并附原样收据到 `tasks/remediation/W9-REPORT-20261122.md`）

1. **新增测试套件**：为 W9-1 ~ W9-6 编写独立、扎实的单测与集成测试（如 `core/tests/test_w9_*.py`），全部通过。
2. **关键契约门禁**：
   - `pytest core/tests/test_lint_gate.py -q` → **1 passed, 0 failed**（`test_lint_gate.py` 与 `ruff_exceptions_baseline.json` **0 字节改动**）
   - `pytest core/tests/test_event_contract.py core/tests/test_route_snapshot.py -q` → **全绿**
   - `atlas.introspect` 检查：`routes.shadowed == 0`
3. **静态门禁**：
   - `ruff check core/atlas --select F821,F601,F811` → EXIT 0
   - 所有本次新增与修改 `.py`：`ruff check --select F,E9` → EXIT 0
   - `python -W error::SyntaxWarning -m compileall -q core/atlas` → EXIT 0
4. **后端全量 4 分片回归（含全部新增 `test_w9_*.py`）**：
   - G1 / G2 / G3 / G4 串行实测全部 **0 failed / 0 errors**（总通过数预计 **4,350+**）。
   - 跑完后宿主机 Python/uvicorn/pwsh/bash 孤儿进程检查 → **0 个残留**。
5. **前端回归**：
   - `frontend`: `npx.cmd tsc -p tsconfig.electron.json --noEmit`、`npx.cmd tsc -p tsconfig.renderer.json --noEmit`、`npm.cmd run build`、`npm.cmd test` → **全部 EXIT 0**（含 `KeymapDialog` Esc 新单测）。
6. **防作弊检查**：
   - `git diff -- core/tests/test_lint_gate.py core/tests/snapshots/ruff_exceptions_baseline.json config/atlas.toml` → 空；
   - 新增 `except BaseException:` / 裸 `except:` / `skip` / `xfail` / `importorskip` → **0**；
   - 未 `git commit`、未 `git push`。

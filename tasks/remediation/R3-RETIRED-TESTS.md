# R3-3 退役测试台账（旧 AIAgent / hermes_cli 遗留测试收口）

日期：2026-11-22
范围：R3 第一阶段 11 个遗留测试文件（`core/tests/*`）。
原则：仅退役“模块已永久删除、现网无等价物”的死测试；仍表达 Atlas 核心能力的用例一律迁移到
`AtlasKernel` + `FakeLLMServer` 的现网契约并跑绿。全程新增 `skip`/`xfail` = 0。

## 1. 退役/删除清单

| 序号 | 原 nodeid | 删除/退役形式 | 删除原因（模块已不存在的证据） | 现网替代覆盖测试位置 | 核实命令与结果 |
|---|---|---|---|---|---|
| 1 | `tests/test_runtime_resources.py::test_mcp_registers_once_across_twenty_turns` | 函数删除 | 运行时不再按轮注册 MCP：`AtlasRuntime._register_atlas_mcp()` / `_ensure_atlas_mcp_registered()` 已是返回 `[]` 的兼容空实现，MCP 连接由 Atlas 延迟启动的 `MCPClient` 独占。旧的“每 20 轮一次注册 + 进程指纹”语义在新架构中不存在。 | `tests/test_mcp_client.py`、`tests/test_mcp_startup_diagnostics.py`、`tests/test_mcp_lifecycle_shutdown.py`（真实 `MCPClient.start/stop` 生命周期与启动失败诊断） | `sed -n '618,625p' core/atlas/engine/atlas_runtime.py` → 两个方法均 `return []`，注释写明 “MCP servers are owned by Atlas' deferred MCPClient startup” |
| 2 | `tests/test_runtime_resources.py::test_mcp_config_change_refreshes_registration` | 函数删除 | 同上：`_ensure_atlas_mcp_registered()` 恒返回 `[]`，不再读取 `tools.servers` 指纹做增量刷新；配置变更由 `MCPClient` 重连/重启接口承担。 | `tests/test_mcp_client.py`（`MCPClient.start/restart_server/disconnect_server`）、`tests/test_mcp_batch_reconnect.py`、`tests/test_mcp_reconnect_budget.py` | `grep -rn "_ensure_atlas_mcp_registered" core/atlas` → 仅定义处；无生产调用会触发刷新 |
| 3 | `tests/test_runtime_resources.py::test_automatic_compaction_futures_do_not_leak` | 函数删除 | `_LIFECYCLE_FUTURES` / `_track_lifecycle_future` / `_fire_lifecycle_hook` 已无任何调用点；现网 `AtlasKernel._run_hook()` 在 run 内直接 `await` 生命周期回调，不存在 fire-and-forget future 集合，“future 泄漏”能力已随架构删除。 | `tests/test_kernel_lifecycle_reasons.py`（kernel 生命周期/终止原因）、`tests/test_c4_hooks.py`（生命周期 hook 执行） | `grep -rn "_track_lifecycle_future(\|_fire_lifecycle_hook(" core/atlas --include=*.py \| grep -v "def "` → 0 行；`grep -rn "_LIFECYCLE_FUTURES" core/atlas/engine/atlas_runtime.py` → 仅定义与 done-callback 自引用 |
| 4 | `tests/test_atlas_runtime.py::test_runtime_bridges_atlas_run_budget_reminders` | 函数删除 | 墙钟运行预算 `agent.run_budget_seconds` / `agent.budget_warning_ratio` 在当前代码库零引用，配置项与实现一并删除；现网预算是输入 token / 费用预算（`atlas.usage.configured_run_usage_budget`）。 | `tests/test_run_usage_aggregation_e2e.py`（`ATLAS_RUN_INPUT_TOKEN_LIMIT` / 预算审计）、`tests/test_w5_kernel_parity.py::test_budget_exhaustion_is_classified_and_carried`（`budget_exceeded` 终止分类） | `grep -rn "run_budget_seconds\|budget_warning_ratio" core/atlas` → 0 行 |
| 5 | `tests/test_atlas_runtime.py::test_slow_agent_construction_does_not_block_the_event_loop` | 函数删除 | `run_turn` 不再构造 agent：`AtlasRuntime.agent_factory` 只在 `__init__` 保存、由 `_agent_factory` 属性暴露，turn 路径不读取；生产路径的 `AgentOrchestrator` 是长生命周期对象，不存在“慢构造 agent”这一事件循环阻塞点。 | `tests/test_runtime_resources.py::test_waiting_on_model_no_longer_polls_event_loop`（真实慢模型等待期间事件循环零轮询）、`tests/test_agent_run_phases.py`（事件驱动 cancel/pump，无定时轮询） | `grep -rn "agent_factory" core/atlas --include=*.py` → 仅 `atlas_runtime.py` 的构造入参/实例属性/property，无 turn 调用点 |
| 6 | `tests/test_c1_lifecycle_images.py::test_real_atlas_request_includes_transient_image_content`（整文件） | 文件删除（`rm core/tests/test_c1_lifecycle_images.py`） | 文件依赖已彻底删除的 `hermes_cli.config.load_config_readonly` 与 `agent.image_routing`；且与 `test_c1_lifecycle_runtime.py` 中的瞬态图片用例完全重复。 | `tests/test_c1_lifecycle_runtime.py::test_real_atlas_request_includes_transient_image_content`（已迁移到真实 `AgentOrchestrator` + `FakeLLMServer`，断言 wire 上的 `image_url` data URL 与持久文本不受影响） | `cd core && ./.venv/Scripts/python.exe -c "import atlas, hermes_cli; import hermes_cli.config"` → `ModuleNotFoundError: No module named 'hermes_cli.config'`；`./.venv/Scripts/python.exe -c "import agent"` → `ModuleNotFoundError: No module named 'agent'` |
| 7 | `tests/test_model_credentials.py::test_atlas_recover_with_credential_pool_swaps_key` | 原 nodeid 退役，替换为同文件 `test_atlas_kernel_credential_pool_swaps_key_on_401`（函数级替换） | 原测试直接 import 已删除的 `agent.agent_runtime_helpers.recover_with_credential_pool` 与 `agent.credential_pool.credential_pool_matches_provider`；现网恢复机制在 `atlas/engine/kernel/model_call.py` 中对 401/403 调用 `route.credential_pool.try_refresh_matching()` / `mark_exhausted_and_rotate()`（429 只做退避重试，不再换 key）。 | 替换测试本身：真实 `AgentOrchestrator.run` → `AtlasKernel` → `FakeLLMServer`，断言请求头 `Bearer k1` → `Bearer k2`、k1 进入 401 冷却；池机制单元覆盖仍在同文件 ①-⑥。 | `cd core && ./.venv/Scripts/python.exe -c "import agent"` → `ModuleNotFoundError: No module named 'agent'`；`grep -n "try_refresh_matching\|mark_exhausted_and_rotate" core/atlas/engine/kernel/model_call.py` → 1397/1404 行 |
| 8 | `tests/test_c1_lifecycle_subtask.py::test_real_atlas_atlas_child_keeps_context_and_permissions_then_cleans_up` | 函数改名/断言退役：改为 `test_real_atlas_child_keeps_context_and_permissions`，删除 “then cleans up” 的 SessionDB/会话清理断言 | 现网 `AgentOrchestrator._run_atlas_subtask` 不再删除子会话；`SubagentManager` 文档明确 “Atlas delta: retain _run_atlas_subtask's canonical session”。清理能力已随架构删除，保留上下文/权限/进度断言。 | 迁移后的同名测试断言子会话与 `capture_session` 均保留；`tests/test_dsh_w4_goal_subagent.py`（原生子会话前缀/元数据保留） | `grep -rn "delete_conversation" core/atlas/agent core/atlas/engine/kernel` → 0 行；`sed -n '13p' core/atlas/engine/kernel/subagents.py` → “retain _run_atlas_subtask's canonical session” |
| 9 | `tests/test_c1_lifecycle_subtask.py::test_atlas_child_lifecycle_isolated_and_sessiondb_is_cleaned` | 函数改名/断言退役：改为 `test_atlas_child_lifecycle_isolated_with_retained_session`，清理断言改为保留断言 | 同上（子会话不再删除）。隔离、权限、生命周期回调顺序、进度聚合等能力全部保留。 | 迁移后的同名测试；`tests/test_dsh_w4_goal_subagent.py` | 同上 |
| 10 | `tests/test_c1_lifecycle_subtask.py::test_atlas_child_cancel_and_failure_both_remove_atlas_session[cancelled]` / `[failed]` | 函数改名/断言退役：改为 `test_atlas_child_cancel_and_failure_retain_receipt_without_deleting`（保留参数化两例），清理断言改为“无删除、会话与收据保留” | 同上（子会话不再删除）；取消/失败状态与异常语义保留。 | 迁移后的参数化测试（`cancelled` / `failed` 两例） | 同上 |
| 11 | `tests/test_autonomous_observability.py` 模块级 `pytest.importorskip("hermes_cli.goals")` 跳过 | 跳过移除（非测试删除） | `hermes_cli.goals` 已不存在；该 skip 会让整个模块静默跳过，属于既存 skip 洗绿。现网 completion judge 是 `GoalManager.evaluate_after_turn(judge=...)`。 | 同文件 `test_observability_snapshot_is_ordered_and_preserves_audit_provenance` 改为显式传入现网 judge seam | `grep -rn "judge_goal" core/atlas` → 0 行；`./.venv/Scripts/python.exe -c "import atlas, hermes_cli; import hermes_cli.config"` → ModuleNotFoundError |
| 12 | `tests/test_c1_tool_policy.py::test_native_v4a_move_checks_destination_and_rewinds_both_paths`（R3-4 退役，R3-5 补记） | 函数删除 | 直接 `import tools.file_tools` / `from tools.registry import registry`；顶层 `tools` 包已永久删除，现网无等价 v4a move 模块。 | `tests/test_c1_native_checkpoints.py::test_native_write_emits_restorable_checkpoint_and_failed_read_is_error`（编辑 checkpoint/restore）；move 目标校验与双路径回滚暂无专门替代测试 | `cd core && ./.venv/Scripts/python.exe -c "import tools"` → `ModuleNotFoundError: No module named 'tools'`；`grep -rn "tools.file_tools\|tools.registry" atlas tests` → 0 行 |

## 2. nodeid 改名/迁移映射（能力保留）

| 旧 nodeid | 新 nodeid / 处理 | 说明 |
|---|---|---|
| `test_runtime_resources.py::test_os_environ_stable_during_runs_and_home_written_once` | `test_os_environ_stable_during_runs` | 保留“运行期间 os.environ 零变更”；`HERMES_HOME` 不再由 turn 写入，断言由“恰好 1 次”收紧为“0 次”。 |
| `test_runtime_resources.py::test_same_session_reuses_one_agent_and_model_switch_rebuilds` | `test_same_session_reuses_one_orchestrator_and_model_switch_does_not_mutate_selection` | 旧 runtime 内部 agent 缓存已不被 `run_turn` 使用；改为验证长生命周期 `AgentOrchestrator` 跨 5 轮复用、逐轮 `model=` 只影响该轮 wire model、`current_model` 不被改写。 |
| `test_runtime_resources.py::test_abandoned_stream_closes_agent_and_skips_cache` | `test_abandoned_stream_closes_without_corrupting_the_session` | 缓存断言无对象；改为“中途放弃流后下一条 turn 正常完成，持久 transcript 末条 assistant 为第二轮答案”。 |
| `test_runtime_resources.py::test_lru_overflow_closes_oldest_agent` / `test_idle_timeout_reclaims_agents` | 名称保留 | 直接测仍保留在 `AtlasRuntime` 的 agent-cache seam（`_store_session_agent` / `_sweep_idle_agents` / `_close_agent` / `aclose`）；注意 run_turn 当前不调用该 seam，测试属 seam 级防回归。 |
| `test_c1_lifecycle_subtask.py` 三个清理类 nodeid | 见退役表 8-10 | 断言方向改为“保留 canonical 子会话”。 |
| `test_model_credentials.py::test_atlas_recover_with_credential_pool_swaps_key` | `test_atlas_kernel_credential_pool_swaps_key_on_401` | 旧 `agent` 包死模块 → 现网 kernel 401 轮换真路径。 |
| `test_c1_lifecycle_images.py` | 整文件删除，覆盖并入 `test_c1_lifecycle_runtime.py` | 重复 + 死 import。 |

## 3. 保留并迁移的文件清单（迁移方式 + 最终 pytest 结果）

| 文件 | 迁移方式 | 最终结果 |
|---|---|---|
| `core/tests/test_runtime_resources.py` | 环境稳定性/会话复用/放弃流/合并失败改走真实 `AgentOrchestrator.run` + `FakeLLMServer`；LRU/空闲回收保留为 `AtlasRuntime` 生产 seam 单测；通知中继改断言 kernel `run_steered` 事件；慢模型等待改为在 provider 真正 sleep 窗口内统计 `loop._run_once`；MCP 注册 2 条与 future 泄漏 1 条退役。 | 7 passed / 0 failed |
| `core/tests/test_atlas_runtime.py` | 回调桥接/取消/MoA 注入改为真实 agent+kernel，断言事件序列、SessionDB transcript、`run_steered`/取消、reference 注入 system prompt；预算耗尽改为 `ATLAS_RUN_INPUT_TOKEN_LIMIT` 真失败事件；墙钟预算提醒与慢构造 2 条退役。 | 5 passed / 0 failed |
| `core/tests/test_c1_lifecycle_runtime.py` | 7 条全部改为 `AgentOrchestrator.run` + `ModelRouter` + `FakeLLMServer`；图片测试去掉 `hermes_cli`，断言 wire 上的 multimodal content；流超时改 `ATLAS_MODEL_STREAM_IDLE_TIMEOUT`；溢出恢复走 kernel 的 host hook 契约；fallback 改为 404 模型错误后的候选切换。 | 7 passed / 0 failed |
| `core/tests/test_c1_lifecycle_subtask.py` | 3 个函数保留（2 参数化），清理断言改为 canonical session 保留断言；真实子任务用 `FakeLLMServer` 验证 goal/context/权限/工具拒绝与进度。 | 4 passed / 0 failed |
| `core/tests/test_c1_lifecycle_titles.py` | 4 条全部保留意图；配置改 `AtlasConfig` + `atlas.config.CONFIG_PATH` 的 `[title_generation]` 开关；标题升级走真实 `AgentOrchestrator` + `FakeLLMServer` aux。 | 4 passed / 0 failed |
| `core/tests/test_c1_lifecycle_notifications.py` | 通知入站改为真实 agent run + `AtlasConfig` 内存库；系统消息包含通知内容、通知被消费、done 事件。 | 1 passed / 0 failed |
| `core/tests/test_engine_model_wiring.py` | MoA 改直接测 `_collect_moa_references`；handoff 改 `AtlasKernel` + `new_context_window` 工具 + 真实 router/假 provider；factory/unknown-model 改测现网 `_resolve_conversation_route` + `_agent_cache_fingerprint`。 | 7 passed / 0 failed |
| `core/tests/test_atlas_mcp_config.py` | 失败 1 条改为真实 `_compact_session_sync`：真实 `SessionDB` + `ModelRouter` + `FakeLLMServer`，断言压缩摘要走 wire 的 `deepseek-v4.1-flash`（无 `openai/` 前缀）。 | 11 passed / 0 failed |
| `core/tests/test_model_credentials.py` | 死 import 用例替换为 kernel 401 凭据池轮换端到端（认证头 k1→k2、k1 冷却）；其余 6 条池单测保留。 | 7 passed / 0 failed |
| `core/tests/test_autonomous_observability.py` | 移除 `hermes_cli.goals` importorskip；judge 改为 `evaluate_after_turn(judge=...)` 现网 seam；3 条全部保留。 | 3 passed / 0 failed |
| `core/tests/test_c1_lifecycle_images.py` | **整文件删除**（重复 + 依赖 `hermes_cli.config` / `agent.image_routing`）。 | 不适用（已删除） |
| **合计** | 10 个文件保留迁移 + 1 个文件删除 | **56 passed / 0 failed** |

统一运行命令（唯一 basetemp 后缀 `r3-3-all2`）：

```bash
cd /c/Users/youdu/Atlas/core
export NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1 HF_HUB_OFFLINE=1
./.venv/Scripts/python.exe -m pytest \
  tests/test_runtime_resources.py tests/test_atlas_runtime.py \
  tests/test_c1_lifecycle_runtime.py tests/test_c1_lifecycle_subtask.py \
  tests/test_c1_lifecycle_titles.py tests/test_c1_lifecycle_notifications.py \
  tests/test_engine_model_wiring.py tests/test_atlas_mcp_config.py \
  tests/test_model_credentials.py tests/test_autonomous_observability.py \
  -q -p no:cacheprovider --basetemp=C:/Users/youdu/Atlas/_tmp/r3-3-all2
# => 56 passed, 4 warnings in 44.85s
```

## 4. 未解决项 / 跨界依赖

1. **跨界依赖（生产缺口，未修改）**：`AtlasKernel`/`model_call._invoke_overflow_recovery` 依赖
   `agent.compact_for_context_overflow` 宿主 hook，但当前 `AgentOrchestrator` 未实现该方法。
   `test_c1_lifecycle_runtime.py::test_provider_context_overflow_recovers_and_continues`
   在测试内以 `MethodType` 注入该 host hook，以验证 kernel 的“压缩后重试”契约；生产侧
   `AgentOrchestrator` 是否补 hook 需由生产代码 owner 决定（R3-3 边界禁止改生产代码）。
2. **能力随架构删除（无等价物）**：MCP 每轮注册/配置指纹刷新、墙钟 `run_budget_seconds`
   提醒、`_LIFECYCLE_FUTURES` fire-and-forget 生命周期 future、子会话删除清理。
   均已在退役表写明替代覆盖或“现网无对应物”。
3. **保留但当前主路径未使用的生产 seam**：`AtlasRuntime` 的 `_store_session_agent` /
   `_release_session_agent` / `_sweep_idle_agents` / `_agent_factory` / `_resolve_conversation_route`
   仍存在于生产模块，但 `run_turn` 已不再调用；相关测试按 seam 单测保留，防止后续接线回归。
4. **测试告警（非失败、非本路引入）**：`tests/test_atlas_mcp_config.py::test_atlas_stdio_npx_uses_atlas_node_runtime`
   运行时会打印 aiosqlite “Event loop is closed” 线程告警（既有问题，不影响断言）。
5. **凭据语义变化**：现网 kernel 只在 401/403 轮换凭据，429 走退避重试；原 429 换 key 用例
   已按现网语义迁移为 401 轮换，并保留池单测中的 429 冷却矩阵覆盖。

## 5. 自证

- 新增 `pytest.skip` / `mark.skip` / `xfail` / `importorskip`：**0**。
  `grep -n "skip\|xfail\|importorskip"` 覆盖 10 个保留文件 → `NO skip/xfail found`。
- 删除的模块级 skip：1（`test_autonomous_observability.py` 的 `hermes_cli.goals` importorskip）。
- `ruff check`（10 个保留文件）：**All checks passed!**
- 改动文件全部在独占边界内；唯一删除为 `core/tests/test_c1_lifecycle_images.py`（边界内）。
- 未修改任何生产代码、`conftest.py`、`data/memory/**`、`config/atlas.toml`。
- 未执行 `git reset/checkout/clean`，未 commit/push。
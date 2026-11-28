# Batch 10 Merge Report

## 状态

已完成。B9–B12 已合入集成分支，集成 HEAD 已快进到 Atlas `main`；Atlas 自有产品面的原生命名已在 `chore/atlas-native-rename` 完成并 `--no-ff` 合回 `main`。B9–B12 worktree 和已合并 feature 分支已清理，集成分支与集成仓已改为 `atlas` 命名。没有 push。

仍有两类非本批回归的已知项：cancel watcher 测试在本批之前的两个基线（`6f2baa2d`、`ab34be1f`）上同样失败；CodeAct 两个测试在全局代理环境下失败，设置 `NO_PROXY=127.0.0.1,localhost` 后通过。另有 Skill Market 运行时仍从 pinned `hermes-agent` checkout 导入 `tools.skills_hub`，作为剩余外部依赖记录。

## 预检与 SHA

- Atlas main 合并前：`6f2baa2d893b26fe86e70869366d7a202bae649e`
- Atlas main（B9–B12 后、改名之前）：`ab34be1fbdcaa3f805ade29b25aec92260418dfe`
- Atlas rename commit：`0db2b71719c03a43bf4b65b78556b502b7f910cc`
- Atlas main 最终：`1e818ff7c77a24b8292f3cdd415c6077dea43ab5`（`--no-ff` merge）
- 集成分支初始：`f61e1cd3f0d82e11705423c65ae5aa2aee586c24`（`integration/hermes-ready`）
- 集成分支最终：`ab34be1fbdcaa3f805ade29b25aec92260418dfe`（已改名 `integration/atlas-ready`）
- Atlas-int 本地 `main` 已快进到 `ab34be1f…`；`origin/main` 仍为旧的 `6f2baa2d…`（没有 push）。

备份 tag（本地，轻量）：

- Atlas：`backup/pre-atlas-merge-main-20261125` → `6f2baa2d…`
- Atlas：`backup/post-atlas-merge-main-20261125` → `ab34be1f…`
- Atlas：`backup/pre-atlas-rename-main-20261125` → `ab34be1f…`
- Atlas：`backup/post-atlas-rename-main-20261125` → `1e818ff7…`
- Atlas-int：`backup/pre-atlas-merge-int-20261125` → `f61e1cd3…`

## B9–B12 合并

| 批次 | 分支 | merge SHA | 结果 |
|---|---|---|---|
| B9 | `feat/hermes-b9-plugins-mcp-skills` | `ffe902d95d3117d45279450fc8116affea872be8` | `--no-ff` 成功 |
| B10 | `feat/hermes-b10-channels-ext` | `e05ee286875405cf0f19dfc618bb0bf8995ac025` | `--no-ff` 成功 |
| B11 | `feat/hermes-b11-voice-local-cua` | `58957ba5f4be02e872fff409babaa13d6b2ebda3` | `--no-ff` 成功 |
| B12 | `feat/hermes-b12-obs-sessions-tui` | `ab34be1fbdcaa3f805ade29b25aec92260418dfe` | `--no-ff` 成功 |

四个 feature 分支均验证为集成分支祖先；Atlas `main` 从集成分支 `fetch` 后 `merge --ff-only` 成功，没有普通 merge，也没有冲突。

## 改名改动

### 产品配置与兼容

- `config/atlas.example.toml`：`[agent] engine = "atlas"`、`[engine] kernel = "atlas"`；新增 `extensions.external_skills`，旧 `hermes_skills` 保留为 deprecated alias。
- `core/atlas/config.py`：加载旧 `engine = "hermes"` / `kernel = "hermes"` 时给出 deprecation warning，`agent_engine` / `engine_kernel` 解析为 Atlas；未知值回退 Atlas。
- `core/atlas/skills/__init__.py` + `server.py`：`extensions.external_skills` 与旧 `extensions.hermes_skills` 统一由 `skill_source_config_overrides` 解析；新键优先，空值不改变默认技能源；CLI 和 server 都走同一路径。
- `README.md`：删除已不存在的 `core/scripts/setup_hermes.py` / `[tool.atlas.hermes]` 安装说明；改为 Atlas 自有运行时、Hermes 仅作为 External Agent；Python 要求按实际 `pyproject.toml` / `start-atlas.bat` 修正为 3.11+。

### 内部命名与产品文案

- `_HERMES_TOOL_ALIASES` → `_EXTERNAL_TOOL_ALIASES`（旧名保留别名）。
- `_install_legacy_hermes_aliases` → `_install_legacy_aliases`（旧名保留别名；`hermes_*` 模块映射不变）。
- `DelegationService`：不再优先 Hermes，按配置/首个可用外部 Agent 选择；错误文案改为“没有可用的外部 Agent（Codex、Claude Code、Pi、ZCode、Hermes 等）”。
- `core/atlas/cli.py`：内部变量改为 `legacy_ids` / `legacy_message_count`；输出新增 `legacy_sessions` / `legacy_messages`，旧 `hermes_sessions` / `hermes_messages` 保留一个兼容周期。
- 存储恢复/错误文案：`atlas_state_user_copy.py`、`atlas_state_errors.py`、`atlas_state.py`、`holders`、`repair`、`health`、`fts`、`wal`、`schema`、`dbfile`、`search` 等改为 Atlas 进程/Atlas 命令；不存在的 `hermes sessions/gateway/update/...` 改为中性操作描述；`atlas doctor` 是唯一真实命令指引。
- 浏览器/模型/能力描述：`browser_tool.py`、`browser_use_cli.py`、`browser_use_compat.py`、`x2/browser.py`、`x2/computer.py`、`models_dev.py`、`capability_diff.py`、`engine/tool_registry.py`、`engine/tools/registry.py`、`env_passthrough.py`、`iron_proxy.py`、`skills/market.py` docstring 等改为 Atlas 自有实现；保留 `Ported/Adapted from` 来源和第三方许可证。
- 前端：`ImportPanel` / `RunSetupMenu` / `IntegrationPanel` 中的 Hermes 保留为 External Agent / 外部导入格式；修正 `en-US.ts` 中一段陈旧 i18n key，英文模式不再回落中文。

### 历史文档归档

- 归档 17 个历史文档到 `docs/research/archive/`（PLAN、PARITY、audit、engine/GAPS、memory、superpowers、ui）。
- 归档 6 个 Hermes 历史任务书/结果/审阅到 `tasks/archive/hermes-history/`，并加归档说明。
- `docs/plan/` **保留为 active**：`core/atlas/evolution/*` 仍在引用 `docs/plan/CORE-PARITY.md`、`VENDORED.md`、`SOURCE-MAP.md`，整批搬走会破坏功能。原计划的 `docs/plan → archive/plan` 已回退，未提交。
- 旧路径保留跳转页，链接改为仓库根相对路径（`/docs/research/archive/...`、`/tasks/archive/hermes-history/...`）；归档内容与 HEAD 原文逐文件校验一致（除 2 处历史文件尾随空格和新文件末尾换行的格式修正）。

## 测试与验收

### Core 定向 pytest（最终态）

命令（合并前在 rename 分支工作树执行；`NO_PROXY` 用于绕过本机全局代理）：

```bash
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost \
core/.venv/Scripts/python.exe -m pytest \
  core/tests/test_w5_session_storage_parity.py core/tests/storage \
  core/tests/test_state_schema_refusal.py core/tests/test_session_handle.py \
  core/tests/test_agent.py core/tests/test_agent_enrichment.py core/tests/test_agent_run_phases.py \
  core/tests/test_agent_capabilities.py core/tests/test_agent_skill_model_invocation.py \
  core/tests/test_config.py core/tests/test_cli_headless.py core/tests/test_backend_parity_wave4.py \
  core/tests/test_c4_wiring.py core/tests/test_skill_sources_dsh.py core/tests/test_c1_tool_compat.py \
  core/tests/test_server_agents_wiring.py core/tests/test_x2_browser.py core/tests/test_evolution.py \
  core/tests/test_evolution_run_learning.py core/tests/test_evolution_skill_curator.py \
  core/tests/test_skills_market.py core/tests/test_market_search_worker.py \
  core/tests/test_atlas_state_repair_preflight.py \
  --deselect tests/test_agent_run_phases.py::test_cancel_event_ends_run_promptly_without_polling -q
```

结果：**346 passed, 4 skipped, 34 deselected**，耗时 139.83s。

失败/豁免项：

- `test_cancel_event_ends_run_promptly_without_polling`：在 `6f2baa2d`（B9–B12 前）和 `ab34be1f`（B9–B12 后）两个基线均失败；测试临时目录 cold-cache 下载 fastembed 模型约 10s，10s 内 watcher 未 park。与本批改名无关，deselect。
- `test_agent_enrichment.py` 两个 CodeAct 测试：本机 `http_proxy/httphttps_proxy/all_proxy=127.0.0.1:7897` 导致子进程把 loopback bridge 请求发给代理并得到 502；`NO_PROXY=127.0.0.1,localhost` 下通过。属既有环境脆弱性，未改生产逻辑。
- `test_api_runtime.py::test_server_lifespan_populates_every_appservices_field`（Agent 7 额外批次）：`scheduling_services_handle` 在 HEAD 就存在未赋值问题，与本批改动无关。
- 未跑全量 `core/tests`；已跑与改名、配置、存储、浏览器、模型、进化、技能市场相关的定向集。

### Frontend build

`cd C:/Users/youdu/Atlas/frontend && npm run build` → **exit 0**：

- `tsc -p tsconfig.electron.json`：0 error
- `npm run build:preload`：通过
- `tsc -p tsconfig.renderer.json --noEmit`：0 error
- `vite build`：通过（最终 4.38s；约 5585 modules）
- 仍有既有 chunk 体积/动态 import 警告，不影响构建。

### 配置兼容探针

临时 `ATLAS_DATA_DIR` + 临时 `atlas.toml` 验证：

1. 新默认 `engine="atlas"`、`kernel="atlas"` 加载成功；
2. 旧 `engine="hermes"`、`kernel="hermes"` 加载成功，输出 deprecation warning，解析为 Atlas；
3. `external_skills` 生效；旧 `hermes_skills` 兼容；两者同时存在时新键优先；空值不产生 override；实际技能源目录被扫描。

结果：`PROBE OK`。

### Git 卫生

- `git diff --check`：0 whitespace errors（归档历史文件的 2 处尾随空格已做格式清理；README 末尾换行已补）。
- `git status --porcelain` 在提交后仅剩原有未跟踪文件（见下），无未提交 tracked 改动。
- 没有 push / force-push / reset --hard。

## 剩余 Hermes 引用分类

按 `git grep -i hermes`，剩余命中归入以下合法类别：

| 类别 | 说明 |
|---|---|
| external-agent | `core/atlas/agents/backends/hermes.py`（`hermes acp` 外部 Agent）、`[integrations.agents] hermes`、前端 External Agents 列表、JSONL 导入格式、executor 白名单 |
| provenance | `Ported/Adapted from NousResearch/hermes-agent@<sha>`、`THIRD_PARTY_NOTICES.md`、`docs/plan/VENDORED.md`、`core/atlas/engine/PORTED.md`、渠道适配器来源注释 |
| legacy-compat | `HERMES_HOME`/`HERMES_*` 环境变量、`hermes_*` 模块别名、旧 `extensions.hermes_skills`、旧 CLI 输出键、`metadata.hermes`、`_HERMES_TOOL_ALIASES` 别名、`HermesBrowserBackend` 等兼容标识 |
| docs-archive | `docs/research/archive/`、`tasks/archive/hermes-history/` 及活跃文档中的历史/对标引用 |
| internal-comment | 仍描述历史 Hermes 命令/行为的内部注释与 docstring（非用户可见）；未做无谓改写 |

**产品面结论**：README、`config/atlas.example.toml` 默认值、CLI 帮助/输出（新增键）、前端产品 UI 均不再把 Hermes 当 Atlas 引擎；前端 7 条 grep 命中全部是 External Agent / 外部导入格式。用户可见的错误/恢复文案已改为 Atlas 身份，不再要求执行 `hermes ...`。

**剩余外部依赖**：`core/atlas/skills/market.py` 仍运行时 `__import__("tools.skills_hub")` 并从 `ATLAS_HERMES_ROOT` / `../hermes-agent` 回退路径加载 pinned checkout；这是尚未 vendor 进 Atlas 的深层依赖，已在模块 docstring 中标注。另有内部注释/docstring 仍提到历史 Hermes 命令（如 `atlas_state_common.py`、`atlas_state_schema.py`、`provider_base.py`、`tool_backend_helpers.py`），不影响产品行为。

## 分支 / worktree 清理

- B9–B12 四个 worktree：已移除。
- `feat/hermes-b9…b12`：已用 `git branch -d` 删除（均已被 integration 包含）。
- B1–B8 feature 分支：验证为集成分支祖先，已用 `git branch -d` 删除。
- 集成仓：`C:/Users/youdu/Atlas-hermes-int` → `C:/Users/youdu/Atlas-int`（repo 完好，工作区干净）。
- 集成分支：`integration/hermes-ready` → `integration/atlas-ready`（HEAD `ab34be1f…`）。
- `C:/Users/youdu/hermes-wt`：worktree 清空后已移除；新建空目录 `C:/Users/youdu/atlas-wt`。
- Atlas 临时基线 worktree `atlas-baseline-check-20261125`：已移除。
- Atlas 现有 worktree：`C:/Users/youdu/Atlas`（main，干净）与既有 `data/upstream/staging/atlas`（detached，未动）。

## 未跟踪文件（未提交）

以下均未进入提交：

- `.claude/`、`frontend/_baseline-test.log`、`frontend/_vite.log`、`frontend/ui-shots-*`：本地配置/日志/截图。
- `SYNC-README.md`：含内部同步与密钥路径信息，**不得提交**。
- `MERGE-REPORT.md`、`RENAME-INVENTORY.raw.txt`、`RENAME-INVENTORY.tsv`：本批验收/审计产物，保留在仓库外供查阅。

## Rollback

- 回到 B9–B12 合并前：`git -C C:/Users/youdu/Atlas reset --hard backup/pre-atlas-merge-main-20261125`（仅用户明确确认后执行）。
- 回到改名合并前：`git -C C:/Users/youdu/Atlas reset --hard backup/post-atlas-merge-main-20261125`。
- 集成分支回退：`git -C C:/Users/youdu/Atlas-int reset --hard backup/pre-atlas-merge-int-20261125`。
- 已推送前请优先用 revert，不要对共享分支 force-push。

## 已知后续项

1. 将 Skill Market 的 `tools.skills_hub` / `skills_sync` 从 pinned Hermes checkout vendor 进 Atlas，去掉 `../hermes-agent` 回退路径。
2. 全量 `core/tests` 尚未跑；建议在稳定环境跑一次并处理既有 cancel watcher / CodeAct 代理环境问题。
3. CodeAct 子进程建议默认设置 loopback `NO_PROXY`，避免带全局代理的 Windows 机器上 bridge 走代理。
4. Master inventory 仍有 394 条 active open、62 条 missing entry refs，Atlas 对照仅 18/1,286；G-01 收口仍待做。
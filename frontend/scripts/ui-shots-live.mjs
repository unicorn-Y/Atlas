// Dev helper: screenshot the live ("working") chat state in every theme.
//
// Read-only by construction: every request to the backend base URL is fulfilled
// from the mock below and the run channel is a mocked WebSocket, so this script
// never reaches a real Atlas backend, never writes to the real database and
// never touches project source.
//
// Usage: node scripts/ui-shots-live.mjs [outDir] [--width 1280] [--height 800]
import { chromium } from 'playwright-core';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

const args = process.argv.slice(2);
const flag = (name, fallback) => {
  const index = args.indexOf(`--${name}`);
  return index >= 0 && args[index + 1] ? args[index + 1] : fallback;
};
const out = args.find((value) => !value.startsWith('--') && !/^\d+$/.test(value)) ?? 'ui-shots-v2';
const width = Number(flag('width', '1280'));
const height = Number(flag('height', '800'));
const themes = (process.env.THEMES ?? 'light,aurora,dark').split(',');
mkdirSync(out, { recursive: true });

const RUN_ID = 'run-live-2f7';
const CONVERSATION_ID = 'conv-release-211';
const now = Date.now();
const iso = (agoMs) => new Date(now - agoMs).toISOString();

const conversations = [
  { id: CONVERSATION_ID, title: '核对 release/2.11 发布清单', updated_at: iso(70_000), workspace: 'D:\\Atlas', pinned: true, archived: false, permission_mode: 'ask_writes', sandbox: { type: 'ssh-bwrap' } },
  { id: 'conv-sidebar', title: '重构侧栏导航与设置页', updated_at: iso(38 * 60_000), workspace: 'D:\\Atlas', archived: false, permission_mode: 'ask_writes' },
  { id: 'conv-weekly', title: '整理本周周报并附上演示截图', updated_at: iso(26 * 3_600_000), workspace: 'D:\\Atlas\\docs', archived: false },
  { id: 'conv-memory', title: '梳理长期记忆里的偏好条目', updated_at: iso(3 * 86_400_000), workspace: 'D:\\Atlas', archived: false },
];

const messages = [
  {
    id: 'm-1', conversation_id: CONVERSATION_ID, role: 'user', created_at: iso(9 * 60_000),
    content: '把 release/2.11 上这批改动整理成发布清单，顺手检查有没有遗漏的迁移脚本。',
  },
  {
    id: 'm-2', conversation_id: CONVERSATION_ID, role: 'assistant', created_at: iso(8.4 * 60_000),
    content: [
      '我看了 `release/2.11` 上的 7 个提交，改动集中在三处：',
      '',
      '- **会话恢复**：运行游标现在会写入本地，重开窗口能接着看；',
      '- **任务面板**：悬浮 Inspector 与左栏圆角对齐，宽度仍然可拖；',
      '- **迁移脚本**：`20261118_add_run_cursor.py` 已经在提交里，但 `alembic/versions` 的索引还没补上。',
      '',
      '发布前建议先跑一次 `pytest -q core/tests`，再确认桌面端的自动更新清单。',
    ].join('\n'),
  },
  {
    id: 'm-3', conversation_id: CONVERSATION_ID, role: 'user', created_at: iso(2.5 * 60_000),
    content: '继续，把风险项也列出来，需要我确认的地方直接问我。',
  },
];

const models = [{ id: 'atlas-v4', name: 'Atlas V4', provider: 'atlas', atlas_provider: 'atlas' }];
const tools = [
  { name: 'local_shell', description: '运行本地命令', server: 'local', input_schema: {} },
  { name: 'local_file', description: '读取与检索工作区文件', server: 'local', input_schema: {} },
  { name: 'local_edit', description: '编辑工作区文件', server: 'local', input_schema: {} },
];

// One realistic run: streaming reply, two folded tool rows, an artifact, then a
// high-risk approval that the user still has to decide.
const events = [
  { event: 'run.started', data: {} },
  { event: 'run.status', data: { status: 'running' } },
  { event: 'run.phase', data: { phase: 'execution' } },
  { event: 'message.delta', data: { content: '风险集中在两处：**迁移脚本顺序**和**远端分支状态**。' } },
  { event: 'message.delta', data: { content: ' 我先把工具链和提交范围核对一遍。' } },
  { event: 'tool.started', data: { tool_call_id: 'call-log', name: 'local_shell', arguments: { command: 'git log --oneline origin/release/2.11..HEAD' } } },
  { event: 'tool.completed', data: { tool_call_id: 'call-log', name: 'local_shell', result: { stdout: 'a1f2c9d 会话恢复游标\n8be40f1 悬浮 Inspector\nc37d0aa 侧栏合并为单层\n0f5b7e2 迁移脚本' }, execution: { exit_code: 0, state: 'done' } } },
  { event: 'message.delta', data: { content: ' 提交范围与发布清单一致，工具链也正常。' } },
  { event: 'tool.started', data: { tool_call_id: 'call-mig', name: 'local_file', arguments: { action: 'search', pattern: 'alembic|migrat', path: 'core' } } },
  { event: 'tool.completed', data: { tool_call_id: 'call-mig', name: 'local_file', result: { matches: ['core/migrations/20261118_add_run_cursor.py', 'core/migrations/index.json'] }, execution: { state: 'done' } } },
  { event: 'message.delta', data: { content: '\n\n清单已经写好；把 7 个提交推到远端 release 分支会触发 CI，需要你确认。' } },
  { event: 'approval.required', data: {
    approval_id: 'apr-push', tool_call_id: 'call-push', tool: 'local_shell',
    input: { command: 'git push origin release/2.11' },
    risk: 'high', allow_session_available: true,
    reason: '发布清单已核对，准备推送远端分支',
    description: '将本地 7 个提交推送到远端 release/2.11，会触发 CI 并刷新自动更新清单。',
  } },
  { event: 'run.status', data: { status: 'waiting' } },
];

function eventEnvelopes() {
  return events.map((entry, index) => ({
    type: 'agent_event', event_id: `evt-${index + 1}`, run_id: RUN_ID,
    sequence: index + 1, timestamp: iso((events.length - index) * 900), event: entry.event, data: entry.data,
  }));
}

const CORS = {
  'access-control-allow-origin': '*',
  'access-control-allow-methods': 'GET,POST,PUT,PATCH,DELETE,OPTIONS',
  'access-control-allow-headers': '*',
};

const json = (route, body, status = 200) => route.fulfill({
  status, headers: { ...CORS, 'content-type': 'application/json; charset=utf-8' }, body: JSON.stringify(body),
});

async function mockApi(route) {
  const request = route.request();
  if (request.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: CORS, body: '' });
  const path = new URL(request.url()).pathname;
  if (path === '/api/health') return json(route, { ok: true, protocol_version: '1.2', agent_runtime: 'atlas' });
  if (path === '/api/runtime/protocol') return json(route, { version: '1.2' });
  if (path === '/api/settings/configuration') return json(route, {
    models, current: 'atlas-v4', gateway_base_url: 'http://127.0.0.1:8765', api_key_configured: true,
    compression_model: '', subagents_enabled: true, subagent_default_model: 'atlas-v4', subagent_max_concurrent: 8,
  });
  if (path === '/api/models') return json(route, { models, current: 'atlas-v4' });
  if (path === '/api/providers') return json(route, []);
  if (path === '/api/models/reasoning-stages') return json(route, { enabled: true, planning: 'high', execution: 'medium', verification: 'high' });
  if (path === '/api/tools') return json(route, { servers: ['local'], tool_count: tools.length, tools });
  if (path === '/api/skills') return json(route, { skills: [{ name: 'release-check', description: '发布前检查清单', path: 'D:\\Atlas\\skills\\release-check' }] });
  if (path === '/api/agent/capabilities') return json(route, { capabilities: [] });
  if (path === '/api/profiles') return json(route, { profiles: [] });
  if (path === '/api/recipes') return json(route, { recipes: [] });
  if (path === '/api/commands') return json(route, { commands: [] });
  if (path === '/api/conversations') return json(route, conversations);
  if (path === `/api/conversations/${CONVERSATION_ID}/messages`) return json(route, messages);
  if (path.match(/\/api\/conversations\/[^/]+\/goal$/)) return json(route, { goal: null, steps: [] });
  if (path.match(/\/api\/conversations\/[^/]+\/branches$/)) return json(route, []);
  if (path === '/api/conversation-activity') return json(route, { items: [{ conversation_id: CONVERSATION_ID, run_id: RUN_ID, status: 'waiting', waiting_for: 'approval' }] });
  if (path === '/api/approvals') return json(route, { pending: [] });
  if (path === `/api/runs/${RUN_ID}/changes`) return json(route, { files: [
    { path: 'frontend/src/renderer/shell/Sidebar.tsx', additions: 84, deletions: 41, status: 'modified' },
    { path: 'frontend/src/renderer/shell/Inspector.tsx', additions: 26, deletions: 12, status: 'modified' },
    { path: 'core/migrations/20261118_add_run_cursor.py', additions: 58, deletions: 0, status: 'added' },
  ] });
  if (path === '/api/artifact-sites') return json(route, { sites: [], hosting: { adapter: 'filesystem', target_root: '', public_base_url: '', terms_title: '', terms_text: '', terms_url: '', terms_version: '' } });
  if (path === '/api/projects') return json(route, { projects: [] });
  if (path === '/api/library') return json(route, { items: [], categories: [], inbox: '', report: null });
  if (path === '/api/u4/proposals') return json(route, { proposals: [] });
  if (path === '/api/u4/settings') return json(route, { advisor_model: '' });
  if (path === '/api/u6/environment') return json(route, { is_git: true, changed: 2, languages: ['TypeScript', 'Python'] });
  if (path === '/api/u6/whatsnew') return json(route, { source: 'mock', highlights: [], changelog: '' });
  if (path === '/api/u6/keybindings') return json(route, { bindings: {} });
  if (path === '/api/diagnostics/alerts') return json(route, { unread: 0, alerts: [] });
  if (path === '/api/diagnostics/tasks') return json(route, { tasks: [] });
  if (path === '/api/diagnostics') return json(route, { alerts: [], tasks: [] });
  if (path === '/api/automations/inbox/unread-count') return json(route, { unread: 0 });
  if (path === '/api/automations') return json(route, { automations: [], items: [] });
  if (path === '/api/schedules') return json(route, { schedules: [], items: [] });
  if (path === '/api/busy') return json(route, { busy: false });
  if (path === '/api/expert-mode') return json(route, { enabled: false, status: 'idle', workflow: null });
  if (path === '/api/ui/conversation-metadata') return json(route, { metadata: {} });
  if (path === '/api/terminal-pty/jobs') return json(route, { jobs: [] });
  if (path === '/api/ide/status') return json(route, { status: 'ok', servers: [] });
  if (path === '/api/computer/status') return json(route, { status: 'idle' });
  if (path === '/api/computer/teach') return json(route, { steps: [] });
  if (path === '/api/personal-todos') return json(route, { items: [] });
  if (/\/peer-inbox$/.test(path)) return json(route, { messages: [] });
  if (/\/pr$/.test(path)) return json(route, { pull_request: null });
  if (path.startsWith('/api/artifacts')) return json(route, { artifacts: [] });
  if (path.startsWith('/api/runs/')) return json(route, {});
  // Unknown mock endpoints still answer success so no real backend is ever contacted.
  return json(route, { items: [], results: [], pending: [], projects: [], conversations: [], skills: [], tools: [], memories: [], entries: [], runs: [], files: [], models: [], providers: [], sessions: [], agents: [], plugins: [], templates: [], recipes: [], profiles: [], commands: [], automations: [], schedules: [], devices: [], groups: [], events: [], history: [], messages: [], branches: [], goals: [], steps: [], tasks: [], boards: [], cards: [], outputs: [], artifacts: [], channels: [], integrations: [], hooks: [], workspaces: [], labels: [], notes: [], jobs: [], alerts: [], proposals: [], metadata: {}, unread: 0, busy: false, status: 'idle', source: 'mock', highlights: [], changelog: '', total: 0, count: 0, ok: true });
}

const browser = await chromium.launch({ channel: 'msedge', headless: true });
for (const theme of themes) {
  const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1.5 });
  await page.addInitScript((appearance) => {
    localStorage.setItem('atlas.preference.appearance', appearance);
    localStorage.setItem('atlas.preference.theme-mode', 'manual');
    localStorage.setItem('atlas.preference.canvas', 'true');
    localStorage.setItem('atlas.preference.sidebar-mini', 'false');
    localStorage.removeItem('atlas.runtime.cursor.run-live-2f7');
    localStorage.setItem('atlas.preference.inspector-width.conv-release-211', '480');
    localStorage.setItem('atlas.preference.statusbar-visible', 'false');
  }, theme);
  page.on('pageerror', (error) => console.warn('[ui-shots-live] ' + String(error?.stack || error).split(String.fromCharCode(10)).slice(0, 6).join(' | ')));
  await page.route('**/api/**', mockApi);
  await page.route('http://127.0.0.1:8765/**', mockApi);
  await page.route('http://localhost:8765/**', mockApi);
  await page.routeWebSocket('**/ws/chat', (socket) => {
    socket.onMessage((message) => {
      let payload = {};
      try { payload = JSON.parse(String(message)); } catch { /* ignore */ }
      if (payload.type !== 'resume') return;
      const envelopes = eventEnvelopes();
      envelopes.forEach((envelope, index) => {
        setTimeout(() => { try { socket.send(JSON.stringify(envelope)); } catch { /* page closed */ } }, 120 + index * 110);
      });
    });
  });
  await page.goto('http://127.0.0.1:5173', { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(900);
  const recent = page.locator('[aria-label="历史任务"] button').filter({ hasText: '核对 release/2.11' }).first();
  if (await recent.count()) await recent.click();
  else await page.locator('[aria-label="历史任务"] button').first().click();
  await page.waitForTimeout(1800);
  const summaryClose = page.getByRole('button', { name: '关闭置顶摘要' }).first();
  if (await summaryClose.count()) { await summaryClose.click().catch(() => undefined); await page.waitForTimeout(200); }
  const approval = page.getByText('需要你确认', { exact: false }).first();
  if (await approval.count()) await approval.waitFor({ state: 'visible', timeout: 5000 }).catch(() => undefined);
  const trajectory = page.getByRole('tab', { name: '轨迹' }).first();
  if (await trajectory.count()) { await trajectory.click().catch(() => undefined); await page.waitForTimeout(450); }
  await page.evaluate(() => {
    const thread = document.querySelector('[aria-label="任务活动"]');
    if (!thread) return;
    const text = Array.from(thread.querySelectorAll('p')).find((el) => el.textContent && el.textContent.includes('需要你确认'));
    const card = text ? text.closest('[class*="rounded-2xl"]') : null;
    if (!card) { thread.scrollTop = thread.scrollHeight; return; }
    const offset = card.getBoundingClientRect().top - thread.getBoundingClientRect().top + thread.scrollTop;
    thread.scrollTop = Math.max(0, offset - thread.clientHeight + 4);
  });
  await page.waitForTimeout(300);
  await page.screenshot({ path: join(out, `live-chat-${theme}.png`) });
  await page.close();
}
await browser.close();
console.log(`saved live-chat-{${themes.join(',')}}.png to ${out} (${width}x${height})`);
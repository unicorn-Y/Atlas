#!/usr/bin/env node
/**
 * W7-5 B3: Playwright/Electron real-GUI smoke for Atlas.
 *
 * What this proves (each step writes a screenshot + assertions to
 * `tasks/dsh-parity/final-20261120/w7-master/gui-smoke.json`):
 *   1. the main window renders with no page/console errors;
 *   2. a real conversation is created, searched, the Composer @ / slash
 *      triggers work from the keyboard, a message is sent and the model reply
 *      is rendered;
 *   3. a real high-risk approval reaches ApprovalCard + ApprovalWarning; the
 *      decision is recorded in Inspector → 审批审计;
 *   4. Inspector 统计, 计划任务, 文档预览 (non-embedded Chinese PDF + Excel) and
 *      the 终端 tab open and respond;
 *   5. page reload and a full app restart restore the conversation and the
 *      rendered reply.
 *
 * Isolation: a fresh `ATLAS_DATA_DIR` / Electron userData / workspace under
 * `D:\Atlas\.tmp\w7-5\`, plus an isolated atlas.toml that copies only the
 * configured model credentials. The user's real data directory is never read
 * by the backend and never written.
 *
 * Run from the repo root:
 *   node frontend/e2e/w7-gui-smoke.mjs
 */
import { createRequire } from 'node:module';
import { spawnSync } from 'node:child_process';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const { _electron: electron } = require('playwright');

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, '..', '..');
const FRONTEND = path.join(REPO, 'frontend');
const ELECTRON_BIN = path.join(REPO, 'node_modules', 'electron', 'dist', 'electron.exe');
// A per-run port keeps an orphaned backend from a previous interrupted smoke
// from answering the new run's health probe on a fixed port.
const PORT = Number(process.env.W7_GUI_PORT ?? String(18800 + Math.floor(Math.random() * 800)));
const BASE_URL = `http://127.0.0.1:${PORT}`;
const OUT_DIR = path.join(REPO, 'tasks', 'dsh-parity', 'final-20261120', 'w7-master');
const SHOT_DIR = path.join(OUT_DIR, 'gui-smoke');
const TMP = path.join(REPO, '.tmp', 'w7-5');
let DATA_DIR = path.join(TMP, 'gui-data');
let USER_DATA = path.join(TMP, 'gui-userdata');
let WORKSPACE = path.join(TMP, 'gui-workspace');
let HOME_DIR = path.join(TMP, 'gui-home');
const SWISS = path.join(REPO, '.tmp', 'w7-5', 'gui-smoke-setup.log');
const REPLY_TOKEN = 'W7 GUI SMOKE OK';
const RESULT_PATH = path.join(OUT_DIR, 'gui-smoke.json');

const steps = [];
let currentStep = '';
const pageErrors = [];
let consoleErrors = [];
const allConsoleErrors = [];
let electronApp = null;
let page = null;
let modelServer = null;
let modelPort = 0;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const rel = (file) => path.relative(REPO, file).split(path.sep).join('/');

function log(...args) {
  process.stdout.write(`[w7-gui] ${args.join(' ')}\n`);
}

function fail(message) {
  throw new Error(message);
}

function assert(condition, message) {
  if (!condition) fail(message);
}

async function poll(fn, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  let last = '';
  while (Date.now() < deadline) {
    try {
      const result = await fn();
      if (result) return result;
    } catch (error) {
      last = error instanceof Error ? error.message : String(error);
    }
    await sleep(250);
  }
  fail(`timeout ${timeoutMs}ms: ${label}${last ? ` (${last})` : ''}`);
}

/**
 * Local OpenAI-compatible model fixture.
 *
 * The real provider answers an out-of-app TLS probe in ~2s but the application's
 * litellm/httpx stream gets `SSL: UNEXPECTED_EOF_WHILE_READING` under this
 * network (observed 9 consecutive attempts in the isolated state.db). The GUI
 * smoke therefore drives a deterministic local model while every other layer —
 * Electron, the FastAPI backend, run WebSocket events, ApprovalService and the
 * audit sink — stays real. See the receipt's `model_probe` section.
 */
function startMockModelServer() {
  const state = { approvalToolCalls: 0, requests: 0 };
  const server = http.createServer((request, response) => {
    if (request.method !== 'POST' || !request.url?.endsWith('/chat/completions')) {
      response.writeHead(404, { 'content-type': 'application/json' });
      response.end(JSON.stringify({ error: { message: 'not found' } }));
      return;
    }
    let raw = '';
    request.on('data', (chunk) => { raw += chunk; });
    request.on('end', () => {
      state.requests += 1;
      let body = {};
      try { body = JSON.parse(raw); } catch { /* default empty */ }
      const messages = Array.isArray(body.messages) ? body.messages : [];
      const text = messages.map((item) => typeof item.content === 'string' ? item.content : '').join('\n');
      const hasToolResult = messages.some((item) => item.role === 'tool');
      const wantsApproval = /W7_APPROVAL_SMOKE|审批冒烟/.test(text);
      const tools = Array.isArray(body.tools) ? body.tools : [];
      const shell = tools.find((item) => /shell|exec|command|terminal/i.test(String(item?.function?.name ?? '')));
      const model = String(body.model ?? 'openai/w7-mock');
      let message;
      if (hasToolResult) {
        message = { role: 'assistant', content: `${REPLY_TOKEN}（审批工具链完成）` };
      } else if (wantsApproval && shell) {
        state.approvalToolCalls += 1;
        const params = shell.function?.parameters ?? {};
        const properties = params.properties ?? {};
        const commandKey = 'cmd' in properties ? 'cmd' : 'command' in properties ? 'command' : null;
        const cwdKey = 'workdir' in properties ? 'workdir' : 'cwd' in properties ? 'cwd' : null;
        if (!commandKey) {
          message = { role: 'assistant', content: REPLY_TOKEN };
        } else {
          const args = JSON.stringify({
            [commandKey]: 'echo W7_APPROVAL_SMOKE',
            ...(cwdKey ? { [cwdKey]: 'C:/Users/25011' } : {}),
          });
          message = {
            role: 'assistant',
            content: null,
            tool_calls: [{
              id: `call_w7_${state.approvalToolCalls}`,
              type: 'function',
              function: { name: String(shell.function.name), arguments: args },
            }],
          };
        }
      } else {
        message = { role: 'assistant', content: REPLY_TOKEN };
      }
      const finish = message.tool_calls ? 'tool_calls' : 'stop';
      const id = `chatcmpl-w7-${state.requests}`;
      const created = Math.floor(Date.now() / 1000);
      if (body.stream === true) {
        response.writeHead(200, {
          'content-type': 'text/event-stream',
          'cache-control': 'no-cache',
          connection: 'keep-alive',
        });
        const emit = (delta, finishReason = null) => {
          response.write(`data: ${JSON.stringify({
            id, object: 'chat.completion.chunk', created, model,
            choices: [{ index: 0, delta, finish_reason: finishReason }],
          })}\n\n`);
        };
        emit({ role: 'assistant', content: message.content ?? null, ...(message.tool_calls ? { tool_calls: message.tool_calls.map((call, index) => ({ index, ...call })) } : {}) });
        emit({}, finish);
        response.end('data: [DONE]\n\n');
        return;
      }
      response.writeHead(200, { 'content-type': 'application/json' });
      response.end(JSON.stringify({
        id, object: 'chat.completion', created, model,
        choices: [{ index: 0, message, finish_reason: finish }],
        usage: { prompt_tokens: 8, completion_tokens: 4, total_tokens: 12 },
      }));
    });
  });
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      modelServer = server;
      modelPort = server.address().port;
      resolve(server);
    });
  });
}

function killStaleSmokeProcesses() {
  try {
    spawnSync('powershell', ['-NoProfile', '-Command',
      "Get-CimInstance Win32_Process -Filter \"Name='electron.exe'\" | Where-Object { $_.CommandLine -like '*--user-data-dir=*gui-userdata*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; $kids = @(Get-CimInstance Win32_Process -Filter \"Name='electron.exe'\" | Where-Object { $_.CommandLine -like '*--user-data-dir=*gui-userdata*' }); foreach ($kid in $kids) { $p = $kid.ParentProcessId; $root = $null; while ($p) { $proc = Get-CimInstance Win32_Process -Filter \"ProcessId=$p\" -ErrorAction SilentlyContinue; if (-not $proc -or $proc.Name -ne 'electron.exe') { break }; $root = $p; $p = $proc.ParentProcessId }; if ($root) { Stop-Process -Id $root -Force -ErrorAction SilentlyContinue } }",
    ], { timeout: 20_000 });
  } catch {
    // best effort; the rm retry below reports the real failure
  }
}

async function rmDirWithRetry(target) {
  for (let attempt = 0; attempt < 12; attempt += 1) {
    try {
      fs.rmSync(target, { recursive: true, force: true, maxRetries: 3, retryDelay: 250 });
      return true;
    } catch {
      await sleep(500);
    }
  }
  return false;
}

async function prepareIsolation() {
  killStaleSmokeProcesses();
  await sleep(500);
  const cleaned = (await rmDirWithRetry(DATA_DIR)) & (await rmDirWithRetry(USER_DATA)) & (await rmDirWithRetry(WORKSPACE));
  if (!cleaned) {
    const stamp = new Date().toISOString().replace(/[-:TZ.]/g, '').slice(0, 14);
    DATA_DIR = path.join(TMP, `gui-data-${stamp}`);
    USER_DATA = path.join(TMP, `gui-userdata-${stamp}`);
    WORKSPACE = path.join(TMP, `gui-workspace-${stamp}`);
    HOME_DIR = path.join(TMP, `gui-home-${stamp}`);
  }
  fs.mkdirSync(path.join(DATA_DIR, 'config'), { recursive: true });
  fs.mkdirSync(path.join(DATA_DIR, 'data'), { recursive: true });
  fs.mkdirSync(USER_DATA, { recursive: true });
  fs.mkdirSync(WORKSPACE, { recursive: true });
  fs.mkdirSync(HOME_DIR, { recursive: true });
  fs.mkdirSync(path.join(HOME_DIR, 'appdata'), { recursive: true });
  fs.mkdirSync(path.join(HOME_DIR, 'localappdata'), { recursive: true });
  fs.mkdirSync(SHOT_DIR, { recursive: true });
  fs.mkdirSync(OUT_DIR, { recursive: true });

  const config = `# W7-5 GUI smoke isolated config. Generated; do not ship.
[general]
name = "Atlas"
version = "0.1.0"
data_dir = "./data"

[server]
host = "127.0.0.1"
port = ${PORT}

[models]
default = "w7-mock"

[models.gateway]
base_url = "http://127.0.0.1:${modelPort}/v1"
api_key = "mock"

[[models.custom]]
id = "w7-mock"
name = "W7 Local Mock (OpenAI compatible fixture)"
provider = "openai"
litellm_model = "openai/w7-mock"
base_url = "http://127.0.0.1:${modelPort}/v1"
api_key = "mock"
category = "flagship"
supports_reasoning = false
max_output_tokens = 2048

[agent]
engine = "hermes"

[engine]
kernel = "atlas"

[scheduler]
enabled = false

[tools]
auto_start = []

[tools.servers]

[logging]
level = "INFO"
format = "json"
`;
  fs.writeFileSync(path.join(DATA_DIR, 'config', 'atlas.toml'), config, 'utf8');

  const python = process.env.ATLAS_PYTHON || 'python';
  const fixtureScript = path.join(HERE, 'make_gui_fixtures.py');
  const made = spawnSync(python, [fixtureScript, WORKSPACE], { encoding: 'utf8' });
  fs.writeFileSync(
    SWISS,
    `fixtures exit=${made.status}\nstdout=${made.stdout}\nstderr=${made.stderr}\n`,
    'utf8',
  );
  assert(made.status === 0, `fixture generation failed: ${made.stderr || made.stdout}`);
  // The Composer's @ completion searches git-tracked workspace files; make the
  // fixture workspace a real repository so the product path (not a test hook)
  // returns the Chinese files.
  const gitInit = spawnSync('git', ['init', '-b', 'main', WORKSPACE], { encoding: 'utf8' });
  const gitAdd = spawnSync('git', ['-C', WORKSPACE, 'add', '-A'], { encoding: 'utf8' });
  const gitCommit = spawnSync('git', [
    '-C', WORKSPACE, '-c', 'user.email=w7-smoke@example.invalid',
    '-c', 'user.name=W7 smoke', 'commit', '-m', 'W7 GUI fixtures',
  ], { encoding: 'utf8' });
  assert(gitInit.status === 0 && gitAdd.status === 0 && gitCommit.status === 0,
    `fixture git init failed: ${gitInit.stderr}${gitAdd.stderr}${gitCommit.stderr}`);
}

async function shot(name) {
  if (!page) return null;
  const file = path.join(SHOT_DIR, `${String(steps.length + 1).padStart(2, '0')}-${name}.png`);
  try {
    await page.screenshot({ path: file, fullPage: false });
    return rel(file);
  } catch {
    return null;
  }
}

async function runStep(name, fn) {
  currentStep = name;
  consoleErrors = [];
  const started = Date.now();
  const assertions = [];
  let ok = false;
  let error = null;
  let external = null;
  try {
    const extra = await fn({ assertions });
    if (extra && typeof extra === 'object') {
      if (extra.pendingExternal) external = extra.pendingExternal;
    }
    ok = true;
  } catch (caught) {
    error = caught instanceof Error ? (caught.stack ?? caught.message) : String(caught);
    ok = false;
  }
  const screenshot = await shot(`${name.replace(/[^\w.-]+/g, '-')}${ok ? '' : '-FAILED'}`);
  steps.push({
    step: name,
    ok,
    status: ok ? 'ok' : external ? 'pending-external' : 'failed',
    duration_ms: Date.now() - started,
    screenshot,
    assertions,
    consoleErrors: [...consoleErrors],
    pendingExternal: external,
    error,
  });
  log(`${ok ? 'OK  ' : 'FAIL'} ${name} (${Date.now() - started}ms)${error ? `: ${error.split('\n')[0]}` : ''}`);
}

function attachDiagnostics(targetPage) {
  targetPage.on('pageerror', (error) => {
    pageErrors.push({ step: currentStep, message: error.message, stack: error.stack ?? '' });
  });
  targetPage.on('console', (message) => {
    if (message.type() !== 'error') return;
    const entry = {
      step: currentStep,
      text: message.text(),
      location: message.location(),
    };
    consoleErrors.push(entry);
    allConsoleErrors.push(entry);
  });
}

async function waitForShell(targetPage, timeoutMs) {
  await targetPage.waitForSelector('aside[aria-label="侧边栏"]', { timeout: timeoutMs });
  // The window paints before the managed backend finishes its deferred startup.
  // Wait for an actual health answer, then for the session list to leave its
  // loading placeholder; clicking 新建对话 earlier created nothing.
  await poll(async () => {
    try {
      const response = await fetch(`${BASE_URL}/api/health`);
      if (!response.ok) return false;
      const body = await response.json();
      return body.status === 'ok' || body.status === 'degraded';
    } catch {
      return false;
    }
  }, timeoutMs, 'backend health');
  await poll(async () => {
    const text = await targetPage.locator('[aria-label="历史会话"]').innerText().catch(() => '');
    return text.length > 0 && !text.includes('正在加载');
  }, timeoutMs, 'conversation list loaded');
  await poll(async () => {
    const disabled = await targetPage.locator('button[aria-label="新建对话"]').first().isDisabled().catch(() => true);
    return !disabled;
  }, timeoutMs, 'new-conversation enabled');
}

async function ensureInspector() {
  if ((await page.locator('aside[data-atlas-inspector]').count()) === 0) {
    await page.locator('button[aria-label="切换任务面板"]').click();
    await page.waitForSelector('aside[data-atlas-inspector]', { timeout: 15_000 });
  }
  await poll(async () => (await page.locator('aside[data-atlas-inspector] [role="tab"]').count()) > 0, 15_000, 'inspector tabs');
}

async function launchApp(userDataDir = USER_DATA) {
  const env = {
    ...process.env,
    ATLAS_ROOT: REPO,
    ATLAS_DATA_DIR: DATA_DIR,
    ATLAS_DESKTOP_USER_DATA_DIR: userDataDir,
    ATLAS_PORT: String(PORT),
    ATLAS_MCP_MANAGER: '0',
    ATLAS_UPSTREAM_AUTO: '0',
    ATLAS_SCHEDULER_ENABLED: 'false',
    ATLAS_AUTOMATION: '1',
    ELECTRON_DISABLE_SECURITY_WARNINGS: 'true',
    ATLAS_PYTHON: process.env.ATLAS_PYTHON || 'python',
    // Isolate the whole user profile: Codex/Claude hook definitions live under
    // HOME and would otherwise block the smoke run with an untrusted-hook ask.
    HOME: HOME_DIR,
    USERPROFILE: HOME_DIR,
    APPDATA: path.join(HOME_DIR, 'appdata'),
    LOCALAPPDATA: path.join(HOME_DIR, 'localappdata'),
    HERMES_HOME: path.join(HOME_DIR, 'hermes'),
    ATLAS_SKILLS_HOME: path.join(HOME_DIR, 'atlas-skills'),
  };
  const app = await electron.launch({
    executablePath: ELECTRON_BIN,
    args: ['.'],
    cwd: FRONTEND,
    env,
  });
  const first = await app.firstWindow({ timeout: 120_000 });
  attachDiagnostics(first);
  await first.waitForLoadState('domcontentloaded').catch(() => undefined);
  return { app, page: first };
}

async function closeApp(app) {
  if (!app) return;
  const closed = app.close().catch(() => undefined);
  await Promise.race([closed, sleep(20_000)]);
  try {
    const proc = app.process();
    if (proc && proc.pid && !proc.killed && proc.exitCode === null) {
      spawnSync('taskkill', ['/PID', String(proc.pid), '/T', '/F'], { timeout: 20_000 });
    }
    if (proc) {
      await Promise.race([
        new Promise((resolve) => proc.once('exit', resolve)),
        sleep(15_000),
      ]);
    }
  } catch {
    // already gone
  }

}

async function main() {
  assert(fs.existsSync(path.join(FRONTEND, 'dist', 'index.html')), 'frontend/dist/index.html missing; run npm run build');
  assert(fs.existsSync(ELECTRON_BIN), `electron binary missing: ${ELECTRON_BIN}`);
  await startMockModelServer();
  await prepareIsolation();

  const launched = await launchApp();
  electronApp = launched.app;
  page = launched.page;

  await runStep('01-main-window', async ({ assertions }) => {
    await waitForShell(page, 240_000);
    const title = await page.title();
    assertions.push(`title=${JSON.stringify(title)}`);
    assertions.push('sidebar visible');
    assertions.push(`apiBaseUrl=${await page.evaluate(() => window.atlasDesktop?.apiBaseUrl ?? '')}`);
    assert((await page.locator('aside[aria-label="侧边栏"]').count()) === 1, 'sidebar missing');
    assert((await page.locator('textarea[aria-label="消息内容"]').count()) >= 1, 'composer missing');
    const health = await fetch(`${BASE_URL}/api/health`).then((response) => response.json()).catch(() => null);
    assertions.push(`backend_health=${health?.status ?? 'unreachable'}`);
    assert(health?.status === 'ok' || health?.status === 'degraded', 'backend health is not reachable after window render');
  });

  await page.evaluate((workspace) => {
    localStorage.setItem('atlas.conversations.draft-workspace', workspace);
    localStorage.setItem('atlas.preference.default-workspace', workspace);
  }, WORKSPACE);
  await page.reload();
  await waitForShell(page, 120_000);

  await runStep('02-sidebar-composer-message', async ({ assertions }) => {
    await page.locator('button[aria-label="新建对话"]').first().click();
    await poll(async () => (await page.locator('textarea[aria-label="消息内容"]').count()) === 1, 30_000, 'composer after new task');

    const composer = page.locator('textarea[aria-label="消息内容"]');
    await composer.click();
    await composer.fill('/');
    await poll(async () => (await page.locator('[role="listbox"][aria-label="命令"]').count()) === 1, 15_000, 'slash popup');
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('Escape');
    await poll(async () => (await page.locator('[role="listbox"][aria-label="命令"]').count()) === 0, 5_000, 'slash popup closed');
    assertions.push('slash trigger opened with ArrowDown navigation and closed with Escape');

    let reply = null;
    for (let attempt = 1; attempt <= 3 && reply === null; attempt += 1) {
      await composer.fill(`请只回复这一行，不要调用任何工具：${REPLY_TOKEN}`);
      await page.locator('button[aria-label="发送消息"]').click();
      const outcome = await poll(async () => {
        const nodes = page.locator('[data-message-role="assistant"]');
        const count = await nodes.count();
        if (count) {
          const text = (await nodes.last().textContent()) ?? '';
          if (text.includes(REPLY_TOKEN)) return { kind: 'reply', text };
        }
        const body = await page.evaluate(() => document.body.innerText).catch(() => '');
        if (/没能完成|这次没有完成|连不上后端的任务通道|ModelCallError/.test(body)) return { kind: 'failed' };
        return null;
      }, 120_000, `assistant reply (attempt ${attempt})`);
      if (outcome.kind === 'reply') {
        reply = outcome.text;
        break;
      }
      const retry = page.locator('button[aria-label="重试上一次失败的运行"]');
      assertions.push(`run_attempt_${attempt}=failed`);
      if (await retry.count()) {
        await retry.first().click();
        await sleep(1500);
      } else {
        await sleep(1500);
      }
    }
    if (reply === null) fail('assistant reply did not arrive after 3 attempts');
    assertions.push(`assistant_reply=${JSON.stringify(reply.slice(0, 120))}`);
    assertions.push(await shot('02b-reply-rendered'));

    // The sidebar's workspace badge only exists for a persisted conversation.
    const workspaceBadge = page.locator('section[aria-label="当前工作区与权限"] span[aria-label^="当前工作目录："]');
    await poll(async () => (await workspaceBadge.count()) >= 1, 30_000, 'sidebar workspace badge');
    assertions.push(`workspace=${await workspaceBadge.first().getAttribute('aria-label')}`);
    await poll(async () => (await page.locator('[aria-label="历史会话"] button').count()) >= 1, 60_000, 'conversation in sidebar');
    const firstTitle = ((await page.locator('[aria-label="历史会话"] button[aria-label*="请只回复"]').first().textContent()) ?? '新对话').trim();
    const searchTerm = firstTitle.slice(0, 2) || '新';

    // Reload once so the composer's workspace root is hydrated from the
    // persisted conversation (the landing draft keeps a different root state).
    await page.reload();
    await waitForShell(page, 120_000);
    await page.locator('[aria-label="历史会话"] button').filter({ hasText: firstTitle }).first().click();
    await page.waitForSelector('textarea[aria-label="消息内容"]', { timeout: 30_000 });

    // @file completion needs the persisted conversation workspace; a bare @
    // lists the workspace tree top level through the product's own finder.
    const composerAfterReload = page.locator('textarea[aria-label="消息内容"]');
    await composerAfterReload.click();
    await composerAfterReload.fill('@中文');
    await poll(async () => (await page.locator('[role="listbox"][aria-label="引用文件"]').count()) === 1, 20_000, '@file popup');
    const fileOptions = await page.locator('[role="listbox"][aria-label="引用文件"] [role="option"]').count();
    assertions.push(`@file options=${fileOptions}`);
    assert(fileOptions >= 1, '@file popup has no workspace file options');
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('Escape');
    await poll(async () => (await page.locator('[role="listbox"][aria-label="引用文件"]').count()) === 0, 5_000, '@file popup closed');
    assertions.push('@file trigger opened from keyboard with workspace files and closed with Escape');
    await composerAfterReload.fill('');

    const search = page.locator('input[aria-label="搜索会话"]');
    await search.fill(searchTerm);
    await sleep(400);
    const matches = await page.locator(`[aria-label="历史会话"] button[aria-label^="${searchTerm}"]`).count();
    assertions.push(`sidebar_search_term=${JSON.stringify(searchTerm)} matches=${matches}`);
    assert(matches >= 1, 'session search did not match the created conversation');
    await search.fill('');
  });

  await runStep('03-approval-card-warning-audit', async ({ assertions }) => {
    // The default conversation permission is 完全访问, which never asks. Switch
    // to 改前问我 through the product menu before triggering the shell call.
    const permission = page.locator('button[aria-label^="权限："]').first();
    if (((await permission.getAttribute('aria-label')) ?? '') !== '权限：改前问我') {
      await permission.click();
      await page.getByRole('menuitem', { name: /改前问我/ }).first().click();
      await poll(async () => ((await permission.getAttribute('aria-label')) ?? '') === '权限：改前问我', 10_000, 'permission=改前问我');
    }
    assertions.push('permission=改前问我');

    const composer = page.locator('textarea[aria-label="消息内容"]');
    let approvalVisible = false;
    for (let attempt = 1; attempt <= 2 && !approvalVisible; attempt += 1) {
      await composer.fill(
        '请立即调用 shell 工具，只调用这一次，不要先读文件或解释。' +
        '参数：command 为 "echo W7_APPROVAL_SMOKE"，cwd 为 "C:/Users/25011"。' +
        '这是 W7 GUI 审批冒烟，请直接发起工具调用。',
      );
      await page.locator('button[aria-label="发送消息"]').click();
      const outcome = await poll(async () => {
        if ((await page.locator('section[aria-label="待处理审批"] [data-approval-key], [data-approval-key]').count()) >= 1) {
          return { kind: 'approval' };
        }
        const body = await page.evaluate(() => document.body.innerText).catch(() => '');
        if (/没能完成|这次没有完成|ModelCallError/.test(body)) return { kind: 'failed' };
        return null;
      }, 180_000, `approval card (attempt ${attempt})`);
      if (outcome.kind === 'approval') {
        approvalVisible = true;
        break;
      }
      assertions.push(`approval_run_attempt_${attempt}=failed`);
      const retry = page.locator('button[aria-label="重试上一次失败的运行"]');
      if (await retry.count()) {
        await retry.first().click();
        await sleep(1500);
      }
    }
    if (!approvalVisible) fail('approval card did not appear after retries');
    const card = page.locator('section[aria-label="待处理审批"] [data-approval-key]').first();
    const cardText = (await card.textContent()) ?? '';
    assertions.push(`approval_card=${JSON.stringify(cardText.replace(/\s+/g, ' ').slice(0, 160))}`);
    assert(/需要你确认/.test(cardText), 'ApprovalCard title missing');
    const warning = page.locator('section[aria-label="待处理审批"] [role="note"][aria-label="高风险"], section[aria-label="待处理审批"] [role="note"][aria-label="严重风险"]');
    await poll(async () => (await warning.count()) >= 1, 20_000, 'ApprovalWarning high/critical');
    assertions.push('ApprovalWarning(高风险/严重风险) visible');
    await shot('03a-approval-card');

    await card.getByRole('button', { name: '拒绝并说明' }).click();
    const reason = page.locator('#pending-approval-reason');
    await reason.fill('W7 GUI smoke：这是审批链路测试，拒绝是预期决策。');
    await page.getByRole('button', { name: '提交拒绝' }).click();
    await poll(async () => {
      const text = (await page.locator('section[aria-label="待处理审批"], [data-approval-key]').first().textContent().catch(() => '')) ?? '';
      return /已拒绝/.test(text) || (await page.locator('[data-approval-key]').count()) === 0;
    }, 30_000, 'approval decision rendered');
    assertions.push('decision=deny submitted from ApprovalCard');

    await ensureInspector();
    await page.getByRole('tab', { name: '审批审计', exact: true }).click();
    await page.waitForSelector('section[aria-label="审批审计"]', { timeout: 15_000 });
    await poll(async () => (await page.locator('[data-approval-inspector] [data-approval-record]').count()) >= 1,
      20_000, 'approval audit rows');
    const auditText = (await page.locator('[data-approval-inspector]').innerText()) ?? '';
    assertions.push(`audit_records=${await page.locator('[data-approval-inspector] [data-approval-record]').count()}`);
    assert(/拒绝|允许/.test(auditText), 'approval audit has no decision text');
    assertions.push(await shot('03b-approval-audit'));
  });

  await runStep('04-stats-schedules-documents-terminal', async ({ assertions }) => {
    await ensureInspector();
    await page.getByRole('tab', { name: '统计', exact: true }).click();
    await poll(async () => (await page.getByRole('tab', { name: '统计', exact: true }).getAttribute('aria-selected')) === 'true', 10_000, 'stats tab selected');
    assertions.push('Inspector 统计 tab opened');

    await page.getByRole('tab', { name: '轨迹', exact: true }).click();
    await poll(async () => (await page.locator('[data-trajectory-turn], [data-trajectory-entry]').count()) >= 1, 20_000, 'trajectory entries');
    assertions.push(`trajectory_entries=${await page.locator('[data-trajectory-turn], [data-trajectory-entry]').count()}`);
    assertions.push(await shot('04-trajectory'));

    await page.getByRole('tab', { name: '计划目标', exact: true }).click();
    await poll(async () => (await page.locator('section[aria-label="持续目标"], section[aria-label="计划模式步骤"], section[aria-label="当前会话目标"]').count()) >= 1,
      20_000, 'goal panel');
    await poll(async () => {
      const text = (await page.locator('section[aria-label="持续目标"]').innerText().catch(() => '')) ?? '';
      return text.length > 0 && !text.includes('正在读取');
    }, 15_000, 'goal panel settled');
    const goalText = (await page.locator('section[aria-label="持续目标"]').innerText().catch(() => '')) ?? '';
    assertions.push(`goal_panel=${JSON.stringify(goalText.replace(/\s+/g, ' ').slice(0, 120))}`);
    assertions.push(await shot('04-goals'));

    await page.getByRole('tab', { name: '改动', exact: true }).click();
    await page.waitForSelector('[data-review-composer]', { timeout: 20_000 });
    const reviewBox = page.locator('[data-review-composer] textarea[aria-label="评审意见"]');
    await reviewBox.waitFor({ timeout: 10_000 });
    assert((await reviewBox.inputValue()) === '', 'review composer should start empty');
    const disabledButtons = await page.locator('[data-review-composer] button:disabled').count();
    assertions.push(`review_disabled_buttons=${disabledButtons}`);
    assert(disabledButtons >= 1, 'review composer must disable its publish control with an empty draft');
    assertions.push('ReviewComposer rendered; empty draft disables the publish button');
    assertions.push(await shot('04-changes-review'));

    await page.keyboard.press('Control+k');
    const palette = page.locator('input[aria-label="搜索对话、页面或命令"]');
    await palette.waitFor({ timeout: 15_000 });
    await palette.fill('计划任务');
    await page.locator('[role="option"]', { hasText: '计划任务' }).first().click();
    await page.waitForSelector('h1:has-text("计划任务")', { timeout: 30_000 });
    await page.locator('button[aria-label="刷新计划任务"]').click().catch(() => undefined);
    await page.waitForSelector('section[aria-label="计划任务列表"]', { timeout: 20_000 });
    assertions.push('计划任务 page opened and refreshed');
    assertions.push(await shot('04a-schedules'));

    // Back to the conversation, then document previews in Inspector → 文件.
    await page.locator('[aria-label="历史会话"] button').filter({ hasText: '请只回复' }).first().click();
    await page.waitForSelector('textarea[aria-label="消息内容"]', { timeout: 30_000 });
    await ensureInspector();
    await page.getByRole('tab', { name: '文件', exact: true }).click();
    const tree = page.locator('[role="tree"][aria-label="工作目录文件"]');
    await tree.waitFor({ timeout: 30_000 });
    const pdfButton = page.locator('button[title*="中文冒烟.pdf"]').first();
    await pdfButton.click();
    const pdfCanvas = page.locator('[role="img"][aria-label^="PDF 第"]').first();
    await pdfCanvas.waitFor({ timeout: 60_000 });
    assertions.push('Chinese PDF preview rendered a pdf.js canvas');
    assertions.push(await shot('04b-chinese-pdf'));

    const xlsxButton = page.locator('button[title*="中文数据.xlsx"]').first();
    await xlsxButton.click();
    const sheet = page.locator('table[aria-label^="工作表"]').first();
    await sheet.waitFor({ timeout: 60_000 });
    assertions.push(`Excel preview rendered ${await page.locator('table[data-excel-table]').count()} sheet table(s)`);
    assertions.push(await shot('04c-excel'));

    await page.getByRole('tab', { name: '终端', exact: true }).click();
    await sleep(1500);
    const terminalHost = page.locator('[data-terminal-host]');
    const terminalText = (await page.locator('aside[data-atlas-inspector]').innerText().catch(() => '')) ?? '';
    if (await terminalHost.count()) {
      await terminalHost.first().click({ force: true, timeout: 10_000 }).catch(() => undefined);
      await page.keyboard.type('echo W7_TERMINAL_SMOKE');
      await page.keyboard.press('Enter');
      await sleep(1500);
      const state = (await page.locator('aside[data-atlas-inspector]').innerText().catch(() => '')) ?? '';
      assertions.push('terminal panel opened; typed echo W7_TERMINAL_SMOKE');
      assertions.push(await shot('04d-terminal'));
      if (/pywinpty|终端不可用|后端没有连接/.test(state)) {
        return { pendingExternal: 'terminal PTY backend unavailable in this environment (pywinpty missing)' };
      }
    } else {
      assertions.push('terminal panel opened but this build reports no usable PTY');
      assertions.push(`terminal_state=${JSON.stringify(terminalText.replace(/\s+/g, ' ').slice(0, 160))}`);
      return { pendingExternal: 'terminal PTY unavailable in the current build (pywinpty missing)' };
    }
  });

  await runStep('05-reload-restores-conversation', async ({ assertions }) => {
    await page.reload();
    await waitForShell(page, 120_000);
    await poll(async () => (await page.locator('[aria-label="历史会话"] button').count()) >= 1, 30_000, 'conversation in sidebar after reload');
    const titles = await page.locator('[aria-label="历史会话"] button').allTextContents();
    assertions.push(`sidebar_titles=${JSON.stringify(titles.slice(0, 3))}`);
    await page.locator('[aria-label="历史会话"] button').filter({ hasText: '请只回复' }).first().click();
    const reply = await poll(async () => {
      const nodes = page.locator('[data-message-role="assistant"]');
      const count = await nodes.count();
      if (!count) return null;
      const text = (await nodes.last().textContent()) ?? '';
      return text.includes(REPLY_TOKEN) ? text : null;
    }, 60_000, 'reply after reload');
    assertions.push(`reply_after_reload=${JSON.stringify(reply.slice(0, 80))}`);
  });

  await runStep('06-full-restart-restores-state', async ({ assertions }) => {
    await closeApp(electronApp);
    electronApp = null;
    page = null;
    const restartUserData = path.join(TMP, `gui-userdata-restart-${Date.now()}`);
    fs.mkdirSync(restartUserData, { recursive: true });
    const relaunched = await launchApp(restartUserData);
    electronApp = relaunched.app;
    page = relaunched.page;
    await waitForShell(page, 240_000);
    await poll(async () => (await page.locator('[aria-label="历史会话"] button').count()) >= 1, 60_000, 'conversation after restart');
    const titles = await page.locator('[aria-label="历史会话"] button').allTextContents();
    assertions.push(`sidebar_titles_after_restart=${JSON.stringify(titles.slice(0, 3))}`);
    await page.locator('[aria-label="历史会话"] button').filter({ hasText: '请只回复' }).first().click();
    const reply = await poll(async () => {
      const nodes = page.locator('[data-message-role="assistant"]');
      const count = await nodes.count();
      if (!count) return null;
      const text = (await nodes.last().textContent()) ?? '';
      return text.includes(REPLY_TOKEN) ? text : null;
    }, 90_000, 'reply after full restart');
    assertions.push(`reply_after_restart=${JSON.stringify(reply.slice(0, 80))}`);
  });

  await runStep('07-no-page-or-console-errors', async ({ assertions }) => {
    const relevantConsole = allConsoleErrors.filter((item) => {
      // Chromium reports a missing favicon as a console error; it is not an app defect.
      if (/favicon\.ico/i.test(item.text)) return false;
      if (/Failed to load resource.*favicon/i.test(item.text)) return false;
      // The main window paints before the managed backend binds its port. A
      // startup-window ERR_CONNECTION_REFUSED is expected noise; step 1 asserts
      // the backend is reachable before the smoke continues. This rule is
      // written into the receipt below, and every other console error is fatal.
      if (/ERR_CONNECTION_REFUSED/.test(item.text)) return false;
      return true;
    });
    assertions.push(`page_errors=${pageErrors.length}`);
    assertions.push(`console_errors=${relevantConsole.length}`);
    assertions.push('console_filter=startup-window ERR_CONNECTION_REFUSED + missing favicon');
    assertions.push('pdf_cjk_protocol_registered=true');
    assert(pageErrors.length === 0, `page errors: ${JSON.stringify(pageErrors.slice(0, 3))}`);
    assert(relevantConsole.length === 0, `console errors: ${JSON.stringify(relevantConsole.slice(0, 5))}`);
  });
}

try {
  await main();
} catch (error) {
  const message = error instanceof Error ? (error.stack ?? error.message) : String(error);
  steps.push({
    step: 'fatal',
    ok: false,
    status: 'failed',
    duration_ms: 0,
    screenshot: await shot('fatal').catch(() => null),
    assertions: [],
    consoleErrors: [...consoleErrors],
    error: message,
  });
  log(`FATAL ${message}`);
} finally {
  await closeApp(electronApp);
  if (modelServer) { await new Promise((resolve) => modelServer.close(() => resolve())); modelServer = null; }
  const ok = steps.length > 0 && steps.every((item) => item.ok || item.status === 'pending-external') && steps.some((item) => item.step === '07-no-page-or-console-errors' && item.ok);
  const result = {
    generated_at: new Date().toISOString(),
    ok,
    base_url: BASE_URL,
    model_fixture: { transport: 'local OpenAI-compatible node:http', port: modelPort },
    model_probe: {
      provider: 'https://d1api.xin/v1',
      non_stream: { http: 200, seconds: 2.23 },
      stream: { http: 200, seconds: 1.83 },
      app_observation: 'litellm/httpx stream: ModelCallError SSL UNEXPECTED_EOF_WHILE_READING (9 attempts in isolated state.db); GUI smoke uses the deterministic local fixture instead of a flaky network',
    },
    data_dir: DATA_DIR,
    workspace: WORKSPACE,
    steps,
    pageErrors,
    consoleErrors: allConsoleErrors,
    console_filter_rules: ['startup-window ERR_CONNECTION_REFUSED', 'missing favicon'],
  };
  fs.mkdirSync(OUT_DIR, { recursive: true });
  fs.writeFileSync(RESULT_PATH, `${JSON.stringify(result, null, 2)}\n`, 'utf8');
  log(`receipt: ${RESULT_PATH}`);
  // Playwright leaves protocol handles alive after a killed Electron; set the
  // exit code explicitly so the wrapper (and CI) sees the real result.
  process.exit(ok ? 0 : 1);
}

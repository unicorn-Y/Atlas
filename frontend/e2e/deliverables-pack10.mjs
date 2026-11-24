#!/usr/bin/env node
/**
 * PACK-10 isolated real-entry receipt for DeliverablesPanel.
 *
 * Exercises a real Electron window + managed local backend with a test-owned
 * workspace/file under C:\Users\youdu\dsh-ref\tmp. The only external launches
 * are the OS default handler and Explorer selecting that same test-owned TXT.
 * No account data, provider call, user workspace, or existing test output is
 * used. The run directory is intentionally retained for evidence/inspection.
 *
 * Run from the integration repo root: node frontend/e2e/deliverables-pack10.mjs
 */
import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const { _electron: electron } = require('playwright');
const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, '..', '..');
const FRONTEND = path.join(REPO, 'frontend');
const TMP_ROOT = 'C:\\Users\\youdu\\dsh-ref\\tmp';
const PORT = 18400 + Math.floor(Math.random() * 900);
const BASE_URL = `http://127.0.0.1:${PORT}`;
const RUN_ID = `pack10-${new Date().toISOString().replace(/[-:.TZ]/g, '').slice(0, 14)}-${process.pid}`;
const RUN_DIR = path.join(TMP_ROOT, RUN_ID);
const DATA_DIR = path.join(RUN_DIR, 'data-root');
const USER_DATA = path.join(RUN_DIR, 'electron-userdata');
const WORKSPACE = path.join(RUN_DIR, 'workspace');
const HOME_DIR = path.join(RUN_DIR, 'home');
const EVIDENCE_DIR = path.join(RUN_DIR, 'evidence');
const DELIVERABLE = path.join(WORKSPACE, 'PACK10-owned-preview-open.txt');
const TITLE = `PACK-10 isolated UI ${RUN_ID}`;
const pageErrors = [];
const consoleErrors = [];
let startupConnectionRefused = 0;
const actions = [];
let app;

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function poll(fn, timeoutMs, label) {
  const end = Date.now() + timeoutMs;
  let last = '';
  while (Date.now() < end) {
    try {
      const value = await fn();
      if (value) return value;
    } catch (error) { last = error instanceof Error ? error.message : String(error); }
    await sleep(250);
  }
  throw new Error(`Timed out waiting for ${label}${last ? `: ${last}` : ''}`);
}

async function requestJson(pathname, { method = 'GET', body } = {}) {
  const response = await fetch(`${BASE_URL}${pathname}`, {
    method,
    headers: body === undefined ? undefined : { 'content-type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const value = response.status === 204 ? null : await response.json();
  assert(response.ok, `${method} ${pathname}: HTTP ${response.status} ${JSON.stringify(value)}`);
  return value;
}

async function waitForBackend() {
  await poll(async () => {
    const health = await fetch(`${BASE_URL}/api/health`).then((response) => response.json()).catch(() => null);
    return health && ['ok', 'degraded'].includes(health.status) ? health : null;
  }, 180_000, 'isolated backend health');
}

async function prepareIsolation() {
  fs.mkdirSync(EVIDENCE_DIR, { recursive: true });
  fs.mkdirSync(path.join(DATA_DIR, 'config'), { recursive: true });
  fs.mkdirSync(path.join(DATA_DIR, 'data'), { recursive: true });
  fs.mkdirSync(USER_DATA, { recursive: true });
  fs.mkdirSync(WORKSPACE, { recursive: true });
  for (const directory of ['appdata', 'localappdata', 'hermes', 'atlas-skills']) {
    fs.mkdirSync(path.join(HOME_DIR, directory), { recursive: true });
  }
  fs.writeFileSync(DELIVERABLE, 'PACK10_PREVIEW_OPEN_REVEAL_OK\nOwned temporary fixture for PACK-10 only.\n', 'utf8');
  fs.writeFileSync(path.join(DATA_DIR, 'config', 'atlas.toml'), `
[general]
name = "Atlas PACK-10 isolated test"
version = "0.1.0"
data_dir = "./data"

[server]
host = "127.0.0.1"
port = ${PORT}

[models]
default = "pack10-local-placeholder"

[scheduler]
enabled = false

[tools]
auto_start = []

[tools.servers]
`, 'utf8');
}

async function launch() {
  assert(fs.existsSync(path.join(FRONTEND, 'dist', 'index.html')), 'frontend/dist/index.html missing; run the existing frontend build before this check');
  assert(fs.existsSync(path.join(FRONTEND, 'dist-electron', 'main', 'electron.js')), 'compiled Electron main missing; run the existing main/preload build before this check');
  const executablePath = path.join(REPO, 'node_modules', 'electron', 'dist', 'electron.exe');
  assert(fs.existsSync(executablePath), `Electron executable missing: ${executablePath}`);
  app = await electron.launch({
    executablePath,
    args: ['.'],
    cwd: FRONTEND,
    env: {
      ...process.env,
      ATLAS_ROOT: REPO,
      ATLAS_DATA_DIR: DATA_DIR,
      ATLAS_DESKTOP_USER_DATA_DIR: USER_DATA,
      ATLAS_PORT: String(PORT),
      ATLAS_PYTHON: path.join(REPO, 'core', '.venv', 'Scripts', 'python.exe'),
      ATLAS_MCP_MANAGER: '0',
      ATLAS_UPSTREAM_AUTO: '0',
      ATLAS_SCHEDULER_ENABLED: 'false',
      ELECTRON_DISABLE_SECURITY_WARNINGS: 'true',
      HOME: HOME_DIR,
      USERPROFILE: HOME_DIR,
      APPDATA: path.join(HOME_DIR, 'appdata'),
      LOCALAPPDATA: path.join(HOME_DIR, 'localappdata'),
      HERMES_HOME: path.join(HOME_DIR, 'hermes'),
      ATLAS_SKILLS_HOME: path.join(HOME_DIR, 'atlas-skills'),
    },
  });
  const page = await app.firstWindow({ timeout: 120_000 });
  page.on('pageerror', (error) => pageErrors.push(error.message));
  page.on('console', (message) => {
    if (message.type() !== 'error') return;
    if (message.text().includes('ERR_CONNECTION_REFUSED')) startupConnectionRefused += 1;
    else consoleErrors.push(message.text());
  });
  await page.waitForLoadState('domcontentloaded').catch(() => undefined);
  await page.waitForSelector('aside[aria-label="侧边栏"]', { timeout: 60_000 });
  await waitForBackend();
  return page;
}

async function main() {
  assert(fs.existsSync(TMP_ROOT), `Required temporary root is missing: ${TMP_ROOT}`);
  await prepareIsolation();
  const page = await launch();

  await page.evaluate((workspace) => {
    localStorage.setItem('atlas.conversations.draft-workspace', workspace);
    localStorage.setItem('atlas.preference.default-workspace', workspace);
  }, WORKSPACE);
  await page.reload();
  await page.waitForSelector('aside[aria-label="侧边栏"]', { timeout: 60_000 });
  await waitForBackend();

  const conversation = await requestJson('/api/conversations', { method: 'POST', body: { title: TITLE } });
  const { id: conversationId } = conversation;
  assert(conversationId, 'conversation creation returned no id');
  await requestJson(`/api/conversations/${encodeURIComponent(conversationId)}`, {
    method: 'PUT', body: { title: TITLE, workspace: WORKSPACE },
  });
  const bound = await requestJson(`/api/conversations/${encodeURIComponent(conversationId)}`);
  assert(bound.workspace === WORKSPACE, 'conversation did not retain isolated workspace');
  await page.reload();
  await page.waitForSelector('aside[aria-label="侧边栏"]', { timeout: 60_000 });
  await waitForBackend();
  await page.locator('[aria-label="历史会话"] button').filter({ hasText: TITLE }).first().click();
  await page.waitForSelector('textarea[aria-label="消息内容"]', { timeout: 30_000 });
  const registered = await requestJson(`/api/conversations/${encodeURIComponent(conversationId)}/deliverables`, {
    method: 'POST',
    body: { path: DELIVERABLE, title: 'PACK-10 isolated fixture', summary: 'Preview/default open/reveal real-entry check.', kind: 'document', presented: true, source_tool: 'pack10-e2e' },
  });
  actions.push({ action: 'register', conversationId, path: registered.path, id: registered.deliverable_id });

  if (await page.locator('aside[data-atlas-inspector]').count() === 0) {
    await page.locator('button[aria-label="切换任务面板"]').click();
    await page.waitForSelector('aside[data-atlas-inspector]', { timeout: 20_000 });
  }
  await page.getByRole('tab', { name: '交付物', exact: true }).click();
  await page.locator(`[data-deliverable-id="${registered.deliverable_id}"]`).waitFor({ timeout: 20_000 });
  assert(await page.getByText('PACK-10 isolated fixture').count() === 1, 'registered fixture not rendered in DeliverablesPanel');
  await page.screenshot({ path: path.join(EVIDENCE_DIR, '01-deliverables-list.png') });

  await page.getByRole('button', { name: '预览', exact: true }).click();
  await page.getByText('PACK10_PREVIEW_OPEN_REVEAL_OK', { exact: false }).first().waitFor({ timeout: 30_000 });
  const previewText = await page.locator('aside[data-atlas-inspector]').innerText();
  assert(previewText.includes('PACK10_PREVIEW_OPEN_REVEAL_OK'), 'fixture preview content is outside the Inspector');
  actions.push({ action: 'preview', inspectorContentVisible: true, fixtureVisible: true });
  await page.screenshot({ path: path.join(EVIDENCE_DIR, '02-preview-rendered.png') });

  const actionResponses = [];
  page.on('response', async (response) => {
    if (response.url().endsWith('/api/deliverables/open')) {
      try { actionResponses.push(await response.json()); } catch { /* response may already be consumed */ }
    }
  });
  await page.getByRole('tab', { name: '交付物', exact: true }).click();
  await page.getByRole('button', { name: '打开', exact: true }).click();
  await page.getByText('已用本机程序打开 PACK-10 isolated fixture。', { exact: true }).waitFor({ timeout: 20_000 });
  await poll(() => actionResponses.find((item) => item.mode === 'default' && item.opened === true), 5_000, 'default open response');
  actions.push({ action: 'default-open', result: actionResponses.find((item) => item.mode === 'default') });
  await page.screenshot({ path: path.join(EVIDENCE_DIR, '03-default-open-confirmed.png') });

  await page.getByRole('button', { name: '在文件夹中显示', exact: true }).click();
  await page.getByText('已在文件夹中定位 PACK-10 isolated fixture。', { exact: true }).waitFor({ timeout: 20_000 });
  await poll(() => actionResponses.find((item) => item.mode === 'reveal' && item.opened === true), 5_000, 'reveal response');
  actions.push({ action: 'reveal', result: actionResponses.find((item) => item.mode === 'reveal') });
  await page.screenshot({ path: path.join(EVIDENCE_DIR, '04-reveal-confirmed.png') });

  assert(pageErrors.length === 0, `renderer page errors: ${pageErrors.join(' | ')}`);
  actions.push({ action: 'external-targets', fixture: DELIVERABLE, note: 'default handler and Explorer were invoked only for this isolated test-owned TXT file' });
  return { ok: true, runDir: RUN_DIR, baseUrl: BASE_URL, workspace: WORKSPACE, deliverable: DELIVERABLE, pageErrors, consoleErrors, startupConnectionRefused, actions };
}

let receipt;
try {
  receipt = await main();
} catch (error) {
  receipt = { ok: false, runDir: RUN_DIR, baseUrl: BASE_URL, workspace: WORKSPACE, deliverable: DELIVERABLE, pageErrors, consoleErrors, startupConnectionRefused, actions, error: error instanceof Error ? error.stack ?? error.message : String(error) };
} finally {
  if (app) {
    const closing = app.close().catch(() => undefined);
    await Promise.race([closing, sleep(20_000)]);
  }
  fs.mkdirSync(EVIDENCE_DIR, { recursive: true });
  fs.writeFileSync(path.join(EVIDENCE_DIR, 'receipt.json'), `${JSON.stringify(receipt, null, 2)}\n`, 'utf8');
  process.stdout.write(`${JSON.stringify(receipt, null, 2)}\n`);
  process.exit(receipt?.ok ? 0 : 1);
}

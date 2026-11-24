#!/usr/bin/env node
/**
 * Desktop IPC: real Electron round-trips for the T6-2/T6-4 desktop IPC group
 * (clipboard image readback, file-drag validation, device info, update channel,
 * Windows titlebar overlay).
 *
 * Launches the actual `electron .` main process + production dist with an
 * isolated data/userData/HOME and a loopback port, then drives the preload API
 * (`window.atlasDesktop`) from the renderer page through Playwright. Every call
 * below crosses preload -> ipcRenderer.invoke -> ipcMain.handle; none of them
 * touches real user data.
 *
 * The clipboard probe is deliberately non-destructive: it reads whatever the
 * OS clipboard holds and asserts a controlled result shape (`ok`/`empty`/
 * `too-large`/`error`); it never writes the clipboard.
 *
 * Run from the repo root after `npm run build` in frontend/:
 *   node frontend/e2e/desktop-ipc.mjs --work <dir> --port 18992
 */
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { _electron: electron } = require('playwright');

const here = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(here, '..');
const repoRoot = path.resolve(frontendRoot, '..');

function arg(name, fallback) {
  const index = process.argv.indexOf(`--${name}`);
  return index >= 0 && process.argv[index + 1] ? process.argv[index + 1] : fallback;
}

const PORT = Number(arg('port', process.env.ATLAS_IPC_PORT ?? 18992));
const WORK = path.resolve(arg('work', path.join(os.tmpdir(), `atlas-desktop-ipc-${PORT}`)));
const BASE_URL = `http://127.0.0.1:${PORT}`;
const DATA_DIR = path.join(WORK, 'data');
const USER_DATA = path.join(WORK, 'userdata');
const HOME_DIR = path.join(WORK, 'home');
const DROP_ROOT = path.join(WORK, 'drop-root');
const PYTHON = process.env.ATLAS_PYTHON ?? 'C:/Users/youdu/Atlas/core/.venv/Scripts/python.exe';

for (const dir of [DATA_DIR, USER_DATA, HOME_DIR, path.join(HOME_DIR, 'appdata'), path.join(HOME_DIR, 'localappdata'), DROP_ROOT]) {
  fs.mkdirSync(dir, { recursive: true });
}
fs.writeFileSync(path.join(DROP_ROOT, 'inside.txt'), 'inside', 'utf8');
fs.writeFileSync(path.join(WORK, 'outside.txt'), 'outside', 'utf8');

const summary = { probe: 'desktop-ipc', work: WORK, port: PORT, checks: [], pageErrors: [], result: 'FAIL', reason: null };

function check(name, ok, observed) {
  summary.checks.push({ name, ok, observed });
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name}${observed === undefined ? '' : ` :: ${JSON.stringify(observed)}`}`);
  if (!ok) throw new Error(`${name} failed: ${JSON.stringify(observed)}`);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function pollHealth(timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  let last = null;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`${BASE_URL}/api/health`, { signal: AbortSignal.timeout(3_000) });
      last = { status: response.status };
      if (response.status === 200) return last;
    } catch (error) {
      last = { error: error instanceof Error ? error.message : String(error) };
    }
    await sleep(1_000);
  }
  return last;
}

let app = null;
const watchdog = setTimeout(() => {
  console.log('GLOBAL_TIMEOUT after 360s');
  fs.mkdirSync(WORK, { recursive: true });
  summary.reason ??= 'global timeout';
  fs.writeFileSync(path.join(WORK, 'summary.json'), `${JSON.stringify(summary, null, 2)}\n`, 'utf8');
  try {
    const proc = app?.process?.();
    if (proc?.pid) spawnSync('taskkill', ['/PID', String(proc.pid), '/T', '/F'], { timeout: 20_000 });
  } catch {
    // best effort
  }
  process.exit(3);
}, 360_000);

try {
  const env = {
    ...process.env,
    ATLAS_ROOT: repoRoot,
    ATLAS_DATA_DIR: DATA_DIR,
    ATLAS_DESKTOP_USER_DATA_DIR: USER_DATA,
    ATLAS_PORT: String(PORT),
    ATLAS_PYTHON: PYTHON,
    ATLAS_AUTOMATION: '1',
    ATLAS_MCP_MANAGER: '0',
    ATLAS_UPSTREAM_AUTO: '0',
    ATLAS_SCHEDULER_ENABLED: 'false',
    ATLAS_BOOT_WATCHDOG_S: '180',
    ATLAS_GUI_HIDDEN: '1',
    ELECTRON_DISABLE_SECURITY_WARNINGS: 'true',
    HOME: HOME_DIR,
    USERPROFILE: HOME_DIR,
    APPDATA: path.join(HOME_DIR, 'appdata'),
    LOCALAPPDATA: path.join(HOME_DIR, 'localappdata'),
    HERMES_HOME: path.join(HOME_DIR, 'hermes'),
    ATLAS_SKILLS_HOME: path.join(HOME_DIR, 'atlas-skills'),
    NO_PROXY: '127.0.0.1,localhost,::1',
    no_proxy: '127.0.0.1,localhost,::1',
    TEMP: path.join(WORK, 'tmp'),
    TMP: path.join(WORK, 'tmp'),
    TMPDIR: path.join(WORK, 'tmp'),
  };
  fs.mkdirSync(env.TEMP, { recursive: true });

  app = await electron.launch({ executablePath: require('electron'), args: ['.'], cwd: frontendRoot, env });
  const page = await app.firstWindow({ timeout: 120_000 });
  page.on('pageerror', (error) => summary.pageErrors.push(error.message));
  await page.waitForSelector('aside[aria-label="侧边栏"]', { timeout: 120_000 });
  await pollHealth(180_000);
  check('preload exposes the desktop API', await page.evaluate(() => typeof window.atlasDesktop?.readClipboardImage === 'function' && typeof window.atlasDesktop?.getDeviceInfo === 'function'), null);

  const device = await page.evaluate(() => window.atlasDesktop.getDeviceInfo());
  check('device:info round-trip returns a scrubbed description', /^platform=win32;/.test(device) && !device.includes('hostname=') && !device.includes('username='), { device });

  const clipboard = await page.evaluate(() => window.atlasDesktop.readClipboardImage());
  check('clipboard:read-image round-trip returns a controlled result', ['ok', 'empty', 'too-large', 'error'].includes(clipboard?.status), {
    status: clipboard?.status,
    format: clipboard?.format,
    size: clipboard?.status === 'ok' ? `${clipboard.width}x${clipboard.height}` : undefined,
    dataUrlPrefix: clipboard?.status === 'ok' ? String(clipboard.dataUrl).slice(0, 22) : undefined,
  });

  const outside = await page.evaluate((request) => window.atlasDesktop.validateFileDrag(request), { paths: [path.join(WORK, 'outside.txt')] });
  check('file-drag:validate rejects a path outside every granted root', outside?.rejected?.length === 1 && outside?.accepted?.length === 0, outside);

  const inside = await page.evaluate((request) => window.atlasDesktop.validateFileDrag(request), {
    paths: [path.join(DROP_ROOT, 'inside.txt')], workspaceRoot: DROP_ROOT,
  });
  check('file-drag:validate accepts a path inside the explicit workspace root', inside?.accepted?.length === 1 && inside?.rejected?.length === 0, inside);

  const broadcast = await page.evaluate(async () => {
    const seen = [];
    const off = window.atlasDesktop.onUpdateChannelChange((state) => seen.push(state));
    const before = await window.atlasDesktop.getUpdateChannel();
    const applied = await window.atlasDesktop.setUpdateChannel('release');
    await new Promise((resolve) => setTimeout(resolve, 300));
    const back = await window.atlasDesktop.setUpdateChannel('source');
    await new Promise((resolve) => setTimeout(resolve, 300));
    off();
    return { before, applied, back, seen };
  });
  check('update-channel:get/set round-trip persists, broadcasts and returns', broadcast?.applied?.kind === 'applied' && broadcast?.applied?.state?.channel === 'release' && broadcast?.back?.state?.channel === 'source' && broadcast?.seen?.length >= 2, {
    before: broadcast?.before, appliedKind: broadcast?.applied?.kind, appliedChannel: broadcast?.applied?.state?.channel,
    backKind: broadcast?.back?.kind, broadcasts: broadcast?.seen?.map((state) => state.channel),
  });
  const prefsFile = path.join(USER_DATA, 'platform-settings.json');
  check('update channel persisted to the isolated userData prefs', fs.existsSync(prefsFile) && fs.readFileSync(prefsFile, 'utf8').includes('"updateChannel"'), { prefsFile });

  const titlebar = await page.evaluate(() => window.atlasDesktop.applyTitlebarColor({ color: '#112233', symbolColor: '#ffffff' }));
  check('window:apply-titlebar-color round-trip resolves the main-window role', titlebar?.role === 'main' && titlebar?.color === '#112233' && typeof titlebar?.applied === 'boolean', titlebar);

  await sleep(1_500);
  check('no pageerror during IPC round-trips', summary.pageErrors.length === 0, summary.pageErrors);
  summary.result = 'PASS';
} catch (error) {
  summary.reason = error instanceof Error ? error.message : String(error);
  console.log(`SUMMARY_FAIL ${summary.reason}`);
} finally {
  clearTimeout(watchdog);
  summary.shutdown = { path: null };
  if (app) {
    try {
      const exitPath = await Promise.race([
        app.evaluate(({ app }) => { app.exit(0); }).then(() => 'app.exit').catch(() => 'app.exit-failed'),
        sleep(5_000).then(() => 'app.exit-timeout'),
      ]);
      summary.shutdown.path = exitPath;
      await Promise.race([app.close().catch(() => undefined), sleep(10_000)]);
      const proc = app.process();
      if (proc && proc.pid && !proc.killed && proc.exitCode === null) {
        summary.shutdown.forced = true;
        spawnSync('taskkill', ['/PID', String(proc.pid), '/T', '/F'], { timeout: 20_000 });
      }
    } catch {
      // best effort
    }
  }
  try {
    const pidFile = path.join(DATA_DIR, 'data', 'runtime', 'backend.pid');
    const pid = Number(fs.readFileSync(pidFile, 'utf8').trim());
    if (Number.isInteger(pid) && pid > 0) spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { timeout: 20_000 });
  } catch {
    // no pid file
  }
  fs.mkdirSync(WORK, { recursive: true });
  const postExit = await fetch(`${BASE_URL}/api/health`, { signal: AbortSignal.timeout(1_000) }).then((response) => response.status).catch(() => null);
  summary.postExitHealth = postExit;
  fs.writeFileSync(path.join(WORK, 'summary.json'), `${JSON.stringify(summary, null, 2)}\n`, 'utf8');
  console.log(`PROBE_RESULT=${summary.result} port=${PORT} work=${WORK} postExitHealth=${postExit} pageErrors=${summary.pageErrors.length}`);
  process.exitCode = summary.result === 'PASS' ? 0 : 1;
}
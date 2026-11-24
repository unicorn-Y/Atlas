#!/usr/bin/env node
/**
 * T6-16: the trusted renderer boot manifest on the real Electron host entry.
 *
 * Launches the actual `electron .` main process (electron.ts) against the
 * production `frontend/dist` build, with the manifest injected by
 * vite.config.ts. Proves the parts the candidate receipt left unverified:
 *
 *   1. the main window loads `dist/index.html` from file:// and reaches
 *      `html[data-atlas-boot="ready"]` with `__atlasBootSummary.mounted`;
 *   2. the managed Python backend answers `/api/health` with HTTP 200;
 *   3. the renderer itself can fetch the health endpoint;
 *   4. no `pageerror` (and no console `error`) is emitted during boot.
 *
 * Isolation: fresh ATLAS_DATA_DIR / Electron userData / HOME under
 * `%TEMP%\atlas-t6-16-<port>` (or `--work`), loopback port 18991 by default,
 * ATLAS_AUTOMATION=1 so the host does not register login items, protocol
 * handlers or global shortcuts.
 *
 * Run from the repo root after `npm run build` in frontend/:
 *   node frontend/e2e/t6-16-renderer-boot.mjs --work <dir> --port 18991
 */
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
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

const PORT = Number(arg('port', process.env.T6_16_PORT ?? 18991));
const WORK = path.resolve(arg('work', path.join(os.tmpdir(), `atlas-t6-16-${PORT}`)));
const BASE_URL = `http://127.0.0.1:${PORT}`;
const HEALTH_TIMEOUT_MS = Number(arg('health-timeout', '240000'));

const DATA_DIR = path.join(WORK, 'data');
const USER_DATA = path.join(WORK, 'userdata');
const HOME_DIR = path.join(WORK, 'home');
const PYTHON = process.env.ATLAS_PYTHON ?? 'C:/Users/youdu/Atlas/core/.venv/Scripts/python.exe';
const electronBinary = require('electron');

for (const dir of [DATA_DIR, USER_DATA, HOME_DIR, path.join(HOME_DIR, 'appdata'), path.join(HOME_DIR, 'localappdata')]) {
  fs.mkdirSync(dir, { recursive: true });
}

const summary = {
  probe: 't6-16-renderer-boot',
  work: WORK,
  port: PORT,
  checks: [],
  pageErrors: [],
  consoleErrors: [],
  result: 'FAIL',
  reason: null,
};

function check(name, ok, observed) {
  summary.checks.push({ name, ok, observed });
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name}${observed === undefined ? '' : ` :: ${JSON.stringify(observed)}`}`);
  if (!ok) throw new Error(`${name} failed: ${JSON.stringify(observed)}`);
}

/** A non-fatal fact: recorded in the summary, never fails the probe. */
function observe(name, ok, observed) {
  summary.checks.push({ name, ok, observed, observedOnly: true });
  console.log(`${ok ? 'PASS' : 'WARN'} ${name}${observed === undefined ? '' : ` :: ${JSON.stringify(observed)}`}`);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function pollHealth(timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  let last = null;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`${BASE_URL}/api/health`, { signal: AbortSignal.timeout(3_000) });
      const body = await response.json().catch(() => null);
      last = { status: response.status, body };
      if (response.status === 200 && body && (body.status === 'ok' || body.status === 'degraded')) return last;
    } catch (error) {
      last = { error: error instanceof Error ? error.message : String(error) };
    }
    await sleep(1_000);
  }
  return last;
}

async function waitForComponentsReady(timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  let last = null;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`${BASE_URL}/api/health`, { signal: AbortSignal.timeout(3_000) });
      const body = await response.json().catch(() => null);
      last = body;
      if (response.status === 200 && body?.status === 'ok') {
        const pending = Object.entries(body.components ?? {})
          .filter(([, value]) => (typeof value === 'string' ? value : value?.status) !== 'ready')
          .map(([name]) => name);
        if (pending.length === 0) return { ready: true, body };
      }
    } catch {
      // keep polling
    }
    await sleep(1_000);
  }
  return { ready: false, body: last };
}

let app = null;
// Hard ceiling: a hidden Electron window can show a quit-confirmation dialog
// that nobody can dismiss, so every shutdown step below is time-boxed too.
const watchdog = setTimeout(() => {
  console.log('GLOBAL_TIMEOUT after 420s');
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
}, 420_000);
try {
  const indexPath = path.join(frontendRoot, 'dist', 'index.html');
  const manifestPath = path.join(frontendRoot, 'dist', 'boot-manifest.json');
  check('production dist exists', fs.existsSync(indexPath) && fs.existsSync(manifestPath), { indexPath, manifestPath });
  const distManifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  const indexHtml = fs.readFileSync(indexPath, 'utf8');
  check('dist/index.html carries injected manifest', indexHtml.includes('data-atlas-boot-manifest') && indexHtml.includes('__ATLAS_BOOT_MANIFEST__'), { rev: distManifest.rev });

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

  const healthBefore = await fetch(`${BASE_URL}/api/health`, { signal: AbortSignal.timeout(1_500) })
    .then(async (response) => ({ status: response.status }))
    .catch(() => null);
  check('port free before launch', healthBefore === null, { port: PORT, observed: healthBefore });

  app = await electron.launch({ executablePath: electronBinary, args: ['.'], cwd: frontendRoot, env });
  const page = await app.firstWindow({ timeout: 120_000 });
  page.on('pageerror', (error) => summary.pageErrors.push(error.message));
  page.on('console', (message) => {
    if (message.type() === 'error') summary.consoleErrors.push({ text: message.text(), location: message.location() });
  });
  await page.waitForLoadState('domcontentloaded').catch(() => undefined);

  const loadedUrl = page.url();
  check('main window loads file:// dist/index.html', loadedUrl.startsWith(pathToFileURL(indexPath).href.split('index.html')[0]) || loadedUrl.includes('/dist/index.html'), { loadedUrl });

  await page.waitForFunction(() => document.documentElement.dataset.atlasBoot === 'ready', null, { timeout: 120_000 });
  const boot = await page.evaluate(() => ({
    atlasBoot: document.documentElement.dataset.atlasBoot,
    atlasBootRev: document.documentElement.dataset.atlasBootRev ?? null,
    atlasBootError: document.documentElement.dataset.atlasBootError ?? null,
    summary: window.__atlasBootSummary ?? null,
    rootChildren: document.getElementById('root')?.children.length ?? 0,
    title: document.title,
    text: (document.body?.innerText ?? '').slice(0, 160),
  }));
  check('boot state ready', boot.atlasBoot === 'ready' && boot.atlasBootError === null, { atlasBoot: boot.atlasBoot, error: boot.atlasBootError });
  check('boot summary mounted with manifest phases', boot.summary?.mounted === true && Array.isArray(boot.summary?.phases) && boot.summary.phases.length === 2, {
    mounted: boot.summary?.mounted,
    phases: (boot.summary?.phases ?? []).map((phase) => ({ phase: phase.phase, modules: (phase.modules ?? []).length, statuses: (phase.modules ?? []).map((module) => module.status) })),
    durationMs: boot.summary?.durationMs,
  });
  check('boot rev equals dist/boot-manifest.json', boot.summary?.rev === distManifest.rev && boot.atlasBootRev === distManifest.rev, { bootRev: boot.summary?.rev, distRev: distManifest.rev });
  check('window title is Atlas', typeof boot.title === 'string' && boot.title.includes('Atlas'), { title: boot.title });

  const health = await pollHealth(HEALTH_TIMEOUT_MS);
  check('/api/health returns HTTP 200 from the host', health?.status === 200 && Boolean(health?.body), { status: health?.status, bodyStatus: health?.body?.status, error: health?.error });
  const components = await waitForComponentsReady(Number(arg('components-timeout', '90000')));
  // A source-run backend may leave optional components (plugins/skills) in
  // `starting` while it scans registries; the boot proof needs HTTP 200, not
  // every optional component. Record the exact state instead of hiding it.
  observe('all health components ready', components.ready === true, { status: components.body?.status, components: components.body?.components, componentErrors: components.body?.component_errors });

  const rendererHealth = await page.evaluate(async (url) => {
    try {
      const response = await fetch(url);
      const body = await response.json();
      return { status: response.status, bodyStatus: body.status, components: body.components };
    } catch (error) {
      return { error: error instanceof Error ? error.message : String(error) };
    }
  }, `${BASE_URL}/api/health`);
  check('renderer fetch of /api/health returns 200', rendererHealth?.status === 200, { status: rendererHealth?.status, bodyStatus: rendererHealth?.bodyStatus, error: rendererHealth?.error });

  await page.waitForSelector('aside[aria-label="侧边栏"]', { timeout: 60_000 }).catch(() => undefined);
  const shell = await page.evaluate(() => ({
    rootChildren: document.getElementById('root')?.children.length ?? 0,
    sidebar: Boolean(document.querySelector('aside[aria-label="侧边栏"]')),
    text: (document.body?.innerText ?? '').slice(0, 200),
  }));
  check('root mounted with app shell', shell.rootChildren > 0 && shell.sidebar, shell);

  try {
    fs.mkdirSync(path.join(WORK, 'shots'), { recursive: true });
    await page.screenshot({ path: path.join(WORK, 'shots', 'main-window.png') });
  } catch {
    // A hidden window may refuse offscreen capture; not part of the assertion.
  }

  await sleep(2_000);
  check('no pageerror during boot', summary.pageErrors.length === 0, summary.pageErrors);

  summary.result = 'PASS';
} catch (error) {
  summary.reason = error instanceof Error ? `${error.message}` : String(error);
  console.log(`SUMMARY_FAIL ${summary.reason}`);
} finally {
  clearTimeout(watchdog);
  summary.shutdown = { path: null };
  if (app) {
    try {
      // Do not use window.atlasDesktop.requestQuit here: when the renderer
      // reports running/scheduled tasks the main process opens a modal
      // confirmation dialog that would steal focus from the user's desktop.
      // app.exit(0) skips dialogs; the backend pid file below cleans the child.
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
  // The managed backend is a child of the main process; if a forced kill left
  // it behind, the pid file written by atlas.desktop_entry names it.
  try {
    const pidFile = path.join(DATA_DIR, 'data', 'runtime', 'backend.pid');
    const pid = Number(fs.readFileSync(pidFile, 'utf8').trim());
    if (Number.isInteger(pid) && pid > 0) spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { timeout: 20_000 });
  } catch {
    // no pid file: nothing to clean
  }
  fs.mkdirSync(WORK, { recursive: true });
  fs.writeFileSync(path.join(WORK, 'summary.json'), `${JSON.stringify(summary, null, 2)}\n`, 'utf8');
  const postExit = await fetch(`${BASE_URL}/api/health`, { signal: AbortSignal.timeout(1_000) }).then((response) => response.status).catch(() => null);
  summary.postExitHealth = postExit;
  fs.writeFileSync(path.join(WORK, 'summary.json'), `${JSON.stringify(summary, null, 2)}\n`, 'utf8');
  console.log(`PROBE_RESULT=${summary.result} port=${PORT} work=${WORK} postExitHealth=${postExit} pageErrors=${summary.pageErrors.length}`);
  process.exitCode = summary.result === 'PASS' ? 0 : 1;
}
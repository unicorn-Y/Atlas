#!/usr/bin/env node
// Source-mode updater and launcher for a personal Atlas checkout.
//
//   node scripts/atlas-update.mjs                  pull + rebuild what changed
//   node scripts/atlas-update.mjs --relaunch       ...then start Atlas
//   node scripts/atlas-update.mjs --launch-only    start Atlas, then check for updates in background
//   --wait-pid <pid>   wait for that process (the running Atlas) to exit first
//
// Local changes no longer block a fast-forward: files the update doesn't touch are left
// alone, and ones it does touch are auto-stashed, pulled, then restored (kept in the stash
// if they now conflict). Dependencies are reinstalled only when their manifests changed; the
// frontend is rebuilt when anything under frontend/ changed or no build exists.
// Log: data/logs/update.log   Status: data/update-status.json
import { execFileSync, spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
const flag = (name) => args.includes(name);
const option = (name) => { const i = args.indexOf(name); return i >= 0 ? args[i + 1] : undefined; };

const logDir = path.join(root, 'data', 'logs');
fs.mkdirSync(logDir, { recursive: true });
const logFile = path.join(logDir, 'update.log');
const log = (line) => fs.appendFileSync(logFile, `${new Date().toISOString()} ${line}\n`, 'utf8');
const status = (value) => fs.writeFileSync(path.join(root, 'data', 'update-status.json'),
  JSON.stringify({ ...value, at: new Date().toISOString() }, null, 2), 'utf8');

const isWin = process.platform === 'win32';
const python = path.join(root, 'core', '.venv', isWin ? 'Scripts/python.exe' : 'bin/python');
const npm = isWin ? 'npm.cmd' : 'npm';

// cmd.exe needs the whole command line as one /c argument (the same shape Node's
// own `shell: true` produced), but doing it explicitly with shell:false avoids
// DEP0190 ("passing args to a child process with shell option true").
const quoteCmdToken = (value) => {
  const text = String(value);
  return /[\s"&<>|^]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
};

function sh(command, commandArgs, options = {}) {
  log(`$ ${command} ${commandArgs.join(' ')}`);
  const base = {
    cwd: root, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true,
    maxBuffer: 64 * 1024 * 1024, shell: false,
  };
  const isBatch = isWin && /\.(cmd|bat)$/i.test(command);
  let output;
  if (isBatch) {
    const comspec = process.env.ComSpec || process.env.COMSPEC || 'cmd.exe';
    const line = [command, ...commandArgs].map(quoteCmdToken).join(' ');
    output = execFileSync(comspec, ['/d', '/s', '/c', `"${line}"`], {
      ...base, windowsVerbatimArguments: true, ...options,
    });
  } else {
    output = execFileSync(command, commandArgs, { ...base, ...options });
  }
  if (output.trim()) log(output.trim().split('\n').slice(-15).join('\n'));
  return output.trim();
}

async function waitForExit(pid, timeoutMs = 60_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try { process.kill(pid, 0); } catch { return; }
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
  log(`pid ${pid} still alive after ${timeoutMs / 1000}s; continuing`);
}

function changedFiles(before, after) {
  return before === after ? [] : sh('git', ['diff', '--name-only', before, after]).split('\n').filter(Boolean);
}

// Pop an auto-stash, keeping the pulled tree if the local change now conflicts
// (e.g. upstream also touched that file): the update still lands and the local
// change is preserved in `git stash list` for the user to reconcile.
function restoreAutoStash() {
  try {
    sh('git', ['stash', 'pop', '--quiet']);
  } catch {
    // Never destructively reset the worktree here. `git reset --hard` would throw away
    // every uncommitted change that was not part of the stash. Leave the conflict in
    // place (the stash still holds the local changes) and stop the update so a human
    // can reconcile it.
    log('auto-stash pop conflicted; update aborted without touching the worktree. '
      + 'The local changes remain in `git stash list` (stash@{0}). '
      + 'Resolve the conflict markers manually (inspect them with `git stash show -p stash@{0}`), '
      + 'run `git add` on the resolved files, then retry the update.');
    throw new Error(
      '自动暂存恢复冲突：更新已中止，没有执行 git reset --hard。'
      + '你的本地改动仍保存在 `git stash list`（stash@{0}）；'
      + '请用 `git stash show -p stash@{0}` 对照后手动解决冲突标记，git add 已解决的文件再重试更新。',
    );
  }
}

function pull() {
  const branch = sh('git', ['rev-parse', '--abbrev-ref', 'HEAD']);
  // A fast-forward only rewrites files that changed between before/after, so a
  // dirty tree no longer blocks the update outright (the Hermes engine rewrites
  // engine/config.yaml on every launch, which used to make updates silently
  // skip). Only stash when the incoming change actually collides with a locally
  // modified file.
  const dirty = Boolean(sh('git', ['status', '--porcelain', '--untracked-files=no']));
  const before = sh('git', ['rev-parse', 'HEAD']);
  let stashed = false;
  try {
    sh('git', ['fetch', '--quiet', 'origin', branch]);
    try {
      sh('git', ['merge', '--ff-only', `origin/${branch}`]);
    } catch (ffError) {
      // A genuine non-fast-forward can't be auto-resolved; only retry when the
      // blocker is local changes to an incoming file, which stashing clears.
      if (!dirty) throw ffError;
      sh('git', ['stash', 'push', '--quiet', '--message', 'atlas-update auto-stash']);
      stashed = true;
      sh('git', ['merge', '--ff-only', `origin/${branch}`]);
    }
  } catch (error) {
    // Offline or a local-only branch: an upstream-tracking result can still be merged below.
    if (!readPending()) { if (stashed) restoreAutoStash(); throw error; }
    log(`fetch/ff from origin skipped: ${String(error?.message || error).split('\n')[0]}`);
  }
  mergePending();
  if (stashed) restoreAutoStash();
  const after = sh('git', ['rev-parse', 'HEAD']);
  return { pulled: before !== after, before, after, changed: changedFiles(before, after) };
}

// Atlas 追新 (core/atlas/upstream) leaves a verified commit in data/upstream/pending-merge.json
// when it could not push it; merge it here so a restart picks it up.
const pendingFile = path.join(root, 'data', 'upstream', 'pending-merge.json');
const readPending = () => { try { return JSON.parse(fs.readFileSync(pendingFile, 'utf8')); } catch { return null; } };

function mergePending() {
  const pending = readPending();
  if (!pending?.commit) return;
  try {
    sh('git', ['merge-base', '--is-ancestor', pending.commit, 'HEAD']);
    return; // already in
  } catch { /* not merged yet */ }
  try {
    sh('git', ['merge', '--ff-only', pending.commit]);
  } catch {
    try {
      sh('git', ['merge', '--no-edit', '-m', 'merge: Atlas 追新结果', pending.commit]);
    } catch (error) {
      try { sh('git', ['merge', '--abort']); } catch { /* nothing to abort */ }
      throw new Error(`追新结果和本地改动冲突，没有合并：${pending.commit.slice(0, 8)}`);
    }
  }
}

// What the last successful rebuild was built from; changes are measured against it, so a
// first switch to source mode, a failed build or a manual pull are all caught up.
const stampFile = path.join(root, 'data', 'build-stamp.json');
const readStamp = () => {
  try {
    // PowerShell 5.1 writes UTF-8 *with BOM*; JSON.parse would reject it and every
    // launch would look like "no baseline" and trigger an unnecessary full rebuild.
    return JSON.parse(fs.readFileSync(stampFile, 'utf8').replace(/^\uFEFF/, '')).commit;
  } catch { return null; }
};

function rebuild() {
  const head = sh('git', ['rev-parse', 'HEAD']);
  const stamp = readStamp();
  let changed = null; // null = unknown baseline: rebuild everything that has a build step
  if (stamp) {
    try { changed = changedFiles(stamp, head); } catch { changed = null; }
  }
  const touched = (prefix) => changed === null || changed.some((file) => file === prefix || file.startsWith(prefix));
  const steps = [];
  if (touched('core/pyproject.toml') || !fs.existsSync(python)) {
    sh(python, ['-m', 'pip', 'install', '-q', '--no-cache-dir', '-e', 'core']);
    steps.push('python');
  }
  // Exact third-party versions verified by Atlas 追新; keeps both machines identical.
  if (changed !== null && touched('core/requirements.lock') && fs.existsSync(path.join(root, 'core', 'requirements.lock'))) {
    sh(python, ['-m', 'pip', 'install', '-q', '--disable-pip-version-check', '--no-cache-dir', '-r', 'core/requirements.lock']);
    steps.push('python-lock');
  }
  // Check the binary, not the package folder: a blocked install script once left
  // node_modules/electron without dist/electron.exe and Atlas could not start.
  const electronExe = path.join(root, 'node_modules', 'electron', 'dist', isWin ? 'electron.exe' : 'electron');
  if ((changed !== null && (touched('package-lock.json') || touched('package.json') || touched('frontend/package.json')))
      || !fs.existsSync(electronExe)) {
    sh(npm, ['ci', '--no-audit', '--no-fund']);
    steps.push('npm');
  }
  if (!fs.existsSync(electronExe)) {
    // GitHub downloads fail on some networks; the npmmirror copy is the usual fallback.
    sh('node', [path.join(root, 'node_modules', 'electron', 'install.js')], {
      env: { ...process.env, ELECTRON_MIRROR: process.env.ELECTRON_MIRROR || 'https://npmmirror.com/mirrors/electron/' },
    });
    steps.push('electron');
  }
  const built = fs.existsSync(path.join(root, 'frontend', 'dist', 'index.html'))
    && fs.existsSync(path.join(root, 'frontend', 'dist-electron', 'preload', 'index.cjs'));
  if (!built || touched('frontend/') || touched('backend-adapter/')) {
    sh(npm, ['--prefix', 'frontend', 'run', 'build']);
    steps.push('frontend');
  }
  fs.writeFileSync(stampFile, JSON.stringify({ commit: head, at: new Date().toISOString(), steps }, null, 2), 'utf8');
  return steps;
}

function postMerge() {
  // Machine-local follow-up of an upstream update: MCP versions in config/atlas.toml.
  try {
    sh(python, ['-m', 'atlas.upstream', 'post-merge'], { cwd: path.join(root, 'core') });
  } catch (error) {
    log(`post-merge failed: ${String(error?.stderr || error?.message || error).trim().split('\n').slice(-5).join(' | ')}`);
  }
}

// CDP is an unauthenticated debugging endpoint: any local process (or a page the
// Electron app browses) can drive the app through it. It is therefore off unless
// the operator explicitly opts in with a valid port. No wildcard origin allowlist
// is ever passed: that combination was a 0-click RCE.
function debugPortFromEnv() {
  // ATLAS_DEV_DEBUG_PORT is an explicit alias for development tooling; it is
  // never a default, and the port is validated before it reaches Electron.
  const raw = String(process.env.ATLAS_DEBUG_PORT ?? process.env.ATLAS_DEV_DEBUG_PORT ?? '').trim();
  if (!/^\d+$/.test(raw)) return null;
  const parsed = Number(raw);
  return Number.isInteger(parsed) && parsed >= 1024 && parsed <= 65535 ? parsed : null;
}

function launch() {
  const electron = path.join(root, 'node_modules', 'electron', 'dist', isWin ? 'electron.exe' : 'electron');
  const debugPort = debugPortFromEnv();
  const electronArgs = [];
  if (debugPort !== null) {
    // Explicit ATLAS_DEBUG_PORT only; no wildcard CDP origin allowlist is ever passed.
    electronArgs.push(`--remote-debugging-port=${debugPort}`);
  }
  electronArgs.push(path.join(root, 'frontend'));
  const child = spawn(electron, electronArgs, {
    cwd: root, detached: true, stdio: 'ignore', windowsHide: false,
    env: { ...process.env, ATLAS_PYTHON: python, VITE_DEV_SERVER_URL: '' },
  });
  child.unref();
  log(`launched Atlas (pid ${child.pid}) debug-port=${debugPort ?? 'off'}`);
}

// The desktop must become visible before any dependency or build work starts: when the
// last build matches HEAD (the usual case) launch right away; UpdateBanner checks for
// updates in the background. Only a stale/missing build (manual pull, merge) rebuilds first.
if (flag('--launch-only') && readStamp() === sh('git', ['rev-parse', 'HEAD'])) {
  launch();
  process.exit(0);
}

// One updater at a time: a double-clicked shortcut once started two, and the second launched
// Atlas while the first was still swapping the Hermes checkout under it (ImportError at run time).
const lockFile = path.join(root, 'data', 'update.lock');
function acquireLock() {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      fs.writeFileSync(lockFile, String(process.pid), { flag: 'wx' });
      return true;
    } catch { /* held, or stale */ }
    const holder = Number((() => { try { return fs.readFileSync(lockFile, 'utf8'); } catch { return ''; } })());
    if (holder && holder !== process.pid) {
      try { process.kill(holder, 0); return false; } catch { /* holder is gone */ }
    }
    try { fs.unlinkSync(lockFile); } catch { /* raced with another cleanup */ }
  }
  return false;
}
if (!acquireLock()) {
  log('another updater is running; it starts Atlas when done');
  process.exit(0);
}
process.on('exit', () => {
  try { if (fs.readFileSync(lockFile, 'utf8') === String(process.pid)) fs.unlinkSync(lockFile); } catch { /* gone */ }
});

const waitPid = Number(option('--wait-pid'));
try {
  if (waitPid) await waitForExit(waitPid);
  if (flag('--launch-only')) {
    rebuild();
  } else {
    const result = pull();
    log(result.pulled ? `pulled ${result.before?.slice(0, 7)}..${result.after?.slice(0, 7)} (${result.changed.length} files)`
      : (result.reason ?? 'already up to date'));
    const steps = rebuild();
    if (result.pulled) postMerge();
    status({ ok: true, pulled: result.pulled, reason: result.reason, steps, head: sh('git', ['rev-parse', '--short', 'HEAD']) });
  }
} catch (error) {
  const detail = String(error?.stderr || error?.message || error).trim().split('\n').slice(-20).join('\n');
  log(`FAILED: ${detail}`);
  status({ ok: false, error: detail });
  process.exitCode = 1;
}
// Relaunch even after a failed update: the previous build is still in place.
if (flag('--relaunch') || flag('--launch-only')) launch();

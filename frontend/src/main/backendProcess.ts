import { execFile, execFileSync, spawn, type ChildProcess } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { BACKEND_STARTUP_CHANNEL, type BackendStartupProgress } from '../shared/ipc.js';
import { hiddenWindowsChildOptions } from './lifecycle/windowsRuntimeGuard.js';

export type BackendStartupFailureKind = 'launcher-missing' | 'permission-denied' | 'configuration' | 'port-conflict' | 'transient';
export class BackendStartupError extends Error {
  readonly kind: BackendStartupFailureKind;
  constructor(kind: BackendStartupFailureKind, message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = 'BackendStartupError';
    this.kind = kind;
  }
}

function failureKind(error: unknown): BackendStartupFailureKind {
  if (error instanceof BackendStartupError) return error.kind;
  const candidate = error as NodeJS.ErrnoException | null;
  if (candidate?.code === 'ENOENT') return 'launcher-missing';
  if (candidate?.code === 'EADDRINUSE') return 'port-conflict';
  if (candidate?.code === 'EACCES' || candidate?.code === 'EPERM') return 'permission-denied';
  const message = error instanceof Error ? error.message.toLowerCase() : '';
  if (/端口.{0,30}(占用|占据)|already in use|eaddrinuse|winerror 10048|does not accept this window's access token/.test(message)) return 'port-conflict';
  if (/backend was not found|set atlas_root|invalid (?:backend )?configuration|configuration file.*(?:invalid|missing)|(?:invalid|failed|error).{0,30}config(?:uration)?|config(?:uration)? (?:validation|parse|load).{0,30}(?:failed|error|invalid)|no such file or directory.*(?:atlas|config)/.test(message)) return 'configuration';
  if (/permission denied|access is denied|operation not permitted/.test(message)) return 'permission-denied';
  return 'transient';
}

/** Retry only transient failures. Permanent launcher/config/permission/port errors need user action. */
export function shouldRetryBackendStartup(error: unknown): boolean {
  return failureKind(error) === 'transient';
}

function asBackendStartupError(error: unknown): BackendStartupError {
  if (error instanceof BackendStartupError) return error;
  const message = error instanceof Error ? error.message : 'Unknown backend startup failure';
  const kind = failureKind(error);
  return new BackendStartupError(kind, message, error instanceof Error ? { cause: error } : undefined);
}

export interface BackendLaunchResult {
  ready: true;
  managed: boolean;
  pid?: number;
}

export interface EnsureBackendOptions {
  /** Receives startup progress while the backend boots (H8 §10.3: the UI shows progress). */
  onProgress?: (progress: BackendStartupProgress) => void;
  /** Launch the backend with its optional minimal-startup mode. */
  safeMode?: boolean;
}

const healthUrl = () => `http://127.0.0.1:${process.env.ATLAS_PORT ?? '8765'}/api/health`;
// A backend busy in a long tool call (page extraction, deep research) answers late, not
// never. A too-short probe turned "busy" into "dead" and got healthy backends killed.
const PROBE_TIMEOUT_MS = 1_500;
const PROBE_INTERVAL_MS = 250;
// Reuse handshake: several consecutive misses spread over ~12 s before a running backend
// is considered unresponsive. Even then it is waited for, never killed.
const REUSE_ATTEMPTS = 6;
const REUSE_BACKOFF_MS = 2_000;
// H8 §10.3: the old fixed 15-second timeout killed slow-but-healthy backends. Now the
// wait continues while the process is alive and health makes progress; STARTUP_MAX_WAIT_MS
// is only the total upper bound. Real failures (process exit / spawn error) surface
// immediately with the log tail instead of waiting out a timer.
const STARTUP_MAX_WAIT_MS = 300_000; // first boot after an update loads ~57 plugins and npx MCP servers; 120 s was too short
// Real failures show the last lines of the backend log (H8 §10.3).
const LOG_TAIL_LINES = 50;
const PROGRESS_HEARTBEAT_MS = 1_000;
const STDERR_TAIL_LIMIT = 8_192;
export const TASKKILL_TIMEOUT_MS = 5_000;
const shutdownToken = randomBytes(32).toString('hex');
const port = () => Number(process.env.ATLAS_PORT ?? '8765');

let managedChild: ChildProcess | null = null;
let stopPromise: Promise<void> | null = null;
const stopReasons = new WeakMap<ChildProcess, string>();
const stopByChild = new WeakMap<ChildProcess, Promise<void>>();
const moduleDir = path.dirname(fileURLToPath(import.meta.url));

function dataRootDir(): string {
  return process.env.ATLAS_DATA_DIR
    ? path.resolve(process.env.ATLAS_DATA_DIR)
    : process.env.ATLAS_ROOT
      ? path.resolve(process.env.ATLAS_ROOT)
      : path.resolve(moduleDir, '../../..');
}

function runtimeDir(): string {
  return path.join(dataRootDir(), 'data', 'runtime');
}

export function getBackendLogPath(): string {
  return path.join(dataRootDir(), 'data', 'logs', 'backend-stdio.log');
}

function recordBackendLifecycle(event: string, fields: Record<string, unknown>): void {
  try {
    const logPath = getBackendLogPath();
    fs.mkdirSync(path.dirname(logPath), { recursive: true });
    fs.appendFileSync(logPath, `${JSON.stringify({ timestamp: new Date().toISOString(), event, ...fields })}\n`);
  } catch (error) {
    // An unavailable diagnostic sink must not prevent shutdown or mask an exit.
    console.error('Atlas backend lifecycle log unavailable', (error as NodeJS.ErrnoException).code);
  }
}

function loadSharedApiToken(): void {
  const tokenPath = path.join(runtimeDir(), 'api-token');
  try {
    const token = fs.readFileSync(tokenPath, 'utf8').trim();
    if (token) process.env.ATLAS_API_TOKEN = token;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** Resolve even if taskkill never emits close/error (Windows shutdown must remain bounded). */
export function waitForTaskkill(killer: Pick<ChildProcess, 'once'>, timeoutMs = TASKKILL_TIMEOUT_MS): Promise<void> {
  return new Promise<void>((resolve) => {
    let settled = false;
    const finish = () => { if (settled) return; settled = true; clearTimeout(timer); resolve(); };
    const timer = setTimeout(finish, timeoutMs);
    killer.once('error', finish);
    killer.once('close', finish);
  });
}

/**
 * Async process query (never blocks the main process). The synchronous PowerShell
 * lookups below froze the UI for their 3 s timeout whenever the backend was slow:
 * Electron's main process is the renderer's IPC thread, so a blocked main process
 * is a frozen window. Failure and timeout both resolve to '' (unknown), never throw.
 */
function execFileText(command: string, args: string[], timeoutMs: number): Promise<string> {
  return new Promise((resolve) => {
    execFile(command, args, { encoding: 'utf8', windowsHide: true, timeout: timeoutMs, maxBuffer: 1 << 20 }, (error, stdout) => {
      resolve(error ? '' : String(stdout ?? '').trim());
    });
  });
}

/** Last N lines of the backend log, for failure reporting (H8 §10.3). */
function logTail(tail: string): string {
  const lines = tail.split(/\r?\n/).filter((line) => line.trim().length > 0);
  return lines.slice(-LOG_TAIL_LINES).join('\n');
}

interface HealthContact {
  /** Settled optional failures are usable, but retain degraded health diagnostics. */
  ready: boolean;
  /** Raw JSON body; used to detect progress between polls. */
  payload: unknown;
}

/** One health poll. Null means "no contact yet" (backend still booting or port not bound). */
async function probeHealth(): Promise<HealthContact | null> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS);
  try {
    const response = await fetch(healthUrl(), { signal: controller.signal });
    let payload: unknown = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    const body = payload as { status?: unknown } | null;
    return { ready: response.status === 200 && (body?.status === 'ok' || body?.status === 'degraded'), payload };
  } catch {
    return null;
  } finally {
    clearTimeout(timeout);
  }
}

/** Back-compat helper: is a backend fully ready right now? */
/** An Atlas health body (as opposed to some other service answering on the port). */
function isAtlasHealthPayload(payload: unknown): boolean {
  return typeof payload === 'object' && payload !== null
    && ('status' in payload || 'components' in payload);
}

async function isBackendHealthy(): Promise<boolean> {
  return (await probeHealth())?.ready ?? false;
}

/** Short progress line for the UI. Prefers the lifespan components report (H8 §10.2)
 *  once the backend exposes it; falls back to a generic "booting" line. */
function progressDetail(payload: unknown): string {
  const body = payload as {
    status?: unknown;
    components?: Record<string, string | { status?: unknown; error?: unknown } | undefined> | null;
    component_errors?: Record<string, string | undefined> | null;
  } | null;
  if (body && typeof body === 'object' && body.components && typeof body.components === 'object') {
    const pending = Object.entries(body.components)
      .map(([name, state]) => {
        const componentStatus = typeof state === 'string' ? state : state?.status;
        if (componentStatus === 'failed') {
          const detail = body.component_errors?.[name]
            ?? (typeof state === 'object' && typeof state?.error === 'string' ? state.error : undefined);
          return detail ? `${name}(failed: ${detail})` : `${name}(failed)`;
        }
        return componentStatus === 'starting' ? name : null;
      })
      .filter((name): name is string => name !== null);
    if (pending.length > 0) return `启动中：${pending.join('、')}`;
    return '组件已就绪，等待后端确认';
  }
  return '后端进程已启动，等待健康检查通过';
}

function resolveCoreDir(): string {
  const repoRoot = process.env.ATLAS_ROOT
    ? path.resolve(process.env.ATLAS_ROOT)
    : path.resolve(moduleDir, '../../..');
  const coreDir = path.join(repoRoot, 'core');
  if (!fs.existsSync(path.join(coreDir, 'atlas', 'server.py'))) {
    throw new Error(`Atlas backend was not found at ${path.join(coreDir, 'atlas', 'server.py')}. Set ATLAS_ROOT to the Atlas repository root.`);
  }
  return coreDir;
}

function pythonCandidates(coreDir: string): Array<{ command: string; args: string[] }> {
  const candidates: Array<{ command: string; args: string[] }> = [];
  if (process.env.ATLAS_PYTHON) candidates.push({ command: process.env.ATLAS_PYTHON, args: [] });
  const virtualenvPython = process.platform === 'win32'
    ? path.join(coreDir, '.venv', 'Scripts', 'python.exe')
    : path.join(coreDir, '.venv', 'bin', 'python');
  if (fs.existsSync(virtualenvPython)) candidates.push({ command: virtualenvPython, args: [] });
  candidates.push({ command: 'python', args: [] });
  if (process.platform === 'win32') candidates.push({ command: 'py', args: ['-3'] });
  return candidates;
}

interface BackendCandidate {
  command: string;
  args: string[];
  cwd: string;
}

type ProcessOutcome =
  | { kind: 'error'; error: NodeJS.ErrnoException }
  | { kind: 'exit'; code: number | null; signal: NodeJS.Signals | null };

async function startCandidate(
  command: string,
  args: string[],
  cwd: string,
): Promise<{ child: ChildProcess; stderr: () => string; outcome: Promise<ProcessOutcome> }> {
  const logDir = path.dirname(getBackendLogPath());
  fs.mkdirSync(logDir, { recursive: true });
  // Share one append-only descriptor for both pipes. Synchronous writes finish
  // before processing an exit event, so a crash cannot strand buffered traceback.
  const logFd = fs.openSync(getBackendLogPath(), 'a');
  let logClosed = false;
  const closeLog = () => {
    if (logClosed) return;
    logClosed = true;
    fs.closeSync(logFd);
  };
  const appendOutput = (chunk: Buffer | string) => {
    if (logClosed) return;
    const bytes = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    let offset = 0;
    while (offset < bytes.length) offset += fs.writeSync(logFd, bytes, offset, bytes.length - offset);
  };
  let child: ChildProcess;
  try {
    child = spawn(command, args, {
      cwd,
      env: { ...process.env, ATLAS_SHUTDOWN_TOKEN: shutdownToken },
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
  } catch (error) {
    closeLog();
    throw error;
  }
  recordBackendLifecycle('backend.process_spawn', {
    pid: child.pid ?? null, parent_pid: process.pid, executable: command,
  });
  // 'close' follows draining stdout/stderr; 'exit' may precede their last chunk.
  child.once('close', closeLog);

  let stderrTail = '';
  child.stdout?.on('data', (chunk: Buffer | string) => {
    appendOutput(chunk);
    if (process.env.ATLAS_DEBUG_BACKEND === '1') process.stderr.write(chunk);
  });
  child.stderr?.on('data', (chunk: Buffer | string) => {
    appendOutput(chunk);
    const text = chunk.toString();
    stderrTail = (stderrTail + text).slice(-STDERR_TAIL_LIMIT);
    if (process.env.ATLAS_DEBUG_BACKEND === '1') process.stderr.write(text);
  });

  const outcome = new Promise<ProcessOutcome>((resolve) => {
    child.once('error', (error: NodeJS.ErrnoException) => {
      recordBackendLifecycle('backend.process_error', {
        pid: child.pid ?? null, parent_pid: process.pid, code: error.code ?? null,
      });
      resolve({ kind: 'error', error });
    });
    child.once('exit', (code, signal) => {
      recordBackendLifecycle('backend.process_exit', {
        pid: child.pid ?? null, parent_pid: process.pid, code, signal,
        stop_reason: stopReasons.get(child) ?? null,
      });
      resolve({ kind: 'exit', code, signal });
    });
  });
  return { child, stderr: () => stderrTail, outcome };
}

/** One poll: either a health answer, "nothing listening", or the process settling first. */
type PollResult =
  | { kind: 'health'; contact: HealthContact }
  | { kind: 'silent' }
  | Extract<ProcessOutcome, { kind: 'exit' }>
  | Extract<ProcessOutcome, { kind: 'error' }>;

async function waitUntilReady(
  child: ChildProcess,
  stderr: () => string,
  outcome: Promise<ProcessOutcome>,
  onProgress?: (progress: BackendStartupProgress) => void,
): Promise<void> {
  const startedAt = Date.now();
  const deadline = startedAt + STARTUP_MAX_WAIT_MS;
  let lastFingerprint: string | null = null;
  let lastHeartbeat = 0;
  const emit = (phase: BackendStartupProgress['phase'], detail?: string) => {
    onProgress?.({ phase, managed: true, elapsedMs: Date.now() - startedAt, detail });
  };
  // The wait loop reports a dead process the moment it settles, from either phase.
  const fail = (settled: Extract<PollResult, { kind: 'exit' | 'error' }>): never => {
    if (settled.kind === 'error') {
      emit('failed', `${settled.error.message}${stderr() ? `\n${logTail(stderr())}` : ''}\n日志文件：${getBackendLogPath()}`);
      if (settled.error.code === 'ENOENT') throw new BackendStartupError('launcher-missing', settled.error.message, { cause: settled.error });
      if (settled.error.code === 'EACCES' || settled.error.code === 'EPERM') {
        throw new BackendStartupError('permission-denied', settled.error.message, { cause: settled.error });
      }
      throw new BackendStartupError('transient', `Atlas backend process failed: ${settled.error.message}${stderr() ? `\n${logTail(stderr())}` : ''}\n日志文件：${getBackendLogPath()}`, { cause: settled.error });
    }
    emit('failed', `exit ${settled.code ?? 'unknown'}${stderr() ? `\n${logTail(stderr())}` : ''}\n日志文件：${getBackendLogPath()}`);
    const detail = stderr();
    const portConflict = /address already in use|eaddrinuse|winerror 10048|only one usage of each socket address/i.test(detail);
    const invalidConfig = /invalid (?:backend )?configuration|configuration file.*(?:invalid|missing)|cannot parse .*config/i.test(detail);
    throw new BackendStartupError(
      portConflict ? 'port-conflict' : invalidConfig ? 'configuration' : 'transient',
      `Atlas backend exited before becoming healthy (code ${settled.code ?? 'unknown'}, signal ${settled.signal ?? 'none'}).` +
      `${detail ? `\n${logTail(detail)}` : ''}\n日志文件：${getBackendLogPath()}`,
    );
  };

  while (Date.now() < deadline) {
    // 1) A poll only ends when the probe itself has settled (or the process died first).
    //    Racing the probe against the interval instead let an instantly-refused connection
    //    win the race and spin the loop at 0 ms, starving the 250 ms throttle (B7).
    const settled = await Promise.race<PollResult>([
      probeHealth().then((contact): PollResult => (contact ? { kind: 'health', contact } : { kind: 'silent' })),
      outcome,
    ]);
    if (settled.kind === 'exit' || settled.kind === 'error') fail(settled);
    if (settled.kind === 'health') {
      if (settled.contact.ready) {
        emit('ready');
        return;
      }
      // Any health response means the server is up and progressing; report changes
      // (component flips) plus a periodic heartbeat so the UI can show movement.
      const fingerprint = JSON.stringify(settled.contact.payload);
      const now = Date.now();
      if (fingerprint !== lastFingerprint || now - lastHeartbeat >= PROGRESS_HEARTBEAT_MS) {
        lastFingerprint = fingerprint;
        lastHeartbeat = now;
        emit('starting', progressDetail(settled.contact.payload));
      }
    }
    // 2) Every round waits the full throttle interval, whatever the poll returned: a
    //    connection refused while the port is still unbound must not re-probe immediately.
    //    Process death still cuts the wait short instead of sleeping it out.
    const interrupted = await Promise.race<ProcessOutcome | null>([
      sleep(PROBE_INTERVAL_MS).then(() => null),
      outcome,
    ]);
    if (interrupted) fail(interrupted);
  }
  emit('failed', `no healthy backend within ${STARTUP_MAX_WAIT_MS / 1000}s${stderr() ? `\n${logTail(stderr())}` : ''}\n日志文件：${getBackendLogPath()}`);
  throw new BackendStartupError('transient',
    `Atlas backend did not become healthy within ${STARTUP_MAX_WAIT_MS / 1000} seconds.` +
    `${stderr() ? `\n${logTail(stderr())}` : ''}\n日志文件：${getBackendLogPath()}`,
  );
}

async function terminate(child: ChildProcess): Promise<void> {
  if (child.exitCode !== null || child.signalCode !== null) return;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 3_000);
  try {
    const response = await fetch(new URL('/api/runtime/shutdown', healthUrl()), {
      method: 'POST',
      headers: { 'X-Atlas-Backend-Shutdown-Token': shutdownToken },
      signal: controller.signal,
    });
    if (response.status === 202 && await waitForExit(child, 15_000)) return;
  } catch {
    // Source-mode or older backends do not expose the packaged graceful-stop endpoint.
  } finally {
    clearTimeout(timeout);
  }
  if (process.platform === 'win32' && child.pid) {
    recordBackendLifecycle('backend.force_stop', { pid: child.pid, method: 'taskkill',
      reason: stopReasons.get(child) ?? null });
    const killer = spawn('taskkill', ['/PID', String(child.pid), '/T', '/F'], hiddenWindowsChildOptions({ stdio: 'ignore' as const }));
    await waitForTaskkill(killer);
    return;
  }
  recordBackendLifecycle('backend.force_stop', { pid: child.pid ?? null, method: 'SIGTERM',
    reason: stopReasons.get(child) ?? null });
  child.kill('SIGTERM');
}

function waitForExit(child: ChildProcess, timeoutMs: number): Promise<boolean> {
  if (child.exitCode !== null || child.signalCode !== null) return Promise.resolve(true);
  return Promise.race([
    new Promise<boolean>((resolve) => child.once('exit', () => resolve(true))),
    sleep(timeoutMs).then(() => false),
  ]);
}

/** Pid recorded under an explicit runtime dir (data-root switches read the OLD root). */
function readBackendPidAt(dir: string): number | null {
  try {
    const value = fs.readFileSync(path.join(dir, 'backend.pid'), 'utf8').trim();
    const parsed = Number(value.startsWith('{') ? (JSON.parse(value) as { pid?: unknown }).pid : value);
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
  } catch {
    return null;
  }
}

function readBackendPid(): number | null {
  return readBackendPidAt(runtimeDir());
}

/** Windows command line of a pid, through the same CIM query the sync path uses. */
function windowsCommandLineQuery(pid: number): string[] {
  return [
    '-NoProfile', '-NonInteractive', '-Command',
    `(Get-CimInstance Win32_Process -Filter 'ProcessId = ${pid}').CommandLine`,
  ];
}

function processCommandLine(pid: number): string {
  try {
    if (process.platform === 'win32') {
      return execFileSync('powershell.exe', windowsCommandLineQuery(pid), {
        encoding: 'utf8', windowsHide: true, timeout: 3_000,
      }).trim();
    }
    return fs.readFileSync(`/proc/${pid}/cmdline`, 'utf8').replace(/\0/g, ' ').trim();
  } catch {
    return '';
  }
}

/** Non-blocking twin of {@link processCommandLine}, for the async PID paths. */
async function processCommandLineAsync(pid: number): Promise<string> {
  if (process.platform === 'win32') return execFileText('powershell.exe', windowsCommandLineQuery(pid), 3_000);
  try {
    return fs.readFileSync(`/proc/${pid}/cmdline`, 'utf8').replace(/\0/g, ' ').trim();
  } catch {
    return '';
  }
}

function matchesAtlasBackendCommandLine(commandLine: string): boolean {
  const lower = commandLine.toLowerCase();
  const packagedExecutable = process.env.ATLAS_BACKEND_EXECUTABLE?.toLowerCase();
  return lower.includes('atlas.desktop_entry')
    || lower.includes('atlasbackend')
    || Boolean(packagedExecutable && lower.includes(packagedExecutable));
}

function isAtlasBackendProcess(pid: number): boolean {
  return matchesAtlasBackendCommandLine(processCommandLine(pid).toLowerCase());
}

/** Non-blocking twin of {@link isAtlasBackendProcess}. */
async function isAtlasBackendProcessAsync(pid: number): Promise<boolean> {
  return matchesAtlasBackendCommandLine((await processCommandLineAsync(pid)).toLowerCase());
}

function findListeningPid(): number | null {
  try {
    if (process.platform === 'win32') {
      const output = execFileSync('netstat.exe', ['-ano', '-p', 'tcp'], {
        encoding: 'utf8', windowsHide: true, timeout: 3_000,
      });
      const match = output.match(new RegExp(`^\\s*TCP\\s+\\S+:${port()}\\s+\\S+\\s+LISTENING\\s+(\\d+)\\s*$`, 'im'));
      return match ? Number(match[1]) : null;
    }
    const output = execFileSync('sh', ['-lc', `lsof -nP -iTCP:${port()} -sTCP:LISTEN -t 2>/dev/null | head -1`], {
      encoding: 'utf8', timeout: 3_000,
    }).trim();
    const parsed = Number(output);
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
  } catch {
    return null;
  }
}

function processName(pid: number): string {
  try {
    if (process.platform === 'win32') {
      const output = execFileSync('tasklist.exe', ['/FI', `PID eq ${pid}`, '/FO', 'CSV', '/NH'], {
        encoding: 'utf8', windowsHide: true, timeout: 3_000,
      }).trim();
      return output.split(',')[0]?.replace(/^"|"$/g, '') || '未知进程';
    }
    return path.basename(processCommandLine(pid).split(/\s+/)[0] || '') || '未知进程';
  } catch {
    return '未知进程';
  }
}

function pidIsRunning(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === 'EPERM';
  }
}

// A previous backend is never killed to make room for a new one. "Slow to answer" and
// "gone" are different states: a busy backend that misses probes is left alone and
// waited for, because killing it aborts whatever the user is running. Only a pid that
// is already gone lets startup continue to the spawn path.
export type PreviousBackendVerdict = 'reuse' | 'wait' | 'none';

async function preparePreviousBackend(onProgress?: (progress: BackendStartupProgress) => void): Promise<PreviousBackendVerdict> {
  const pid = readBackendPid();
  const ownerPid = findListeningPid();
  if (ownerPid !== null && ownerPid !== pid) {
    // An Atlas health response without our pid file is still eligible for the
    // legacy attach path below; any other listener is a hard, named conflict.
    const contact = await probeHealth();
    if (!(contact && isAtlasHealthPayload(contact.payload))) {
      throw new Error(`端口 ${port()} 已被 ${processName(ownerPid)} (PID ${ownerPid}) 占用。请关闭该程序后重试。`);
    }
  }
  if (pid === null || !pidIsRunning(pid)) return 'none';
  if (!isAtlasBackendProcess(pid)) {
    if (ownerPid === pid) {
      throw new Error(`端口 ${port()} 由 ${processName(pid)} (PID ${pid}) 占用，backend.pid 指向的进程无法确认为 Atlas 后端。`);
    }
    return 'none';
  }

  // The pid is alive and is ours. Give it several spaced-out chances to answer before
  // concluding anything: a backend inside a long tool call answers late, not never.
  let detail = '等待已运行的后端响应';
  for (let attempt = 0; attempt < REUSE_ATTEMPTS; attempt += 1) {
    if (attempt > 0) {
      onProgress?.({ phase: 'starting', managed: false, elapsedMs: 0, detail });
      await sleep(REUSE_BACKOFF_MS);
    }
    if (!pidIsRunning(pid)) return 'none';
    const contact = await probeHealth();
    if (contact?.ready && await externalAcceptsSessionToken()) return 'reuse';
    if (contact) detail = progressDetail(contact.payload);
  }
  // Still alive but not answering: degrade and wait. Never kill.
  onProgress?.({ phase: 'starting', managed: false, elapsedMs: 0, detail: `${detail}（进程仍在运行，继续等待，不会结束它）` });
  return 'wait';
}

/**
 * An external backend is only usable if it accepts this session's API token: the
 * renderer's requests carry ``Origin: null`` plus the token Electron injects. A stale
 * dev backend (or another Atlas) on the port answers /api/health but rejects every
 * real request, which used to surface only as "cannot reach the backend".
 */
/** Pid + port recorded by the backend on its last successful boot (see backend.pid). */
export function readRunningBackendPid(): number | null {
  const pid = readBackendPid();
  if (pid === null || !pidIsRunning(pid)) return null;
  return isAtlasBackendProcess(pid) ? pid : null;
}

/**
 * Non-blocking twin of {@link readRunningBackendPid}, for render paths (tray health
 * polling) and data-root switches: the synchronous version shells out to PowerShell and
 * froze the window for up to 3 s whenever the backend was slow to answer.
 * @param runtimeDirOverride - runtime dir to read instead of the env-derived one; a
 *   data-root switch must verify the OLD root before `ATLAS_DATA_DIR` changes.
 */
export async function readRunningBackendPidAsync(runtimeDirOverride?: string): Promise<number | null> {
  const pid = runtimeDirOverride ? readBackendPidAt(runtimeDirOverride) : readBackendPid();
  if (pid === null || !pidIsRunning(pid)) return null;
  return await isAtlasBackendProcessAsync(pid) ? pid : null;
}

/** Last resort, only ever reached on an explicit user restart request. */
export async function terminateBackendPid(pid: number, reason: string): Promise<boolean> {
  if (!pidIsRunning(pid)) return true;
  // Verify asynchronously: this runs on the data-root switch and explicit-restart paths,
  // where a synchronous PowerShell query would freeze the window mid-relaunch.
  if (!await isAtlasBackendProcessAsync(pid)) return false;
  recordBackendLifecycle('backend.force_stop', { pid, method: 'taskkill', reason });
  if (process.platform === 'win32') {
    const killer = spawn('taskkill.exe', ['/PID', String(pid), '/T', '/F'], hiddenWindowsChildOptions({ stdio: 'ignore' as const }));
    await waitForTaskkill(killer);
    const deadline = Date.now() + 5_000;
    while (Date.now() < deadline && pidIsRunning(pid)) await sleep(100);
  } else {
    try { process.kill(pid, 'SIGKILL'); } catch { /* Exited between checks. */ }
  }
  return !pidIsRunning(pid);
}

async function externalAcceptsSessionToken(): Promise<boolean> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 3_000);
  try {
    const response = await fetch(healthUrl().replace('/api/health', '/api/configuration'), {
      signal: controller.signal,
      headers: { Origin: 'null', 'X-Atlas-Api-Token': process.env.ATLAS_API_TOKEN ?? '' },
    });
    return response.status !== 401 && response.status !== 403;
  } catch {
    return false;
  } finally {
    clearTimeout(timeout);
  }
}

async function attachExternal(): Promise<BackendLaunchResult> {
  if (!(await externalAcceptsSessionToken())) {
    throw new Error(
      `端口 ${new URL(healthUrl()).port} 已被另一个 Atlas 后端占用，它不接受本窗口的访问令牌`
      + '（通常是没关掉的开发版后端）。请关闭那个进程后重新打开 Atlas。',
    );
  }
  return { ready: true, managed: false };
}

export { BACKEND_STARTUP_CHANNEL };

/**
 * Wait for a live-but-unresponsive backend to answer. Deliberately has no kill path.
 *
 * Liveness comes from the probe itself, never from `netstat`: a fast refusal means nothing
 * is listening (so the caller may spawn), while a timeout means something holds the port
 * and is merely busy. Treating "no listening pid yet" as death would abort the wait for a
 * backend that is still booting.
 */
async function waitForRunningBackend(
  onProgress: EnsureBackendOptions['onProgress'],
  deadline: number,
): Promise<BackendLaunchResult> {
  while (Date.now() < deadline) {
    const probeStartedAt = Date.now();
    const contact = await probeHealth();
    if (contact?.ready) {
      const attached = await attachExternal();
      onProgress?.({ phase: 'ready', managed: false, elapsedMs: 0 });
      return attached;
    }
    if (contact === null && Date.now() - probeStartedAt < PROBE_TIMEOUT_MS) {
      // Refused connection, not a slow answer: the port really is free now.
      throw new Error('__backend_gone__');
    }
    onProgress?.({
      phase: 'starting', managed: false, elapsedMs: 0,
      detail: contact ? progressDetail(contact.payload) : '已运行的后端正忙（仍在运行，继续等待）',
    });
    await sleep(PROBE_INTERVAL_MS);
  }
  throw new Error(
    `An Atlas backend is already running but did not answer within ${STARTUP_MAX_WAIT_MS / 1000} seconds. `
    + 'It was left running: restart Atlas manually if you want it replaced.',
  );
}

async function ensureBackendRunningImpl(options?: EnsureBackendOptions): Promise<BackendLaunchResult> {
  const onProgress = options?.onProgress;
  const startedAt = Date.now();
  const emit = (phase: BackendStartupProgress['phase'], managed: boolean, detail?: string) => {
    onProgress?.({ phase, managed, elapsedMs: Date.now() - startedAt, detail });
  };

  try {
    loadSharedApiToken();
    // The window reports "probing" as soon as it starts looking, before it knows whether
    // it will attach to a resident backend or spawn one.
    emit('probing', false);
    // Fast path (resident backend): a healthy Atlas that accepts our token is attached
    // without the netstat/PowerShell process checks below, which cost seconds on Windows.
    const live = await probeHealth();
    if (live?.ready && isAtlasHealthPayload(live.payload) && await externalAcceptsSessionToken()) {
      emit('ready', false, '复用已运行的 Atlas 后端');
      return { ready: true, managed: false, pid: readBackendPid() ?? undefined };
    }
    const verdict = await preparePreviousBackend(onProgress);
    if (verdict === 'reuse') {
      emit('ready', false, '复用已运行的 Atlas 后端');
      return { ready: true, managed: false, pid: readBackendPid() ?? undefined };
    }
    if (verdict === 'wait') {
      // Alive and ours, just slow. Wait it out; never take it down.
      try {
        return await waitForRunningBackend(onProgress, startedAt + STARTUP_MAX_WAIT_MS);
      } catch (error) {
        if (error instanceof Error && error.message === '__backend_gone__') {
          // Fall through to the spawn path below.
        } else {
          throw error;
        }
      }
    }
  } catch (error) {
    const original = asBackendStartupError(error);
    const message = original.message;
    emit('failed', false, `${message}\n日志文件：${getBackendLogPath()}`);
    throw new BackendStartupError(original.kind, `${message}\n日志文件：${getBackendLogPath()}`, { cause: original });
  }

  // A busy backend (mid model-switch engine rebuild, heartbeat/automation tick
  // burst) can miss one probe, and an external backend may still be starting
  // its deferred components. Spawning a second backend then dies on the occupied
  // port and takes the window down with it, so: re-probe a few times, and once
  // an external backend answers at all, wait for it instead of spawning.
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const probeStartedAt = Date.now();
    const contact = await probeHealth();
    if (contact?.ready) {
      const attached = await attachExternal();
      emit('ready', false);
      return attached;
    }
    if (contact && isAtlasHealthPayload(contact.payload)) {
      // Something Atlas-shaped owns the port; wait for it rather than race it.
      try {
        return await waitForRunningBackend(onProgress, startedAt + STARTUP_MAX_WAIT_MS);
      } catch (error) {
        // It exited while we waited; the port is free, so spawn normally.
        if (!(error instanceof Error && error.message === '__backend_gone__')) throw error;
        break;
      }
    }
    // Only a probe that ran into its timeout suggests a busy backend worth re-probing;
    // a refused connection means nothing is listening, so spawn right away.
    const timedOut = contact === null && Date.now() - probeStartedAt >= PROBE_TIMEOUT_MS;
    if (!timedOut) break;
    if (attempt < 2) await sleep(600);
  }

  const packagedBackend = process.env.ATLAS_BACKEND_EXECUTABLE;
  const rootDir = process.env.ATLAS_ROOT
    ? path.resolve(process.env.ATLAS_ROOT)
    : path.resolve(moduleDir, '../../..');
  const coreDir = packagedBackend ? rootDir : resolveCoreDir();
  const candidates: BackendCandidate[] = packagedBackend
    ? [{ command: packagedBackend, args: options?.safeMode ? ['--safe-mode'] : [], cwd: rootDir }]
    : pythonCandidates(coreDir).map((candidate) => ({
      command: candidate.command,
      args: [...candidate.args, '-m', 'atlas.desktop_entry', ...(options?.safeMode ? ['--safe-mode'] : [])],
      cwd: coreDir,
    }));
  let lastNotFound: Error | null = null;
  for (const candidate of candidates) {
    let started: Awaited<ReturnType<typeof startCandidate>> | null = null;
    try {
      started = await startCandidate(candidate.command, candidate.args, candidate.cwd);
      managedChild = started.child;
      emit('starting', true, '后端进程已启动，等待健康检查');
      await waitUntilReady(started.child, started.stderr, started.outcome, onProgress);
      return { ready: true, managed: true, pid: started.child.pid };
    } catch (error) {
      if (started && started.child.exitCode === null && started.child.signalCode === null) await stopOwnedChild(started.child, 'startup_failed');
      if (failureKind(error) === 'launcher-missing') {
        lastNotFound = error instanceof Error ? error : new Error('Backend launcher was not found');
        continue;
      }
      throw error;
    }
  }
  const message = `Could not start the Atlas backend.${lastNotFound ? ` ${lastNotFound.message}` : ''}`;
  emit('failed', false, `${message}\n日志文件：${getBackendLogPath()}`);
  throw new BackendStartupError('launcher-missing', `${message}\n日志文件：${getBackendLogPath()}`, lastNotFound ? { cause: lastNotFound } : undefined);
}

// Single-flight: two windows (or boot + retry) calling ensureBackendRunning at the
// same time used to spawn two Python processes; the second overwrote managedChild
// and the first became an orphan that kept the port. Concurrent callers share one
// attempt (and its progress stream).
let ensureBackendInFlight: Promise<BackendLaunchResult> | null = null;

/** Start or attach to the backend. Calling again after rejection is the retry API. */
export function ensureBackendRunning(options?: EnsureBackendOptions): Promise<BackendLaunchResult> {
  if (ensureBackendInFlight) return ensureBackendInFlight;
  const startedAt = Date.now();
  let lastPhase: BackendStartupProgress['phase'] | undefined;
  // The slot is published before the attempt body runs even one line: the body emits
  // 'probing' synchronously, so a re-entrant call from an onProgress handler (or any
  // module hook invoked during that emit) must join this attempt. Starting the body
  // immediately left a window in which a second call spawned a second Python process.
  let releaseGate!: () => void;
  const gate = new Promise<void>((resolve) => { releaseGate = resolve; });
  let tracked!: Promise<BackendLaunchResult>;
  tracked = gate.then(() => ensureBackendRunningImpl({
    ...options,
    onProgress: (progress) => {
      lastPhase = progress.phase;
      options?.onProgress?.(progress);
    },
  })).catch((error: unknown) => {
    const failure = asBackendStartupError(error);
    if (lastPhase !== 'failed') {
      options?.onProgress?.({
        phase: 'failed',
        managed: false,
        elapsedMs: Date.now() - startedAt,
        detail: `${failure.message}\n日志文件：${getBackendLogPath()}`,
      });
    }
    throw failure;
  }).finally(() => {
    // Clear the slot only when this attempt settles, so a later call can retry.
    if (ensureBackendInFlight === tracked) ensureBackendInFlight = null;
  });
  ensureBackendInFlight = tracked;
  releaseGate();
  return tracked;
}

export function stopManagedBackend(reason = 'app_quit'): Promise<void> {
  if (stopPromise) return stopPromise;
  const child = managedChild;
  managedChild = null;
  if (!child) return Promise.resolve();
  stopPromise = stopOwnedChild(child, reason).finally(() => { stopPromise = null; });
  return stopPromise;
}

function stopOwnedChild(child: ChildProcess, reason: string): Promise<void> {
  const existing = stopByChild.get(child);
  if (existing) return existing;
  stopReasons.set(child, reason);
  recordBackendLifecycle('backend.stop_requested', { pid: child.pid ?? null, reason });
  const promise = terminate(child).finally(() => { stopByChild.delete(child); });
  stopByChild.set(child, promise);
  return promise;
}

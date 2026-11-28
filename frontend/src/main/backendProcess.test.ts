import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { BackendStartupProgress } from '../shared/ipc.js';
import { injectBackendPort } from './backendPort.js';

// H8 §10.3 unit tests: slow starts are not killed, process exits surface immediately,
// the total cap still bounds the wait, and failure reports carry the log tail.
// Only `spawn` is replaced (partial mock keeps the worker's own child_process usable).
const h = vi.hoisted(() => ({ spawn: vi.fn() }));
vi.mock('node:child_process', async (importOriginal) => {
  const actual = await importOriginal<typeof import('node:child_process')>();
  return { ...actual, spawn: h.spawn };
});

import { BackendStartupError, ensureBackendRunning, readRunningBackendPidAsync, shouldRetryBackendStartup } from './backendProcess.js';

/** Repository root (this file lives at <root>/frontend/src/main/). */
const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../../..');

interface FakeChild extends EventEmitter {
  stdout: EventEmitter;
  stderr: EventEmitter;
  pid: number;
  exitCode: number | null;
  signalCode: number | null;
  kill: ReturnType<typeof vi.fn>;
}

function makeChild(): FakeChild {
  const child = new EventEmitter() as FakeChild;
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  child.pid = 4242;
  child.exitCode = null;
  child.signalCode = null;
  child.kill = vi.fn();
  return child;
}

/** One fake child for the backend process; `taskkill` invocations get their own child that closes instantly. */
function stubSpawn(child: FakeChild): void {
  h.spawn.mockImplementation((command: string) => {
    if (command === 'taskkill') {
      const killer = new EventEmitter();
      queueMicrotask(() => killer.emit('close'));
      return killer;
    }
    return child;
  });
}

function stubHealth(body: () => unknown, status = 200): void {
  vi.stubGlobal('fetch', vi.fn(async () => ({ status, json: async () => body() })));
}

/** Health for a backend this session spawns: nothing listens on the port until spawn. */
function stubManagedHealth(body: () => unknown, status = 200): void {
  vi.stubGlobal('fetch', vi.fn(async () => {
    if (h.spawn.mock.calls.length === 0) throw new Error('ECONNREFUSED');
    return { status, json: async () => body() };
  }));
}

describe('backendProcess startup (H8 §10.3)', () => {
  it('marks missing launchers, permission failures, fixed configuration, and occupied ports as non-retryable', () => {
    expect(shouldRetryBackendStartup(Object.assign(new Error('missing'), { code: 'ENOENT' }))).toBe(false);
    expect(shouldRetryBackendStartup(Object.assign(new Error('denied'), { code: 'EACCES' }))).toBe(false);
    expect(shouldRetryBackendStartup(new BackendStartupError('configuration', 'invalid configuration'))).toBe(false);
    expect(shouldRetryBackendStartup(new Error('端口 8765 已被其他进程占用'))).toBe(false);
  });

  it('allows retries for transient process exits and startup timeouts', () => {
    expect(shouldRetryBackendStartup(new BackendStartupError('transient', 'process exited'))).toBe(true);
    expect(shouldRetryBackendStartup(new Error('backend did not become healthy within 300 seconds'))).toBe(true);
  });

  it('types exhausted missing-launcher candidates as permanent without leaving a child', async () => {
    stubHealth(() => null);
    h.spawn.mockImplementation(() => { throw Object.assign(new Error('spawn ENOENT'), { code: 'ENOENT' }); });
    await expect(ensureBackendRunning()).rejects.toMatchObject({ name: 'BackendStartupError', kind: 'launcher-missing' });
    expect(h.spawn).toHaveBeenCalled();
  });

  beforeEach(() => {
    vi.useFakeTimers();
    // Point the backend resolver at this repository; spawn itself is mocked.
    vi.stubEnv('ATLAS_ROOT', REPO_ROOT);
    vi.stubEnv('ATLAS_PYTHON', 'atlas-fake-python');
    // Avoid coupling this mocked process test to a real backend on the developer's default port.
    vi.stubEnv('ATLAS_PORT', '0');
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    vi.useRealTimers();
    h.spawn.mockReset();
  });

  it('attaches to an external ready backend without spawning anything', async () => {
    stubHealth(() => ({ status: 'ok' }));
    const progress: BackendStartupProgress[] = [];
    const result = await ensureBackendRunning({ onProgress: (p) => progress.push(p) });
    expect(result).toMatchObject({ ready: true, managed: false });
    expect(h.spawn).not.toHaveBeenCalled();
    expect(progress.map((p) => p.phase)).toEqual(['probing', 'ready']);
  });

  // D1: boot injection end to end — the OS port selected at Electron ready must be the
  // one the health probe hits and the one the spawned backend inherits, not the 8765 default.
  it('probes and spawns on the ATLAS_PORT injected at boot', async () => {
    fs.mkdirSync(resolve(REPO_ROOT, '.tmp'), { recursive: true });
    vi.stubEnv('ATLAS_DATA_DIR', fs.mkdtempSync(resolve(REPO_ROOT, '.tmp', 'backend-port-')));
    const injected = await injectBackendPort();
    expect(injected).toBe(Number(process.env.ATLAS_PORT));

    const probeUrls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (h.spawn.mock.calls.length === 0) throw new Error('ECONNREFUSED');
      const url = String(input);
      probeUrls.push(url);
      return { status: 200, json: async () => ({ status: 'ok' }) };
    }));
    const child = makeChild();
    stubSpawn(child);
    await expect(ensureBackendRunning()).resolves.toEqual({ ready: true, managed: true, pid: 4242 });

    expect(probeUrls.length).toBeGreaterThan(0);
    expect(new Set(probeUrls)).toEqual(new Set([`http://127.0.0.1:${injected}/api/health`]));
    expect(h.spawn).toHaveBeenCalledTimes(1);
    expect(h.spawn.mock.calls[0]?.[2]?.env?.ATLAS_PORT).toBe(String(injected));
  });

  it('keeps waiting through a slow 30-second start and kills nothing', async () => {
    let health: unknown = { status: 'starting', components: { mcp: { status: 'starting' } } };
    stubManagedHealth(() => health);
    const child = makeChild();
    stubSpawn(child);
    const progress: BackendStartupProgress[] = [];
    const promise = ensureBackendRunning({ onProgress: (p) => progress.push(p) });

    // A slow boot that used to lose the race against the fixed 15s timeout.
    await vi.advanceTimersByTimeAsync(30_000);
    expect(h.spawn).toHaveBeenCalledTimes(1);
    expect(child.kill).not.toHaveBeenCalled();
    expect(progress.some((p) => p.phase === 'starting')).toBe(true);

    health = { status: 'ok' };
    await vi.advanceTimersByTimeAsync(1_000);
    await expect(promise).resolves.toEqual({ ready: true, managed: true, pid: 4242 });
    expect(child.kill).not.toHaveBeenCalled();
    expect(progress.at(-1)?.phase).toBe('ready');
    expect(progress.at(-1)?.managed).toBe(true);
  });

  it('reports progress details while health components are still starting', async () => {
    let health: unknown = { status: 'starting', components: { mcp: { status: 'starting' }, lsp: { status: 'starting' } } };
    stubManagedHealth(() => health);
    const child = makeChild();
    stubSpawn(child);
    const progress: BackendStartupProgress[] = [];
    const promise = ensureBackendRunning({ onProgress: (p) => progress.push(p) });
    await vi.advanceTimersByTimeAsync(1_200);

    const starting = progress.filter((p) => p.phase === 'starting');
    expect(starting.length).toBeGreaterThan(0);
    expect(starting.at(-1)?.detail).toContain('mcp');

    health = { status: 'ok' };
    await vi.advanceTimersByTimeAsync(1_000);
    await promise;
  });

  it('reads the backend string state contract and shows failed component details', async () => {
    let health: unknown = {
      status: 'starting',
      components: { session_migration: 'failed', mcp: 'starting' },
      component_errors: { session_migration: 'legacy import failed' },
    };
    stubManagedHealth(() => health);
    const child = makeChild();
    stubSpawn(child);
    const progress: BackendStartupProgress[] = [];
    const promise = ensureBackendRunning({ onProgress: (p) => progress.push(p) });
    await vi.advanceTimersByTimeAsync(1_200);

    expect(progress.at(-1)?.detail).toContain('session_migration(failed: legacy import failed)');
    expect(progress.at(-1)?.detail).toContain('mcp');

    health = { status: 'ok' };
    await vi.advanceTimersByTimeAsync(1_000);
    await promise;
  });

  it('fails immediately when the process exits, with the last 50 log lines', async () => {
    stubManagedHealth(() => null);
    const child = makeChild();
    stubSpawn(child);

    const promise = ensureBackendRunning();
    // Let the spawn + wait loop actually start before the process dies.
    await vi.advanceTimersByTimeAsync(300);
    child.stderr.emit('data', 'FIRST-LINE\n');
    for (let i = 0; i < 58; i += 1) child.stderr.emit('data', `filler ${i}\n`);
    child.stderr.emit('data', 'LAST-LINE\n');
    child.exitCode = 1;
    child.emit('exit', 1, null);
    const error = await promise.then(
      () => { throw new Error('expected rejection'); },
      (caught: Error) => caught,
    );
    expect(error.message).toContain('exited before becoming healthy');
    expect(error.message).toContain('LAST-LINE');
    expect(error.message).not.toContain('FIRST-LINE');
  });

  it('waits for an external backend that is still starting instead of spawning a second one', async () => {
    let health: unknown = { status: 'starting', components: { mcp: 'starting' } };
    stubHealth(() => health);
    const promise = ensureBackendRunning();
    await vi.advanceTimersByTimeAsync(5_000);
    expect(h.spawn).not.toHaveBeenCalled();
    health = { status: 'ok' };
    await vi.advanceTimersByTimeAsync(1_000);
    await expect(promise).resolves.toMatchObject({ ready: true, managed: false });
  });

  it('still gives up at the 300-second total cap, with the log tail', async () => {
    stubManagedHealth(() => ({ status: 'starting' }));
    const child = makeChild();
    stubSpawn(child);
    child.stderr.emit('data', 'booting\n');
    const promise = ensureBackendRunning();
    const expectation = expect(promise).rejects.toThrow(/did not become healthy within 300 seconds/);
    await vi.advanceTimersByTimeAsync(301_000);
    await expectation;
  });

  it('keeps a managed backend alive after optional startup failure settles', async () => {
    let health: unknown = { status: 'starting', components: { scheduler: 'starting' } };
    stubManagedHealth(() => health);
    const child = makeChild();
    stubSpawn(child);
    const promise = ensureBackendRunning();
    await vi.advanceTimersByTimeAsync(1_000);
    health = {
      status: 'degraded', components: { scheduler: 'failed' },
      component_errors: { scheduler: 'unavailable' },
    };
    await vi.advanceTimersByTimeAsync(1_000);
    await expect(promise).resolves.toEqual({ ready: true, managed: true, pid: child.pid });
    expect(child.kill).not.toHaveBeenCalled();
    expect(h.spawn).toHaveBeenCalledTimes(1);
  });

  it('attaches to a degraded external backend without spawning', async () => {
    stubHealth(() => ({ status: 'degraded', components: { mcp: 'failed' } }));
    await expect(ensureBackendRunning()).resolves.toMatchObject({ ready: true, managed: false });
    expect(h.spawn).not.toHaveBeenCalled();
  });

  // B7 regression: an instantly refused connection used to win the Promise.race against
  // the 250 ms throttle and `continue` straight into the next probe, spinning the loop at
  // 0 ms until the test's 5000 ms timeout. Every round must now wait the interval.
  it('paces health polls so an instantly refused connection cannot spin the loop', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('ECONNREFUSED'); }));
    const child = makeChild();
    stubSpawn(child);
    const promise = ensureBackendRunning();
    const settled = promise.catch(() => undefined);

    await vi.advanceTimersByTimeAsync(5_000);
    const polls = vi.mocked(fetch).mock.calls.filter(([input]) => String(input).includes('/api/health')).length;
    // 5000 ms at a 250 ms floor is 20 rounds (plus the fast-path probes before spawn).
    expect(polls).toBeGreaterThan(10);
    expect(polls).toBeLessThanOrEqual(25);

    // Process death still cuts the pacing short instead of sleeping to the deadline.
    child.exitCode = 1;
    child.emit('exit', 1, null);
    await expect(settled).resolves.toBeUndefined();
    expect(child.kill).not.toHaveBeenCalled();
  }, 15_000);

  it('does not start the next poll until the probe itself has settled', async () => {
    // Prep probes refuse immediately; the managed wait's probe hangs. No amount of fake
    // time may start a second poll: a round ends only when the probe settles *and* the
    // interval elapsed (probe && sleep), not when either one wins a race.
    const pending: Array<() => void> = [];
    vi.stubGlobal('fetch', vi.fn(() => new Promise((_resolve, reject) => {
      if (h.spawn.mock.calls.length === 0) { reject(new Error('ECONNREFUSED')); return; }
      pending.push(() => reject(new Error('ECONNREFUSED')));
    })));
    const child = makeChild();
    stubSpawn(child);
    const promise = ensureBackendRunning();
    const settled = promise.then(() => 'resolved', () => 'rejected');

    await vi.advanceTimersByTimeAsync(50);
    expect(h.spawn).toHaveBeenCalledTimes(1);
    const polls = () => vi.mocked(fetch).mock.calls.filter(([input]) => String(input).includes('/api/health')).length;
    const firstPoll = polls();
    expect(pending).toHaveLength(1);

    await vi.advanceTimersByTimeAsync(1_000);
    expect(polls()).toBe(firstPoll);

    // Release the probe; the loop must still wait the full interval before probing again.
    pending.shift()?.();
    await vi.advanceTimersByTimeAsync(249);
    expect(polls()).toBe(firstPoll);
    await vi.advanceTimersByTimeAsync(251);
    expect(polls()).toBe(firstPoll + 1);

    pending.shift()?.();
    child.exitCode = 0;
    child.emit('exit', 0, null);
    await expect(settled).resolves.toBe('rejected');
  }, 15_000);

  it('shares a single spawn between concurrent callers (single-flight)', async () => {
    let health: unknown = { status: 'starting' };
    stubManagedHealth(() => health);
    const child = makeChild();
    stubSpawn(child);

    const first = ensureBackendRunning();
    const second = ensureBackendRunning();
    const third = ensureBackendRunning();
    await vi.advanceTimersByTimeAsync(300);
    expect(h.spawn).toHaveBeenCalledTimes(1);

    health = { status: 'ok' };
    await vi.advanceTimersByTimeAsync(1_000);
    const results = await Promise.all([first, second, third]);
    for (const result of results) expect(result).toEqual({ ready: true, managed: true, pid: 4242 });
    expect(h.spawn).toHaveBeenCalledTimes(1);
    expect(child.kill).not.toHaveBeenCalled();
  });

  it('joins an attempt re-entered from its own progress callback instead of spawning twice', async () => {
    let health: unknown = { status: 'starting' };
    stubManagedHealth(() => health);
    const child = makeChild();
    stubSpawn(child);
    let nested: Promise<unknown> | null = null;
    const first = ensureBackendRunning({
      onProgress: (progress) => {
        if (progress.phase === 'probing' && nested === null) nested = ensureBackendRunning();
      },
    });
    await vi.advanceTimersByTimeAsync(300);
    expect(nested).toBe(first);
    expect(h.spawn).toHaveBeenCalledTimes(1);

    health = { status: 'ok' };
    await vi.advanceTimersByTimeAsync(1_000);
    await expect(first).resolves.toMatchObject({ managed: true });
    expect(h.spawn).toHaveBeenCalledTimes(1);
  });

  it('lets a retry start a fresh attempt after the previous one failed', async () => {
    const backendChildren: FakeChild[] = [];
    h.spawn.mockImplementation((command: string) => {
      if (command === 'taskkill' || command === 'taskkill.exe') {
        const killer = new EventEmitter();
        queueMicrotask(() => killer.emit('close'));
        return killer;
      }
      const child = makeChild();
      child.pid = 5_000 + backendChildren.length;
      backendChildren.push(child);
      return child;
    });
    // Health only answers while an attempt's process is alive, like a real backend.
    vi.stubGlobal('fetch', vi.fn(async () => {
      const alive = backendChildren.some((child) => child.exitCode === null && child.signalCode === null);
      if (!alive) throw new Error('ECONNREFUSED');
      return { status: 200, json: async () => ({ status: 'starting' }) };
    }));

    const first = ensureBackendRunning();
    await vi.advanceTimersByTimeAsync(300);
    expect(backendChildren).toHaveLength(1);
    backendChildren[0].exitCode = 1;
    backendChildren[0].emit('exit', 1, null);
    await expect(first).rejects.toThrow(/exited before becoming healthy/);

    const retry = ensureBackendRunning();
    await vi.advanceTimersByTimeAsync(300);
    expect(backendChildren).toHaveLength(2);
    backendChildren[1].exitCode = 0;
    backendChildren[1].emit('exit', 0, null);
    await expect(retry).rejects.toThrow(/exited before becoming healthy/);
  }, 15_000);

  it('reads the running pid asynchronously without shelling out when no pid file exists', async () => {
    const root = fs.mkdtempSync(resolve(REPO_ROOT, '.tmp', 'async-pid-'));
    vi.stubEnv('ATLAS_DATA_DIR', root);
    await expect(readRunningBackendPidAsync()).resolves.toBeNull();
    await expect(readRunningBackendPidAsync(resolve(root, 'data', 'runtime'))).resolves.toBeNull();
  });
});

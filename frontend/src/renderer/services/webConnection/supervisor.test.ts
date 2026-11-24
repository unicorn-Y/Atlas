import { afterEach, describe, expect, it, vi } from 'vitest';
import { probeBackendHealth, type BackendHealth } from './health.js';
import { WebConnectionSupervisor } from './supervisor.js';

afterEach(() => vi.useRealTimers());

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

describe('web connection health', () => {
  it('probes only the host API health route and classifies components', async () => {
    const fetcher = vi.fn(async (input: URL | RequestInfo) => {
      expect(String(input)).toBe('http://127.0.0.1:8200/atlas/api/health');
      return { ok: true, status: 200, json: async () => ({ components: { api: 'ready', plugins: { status: 'loading' }, voice: 'disabled' } }) } as Response;
    });
    await expect(probeBackendHealth('http://127.0.0.1:8200/atlas/', new AbortController().signal, fetcher))
      .resolves.toEqual({ healthy: false, components: [{ name: 'api', status: 'ready' }, { name: 'plugins', status: 'loading' }, { name: 'voice', status: 'disabled' }] });
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('rejects credentialed or non HTTP API origins before fetch', async () => {
    const fetcher = vi.fn();
    await expect(probeBackendHealth('file:///tmp', new AbortController().signal, fetcher)).rejects.toThrow('不受支持');
    await expect(probeBackendHealth('https://user:secret@example.test', new AbortController().signal, fetcher)).rejects.toThrow('不受支持');
    expect(fetcher).not.toHaveBeenCalled();
  });
});

describe('WebConnectionSupervisor', () => {
  it('backs off exponentially, reports degraded components, and reconnects after recovery', async () => {
    vi.useFakeTimers();
    const outcomes: Array<() => Promise<BackendHealth>> = [
      async () => { throw new Error('offline'); },
      async () => { throw new Error('offline again'); },
      async () => ({ healthy: false, components: [{ name: 'plugins', status: 'loading' }] }),
      async () => ({ healthy: true, components: [] }),
    ];
    const probe = vi.fn(() => outcomes.shift()?.() ?? Promise.resolve({ healthy: true, components: [] }));
    const reconnect = vi.fn();
    const supervisor = new WebConnectionSupervisor(probe, reconnect, { intervalMs: 100, maxBackoffMs: 500, requestTimeoutMs: 50, now: () => Date.now() });
    supervisor.start();
    await vi.advanceTimersByTimeAsync(0);
    expect(supervisor.getSnapshot()).toMatchObject({ phase: 'offline', consecutiveFailures: 1, nextRetryAt: expect.any(Number) });
    await vi.advanceTimersByTimeAsync(100);
    expect(supervisor.getSnapshot()).toMatchObject({ phase: 'offline', consecutiveFailures: 2 });
    await vi.advanceTimersByTimeAsync(200);
    expect(supervisor.getSnapshot()).toMatchObject({ phase: 'degraded', consecutiveFailures: 3, components: [{ name: 'plugins', status: 'loading' }] });
    await vi.advanceTimersByTimeAsync(400);
    expect(supervisor.getSnapshot()).toMatchObject({ phase: 'connected', consecutiveFailures: 0 });
    expect(probe).toHaveBeenCalledTimes(4);
    expect(reconnect).toHaveBeenCalledTimes(2);
    supervisor.stop();
  });

  it('joins manual retry to an active probe and schedules after request timeout', async () => {
    vi.useFakeTimers();
    const probe = vi.fn((signal: AbortSignal) => new Promise<BackendHealth>((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true });
    }));
    const supervisor = new WebConnectionSupervisor(probe, vi.fn(), { intervalMs: 100, requestTimeoutMs: 30 });
    supervisor.start();
    const retry = supervisor.retryNow();
    expect(probe).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(30);
    await retry;
    expect(supervisor.getSnapshot().phase).toBe('offline');
    await vi.advanceTimersByTimeAsync(100);
    expect(probe).toHaveBeenCalledTimes(2);
    supervisor.stop();
  });

  it('aborts in-flight health checks on stop and does not schedule retries', async () => {
    vi.useFakeTimers();
    let signal: AbortSignal | undefined;
    const probe = vi.fn((_signal: AbortSignal) => new Promise<BackendHealth>((_resolve, reject) => {
      signal = _signal;
      _signal.addEventListener('abort', () => reject(_signal.reason), { once: true });
    }));
    const supervisor = new WebConnectionSupervisor(probe, vi.fn(), { intervalMs: 100, requestTimeoutMs: 1000 });
    supervisor.start();
    expect(probe).toHaveBeenCalledTimes(1);
    supervisor.stop();
    await vi.advanceTimersByTimeAsync(0);
    expect(signal?.aborted).toBe(true);
    expect(supervisor.getSnapshot().phase).toBe('stopped');
    await vi.advanceTimersByTimeAsync(5000);
    expect(probe).toHaveBeenCalledTimes(1);
  });

  it('aborts while hidden and probes immediately when visible again', async () => {
    vi.useFakeTimers();
    const first = deferred<BackendHealth>();
    const probe = vi.fn().mockReturnValueOnce(first.promise).mockResolvedValue({ healthy: true, components: [] });
    const supervisor = new WebConnectionSupervisor(probe, vi.fn(), { intervalMs: 1000 });
    supervisor.start();
    supervisor.setVisible(false);
    supervisor.setVisible(true);
    first.reject(new Error('aborted'));
    await vi.advanceTimersByTimeAsync(0);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(supervisor.getSnapshot().phase).toBe('connected');
    supervisor.stop();
  });
});

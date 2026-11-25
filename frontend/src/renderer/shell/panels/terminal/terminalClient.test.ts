import { describe, expect, it, vi } from 'vitest';
import {
  TerminalHttpError, TerminalPtyClient, TerminalPtyUnavailable,
} from './terminalClient';

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Not Found',
    json: async () => body,
  } as unknown as Response;
}

describe('TerminalPtyClient', () => {
  it('posts session creation and defaults the shell to powershell', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse({ id: 'term-1', is_pty: true }));
    const client = new TerminalPtyClient('http://127.0.0.1:8765/', fetchImpl);
    await client.createSession({ cwd: 'C:/ws', cols: 100, rows: 30 });
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    const [url, init] = fetchImpl.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('http://127.0.0.1:8765/api/terminal-pty/sessions');
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({ shell: 'powershell', cwd: 'C:/ws', cols: 100, rows: 30 });
  });

  it('raises TerminalPtyUnavailable only when the router is missing', async () => {
    const missing = vi.fn(async () => jsonResponse({ detail: 'Not Found' }, 404));
    await expect(new TerminalPtyClient('http://x', missing).createSession({ cwd: 'C:/ws', cols: 80, rows: 24 }))
      .rejects.toBeInstanceOf(TerminalPtyUnavailable);

    const bad = vi.fn(async () => jsonResponse({ detail: 'cwd is not an existing directory' }, 400));
    await expect(new TerminalPtyClient('http://x', bad).createSession({ cwd: 'C:/nope', cols: 80, rows: 24 }))
      .rejects.toMatchObject({ status: 400, message: 'cwd is not an existing directory' });
  });

  it('builds offset/wait queries for long-poll output and encodes ids', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse({ next: 10 }));
    await new TerminalPtyClient('http://x', fetchImpl).output('term-1/2', 7, 250);
    const [url] = fetchImpl.mock.calls[0] as unknown as [string];
    expect(url).toBe('http://x/api/terminal-pty/sessions/term-1%2F2/output?after=7&wait_ms=250');
  });

  it('gives long polls a request timeout beyond the server wait interval', async () => {
    const timeout = vi.spyOn(AbortSignal, 'timeout');
    const fetchImpl = vi.fn(async () => jsonResponse({ next: 10 }));
    try {
      await new TerminalPtyClient('http://x', fetchImpl).output('term', 0, 250);
      expect(timeout).toHaveBeenCalledWith(8250);
      expect((fetchImpl.mock.calls[0] as unknown as [string, RequestInit])[1].signal).toBeDefined();
    } finally { timeout.mockRestore(); }
  });

  it('sends input, resize and terminate to the session routes', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse({ ok: true }));
    const client = new TerminalPtyClient('http://x', fetchImpl);
    await client.input('term-1', 'ls\r');
    await client.resize('term-1', 120, 40);
    await client.terminate('term-1');
    const calls = fetchImpl.mock.calls as unknown as Array<[string, RequestInit]>;
    expect(calls[0][0]).toBe('http://x/api/terminal-pty/sessions/term-1/input');
    expect(JSON.parse(String(calls[0][1].body))).toEqual({ data: 'ls\r' });
    expect(JSON.parse(String(calls[1][1].body))).toEqual({ cols: 120, rows: 40 });
    expect(calls[2][0]).toBe('http://x/api/terminal-pty/sessions/term-1');
    expect(calls[2][1].method).toBe('DELETE');
  });

  it('turns a missing/503 jobs surface into an unavailable result instead of throwing', async () => {
    const missing = new TerminalPtyClient('http://x', vi.fn(async () => jsonResponse({}, 404)));
    await expect(missing.jobs()).resolves.toMatchObject({ available: false, jobs: [] });
    const unavailable = new TerminalPtyClient('http://x', vi.fn(async () => jsonResponse({ detail: 'JobEngine is not wired' }, 503)));
    await expect(unavailable.jobs()).resolves.toMatchObject({ available: false, reason: 'JobEngine is not wired' });
  });

  it('reads and cancels attached jobs', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse({ cancelled: true, job: null }));
    const client = new TerminalPtyClient('http://x', fetchImpl);
    await client.cancelJob('job-42');
    const [url, init] = fetchImpl.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('http://x/api/terminal-pty/jobs/job-42/cancel');
    expect(init.method).toBe('POST');
  });

  it('surfaces non-2xx status and detail via TerminalHttpError', async () => {
    const client = new TerminalPtyClient('http://x', vi.fn(async () => jsonResponse({ detail: 'unknown terminal session' }, 404)));
    await expect(client.input('nope', 'x')).rejects.toMatchObject({
      name: 'TerminalHttpError', status: 404, message: 'unknown terminal session',
    });
    expect(TerminalHttpError).toBeDefined();
  });

  it('defaults the fetch implementation to a receiver-safe call', async () => {
    // Chromium's window.fetch throws "Illegal invocation" when called with an
    // arbitrary `this` (the old `this.fetchImpl(...)` path did exactly that).
    const stub = vi.fn(function (this: unknown) {
      if (this !== undefined && this !== globalThis) {
        throw new TypeError("Failed to execute 'fetch' on 'Window': Illegal invocation");
      }
      return Promise.resolve(jsonResponse({ sessions: [], capability: {} }));
    });
    vi.stubGlobal('fetch', stub);
    try {
      const client = new TerminalPtyClient('http://x');
      await expect(client.listSessions()).resolves.toMatchObject({ sessions: [] });
      expect(stub).toHaveBeenCalledTimes(1);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

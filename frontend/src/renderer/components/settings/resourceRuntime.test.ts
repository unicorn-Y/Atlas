import { describe, expect, it, vi } from 'vitest';
import { createResourceFanOut, sampleFailureMessage, singleHostValue } from './resourceRuntime';

const HOST = { id: 'local', apiBaseUrl: 'http://backend' };
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as Response;
}

describe('resource fan-out runtime', () => {
  it('shares one in-flight request per host/path (single-flight)', async () => {
    let resolve!: (value: Response) => void;
    const fetchImpl = vi.fn(() => new Promise<Response>((settle) => { resolve = settle; }));
    const runtime = createResourceFanOut({ fetchImpl: fetchImpl as unknown as typeof fetch });

    const first = runtime.sample<{ n: number }>([HOST], '/api/resources/snapshot');
    const second = runtime.sample<{ n: number }>([HOST], '/api/resources/snapshot');
    await tick();
    // The second poll shares the in-flight call instead of issuing a duplicate.
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    resolve(jsonResponse({ n: 7 }));

    const [a, b] = await Promise.all([first, second]);
    expect(singleHostValue(a)).toEqual({ n: 7 });
    // Both calls share the same completed promise; the panel's per-path
    // sequence (not the runtime) decides which response may render.
    expect(b.results[0].status).toBe('ok');
  });

  it('times out at the deadline and keeps a usable error message', async () => {
    const fetchImpl = vi.fn((_url: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(new Error('aborted')));
    }));
    const runtime = createResourceFanOut({
      fetchImpl: fetchImpl as unknown as typeof fetch,
      timeoutMs: 20,
    });
    const sample = await runtime.sample([HOST], '/api/resources/snapshot');
    expect(sample.results[0].status).toBe('timeout');
    expect(sampleFailureMessage(sample)).toContain('超时');
  });

  it('marks late results stale after cancelAll', async () => {
    const fetchImpl = vi.fn((_url: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(new Error('aborted')));
    }));
    const runtime = createResourceFanOut({ fetchImpl: fetchImpl as unknown as typeof fetch });

    const pending = runtime.sample([HOST], '/api/resources/snapshot');
    await tick();
    const generation = runtime.cancelAll();
    const sample = await pending;
    expect(sample.generation).toBeLessThan(generation);
    expect(sample.results[0].status).toBe('stale');
  });

  it('keeps per-host fan-out independent when one host fails', async () => {
    const fetchImpl = vi.fn(async (url: string) => (
      url.startsWith('http://good') ? jsonResponse({ ok: true }) : jsonResponse({ detail: 'down' }, 503)
    ));
    const runtime = createResourceFanOut({ fetchImpl: fetchImpl as unknown as typeof fetch });
    const sample = await runtime.sample(
      [{ id: 'good', apiBaseUrl: 'http://good' }, { id: 'bad', apiBaseUrl: 'http://bad' }],
      '/api/resources/snapshot',
    );
    const byHost = Object.fromEntries(sample.results.map((row) => [row.hostId, row]));
    expect(byHost.good.status).toBe('ok');
    expect(byHost.bad.status).toBe('error');
    expect(byHost.bad.error).toContain('503');
  });
});
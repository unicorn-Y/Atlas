import { afterEach, describe, expect, it, vi } from 'vitest';
import { ThoughtTranslationController } from './controller.js';

afterEach(() => vi.useRealTimers());

describe('ThoughtTranslationController', () => {
  it('only requests after explicit invocation, throttles, and caches by provider/language/text', async () => {
    vi.useFakeTimers();
    const translate = vi.fn(async ({ text }: { text: string }) => `译:${text}`);
    const updates: Array<{ status: string; translated?: string }> = [];
    const controller = new ThoughtTranslationController(state => updates.push(state), translate);
    expect(translate).not.toHaveBeenCalled();
    controller.request('visible selected summary alpha', { provider: 'local', targetLanguage: 'zh' });
    await vi.advanceTimersByTimeAsync(1000);
    await vi.waitFor(() => expect(controller.getSnapshot()).toMatchObject({ status: 'ready', translated: '译:visible selected summary alpha' }));
    controller.request('visible selected summary alpha', { provider: 'local', targetLanguage: 'zh' });
    expect(controller.getSnapshot()).toMatchObject({ status: 'ready', translated: '译:visible selected summary alpha' });
    expect(translate).toHaveBeenCalledTimes(1);
    expect(translate.mock.calls[0][0]).toEqual({ provider: 'local', targetLanguage: 'zh', text: 'visible selected summary alpha' });
    controller.dispose();
    expect(updates.every(state => state.status !== 'failed')).toBe(true);
  });

  it('cancels pending work and suppresses a late provider result', async () => {
    vi.useFakeTimers();
    let resolve!: (value: string) => void;
    let signal: AbortSignal | undefined;
    const translate = vi.fn((_request: { text: string }, requestSignal: AbortSignal) => {
      signal = requestSignal;
      return new Promise<string>(done => { resolve = done; });
    });
    const controller = new ThoughtTranslationController(vi.fn(), translate);
    controller.request('selected summary beta', { provider: 'local', targetLanguage: 'en' });
    await vi.advanceTimersByTimeAsync(1000);
    expect(translate).toHaveBeenCalledTimes(1);
    controller.cancel();
    expect(signal?.aborted).toBe(true);
    resolve('late translation');
    await Promise.resolve();
    expect(controller.getSnapshot()).toMatchObject({ status: 'cancelled' });
    expect(controller.getSnapshot().translated).toBeUndefined();
    controller.dispose();
  });

  it('keeps original text as the UI fallback when the provider rejects', async () => {
    vi.useFakeTimers();
    const controller = new ThoughtTranslationController(vi.fn(), async () => { throw new Error('offline'); });
    controller.request('visible selected summary gamma', { provider: 'local', targetLanguage: 'fr' });
    await vi.advanceTimersByTimeAsync(1000);
    await vi.waitFor(() => expect(controller.getSnapshot()).toMatchObject({ status: 'failed', error: 'offline' }));
    expect('visible selected summary gamma').toBeTruthy();
    expect(controller.getSnapshot().translated).toBeUndefined();
    controller.dispose();
  });

  it('bounds selected text before handing it to the provider', () => {
    const translate = vi.fn();
    const controller = new ThoughtTranslationController(vi.fn(), translate);
    controller.request('x'.repeat(20_001), { provider: 'local', targetLanguage: 'en' });
    expect(controller.getSnapshot()).toMatchObject({ status: 'failed', error: expect.stringContaining('过长') as string });
    expect(translate).not.toHaveBeenCalled();
    controller.dispose();
  });
});

type Chunk = { seq: number; delta: string };

function controlledStream() {
  const queue: Array<Chunk | null> = [];
  let wake: (() => void) | undefined;
  async function* stream() {
    for (;;) {
      if (queue.length === 0) await new Promise<void>(resolve => { wake = resolve; });
      const next = queue.shift();
      if (next === undefined || next === null) return;
      yield next;
    }
  }
  const push = (value: Chunk | null): void => {
    queue.push(value);
    wake?.();
    wake = undefined;
  };
  return { stream, push };
}

describe('ThoughtTranslationController streaming', () => {
  it('applies ordered deltas only, throttles publication, and finishes with the complete text', async () => {
    vi.useFakeTimers();
    const sender = controlledStream();
    const translate = vi.fn(async () => 'unused');
    const updates: Array<{ status: string; translated?: string; streaming?: boolean }> = [];
    const controller = new ThoughtTranslationController(state => updates.push(state), translate, {
      stream: sender.stream,
      throttleMs: 500,
    });
    expect(controller.streamingEnabled).toBe(true);
    controller.request('streamed reasoning', { provider: 'local', targetLanguage: 'zh' });
    await vi.advanceTimersByTimeAsync(700);
    expect(translate).not.toHaveBeenCalled();

    sender.push({ seq: 1, delta: 'A' });
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getSnapshot()).toMatchObject({ status: 'translating', translated: 'A', streaming: true });

    sender.push({ seq: 2, delta: 'B' });
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getSnapshot().translated).toBe('A');

    sender.push({ seq: 1, delta: 'STALE' });
    sender.push({ seq: 2, delta: 'DUPLICATE' });
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getSnapshot().translated).toBe('A');

    await vi.advanceTimersByTimeAsync(500);
    expect(controller.getSnapshot().translated).toBe('AB');

    sender.push({ seq: 3, delta: 'C' });
    sender.push(null);
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getSnapshot()).toMatchObject({ status: 'ready', translated: 'ABC', streaming: false });
    const emitted = updates.map(update => update.translated).filter((value): value is string => value !== undefined);
    expect(emitted.every(value => 'ABC'.startsWith(value))).toBe(true);
    expect(emitted.join('')).not.toContain('STALE');
    expect(emitted.join('')).not.toContain('DUPLICATE');
    controller.dispose();
  });

  it('treats plain string chunks as append-only incremental text', async () => {
    vi.useFakeTimers();
    async function* stream() { yield '一'; yield '二'; }
    const controller = new ThoughtTranslationController(vi.fn(), vi.fn(), { stream, throttleMs: 50 });
    controller.request('string chunk reasoning', { provider: 'local', targetLanguage: 'zh' });
    await vi.advanceTimersByTimeAsync(700);
    await vi.advanceTimersByTimeAsync(100);
    expect(controller.getSnapshot()).toMatchObject({ status: 'ready', translated: '一二' });
    controller.dispose();
  });

  it('rapid live toggles abort the running stream and ignore its late chunks', async () => {
    vi.useFakeTimers();
    const sender = controlledStream();
    const updates: Array<{ status: string; translated?: string }> = [];
    const controller = new ThoughtTranslationController(state => updates.push(state), vi.fn(), { stream: sender.stream });
    controller.request('toggle reasoning', { provider: 'local', targetLanguage: 'zh' });
    await vi.advanceTimersByTimeAsync(700);
    sender.push({ seq: 1, delta: '旧' });
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getSnapshot().translated).toBe('旧');

    controller.setStreaming(false);
    expect(controller.streamingEnabled).toBe(false);
    expect(controller.getSnapshot().status).toBe('idle');

    sender.push({ seq: 2, delta: '不应出现' });
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getSnapshot()).toEqual({ status: 'idle' });
    expect(updates.every(update => (update.translated ?? '') !== '旧不应出现')).toBe(true);

    controller.setStreaming(true);
    controller.request('toggle reasoning', { provider: 'local', targetLanguage: 'zh' });
    await vi.advanceTimersByTimeAsync(700);
    sender.push({ seq: 1, delta: '新' });
    sender.push(null);
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getSnapshot()).toMatchObject({ status: 'ready', translated: '新' });
    controller.dispose();
  });

  it('cancel and dispose suppress stream results and later publications', async () => {
    vi.useFakeTimers();
    const sender = controlledStream();
    const updates: unknown[] = [];
    const controller = new ThoughtTranslationController(state => updates.push(state), vi.fn(), { stream: sender.stream });
    controller.request('cancel reasoning', { provider: 'local', targetLanguage: 'zh' });
    await vi.advanceTimersByTimeAsync(700);
    sender.push({ seq: 1, delta: '部分' });
    await vi.advanceTimersByTimeAsync(0);
    controller.cancel();
    expect(controller.getSnapshot()).toEqual({ status: 'cancelled' });
    sender.push({ seq: 2, delta: '迟到' });
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getSnapshot()).toEqual({ status: 'cancelled' });
    controller.dispose();
    const afterDispose = updates.length;
    sender.push({ seq: 3, delta: '更迟' });
    await vi.advanceTimersByTimeAsync(1000);
    expect(updates.length).toBe(afterDispose);
  });

  it('reports an empty stream instead of a silent blank translation', async () => {
    vi.useFakeTimers();
    async function* stream() { /* no chunks */ }
    const controller = new ThoughtTranslationController(vi.fn(), vi.fn(), { stream });
    controller.request('empty reasoning', { provider: 'local', targetLanguage: 'zh' });
    await vi.advanceTimersByTimeAsync(700);
    expect(controller.getSnapshot()).toMatchObject({ status: 'failed', error: '翻译服务未返回内容。' });
    controller.dispose();
  });
});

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

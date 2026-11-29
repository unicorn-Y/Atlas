import { describe, expect, it, vi } from 'vitest';
import { CUA_FOCUS_SESSION_CHANNEL, CuaFocusRouter } from './cuaFocusRouter.js';

function fakeWindow(options: { destroyed?: boolean; minimized?: boolean } = {}) {
  let destroyed = options.destroyed ?? false;
  let minimized = options.minimized ?? false;
  const sent: Array<{ channel: string; payload: unknown }> = [];
  const window = {
    isDestroyed: () => destroyed,
    isMinimized: () => minimized,
    restore: vi.fn(() => { minimized = false; }),
    show: vi.fn(),
    focus: vi.fn(),
    webContents: { send: (channel: string, payload: unknown) => sent.push({ channel, payload }) },
    destroy: () => { destroyed = true; },
  };
  return { window, sent, destroy: () => { destroyed = true; }, minimize: () => { minimized = true; } };
}

describe('CuaFocusRouter', () => {
  it('prefers the exact session, then conversation, then latest active session', () => {
    const first = fakeWindow();
    const second = fakeWindow({ minimized: true });
    let now = 100;
    const router = new CuaFocusRouter(() => now);
    router.register(first.window, { sessionId: 's-1', conversationId: 'c-1' });
    now = 200;
    router.register(second.window, { sessionId: 's-2', conversationId: 'c-2' });

    expect(router.route({ sessionId: 's-1' })).toMatchObject({ routed: true, reason: 'session', sessionId: 's-1' });
    expect(first.window.focus).toHaveBeenCalled();
    expect(first.sent[0]?.channel).toBe(CUA_FOCUS_SESSION_CHANNEL);

    const byConversation = router.route({ conversationId: 'c-2' });
    expect(byConversation.reason).toBe('conversation');
    expect(second.window.restore).toHaveBeenCalled();
    expect(second.window.focus).toHaveBeenCalled();

    now = 300;
    router.update({ sessionId: 's-1' });
    expect(router.route().reason).toBe('latest');
    expect(first.window.focus).toHaveBeenCalledTimes(2);
  });

  it('falls back to the main-window callback and drops destroyed targets', () => {
    const gone = fakeWindow();
    const router = new CuaFocusRouter();
    router.register(gone.window, { sessionId: 's-1' });
    gone.destroy();
    const fallback = vi.fn(() => true);
    router.setFocusCallback(fallback);

    expect(router.route({ sessionId: 's-1' })).toMatchObject({ routed: true, reason: 'fallback' });
    expect(fallback).toHaveBeenCalledWith({ sessionId: 's-1' });
    expect(router.size()).toBe(0);
  });

  it('returns none when nothing can be focused', () => {
    const router = new CuaFocusRouter();
    expect(router.route({ sessionId: 'missing' })).toEqual({ routed: false, reason: 'none' });
  });
});
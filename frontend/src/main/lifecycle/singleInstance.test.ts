import { describe, expect, it, vi } from 'vitest';
import {
  applySecondInstance,
  claimSingleInstance,
  planSecondInstance,
  type OpenUrlListener,
  type SecondInstanceListener,
  type SingleInstanceApplication,
  type SingleInstanceRouting,
} from './singleInstance.js';

/** 假 Electron app：只实现 claim 需要的最小表面，并记录注册的监听器。 */
class FakeApp implements SingleInstanceApplication {
  secondInstance: SecondInstanceListener | null = null;
  openUrl: OpenUrlListener | null = null;
  quitCalls = 0;

  constructor(private readonly lock: boolean) {}

  requestSingleInstanceLock(): boolean {
    return this.lock;
  }

  quit(): void {
    this.quitCalls += 1;
  }

  on(event: 'second-instance', listener: SecondInstanceListener): unknown;
  on(event: 'open-url', listener: OpenUrlListener): unknown;
  on(event: 'second-instance' | 'open-url', listener: SecondInstanceListener | OpenUrlListener): unknown {
    if (event === 'second-instance') this.secondInstance = listener as SecondInstanceListener;
    else this.openUrl = listener as OpenUrlListener;
    return this;
  }
}

function makeRouting(overrides: Partial<SingleInstanceRouting> = {}): SingleInstanceRouting & {
  received: string[];
} {
  const received: string[] = [];
  return {
    received,
    receiveDeepLink: (url) => { received.push(url); return true; },
    focusMainWindow: vi.fn(),
    focusConversationWindow: vi.fn(() => false),
    ...overrides,
  };
}

// 编译期契约：真实的 Electron app 必须能直接传进 claimSingleInstance（无需 adapter）。
const acceptsElectronApp = (application: Electron.App, routing: SingleInstanceRouting): boolean =>
  claimSingleInstance(application, routing);
void acceptsElectronApp;

describe('second instance routing plan', () => {
  it('focuses the main window for a plain second launch', () => {
    expect(planSecondInstance(['atlas.exe'])).toEqual({ url: null, backgroundLaunch: false, focus: 'main' });
  });

  it('never steals focus for a background (login item) launch', () => {
    expect(planSecondInstance(['atlas.exe', '--background'])).toMatchObject({ focus: 'none', backgroundLaunch: true });
  });

  it('routes a deep link to the window that owns the conversation', () => {
    const plan = planSecondInstance(['atlas.exe', 'atlas://conversation/conv-1'], {
      knownConversations: new Set(['conv-1']),
    });
    expect(plan).toEqual({
      url: 'atlas://conversation/conv-1', backgroundLaunch: false, focus: 'conversation', conversationId: 'conv-1',
    });
  });

  it('treats an explicit deep link as a user action even on a background launch', () => {
    expect(planSecondInstance(['atlas.exe', '--background', '#/c/conv-2/t/4'])).toMatchObject({
      url: '#/c/conv-2/t/4', focus: 'main', backgroundLaunch: true,
    });
  });

  it('falls back to the main window when the conversation has no window yet', () => {
    expect(planSecondInstance(['atlas.exe', 'atlas://conversation/conv-3'], { knownConversations: new Set() }))
      .toMatchObject({ focus: 'main', url: 'atlas://conversation/conv-3' });
  });
});

describe('second instance application', () => {
  it('raises the owning conversation window instead of the main window', () => {
    const routing = makeRouting({ focusConversationWindow: vi.fn(() => true) });
    applySecondInstance(planSecondInstance(['atlas.exe', 'atlas://conversation/conv-1'], {
      knownConversations: new Set(['conv-1']),
    }), routing);
    expect(routing.received).toEqual(['atlas://conversation/conv-1']);
    expect(routing.focusConversationWindow).toHaveBeenCalledWith('conv-1');
    expect(routing.focusMainWindow).not.toHaveBeenCalled();
  });

  it('does not raise the main window when the deep link already opened a new window', () => {
    const routing = makeRouting();
    applySecondInstance({ url: 'atlas://conversation/conv-9', backgroundLaunch: false, focus: 'conversation', conversationId: 'conv-9' }, routing);
    expect(routing.received).toEqual(['atlas://conversation/conv-9']);
    expect(routing.focusMainWindow).not.toHaveBeenCalled();
  });

  it('focuses the main window when nothing consumed the link', () => {
    const routing = makeRouting({ receiveDeepLink: () => false, focusConversationWindow: vi.fn(() => false) });
    applySecondInstance({ url: 'atlas://bogus', backgroundLaunch: false, focus: 'conversation', conversationId: 'conv-9' }, routing);
    expect(routing.focusMainWindow).toHaveBeenCalledOnce();
  });

  it('stays inert for a background launch without a deep link', () => {
    const routing = makeRouting();
    applySecondInstance(planSecondInstance(['atlas.exe', '--background']), routing);
    expect(routing.received).toEqual([]);
    expect(routing.focusMainWindow).not.toHaveBeenCalled();
  });
});

describe('single instance claim', () => {
  it('quits the second process without registering entry points', () => {
    const application = new FakeApp(false);
    const routing = makeRouting();
    expect(claimSingleInstance(application, routing)).toBe(false);
    expect(application.quitCalls).toBe(1);
    expect(application.secondInstance).toBeNull();
    expect(application.openUrl).toBeNull();
  });

  it('registers second-instance and open-url only in the owner', () => {
    const application = new FakeApp(true);
    const routing = makeRouting();
    expect(claimSingleInstance(application, routing)).toBe(true);
    expect(application.secondInstance).toBeTypeOf('function');
    expect(application.openUrl).toBeTypeOf('function');
    expect(application.quitCalls).toBe(0);

    application.secondInstance?.({}, ['atlas.exe', 'atlas://settings/mcp'], '/atlas');
    expect(routing.received).toEqual(['atlas://settings/mcp']);
    expect(routing.focusMainWindow).toHaveBeenCalledOnce();

    const prevented = vi.fn();
    application.openUrl?.({ preventDefault: prevented }, 'atlas://settings/models');
    expect(prevented).toHaveBeenCalledOnce();
    expect(routing.received).toEqual(['atlas://settings/mcp', 'atlas://settings/models']);
  });

  it('consults the conversation ownership table captured at claim time', () => {
    const application = new FakeApp(true);
    const routing = makeRouting({ focusConversationWindow: vi.fn(() => true) });
    claimSingleInstance(application, routing, { knownConversations: new Set(['conv-7']) });
    application.secondInstance?.({}, ['atlas.exe', '#/c/conv-7/t/2'], '/atlas');
    expect(routing.focusConversationWindow).toHaveBeenCalledWith('conv-7');
    expect(routing.focusMainWindow).not.toHaveBeenCalled();
  });
});
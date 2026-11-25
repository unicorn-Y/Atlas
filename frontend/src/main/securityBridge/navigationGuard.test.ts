import { describe, expect, it, vi } from 'vitest';
import type { GuardedWebContents } from './contracts.js';
import type { NavigationEvent, WindowOpenDecision } from './policy.js';
import {
  appWindowNavigationPolicy,
  attachWindowNavigationGuard,
  auxiliaryWindowNavigationPolicy,
} from './navigationGuard.js';

type FakeListener = (event: NavigationEvent, url: string) => void;

function fakeContents(): {
  contents: GuardedWebContents;
  emit(kind: 'will-navigate' | 'will-redirect', url: string): boolean;
  openWindow(url: string): WindowOpenDecision | undefined;
  listenerCount(kind: string): number;
  hasOpenHandler(): boolean;
} {
  const listeners = new Map<string, FakeListener[]>();
  let openHandler: ((details: { readonly url: string }) => WindowOpenDecision) | undefined;
  const contents: GuardedWebContents = {
    getURL: () => '',
    getType: () => 'window',
    isDestroyed: () => false,
    setWindowOpenHandler(handler) { openHandler = handler; },
    on(event, listener) {
      const list = listeners.get(event) ?? [];
      list.push(listener as FakeListener);
      listeners.set(event, list);
      return contents;
    },
    removeListener(event, listener) {
      listeners.set(event, (listeners.get(event) ?? []).filter((item) => item !== (listener as FakeListener)));
      return contents;
    },
  };
  return {
    contents,
    emit(kind, url) {
      let prevented = false;
      const event: NavigationEvent = { preventDefault() { prevented = true; } };
      for (const listener of listeners.get(kind) ?? []) listener(event, url);
      return prevented;
    },
    openWindow(url) { return openHandler?.({ url }); },
    listenerCount(kind) { return (listeners.get(kind) ?? []).length; },
    hasOpenHandler() { return openHandler !== undefined; },
  };
}

const isTrusted = (url: string) => url.startsWith('file:///C:/atlas/dist/index.html');

describe('window navigation containment', () => {
  it('cancels an untrusted navigation and sends HTTPS links to the system browser', () => {
    const fake = fakeContents();
    const openExternal = vi.fn();
    const onBlockedNavigation = vi.fn();
    attachWindowNavigationGuard(fake.contents, appWindowNavigationPolicy(isTrusted, { openExternal, onBlockedNavigation }));

    expect(fake.emit('will-navigate', 'https://example.com/docs')).toBe(true);
    expect(openExternal).toHaveBeenCalledWith('https://example.com/docs');
    expect(onBlockedNavigation).toHaveBeenCalledWith('https://example.com/docs', 'navigate');
  });

  it('does not open non-HTTPS external targets', () => {
    const fake = fakeContents();
    const openExternal = vi.fn();
    attachWindowNavigationGuard(fake.contents, appWindowNavigationPolicy(isTrusted, { openExternal }));

    for (const url of ['http://example.com/', 'file:///C:/Windows/System32/calc.exe', 'javascript:alert(1)', 'atlas://settings/privacy']) {
      expect(fake.emit('will-navigate', url)).toBe(true);
    }
    expect(openExternal).not.toHaveBeenCalled();
  });

  it('lets a trusted page navigate and reports it as not prevented', () => {
    const fake = fakeContents();
    const openExternal = vi.fn();
    attachWindowNavigationGuard(fake.contents, appWindowNavigationPolicy(isTrusted, { openExternal }));

    expect(fake.emit('will-navigate', 'file:///C:/atlas/dist/index.html?conversationId=x')).toBe(false);
    expect(openExternal).not.toHaveBeenCalled();
  });

  it('guards server redirects too', () => {
    const fake = fakeContents();
    attachWindowNavigationGuard(fake.contents, appWindowNavigationPolicy(isTrusted));

    expect(fake.emit('will-redirect', 'https://evil.example/')).toBe(true);
    expect(fake.emit('will-redirect', 'file:///C:/atlas/dist/index.html')).toBe(false);
  });

  it('accepts a BrowserWindow-like target and never allows renderer-created windows', () => {
    const fake = fakeContents();
    const openExternal = vi.fn();
    attachWindowNavigationGuard({ webContents: fake.contents, isDestroyed: () => false }, appWindowNavigationPolicy(isTrusted, { openExternal }));

    expect(fake.openWindow('https://example.com/')).toEqual({ action: 'deny' });
    expect(openExternal).toHaveBeenCalledWith('https://example.com/');
    openExternal.mockClear();
    expect(fake.openWindow('http://example.com/')).toEqual({ action: 'deny' });
    expect(openExternal).not.toHaveBeenCalled();
  });

  it('never trusts external links for auxiliary windows', () => {
    const fake = fakeContents();
    const openExternal = vi.fn();
    attachWindowNavigationGuard(fake.contents, auxiliaryWindowNavigationPolicy(isTrusted));

    expect(fake.emit('will-navigate', 'https://example.com/')).toBe(true);
    expect(fake.openWindow('https://example.com/')).toEqual({ action: 'deny' });
    expect(openExternal).not.toHaveBeenCalled();
  });

  it('removes its listeners when disposed', () => {
    const fake = fakeContents();
    const dispose = attachWindowNavigationGuard(fake.contents, appWindowNavigationPolicy(isTrusted));
    expect(fake.listenerCount('will-navigate')).toBe(1);
    dispose();
    expect(fake.listenerCount('will-navigate')).toBe(0);
    expect(fake.listenerCount('will-redirect')).toBe(0);
    expect(fake.emit('will-navigate', 'https://evil.example/')).toBe(false);
    // The open handler stays denied even after disposal.
    expect(fake.hasOpenHandler()).toBe(true);
  });

  it('can skip redirect guarding when explicitly configured', () => {
    const fake = fakeContents();
    attachWindowNavigationGuard(fake.contents, { isTrustedUrl: isTrusted, guardRedirects: false });
    expect(fake.listenerCount('will-redirect')).toBe(0);
  });
});
import { describe, expect, it, vi } from 'vitest';
import type { GuardedTokenContents } from './contracts.js';
import type { NavigationEvent } from './policy.js';
import { createBackendTokenGuard, isTrustedTokenRecipient } from './tokenAttachGuard.js';

type FakeListener = (...args: never[]) => void;

function fakeContents(url: string, type = 'window'): {
  contents: GuardedTokenContents;
  emitDidNavigate(url: string): void;
  emitWillNavigate(url: string): void;
  emitDidFinishLoad(): void;
  setUrl(url: string): void;
} {
  const listeners = new Map<string, FakeListener[]>();
  let current = url;
  let destroyed = false;
  const contents: GuardedTokenContents = {
    id: 1,
    getURL: () => current,
    getType: () => type,
    isDestroyed: () => destroyed,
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
  const fire = (event: string, ...args: unknown[]) => {
    for (const listener of listeners.get(event) ?? []) listener(...(args as never[]));
  };
  return {
    contents,
    emitDidNavigate(url) { current = url; fire('did-navigate', { preventDefault() {} } satisfies NavigationEvent, url); },
    emitWillNavigate(url) { fire('will-navigate', { preventDefault() {} } satisfies NavigationEvent, url); },
    emitDidFinishLoad() { fire('did-finish-load'); },
    setUrl(url) { current = url; },
  };
}

const appUrl = 'file:///C:/atlas/dist/index.html';
const isTrusted = (url: string) => url.split('?')[0].split('#')[0] === appUrl;

describe('backend token recipient guard', () => {
  it('fails closed for contents that were never watched', () => {
    const guard = createBackendTokenGuard();
    const fake = fakeContents(appUrl);
    expect(guard.allows(fake.contents)).toBe(false);
    expect(guard.isRevoked(fake.contents)).toBe(true);
  });

  it('allows a watched window that is currently on the app page', () => {
    const guard = createBackendTokenGuard();
    const fake = fakeContents(appUrl);
    guard.watch(fake.contents, isTrusted);
    expect(guard.allows(fake.contents)).toBe(true);
    expect(guard.isRevoked(fake.contents)).toBe(false);
  });

  it('keeps the credential away until the app page has committed', () => {
    const guard = createBackendTokenGuard();
    const fake = fakeContents('');
    guard.watch(fake.contents, isTrusted);
    expect(guard.allows(fake.contents)).toBe(false);
    fake.emitDidNavigate(appUrl);
    expect(guard.allows(fake.contents)).toBe(true);
  });

  it('revokes the credential as soon as a navigation starts', () => {
    const guard = createBackendTokenGuard();
    const fake = fakeContents(appUrl);
    guard.watch(fake.contents, isTrusted);
    fake.emitWillNavigate('https://evil.example/');
    expect(guard.allows(fake.contents)).toBe(false);
    fake.emitDidNavigate('https://evil.example/');
    expect(guard.allows(fake.contents)).toBe(false);
    fake.emitDidNavigate(appUrl);
    expect(guard.allows(fake.contents)).toBe(true);
  });

  it('clears the credential after navigation away and a reload of that page', () => {
    const guard = createBackendTokenGuard();
    const fake = fakeContents(appUrl);
    guard.watch(fake.contents, isTrusted);
    fake.setUrl('https://evil.example/');
    fake.emitDidFinishLoad();
    expect(guard.allows(fake.contents)).toBe(false);
    fake.emitDidFinishLoad();
    expect(guard.allows(fake.contents)).toBe(false);
  });

  it('never gives a backend credential to a guest webview', () => {
    const guard = createBackendTokenGuard();
    const guest = fakeContents(appUrl, 'webview');
    guard.watch(guest.contents, isTrusted);
    expect(guard.allows(guest.contents)).toBe(false);

    const permissive = createBackendTokenGuard({ allowGuests: true });
    permissive.watch(guest.contents, isTrusted);
    expect(permissive.allows(guest.contents)).toBe(true);
  });

  it('fails closed when the URL or the predicate misbehaves', () => {
    const throwing = createBackendTokenGuard();
    const fake = fakeContents(appUrl);
    throwing.watch(fake.contents, () => { throw new Error('boom'); });
    expect(throwing.allows(fake.contents)).toBe(false);

    const noUrl = createBackendTokenGuard();
    const broken = fakeContents(appUrl);
    broken.contents.getURL = () => { throw new Error('gone'); };
    noUrl.watch(broken.contents, isTrusted);
    expect(noUrl.allows(broken.contents)).toBe(false);
  });

  it('re-watching replaces the previous tracking instead of duplicating it', () => {
    const guard = createBackendTokenGuard();
    const fake = fakeContents(appUrl);
    const first = vi.fn(isTrusted);
    guard.watch(fake.contents, first);
    guard.watch(fake.contents, isTrusted);
    first.mockClear();
    fake.emitDidNavigate(appUrl);
    expect(first).not.toHaveBeenCalled();
    expect(guard.allows(fake.contents)).toBe(true);
  });

  it('stops allowing after dispose', () => {
    const guard = createBackendTokenGuard();
    const fake = fakeContents(appUrl);
    guard.watch(fake.contents, isTrusted);
    expect(guard.allows(fake.contents)).toBe(true);
    guard.dispose();
    expect(guard.allows(fake.contents)).toBe(false);
  });

  it('offers a stateless recipient check', () => {
    const fake = fakeContents(appUrl);
    expect(isTrustedTokenRecipient(fake.contents, isTrusted)).toBe(true);
    expect(isTrustedTokenRecipient(fakeContents('https://evil.example/').contents, isTrusted)).toBe(false);
    expect(isTrustedTokenRecipient(fakeContents('').contents, isTrusted)).toBe(false);
    expect(isTrustedTokenRecipient(fakeContents(appUrl, 'webview').contents, isTrusted)).toBe(false);
  });
});
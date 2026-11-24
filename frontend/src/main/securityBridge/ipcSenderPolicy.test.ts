import { describe, expect, it } from 'vitest';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import type { GuardedSenderContents, GuardedSenderEvent } from './contracts.js';
import {
  appSenderPolicy,
  assertTrustedAppSender,
  assertTrustedSender,
  createAppSenderGuard,
  isTrustedSenderEvent,
  senderRejectionReason,
} from './ipcSenderPolicy.js';
import { createAppTrustPolicy, isTrustedAppUrl } from './policy.js';

const rendererRoot = path.resolve('atlas-test-fixture', 'dist');
const appUrl = pathToFileURL(path.join(rendererRoot, 'index.html')).href;
const trust = createAppTrustPolicy({ rendererRoot });
const policy = appSenderPolicy((url) => isTrustedAppUrl(url, trust));

const mainFrame = { url: appUrl };
const trustedSender: GuardedSenderContents = {
  mainFrame,
  getURL: () => appUrl,
  getType: () => 'window',
  isDestroyed: () => false,
};
const trustedEvent: GuardedSenderEvent = { sender: trustedSender, senderFrame: mainFrame };

function withFrame(frame: { url?: string } | null): GuardedSenderEvent {
  // A main-frame IPC always reports the same frame object in both places.
  if (!frame) return { sender: trustedSender, senderFrame: null };
  return { sender: { ...trustedSender, mainFrame: frame }, senderFrame: frame };
}

describe('privileged IPC sender verification', () => {
  it('accepts the main frame of the Atlas app shell', () => {
    expect(senderRejectionReason(trustedEvent, policy)).toBeNull();
    expect(isTrustedSenderEvent(trustedEvent, policy)).toBe(true);
    expect(() => assertTrustedAppSender(trustedEvent, policy)).not.toThrow();
    expect(() => assertTrustedSender(trustedEvent, policy)).not.toThrow();
  });

  it('rejects a null senderFrame (destroyed/invalid frame) instead of trusting it', () => {
    expect(senderRejectionReason(withFrame(null), policy)).toBe('missing-sender-frame');
    expect(() => assertTrustedAppSender(withFrame(null), policy)).toThrow(/missing-sender-frame/);
  });

  it('rejects malformed events, missing senders and empty frame URLs', () => {
    expect(senderRejectionReason(undefined, policy)).toBe('missing-event');
    expect(senderRejectionReason(null, policy)).toBe('missing-event');
    expect(senderRejectionReason({ sender: undefined, senderFrame: null } as unknown as GuardedSenderEvent, policy)).toBe('missing-sender');
    expect(senderRejectionReason(withFrame({}), policy)).toBe('missing-frame-url');
    expect(senderRejectionReason(withFrame({ url: '' }), policy)).toBe('missing-frame-url');
  });

  it('rejects a subframe even when it reports the trusted URL', () => {
    const subFrameEvent: GuardedSenderEvent = {
      sender: {
        mainFrame: { url: appUrl },
        getType: () => 'window',
        getURL: () => appUrl,
        isDestroyed: () => false,
      },
      senderFrame: { url: appUrl },
    };
    expect(senderRejectionReason(subFrameEvent, policy)).toBe('subframe-sender');
  });

  it('rejects a guest (webview) sender and a destroyed sender', () => {
    const guestEvent: GuardedSenderEvent = {
      sender: { mainFrame, getType: () => 'webview', getURL: () => appUrl },
      senderFrame: mainFrame,
    };
    expect(senderRejectionReason(guestEvent, policy)).toBe('guest-sender');
    const destroyedEvent: GuardedSenderEvent = {
      sender: { mainFrame, getType: () => 'window', isDestroyed: () => true },
      senderFrame: mainFrame,
    };
    expect(senderRejectionReason(destroyedEvent, policy)).toBe('destroyed-sender');
  });

  it.each([
    'https://evil.example/',
    'about:blank',
    'javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'file:///C:/Windows/System32/win.ini',
    'http://127.0.0.1:5173/settings',
  ])('rejects a frame on %s', (url) => {
    expect(senderRejectionReason(withFrame({ url }), policy)).toBe('untrusted-frame-url');
    expect(() => assertTrustedAppSender(withFrame({ url }), policy)).toThrow(/此操作仅允许 Atlas 应用页面调用/);
  });

  it('treats a throwing predicate as untrusted', () => {
    const throwing = appSenderPolicy(() => { throw new Error('boom'); });
    expect(senderRejectionReason(trustedEvent, throwing)).toBe('untrusted-frame-url');
  });

  it('optionally requires the contents URL to be trusted as well', () => {
    const strict = appSenderPolicy((url) => isTrustedAppUrl(url, trust), { requireContentsUrl: true });
    expect(senderRejectionReason(trustedEvent, strict)).toBeNull();
    const redirecting: GuardedSenderEvent = {
      sender: { mainFrame, getURL: () => 'https://evil.example/', getType: () => 'window' },
      senderFrame: mainFrame,
    };
    expect(senderRejectionReason(redirecting, strict)).toBe('untrusted-contents-url');
  });

  it('prebinds the policy for terse handler guards', () => {
    const assertSender = createAppSenderGuard(policy);
    expect(() => assertSender(trustedEvent)).not.toThrow();
    expect(() => assertSender(withFrame({ url: 'https://evil.example/' }))).toThrow();
  });

  it('rejects auxiliary pages that are not the app shell', () => {
    const auxUrl = pathToFileURL(path.join(rendererRoot, 'floating-composer.html')).href;
    const auxFrame = { url: auxUrl };
    const auxEvent: GuardedSenderEvent = {
      sender: { ...trustedSender, mainFrame: auxFrame },
      senderFrame: auxFrame,
    };
    expect(senderRejectionReason(auxEvent, policy)).toBe('untrusted-frame-url');
  });
});
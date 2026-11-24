import { describe, expect, it, vi } from 'vitest';
import type { GuardedGuestContents, GuardedWebviewHostContents, MutableWebPreferences, WritableWebviewParams } from './contracts.js';
import type { NavigationEvent, WindowOpenDecision } from './policy.js';
import {
  attachGuestNavigationPolicy,
  attachWebviewAttachPolicy,
  installWebviewPolicy,
  sanitizeWebPreferences,
  sanitizeWebviewParams,
} from './webviewPolicy.js';

type FakeListener = (...args: never[]) => void;

interface FakeContents {
  listeners: Map<string, FakeListener[]>;
  openHandler?: (details: { readonly url: string }) => WindowOpenDecision;
  emit(event: string, ...args: unknown[]): void;
  openWindow(url: string): WindowOpenDecision | undefined;
}

function fakeBase(type: string): FakeContents & { contents: GuardedGuestContents } {
  const listeners = new Map<string, FakeListener[]>();
  const fake: FakeContents = {
    listeners,
    emit(event, ...args) {
      for (const listener of listeners.get(event) ?? []) listener(...(args as never[]));
    },
    openWindow(url) { return fake.openHandler?.({ url }); },
  };
  const contents = {
    getURL: () => '',
    getType: () => type,
    isDestroyed: () => false,
    loadURL: () => undefined,
    setWindowOpenHandler(handler: (details: { readonly url: string }) => WindowOpenDecision) {
      fake.openHandler = handler;
    },
    on(event: string, listener: FakeListener) {
      const list = listeners.get(event) ?? [];
      list.push(listener);
      listeners.set(event, list);
      return contents;
    },
    removeListener(event: string, listener: FakeListener) {
      listeners.set(event, (listeners.get(event) ?? []).filter((item) => item !== listener));
      return contents;
    },
  };
  return Object.assign(fake, { contents: contents as unknown as GuardedGuestContents });
}

function event(): NavigationEvent & { prevented: boolean } {
  return {
    prevented: false,
    preventDefault() { this.prevented = true; },
  };
}

describe('webview attach sanitization', () => {
  it('rewrites renderer-supplied preferences to the safe baseline', () => {
    const preferences: MutableWebPreferences = {
      preload: '/evil/preload.js',
      nodeIntegration: true,
      nodeIntegrationInWorker: true,
      nodeIntegrationInSubFrames: true,
      contextIsolation: false,
      sandbox: false,
      webSecurity: false,
      allowRunningInsecureContent: true,
      experimentalFeatures: true,
      webviewTag: true,
      enableBlinkFeatures: 'UnsafeThing',
      additionalArguments: ['--inspect'],
    };
    sanitizeWebPreferences(preferences);
    expect(preferences).toEqual({
      nodeIntegration: false,
      nodeIntegrationInWorker: false,
      nodeIntegrationInSubFrames: false,
      contextIsolation: true,
      sandbox: true,
      webSecurity: true,
      allowRunningInsecureContent: false,
      experimentalFeatures: false,
      webviewTag: false,
      enableBlinkFeatures: '',
      additionalArguments: [],
    });
    expect(preferences.preload).toBeUndefined();
  });

  it('strips dangerous <webview> attributes and forces the configured partition', () => {
    const params: WritableWebviewParams = {
      src: 'https://example.com/',
      preload: '/evil/preload.js',
      nodeintegration: 'true',
      plugins: 'true',
      webpreferences: 'nodeIntegration=yes',
      disablewebsecurity: 'true',
      allowpopups: 'true',
      enableblinkfeatures: 'UnsafeThing',
      partition: 'persist:attacker',
    };
    sanitizeWebviewParams(params, { partition: 'persist:atlas-browser' });
    expect(params).toEqual({ src: 'https://example.com/', partition: 'persist:atlas-browser' });
  });
});

describe('webview attach policy', () => {
  it('refuses file:, javascript: and data: sources', () => {
    const host = fakeBase('window');
    const onBlocked = vi.fn();
    attachWebviewAttachPolicy(host.contents as unknown as GuardedWebviewHostContents, { onBlocked, partition: 'persist:atlas-browser' });
    for (const src of ['file:///C:/Windows/System32/config/SAM', 'javascript:alert(1)', 'data:text/html,<script>alert(1)</script>']) {
      const attachEvent = event();
      const preferences: MutableWebPreferences = { preload: '/evil.js', nodeIntegration: true };
      const params: WritableWebviewParams = { src, nodeintegration: 'true' };
      host.emit('will-attach-webview', attachEvent, preferences, params);
      expect(attachEvent.prevented).toBe(true);
      expect(preferences.nodeIntegration).toBe(false);
      expect(preferences.preload).toBeUndefined();
      expect(params.nodeintegration).toBeUndefined();
      expect(params.partition).toBe('persist:atlas-browser');
      expect(onBlocked).toHaveBeenCalledWith(src, 'attach');
    }
  });

  it('allows http(s) and a blank initial source', () => {
    const host = fakeBase('window');
    attachWebviewAttachPolicy(host.contents as unknown as GuardedWebviewHostContents, { partition: 'persist:atlas-browser' });
    for (const src of ['https://example.com/', 'http://127.0.0.1:3000/', '']) {
      const attachEvent = event();
      host.emit('will-attach-webview', attachEvent, {} as MutableWebPreferences, { src } as WritableWebviewParams);
      expect(attachEvent.prevented).toBe(false);
    }
  });

  it('guards the guest as soon as it attaches', () => {
    const host = fakeBase('window');
    attachWebviewAttachPolicy(host.contents as unknown as GuardedWebviewHostContents);
    const guest = fakeBase('webview');
    host.emit('did-attach-webview', event(), guest.contents);
    expect(guest.listeners.get('will-navigate')).toHaveLength(1);
    const navigation = event();
    guest.emit('will-navigate', navigation, 'file:///C:/Windows/System32/calc.exe');
    expect(navigation.prevented).toBe(true);
  });
});

describe('guest navigation containment', () => {
  it('blocks file:, javascript:, data: and blob: navigation after attach', () => {
    const guest = fakeBase('webview');
    attachGuestNavigationPolicy(guest.contents);
    for (const url of ['file:///C:/Windows/System32/config/SAM', 'javascript:alert(1)', 'data:text/html,<script>alert(1)</script>', 'blob:https://example.com/x']) {
      const navigation = event();
      guest.emit('will-navigate', navigation, url);
      expect(navigation.prevented).toBe(true);
      const redirect = event();
      guest.emit('will-redirect', redirect, url);
      expect(redirect.prevented).toBe(true);
    }
  });

  it('allows ordinary web navigation', () => {
    const guest = fakeBase('webview');
    attachGuestNavigationPolicy(guest.contents);
    const navigation = event();
    guest.emit('will-navigate', navigation, 'https://example.com/docs');
    expect(navigation.prevented).toBe(false);
  });

  it('denies window.open and routes HTTPS through the host hook', () => {
    const guest = fakeBase('webview');
    const onWindowOpen = vi.fn();
    const openExternal = vi.fn();
    attachGuestNavigationPolicy(guest.contents, { onWindowOpen, openExternal });
    expect(guest.openWindow('https://example.com/')).toEqual({ action: 'deny' });
    expect(onWindowOpen).toHaveBeenCalledWith(guest.contents, 'https://example.com/');
    expect(openExternal).not.toHaveBeenCalled();

    const fallback = fakeBase('webview');
    attachGuestNavigationPolicy(fallback.contents, { openExternal });
    expect(fallback.openWindow('https://example.com/')).toEqual({ action: 'deny' });
    expect(openExternal).toHaveBeenCalledWith('https://example.com/');
    openExternal.mockClear();
    expect(fallback.openWindow('http://example.com/')).toEqual({ action: 'deny' });
    expect(openExternal).not.toHaveBeenCalled();
  });

  it('is idempotent for the same guest contents', () => {
    const guest = fakeBase('webview');
    attachGuestNavigationPolicy(guest.contents);
    attachGuestNavigationPolicy(guest.contents);
    expect(guest.listeners.get('will-navigate')).toHaveLength(1);
  });
});

describe('process-wide webview installation', () => {
  it('sanitizes every embedder and guards guests created by Electron', () => {
    const appListeners = new Map<string, FakeListener[]>();
    const app = {
      on(event: string, listener: FakeListener) {
        const list = appListeners.get(event) ?? [];
        list.push(listener);
        appListeners.set(event, list);
        return app;
      },
      removeListener(event: string, listener: FakeListener) {
        appListeners.set(event, (appListeners.get(event) ?? []).filter((item) => item !== listener));
        return app;
      },
    };
    const dispose = installWebviewPolicy(app, { partition: 'persist:atlas-browser' });
    const emit = (contents: unknown) => {
      for (const listener of appListeners.get('web-contents-created') ?? []) {
        listener(...([{ preventDefault() {} }, contents] as never[]));
      }
    };

    const windowContents = fakeBase('window');
    emit(windowContents.contents);
    const attachEvent = event();
    windowContents.emit('will-attach-webview', attachEvent, { nodeIntegration: true }, { src: 'file:///C:/x', nodeintegration: 'true' });
    expect(attachEvent.prevented).toBe(true);
    expect(windowContents.listeners.get('will-navigate')).toBeUndefined();

    const guestContents = fakeBase('webview');
    emit(guestContents.contents);
    expect(guestContents.listeners.get('will-navigate')).toHaveLength(1);

    dispose();
    expect(appListeners.get('web-contents-created')).toHaveLength(0);
  });
});
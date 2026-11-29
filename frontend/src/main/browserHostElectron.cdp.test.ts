import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { BrowserWindow } from 'electron';

type Listener = (...args: unknown[]) => void;

const mocks = vi.hoisted(() => {
  class FakeDebugger {
    attached = false;
    attachVersions: Array<string | undefined> = [];
    detachCalls = 0;
    commands: Array<{ method: string; params?: Record<string, unknown> }> = [];
    axNodes: unknown[] = [];
    pageState = {
      url: 'https://example.test/', title: 'Example', readyState: 'complete',
      viewportWidth: 1280, viewportHeight: 720, scrollX: 0, scrollY: 0,
    };
    private readonly listeners = new Set<() => void>();

    attach(protocolVersion?: string): void {
      if (this.attached) throw new Error('debugger already attached');
      this.attached = true;
      this.attachVersions.push(protocolVersion);
    }

    detach(): void {
      this.detachCalls += 1;
      this.attached = false;
      for (const listener of [...this.listeners]) listener();
    }

    isAttached(): boolean { return this.attached; }

    async sendCommand(method: string, params?: Record<string, unknown>): Promise<unknown> {
      this.commands.push({ method, params });
      switch (method) {
        case 'Accessibility.getFullAXTree':
          return { nodes: this.axNodes };
        case 'Runtime.evaluate': {
          const expression = typeof params?.expression === 'string' ? params.expression : '';
          return { result: { value: expression.includes('readyState') ? this.pageState : { url: this.pageState.url, title: this.pageState.title } } };
        }
        case 'DOM.resolveNode':
          return { object: { objectId: 'electron-object' } };
        case 'DOM.getBoxModel':
          return { model: { border: [10, 20, 110, 20, 110, 60, 10, 60] } };
        case 'Page.getNavigationHistory':
          return { currentIndex: 0, entries: [{}] };
        default:
          return {};
      }
    }

    on(_event: 'detach', listener: () => void): void { this.listeners.add(listener); }
    off(_event: 'detach', listener: () => void): void { this.listeners.delete(listener); }
    listenerCount(): number { return this.listeners.size; }
  }

  class FakeWebContents {
    private static nextId = 1;
    readonly id = FakeWebContents.nextId++;
    readonly debugger = new FakeDebugger();
    readonly handlers = new Map<string, Listener[]>();
    destroyed = false;
    url = '';
    setWindowOpenHandler = vi.fn();
    setZoomMode = vi.fn();
    capturePage = vi.fn(async () => ({ toDataURL: () => 'data:image/png;base64,AAAA' }));
    findInPage = vi.fn(() => 1);
    stopFindInPage = vi.fn();
    openDevTools = vi.fn();
    executeJavaScript = vi.fn(async () => undefined);
    setZoomFactor = vi.fn();
    loadURL = vi.fn(async (url: string) => { this.url = url; });
    getURL = vi.fn(() => this.url);
    canGoBack = vi.fn(() => false);
    canGoForward = vi.fn(() => false);
    isDestroyed = vi.fn(() => this.destroyed);
    close = vi.fn(() => { this.destroyed = true; });
    on = vi.fn((event: string, listener: Listener) => {
      const listeners = this.handlers.get(event) ?? [];
      listeners.push(listener);
      this.handlers.set(event, listeners);
      return this;
    });

    emit(event: string, ...args: unknown[]): void {
      for (const listener of [...(this.handlers.get(event) ?? [])]) listener(...args);
    }
  }

  class FakeWebContentsView {
    static readonly instances: FakeWebContentsView[] = [];
    readonly webContents = new FakeWebContents();
    readonly setBounds = vi.fn();
    constructor(readonly options: unknown) {
      FakeWebContentsView.instances.push(this);
    }
  }

  const handlers = new Map<string, (...args: unknown[]) => unknown>();
  const ipcMain = {
    handle: vi.fn((channel: string, handler: (...args: unknown[]) => unknown) => { handlers.set(channel, handler); }),
    removeHandler: vi.fn((channel: string) => { handlers.delete(channel); }),
  };
  return { FakeWebContents, FakeWebContentsView, handlers, ipcMain };
});

vi.mock('electron', () => ({
  app: { getPath: vi.fn(() => 'C:/atlas-absorb-cdp-test') },
  ipcMain: mocks.ipcMain,
  WebContentsView: mocks.FakeWebContentsView,
}));

const { createElectronBrowserHost, registerBrowserCdpIpc } = await import('./browserHostElectron.js');

const AX_NODES = [
  { nodeId: 'root', ignored: false, role: { value: 'RootWebArea' }, name: { value: 'Example' }, childIds: ['button'] },
  { nodeId: 'button', ignored: false, role: { value: 'button' }, name: { value: 'Submit' }, backendDOMNodeId: 77 },
];

function makeWindow(): BrowserWindow {
  const contentView = { addChildView: vi.fn(), removeChildView: vi.fn() };
  return { contentView, isDestroyed: () => false } as unknown as BrowserWindow;
}

function makeHost() {
  const win = makeWindow();
  const host = createElectronBrowserHost({
    getWindow: () => win,
    partition: 'persist:atlas-cdp-test',
    onEvent: () => undefined,
    // Keep tests away from the real userData shell-recovery file.
    recoveryPath: '',
  });
  return { host, win };
}

function createTab(host: ReturnType<typeof makeHost>['host']) {
  const created = host.create({ url: 'https://example.test/', source: 'user' });
  if (!created.ok) throw new Error(created.message);
  const view = mocks.FakeWebContentsView.instances.at(-1);
  if (!view) throw new Error('WebContentsView was not created');
  return { tabId: created.tab.id, view };
}

beforeEach(() => {
  mocks.FakeWebContentsView.instances.length = 0;
  mocks.handlers.clear();
  vi.clearAllMocks();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('browserHostElectron CDP adapter', () => {
  it('drives the real webContents.debugger through snapshot and click', async () => {
    const { host } = makeHost();
    const { tabId, view } = createTab(host);
    view.webContents.debugger.axNodes = AX_NODES;

    const snapshot = await host.cdpSnapshot(tabId);
    expect(snapshot.ok).toBe(true);
    if (!snapshot.ok) return;
    expect(snapshot.snapshot.text).toContain('- button "Submit" [ref=e1]');
    expect(view.webContents.debugger.attachVersions).toEqual(['1.3']);
    expect(view.webContents.debugger.commands.map((entry) => entry.method)).toContain('Accessibility.getFullAXTree');

    const click = await host.cdpClick(tabId, 'e1');
    expect(click).toMatchObject({ ok: true, action: 'click', ref: 'e1' });
    expect(view.webContents.debugger.commands.map((entry) => entry.method)).toContain('Input.dispatchMouseEvent');

    const state = await host.cdpState(tabId);
    expect(state.ok && state.state).toMatchObject({ url: 'https://example.test/', attached: true });
  });

  it('detaches the debugger on did-navigate and on tab close', async () => {
    const { host } = makeHost();
    const { tabId, view } = createTab(host);
    view.webContents.debugger.axNodes = AX_NODES;

    await host.cdpAttach(tabId);
    expect(view.webContents.debugger.attached).toBe(true);

    view.webContents.emit('did-navigate', {}, 'https://example.test/next');
    expect(view.webContents.debugger.attached).toBe(false);

    await host.cdpAttach(tabId);
    expect(view.webContents.debugger.attached).toBe(true);
    host.close(tabId);
    expect(view.webContents.debugger.attached).toBe(false);
    expect(view.webContents.debugger.detachCalls).toBeGreaterThanOrEqual(2);
    expect(view.webContents.debugger.listenerCount()).toBe(0);
  });
});

describe('browser-cdp IPC handlers', () => {
  it('enforces the trusted-sender gate before resolving the host', async () => {
    const cleanup = registerBrowserCdpIpc({
      getHost: () => null,
      assertTrustedSender: () => { throw new Error('untrusted sender'); },
    });
    try {
      const handler = mocks.handlers.get('browser-cdp:attach');
      expect(handler).toBeDefined();
      expect(() => handler!({}, 'tab-1')).toThrow('untrusted sender');
    } finally {
      cleanup();
    }
  });

  it('validates tab ids and option shapes before calling the host', async () => {
    const { host } = makeHost();
    const { tabId, view } = createTab(host);
    view.webContents.debugger.axNodes = AX_NODES;
    const cleanup = registerBrowserCdpIpc({
      getHost: () => host,
      assertTrustedSender: () => undefined,
    });

    try {
      const snapshotHandler = mocks.handlers.get('browser-cdp:snapshot');
      expect(snapshotHandler).toBeDefined();
      const snapshot = await snapshotHandler!({}, tabId);
      expect(snapshot).toMatchObject({ ok: true });

      const badOptions = await snapshotHandler!({}, tabId, { maxNodes: 'many' });
      expect(badOptions).toMatchObject({ ok: false, code: 'invalid-request' });
      const badId = await snapshotHandler!({}, 'bad id!');
      expect(badId).toMatchObject({ ok: false, code: 'invalid-request' });

      const clickHandler = mocks.handlers.get('browser-cdp:click');
      const badRef = await clickHandler!({}, tabId, 42);
      expect(badRef).toMatchObject({ ok: false, code: 'invalid-request' });

      const viewportHandler = mocks.handlers.get('browser-cdp:viewport');
      const badViewport = await viewportHandler!({}, tabId, 10, 10);
      expect(badViewport).toMatchObject({ ok: false, code: 'invalid-viewport' });
    } finally {
      cleanup();
    }
    expect(mocks.handlers.has('browser-cdp:snapshot')).toBe(false);
    expect(mocks.handlers.has('browser-cdp:click')).toBe(false);
  });
});

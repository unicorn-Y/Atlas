import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/** Regression harness for the multi-window surface (DSH-GAP D31): one window per
 * conversation, reuse instead of recreation, guarded navigation, clean close cleanup. */

const mocks = vi.hoisted(() => ({
  app: {
    isPackaged: false, isReady: vi.fn(() => false), getAppPath: vi.fn(() => '/atlas-multiwindow-test'),
    getPath: vi.fn(() => '/atlas-multiwindow-test'), getVersion: vi.fn(() => '1.0.0'),
    requestSingleInstanceLock: vi.fn(() => true), whenReady: vi.fn(() => new Promise<void>(() => undefined)),
    on: vi.fn(), quit: vi.fn(),
  },
  BrowserWindow: Object.assign(vi.fn(), {
    getAllWindows: vi.fn(() => []),
    getFocusedWindow: vi.fn(),
    fromWebContents: vi.fn(() => undefined),
  }),
  ipcMain: { on: vi.fn(), handle: vi.fn() },
  protocol: { registerSchemesAsPrivileged: vi.fn(), handle: vi.fn(), unhandle: vi.fn() },
  Menu: { buildFromTemplate: vi.fn((items: unknown[]) => items), setApplicationMenu: vi.fn() },
  Tray: vi.fn(function () { return { on: vi.fn(), setContextMenu: vi.fn(), setImage: vi.fn(), setToolTip: vi.fn() }; }),
  nativeImage: { createFromPath: vi.fn(() => ({ isEmpty: () => true })), createEmpty: vi.fn(), createFromDataURL: vi.fn() },
  dialog: { showMessageBox: vi.fn(async () => ({ response: 0 })), showErrorBox: vi.fn() },
  shell: { openExternal: vi.fn(async () => undefined) },
  backend: {
    ensureBackendRunning: vi.fn(async () => ({ ready: true })), readRunningBackendPid: vi.fn(() => null), readRunningBackendPidAsync: vi.fn(async () => null),
    stopManagedBackend: vi.fn(async () => undefined), terminateBackendPid: vi.fn(async () => undefined),
  },
  writeFileSync: vi.fn(),
}));

vi.mock('electron', () => mocks);
vi.mock('./backendProcess.js', () => mocks.backend);
vi.mock('./stdoutSafety.js', () => ({}));
vi.mock('node:fs', async (original) => ({
  ...await original<typeof import('node:fs')>(), mkdirSync: vi.fn(), writeFileSync: mocks.writeFileSync,
}));

type FakeWin = {
  webContents: {
    setWindowOpenHandler: ReturnType<typeof vi.fn>;
    on: (event: string, handler: (...args: unknown[]) => void) => void;
    executeJavaScript: ReturnType<typeof vi.fn>;
  };
  on: (event: string, handler: (...args: unknown[]) => void) => void;
  once: ReturnType<typeof vi.fn>;
  loadURL: ReturnType<typeof vi.fn>;
  loadFile: ReturnType<typeof vi.fn>;
  isDestroyed: ReturnType<typeof vi.fn>;
  isMinimized: ReturnType<typeof vi.fn>;
  restore: ReturnType<typeof vi.fn>;
  show: ReturnType<typeof vi.fn>;
  focus: ReturnType<typeof vi.fn>;
  handlers: Record<string, (...args: unknown[]) => void>;
};

const instances: FakeWin[] = [];
function makeWin(): FakeWin {
  const handlers: Record<string, (...args: unknown[]) => void> = {};
  const win: FakeWin = {
    webContents: {
      setWindowOpenHandler: vi.fn(),
      on: (event, handler) => { handlers[event] = handler; },
      executeJavaScript: vi.fn(async () => undefined),
    },
    on: (event, handler) => { handlers[event] = handler; },
    once: vi.fn(),
    loadURL: vi.fn(async () => undefined),
    loadFile: vi.fn(async () => undefined),
    isDestroyed: vi.fn(() => false),
    isMinimized: vi.fn(() => false),
    restore: vi.fn(),
    show: vi.fn(),
    focus: vi.fn(),
    handlers,
  };
  instances.push(win);
  return win;
}

let desktop: typeof import('./electron.js');

beforeEach(async () => {
  vi.resetModules();
  vi.clearAllMocks();
  instances.length = 0;
  mocks.BrowserWindow.mockImplementation(function mockWindowConstructor() { return makeWin(); } as never);
  vi.stubEnv('ATLAS_LOG_ROOT', '/atlas-multiwindow-test');
  vi.stubEnv('ATLAS_SKILL_CENTER_TOKEN', 'test-token');
  vi.stubEnv('VITE_DEV_SERVER_URL', 'http://127.0.0.1:5173');
  desktop = await import('./electron.js');
});

afterEach(() => { vi.unstubAllEnvs(); });

describe('multi-window lifecycle', () => {
  it('opens one window per conversation and focuses the existing one instead of recreating', () => {
    desktop.openConversationWindow('session_1');
    expect(mocks.BrowserWindow).toHaveBeenCalledTimes(1);
    expect(instances[0].loadURL).toHaveBeenCalledWith(expect.stringContaining('conversationId=session_1'));

    desktop.openConversationWindow('session_1');
    expect(mocks.BrowserWindow).toHaveBeenCalledTimes(1);
    expect(instances[0].focus).toHaveBeenCalledOnce();

    // A different conversation gets its own window.
    desktop.openConversationWindow('session_2');
    expect(mocks.BrowserWindow).toHaveBeenCalledTimes(2);
  });

  it('rejects invalid conversation ids before creating any window', () => {
    expect(() => desktop.openConversationWindow('bad id!')).toThrow('无效的会话 ID。');
    expect(() => desktop.openConversationWindow('../escape')).toThrow('无效的会话 ID。');
    expect(mocks.BrowserWindow).not.toHaveBeenCalled();
  });

  it('forgets a closed conversation window so the id can be reopened later', () => {
    desktop.openConversationWindow('session_1');
    const closed = instances[0].handlers['closed'];
    expect(closed).toBeTypeOf('function');
    closed();
    desktop.openConversationWindow('session_1');
    expect(mocks.BrowserWindow).toHaveBeenCalledTimes(2);
  });

  it('restores a minimized conversation window instead of spawning a new one', () => {
    desktop.openConversationWindow('session_1');
    instances[0].isMinimized.mockReturnValue(true);
    desktop.openConversationWindow('session_1');
    expect(mocks.BrowserWindow).toHaveBeenCalledTimes(1);
    expect(instances[0].restore).toHaveBeenCalledOnce();
    expect(instances[0].focus).toHaveBeenCalledOnce();
  });

  it('keeps window navigation on the app origin and sends foreign http(s) URLs to the browser', () => {
    desktop.openConversationWindow('session_1');
    const navigate = instances[0].handlers['will-navigate'];
    expect(navigate).toBeTypeOf('function');

    const blocked = { preventDefault: vi.fn() };
    navigate(blocked, 'https://evil.example.com');
    expect(blocked.preventDefault).toHaveBeenCalledOnce();
    expect(mocks.shell.openExternal).toHaveBeenCalledWith('https://evil.example.com');

    const allowed = { preventDefault: vi.fn() };
    navigate(allowed, 'http://127.0.0.1:5173/index.html#section');
    expect(allowed.preventDefault).not.toHaveBeenCalled();
    expect(mocks.shell.openExternal).not.toHaveBeenCalledWith('http://127.0.0.1:5173/index.html#section');

    const opener = instances[0].webContents.setWindowOpenHandler.mock.lastCall?.[0] as (details: { url: string }) => { action: string };
    expect(opener({ url: 'https://external.example.com/doc' })).toEqual({ action: 'deny' });
    expect(mocks.shell.openExternal).toHaveBeenCalledWith('https://external.example.com/doc');
  });

  it('opens a conversation window at a turn with the renderer deep-link hash', () => {
    desktop.openConversationWindow('session_1', false, 7);
    const loaded = new URL(String(instances[0].loadURL.mock.calls[0][0]));
    expect(loaded.searchParams.get('conversationId')).toBe('session_1');
    expect(loaded.hash).toBe('#/c/session_1/t/7');
  });

  it('navigates an existing conversation window by hash without recreating or reloading it', () => {
    desktop.openConversationWindow('session_1');
    desktop.openConversationWindow('session_1', false, 9);
    expect(mocks.BrowserWindow).toHaveBeenCalledTimes(1);
    expect(instances[0].loadURL).toHaveBeenCalledTimes(1);
    expect(instances[0].webContents.executeJavaScript).toHaveBeenCalledWith(
      'window.location.hash = "#/c/session_1/t/9"',
    );
    expect(instances[0].focus).toHaveBeenCalledOnce();
  });

  it('rejects an invalid turn or a turn without a conversation id', () => {
    for (const turn of [0, -1, 1.5, Number.NaN]) {
      expect(() => desktop.openConversationWindow('session_1', false, turn)).toThrow('无效的对话轮次。');
    }
    expect(() => desktop.openConversationWindow(undefined, false, 2)).toThrow('无效的对话轮次。');
    expect(mocks.BrowserWindow).not.toHaveBeenCalled();
  });

  it('carries the deep-link hash through a packaged file load (cold start)', () => {
    vi.stubEnv('VITE_DEV_SERVER_URL', '');
    desktop.openConversationWindow('session_1', false, 5);
    const [file, options] = instances[0].loadFile.mock.calls[0] as [string, Record<string, unknown>];
    expect(file.replace(/\\/g, '/')).toMatch(/dist\/index\.html$/);
    expect(options).toEqual({ query: { conversationId: 'session_1' }, hash: '/c/session_1/t/5' });
  });

  it('keeps each conversation window on its own conversation and state surface', () => {
    desktop.openConversationWindow('session_a');
    desktop.openConversationWindow('session_b');
    expect(mocks.BrowserWindow).toHaveBeenCalledTimes(2);
    expect(instances[0]).not.toBe(instances[1]);
    const urls = instances.map((win) => new URL(String(win.loadURL.mock.calls[0][0])));
    expect(urls.map((url) => url.searchParams.get('conversationId'))).toEqual(['session_a', 'session_b']);
    expect(urls[0].href).not.toBe(urls[1].href);
  });

  it('wires the new-window accelerators to real window actions', () => {
    desktop.createApplicationMenu();
    const menu = mocks.Menu.buildFromTemplate.mock.lastCall?.[0] as Array<{
      label?: string;
      submenu: Array<{ label?: string; accelerator?: string; click?: () => void }>;
    }>;
    const file = menu.find((item) => item.label === '文件')?.submenu ?? [];
    const plain = file.find((item) => item.label === '新建窗口');
    const newSession = file.find((item) => item.label === '新会话并在新窗口打开');
    expect(plain?.accelerator).toBe('CommandOrControl+Shift+N');
    expect(newSession?.accelerator).toBe('CommandOrControl+Alt+N');

    plain?.click?.();
    expect(mocks.BrowserWindow).toHaveBeenCalledTimes(1);
    expect(instances[0].loadURL).toHaveBeenCalledWith('http://127.0.0.1:5173/');

    newSession?.click?.();
    expect(mocks.BrowserWindow).toHaveBeenCalledTimes(2);
    expect(instances[1].loadURL).toHaveBeenCalledWith(
      expect.stringContaining('newSession=1'),
    );
  });

  it('accepts window-scoped IPC from a conversation window and rejects auxiliary pages', () => {
    const handler = mocks.ipcMain.on.mock.calls
      .find(([channel]) => channel === 'window:set-title')?.[1] as
      ((event: unknown, value: unknown) => void) | undefined;
    expect(handler).toBeTypeOf('function');

    const conversation = {
      id: 2,
      mainFrame: { url: 'http://127.0.0.1:5173/index.html?conversationId=session_1#/c/session_1/t/2' },
    };
    expect(() => handler?.({
      sender: conversation, senderFrame: conversation.mainFrame,
    }, 'Atlas · 对话')).not.toThrow();

    const auxiliary = {
      id: 3,
      mainFrame: { url: 'https://evil.example.com/floating-composer.html' },
    };
    expect(() => handler?.({
      sender: auxiliary, senderFrame: auxiliary.mainFrame,
    }, 'Atlas · 对话')).toThrow('此操作仅允许 Atlas 应用页面调用。');
  });
});

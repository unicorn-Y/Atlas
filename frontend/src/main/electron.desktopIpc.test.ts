import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { mkdtempSync, rmSync } from 'node:fs';
import { mkdir, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

const mocks = vi.hoisted(() => {
  const frame = { url: 'http://127.0.0.1:5173/' };
  type Handler = (...args: unknown[]) => void;
  function makeWindow() {
    const handlers: Record<string, Handler[]> = {};
    const webContents = {
      mainFrame: frame,
      send: vi.fn(),
      setWindowOpenHandler: vi.fn(),
      on: vi.fn((event: string, handler: Handler) => { (handlers[`wc:${event}`] ??= []).push(handler); }),
      removeListener: vi.fn(),
      reload: vi.fn(),
      isLoading: vi.fn(() => false),
      getURL: vi.fn(() => 'http://127.0.0.1:5173/'),
      takeHeapSnapshot: vi.fn(),
    };
    const win = {
      webContents,
      handlers,
      on: vi.fn((event: string, handler: Handler) => { (handlers[event] ??= []).push(handler); }),
      once: vi.fn(),
      removeListener: vi.fn(),
      loadURL: vi.fn(async () => undefined),
      loadFile: vi.fn(async () => undefined),
      isDestroyed: vi.fn(() => false),
      isMinimized: vi.fn(() => false),
      isMaximized: vi.fn(() => false),
      restore: vi.fn(),
      show: vi.fn(),
      focus: vi.fn(),
      setAlwaysOnTop: vi.fn(),
      setIcon: vi.fn(),
      setTitle: vi.fn(),
      setTitleBarOverlay: vi.fn(),
      maximize: vi.fn(),
      unmaximize: vi.fn(),
      minimize: vi.fn(),
      close: vi.fn(),
    };
    return win;
  }
  const instances: ReturnType<typeof makeWindow>[] = [];
  const BrowserWindow = Object.assign(vi.fn(function mockBrowserWindow() { return makeWindow(); }), {
    getAllWindows: vi.fn(() => instances),
    getFocusedWindow: vi.fn(() => instances[0] ?? null),
    fromWebContents: vi.fn(() => null),
  });
  const tray = { on: vi.fn(), setContextMenu: vi.fn(), setImage: vi.fn(), setToolTip: vi.fn() };
  return {
    frame, makeWindow, instances, BrowserWindow, tray,
    app: {
      isPackaged: false, isReady: vi.fn(() => false), getAppPath: vi.fn(() => '/atlas-desktop-ipc-test'),
      getPath: vi.fn((name?: string) => `/atlas-desktop-ipc-test/${name ?? 'userData'}`), getVersion: vi.fn(() => '1.0.0'),
      requestSingleInstanceLock: vi.fn(() => true), whenReady: vi.fn(() => new Promise<void>(() => undefined)),
      on: vi.fn(), quit: vi.fn(), exit: vi.fn(), setLoginItemSettings: vi.fn(), setAsDefaultProtocolClient: vi.fn(),
    },
    ipcMain: { on: vi.fn(), handle: vi.fn() },
    Menu: { buildFromTemplate: vi.fn((items: unknown[]) => items), setApplicationMenu: vi.fn() },
    Tray: vi.fn(function mockTray() { return tray; }),
    nativeImage: {
      createFromPath: vi.fn(() => ({ isEmpty: () => true })), createEmpty: vi.fn(), createFromDataURL: vi.fn(),
      createFromBuffer: vi.fn((): { isEmpty: () => boolean } => ({ isEmpty: () => true })),
    },
    dialog: { showMessageBox: vi.fn(async () => ({ response: 0 })), showErrorBox: vi.fn(), showOpenDialog: vi.fn(), showSaveDialog: vi.fn() },
    shell: { openExternal: vi.fn(async () => undefined), openPath: vi.fn(async () => ''), showItemInFolder: vi.fn() },
    screen: {
      getAllDisplays: vi.fn(() => [{ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }]),
      getPrimaryDisplay: vi.fn(() => ({ id: 1, workArea: { x: 0, y: 0, width: 1920, height: 1080 }, size: { width: 1920, height: 1080 } })),
      getCursorScreenPoint: vi.fn(() => ({ x: 0, y: 0 })),
      getDisplayNearestPoint: vi.fn(() => ({ id: 1, workArea: { x: 0, y: 0, width: 1920, height: 1080 }, size: { width: 1920, height: 1080 } })),
    },
    globalShortcut: { register: vi.fn(() => true), unregister: vi.fn(), unregisterAll: vi.fn() },
    powerSaveBlocker: { isStarted: vi.fn(() => false), start: vi.fn(() => 1), stop: vi.fn() },
    session: { defaultSession: { webRequest: { onBeforeSendHeaders: vi.fn(), onBeforeRequest: vi.fn() } } },
    desktopCapturer: { getSources: vi.fn(async () => []) },
    systemPreferences: { getMediaAccessStatus: vi.fn(() => 'granted'), isTrustedAccessibilityClient: vi.fn(() => true) },
    contentTracing: { startRecording: vi.fn(), stopRecording: vi.fn() },
    // The wave4-8 baseline registers the atlas-asset PDF scheme at import time.
    protocol: { registerSchemesAsPrivileged: vi.fn(), handle: vi.fn(), unhandle: vi.fn() },
    webContents: { fromId: vi.fn(() => null) },
    clipboard: { read: vi.fn(async () => [] as unknown[]), writeText: vi.fn() },
    backend: {
      ensureBackendRunning: vi.fn(async () => ({ ready: true })), readRunningBackendPid: vi.fn(() => null), readRunningBackendPidAsync: vi.fn(async () => null),
      stopManagedBackend: vi.fn(async () => undefined), terminateBackendPid: vi.fn(async () => undefined),
    },
    writeFileSync: vi.fn(),
  };
});

vi.mock('electron', () => mocks);
vi.mock('./backendProcess.js', () => mocks.backend);
vi.mock('./stdoutSafety.js', () => ({}));
vi.mock('node:fs', async (original) => ({
  ...await original<typeof import('node:fs')>(), mkdirSync: vi.fn(), writeFileSync: mocks.writeFileSync,
}));

type FakeWindow = ReturnType<typeof mocks.makeWindow>;
let desktop: typeof import('./electron.js');
let base = '';
let root = '';
let insideFile = '';
let secondInsideFile = '';
let outsideRoot = '';
let outsideFile = '';

beforeAll(async () => {
  base = mkdtempSync(path.join(process.env.ATLAS_TEST_TMP || tmpdir(), 'atlas-desktop-ipc-'));
  root = path.join(base, 'root');
  outsideRoot = path.join(base, 'outside');
  insideFile = path.join(root, 'alpha.txt');
  secondInsideFile = path.join(root, 'beta.txt');
  outsideFile = path.join(outsideRoot, 'secret.txt');
  await mkdir(root, { recursive: true });
  await mkdir(outsideRoot, { recursive: true });
  await writeFile(insideFile, 'alpha');
  await writeFile(secondInsideFile, 'beta');
  await writeFile(outsideFile, 'secret');
});

afterAll(() => { rmSync(base, { recursive: true, force: true }); });

beforeEach(async () => {
  vi.resetModules();
  vi.clearAllMocks();
  mocks.instances.length = 0;
  mocks.app.isPackaged = false;
  mocks.BrowserWindow.mockImplementation(function mockBrowserWindow() { const win = mocks.makeWindow(); mocks.instances.push(win); return win; });
  mocks.BrowserWindow.getAllWindows.mockImplementation(() => mocks.instances);
  mocks.nativeImage.createFromBuffer.mockReturnValue({ isEmpty: () => true });
  mocks.dialog.showOpenDialog.mockResolvedValue({ canceled: true, filePaths: [] });
  mocks.dialog.showSaveDialog.mockResolvedValue({ canceled: true, filePath: undefined });
  mocks.dialog.showMessageBox.mockResolvedValue({ response: 0 });
  mocks.clipboard.read.mockResolvedValue([]);
  delete (mocks.clipboard as { readImage?: unknown }).readImage;
  mocks.writeFileSync.mockImplementation(() => undefined);
  vi.stubEnv('ATLAS_LOG_ROOT', base);
  vi.stubEnv('ATLAS_TEST_TMP', base);
  vi.stubEnv('ATLAS_DATA_DIR', path.join(base, 'data'));
  vi.stubEnv('ATLAS_SKILL_CENTER_TOKEN', 'test-token');
  vi.stubEnv('VITE_DEV_SERVER_URL', 'http://127.0.0.1:5173');
  desktop = await import('./electron.js');
});

afterEach(() => vi.unstubAllEnvs());

function handlerFor(channel: string): (event: unknown, ...args: unknown[]) => unknown {
  const call = mocks.ipcMain.handle.mock.calls.find(([name]) => name === channel);
  if (!call) throw new Error(`missing ipc handler: ${channel}`);
  return call[1] as (event: unknown, ...args: unknown[]) => unknown;
}

async function invoke(channel: string, event: unknown, ...args: unknown[]): Promise<unknown> {
  return await handlerFor(channel)(event, ...args);
}

function trusted(win: FakeWindow) {
  return { sender: win.webContents, senderFrame: win.webContents.mainFrame };
}

function fire(win: FakeWindow, event: string): void {
  for (const handler of win.handlers[event] ?? []) handler();
}

function mainWindow(): FakeWindow {
  desktop.createWindow();
  return mocks.instances[0];
}

const fakeNativeImage = () => ({
  isEmpty: () => false,
  getSize: () => ({ width: 6, height: 4 }),
  resize: vi.fn(function mockResize() { return fakeNativeImage(); }),
  toPNG: () => Buffer.from('png-bytes'),
  toJPEG: () => Buffer.alloc(8, 2),
});

const untrustedEvent = () => ({
  sender: { mainFrame: { url: 'http://127.0.0.1:5173/' }, send: vi.fn() },
  senderFrame: { url: 'http://127.0.0.1:5173/' },
});

describe('desktop IPC: clipboard image readback', () => {
  it('reads an Electron 44 clipboard image item and returns a controlled PNG data URL', async () => {
    const image = fakeNativeImage();
    const getType = vi.fn(async () => new Blob([Buffer.from('image-bytes')], { type: 'image/png' }));
    mocks.clipboard.read.mockResolvedValue([{ types: ['text/plain', 'image/png'], getType }]);
    mocks.nativeImage.createFromBuffer.mockReturnValue(image);
    const win = mainWindow();

    await expect(invoke('clipboard:read-image', trusted(win))).resolves.toMatchObject({
      status: 'ok', format: 'png', width: 6, height: 4,
    });
    expect(getType).toHaveBeenCalledWith('image/png');
    expect(mocks.nativeImage.createFromBuffer).toHaveBeenCalledWith(Buffer.from('image-bytes'));
  });

  it('supports the legacy readImage path and reports an empty clipboard explicitly', async () => {
    const win = mainWindow();
    (mocks.clipboard as { readImage?: unknown }).readImage = vi.fn(() => fakeNativeImage());
    await expect(invoke('clipboard:read-image', trusted(win))).resolves.toMatchObject({ status: 'ok', resized: false });

    (mocks.clipboard as { readImage?: unknown }).readImage = vi.fn(() => null);
    await expect(invoke('clipboard:read-image', trusted(win))).resolves.toEqual({ status: 'empty' });
    mocks.clipboard.read.mockResolvedValue([]);
    delete (mocks.clipboard as { readImage?: unknown }).readImage;
    await expect(invoke('clipboard:read-image', trusted(win))).resolves.toEqual({ status: 'empty' });
  });

  it('rejects a sender that is not the Atlas main window', async () => {
    mainWindow();
    await expect(invoke('clipboard:read-image', untrustedEvent())).rejects.toThrow('此操作仅允许 Atlas 应用页面调用。');
  });
});

describe('desktop IPC: device info', () => {
  it('returns a minimal DSH-aligned machine description', async () => {
    const win = mainWindow();
    const info = await invoke('device:info', trusted(win)) as string;
    // Node (the vitest host) has no Electron process.getSystemVersion, so os may be
    // omitted here; the module test covers the full DSH string with injected sources.
    expect(info).toMatch(/^platform=win32;/);
    expect(info).toContain('app_arch=');
    expect(info).not.toContain('hostname=');
    expect(info).not.toContain('username=');
  });

  it('rejects non-main senders', async () => {
    mainWindow();
    await expect(invoke('device:info', untrustedEvent())).rejects.toThrow('此操作仅允许 Atlas 应用页面调用。');
  });
});

describe('desktop IPC: file drag validation', () => {
  it('grants a root through the native picker and accepts inside paths only', async () => {
    const win = mainWindow();
    mocks.dialog.showOpenDialog.mockResolvedValue({ canceled: false, filePaths: [root] });
    await expect(invoke('dialog:open-directory', { sender: win.webContents, senderFrame: win.webContents.mainFrame })).resolves.toBe(root);

    const result = await invoke('file-drag:validate', trusted(win), { paths: [insideFile, secondInsideFile, outsideFile] }) as {
      accepted: Array<{ name: string }>; rejected: Array<{ path: string; reason: string }>;
    };
    expect(result.accepted.map((item) => item.name)).toEqual(['alpha.txt', 'beta.txt']);
    expect(result.rejected).toEqual([{ path: outsideFile, reason: '路径不在授权工作区内。' }]);
  });

  it('requires a picker grant before accepting a renderer workspace root', async () => {
    const win = mainWindow();
    const result = await invoke('file-drag:validate', trusted(win), { paths: [insideFile], workspaceRoot: root }) as { accepted: unknown[]; rejected: unknown[] };
    expect(result.accepted).toHaveLength(0);
    expect(result.rejected).toHaveLength(1);
  });

  it('rejects malformed requests and untrusted senders', async () => {
    const win = mainWindow();
    await expect(invoke('file-drag:validate', trusted(win), { paths: [] })).rejects.toThrow('没有可校验的拖入路径。');
    await expect(invoke('file-drag:validate', untrustedEvent(), { paths: [insideFile], workspaceRoot: root }))
      .rejects.toThrow('此操作仅允许 Atlas 应用页面调用。');
  });
});

describe('desktop IPC: open file in editor', () => {
  it('validates and opens an SSH Remote URI through the OS protocol handler', async () => {
    const win = mainWindow();
    await expect(invoke(
      'platform:open-file-in-editor', trusted(win), 'vscode',
      'ssh://build-host/srv/app', 'src/main.ts',
      'vscode-remote://ssh-remote+build-host/srv/app/src/main.ts',
    )).resolves.toBeUndefined();
    expect(mocks.shell.openExternal).toHaveBeenCalledWith('vscode://vscode-remote/ssh-remote+build-host/srv/app/src/main.ts');
  });

  it('rejects URIs that target another host or file, and editors without remote support', async () => {
    const win = mainWindow();
    await expect(invoke(
      'platform:open-file-in-editor', trusted(win), 'vscode',
      'ssh://build-host/srv/app', 'src/main.ts',
      'vscode-remote://ssh-remote+other-host/srv/app/src/main.ts',
    )).rejects.toThrow('远程编辑器链接与工作区主机不匹配');
    await expect(invoke(
      'platform:open-file-in-editor', trusted(win), 'vscode',
      'ssh://build-host/srv/app', 'src/main.ts',
      'vscode-remote://ssh-remote+build-host/srv/app/src/other.ts',
    )).rejects.toThrow('远程编辑器链接与目标文件不匹配');
    await expect(invoke(
      'platform:open-file-in-editor', trusted(win), 'zed',
      'ssh://build-host/srv/app', 'src/main.ts',
      'vscode-remote://ssh-remote+build-host/srv/app/src/main.ts',
    )).rejects.toThrow('该编辑器不支持通过 SSH Remote 打开远程文件');
    expect(mocks.shell.openExternal).not.toHaveBeenCalled();
  });

  it('keeps remote URIs out of local workspaces and requires one for ssh workspaces', async () => {
    const win = mainWindow();
    await expect(invoke(
      'platform:open-file-in-editor', trusted(win), 'vscode',
      'C:\\repo', 'C:\\repo\\a.ts', 'vscode-remote://ssh-remote+build-host/C:/repo/a.ts',
    )).rejects.toThrow('本地工作区不能使用远程编辑器链接');
    await expect(invoke(
      'platform:open-file-in-editor', trusted(win), 'vscode',
      'ssh://build-host/srv/app', 'a.ts',
    )).rejects.toThrow('远程工作区需要提供远程编辑器链接');
  });
});

describe('desktop IPC: update channel switching', () => {
  it('reports the packaged channel, applies a switch, persists it and broadcasts the final state', async () => {
    const win = mainWindow();
    await expect(invoke('update-channel:get', trusted(win))).resolves.toMatchObject({ channel: 'source', packagedChannel: 'source', changing: false });

    const result = await invoke('update-channel:set', trusted(win), 'release') as { kind: string; state: Record<string, unknown> };
    expect(result.kind).toBe('applied');
    expect(result.state).toMatchObject({ channel: 'release', packagedChannel: 'source', changing: false });
    const persisted = mocks.writeFileSync.mock.calls.at(-1)?.[1] as string;
    expect(persisted).toContain('"updateChannel": "release"');
    expect(persisted).not.toContain('updateChannelError');
    const broadcasts = win.webContents.send.mock.calls.filter(([channel]) => channel === 'update-channel:changed');
    expect(broadcasts.at(-1)?.[1]).toMatchObject({ channel: 'release', changing: false });
  });

  it('does not rewrite an unchanged channel and rejects unsupported or untrusted requests', async () => {
    const win = mainWindow();
    await invoke('update-channel:set', trusted(win), 'release');
    const writes = mocks.writeFileSync.mock.calls.length;
    await expect(invoke('update-channel:set', trusted(win), 'release')).resolves.toMatchObject({ kind: 'unchanged' });
    expect(mocks.writeFileSync.mock.calls.length).toBe(writes);
    await expect(invoke('update-channel:set', trusted(win), 'nightly')).rejects.toThrow('更新渠道无效。');
    await expect(invoke('update-channel:get', untrustedEvent())).rejects.toThrow('此操作仅允许 Atlas 应用页面调用。');
  });

  it('keeps the previous channel and reports a read error when persistence fails', async () => {
    const win = mainWindow();
    mocks.writeFileSync.mockImplementationOnce(() => { throw new Error('disk full'); });
    const result = await invoke('update-channel:set', trusted(win), 'release') as { kind: string; state: Record<string, unknown>; reason?: string };
    expect(result.kind).toBe('failed');
    expect(result.state).toMatchObject({ channel: 'source', changing: false, error: 'read' });
    expect(result.reason).toContain('disk full');
  });
});

describe('desktop IPC: titlebar color', () => {
  it('applies the main-window palette and leaves window state untouched', async () => {
    const win = mainWindow();
    win.isMaximized.mockReturnValue(true);
    const state = await invoke('window:apply-titlebar-color', trusted(win), { color: '#112233', symbolColor: '#ffffff' }) as Record<string, unknown>;
    expect(state).toMatchObject({ role: 'main', color: '#112233', symbolColor: '#ffffff', height: 40 });
    if (process.platform === 'win32') {
      expect(state.applied).toBe(true);
      expect(win.setTitleBarOverlay).toHaveBeenCalledWith({ color: '#112233', symbolColor: '#ffffff', height: 40 });
    }
    expect(win.isMaximized()).toBe(true);
    expect(win.maximize).not.toHaveBeenCalled();
    expect(win.unmaximize).not.toHaveBeenCalled();
    expect(win.minimize).not.toHaveBeenCalled();
    expect(win.restore).not.toHaveBeenCalled();
  });

  it('resolves the role from the sender, so a conversation window gets its own palette', async () => {
    desktop.openConversationWindow('session_1');
    const second = mocks.instances[0];
    const state = await invoke('window:apply-titlebar-color', trusted(second)) as Record<string, unknown>;
    expect(state).toMatchObject({ role: 'conversation', color: '#FAF9F6', symbolColor: '#1A1A19' });
    if (process.platform === 'win32') expect(second.setTitleBarOverlay).toHaveBeenCalled();
  });

  it('rejects malformed colors and untrusted senders', async () => {
    const win = mainWindow();
    await expect(invoke('window:apply-titlebar-color', trusted(win), { color: 'red' })).rejects.toThrow('标题栏颜色无效。');
    await expect(invoke('window:apply-titlebar-color', untrustedEvent(), { color: '#112233' }))
      .rejects.toThrow('此操作仅允许 Atlas 应用窗口调用。');
  });

  it.runIf(process.platform === 'win32')('re-applies the palette after unmaximize without changing maximize state', async () => {
    const win = mainWindow();
    await invoke('window:apply-titlebar-color', trusted(win), { color: '#010203', symbolColor: '#f0f0f0' });
    const calls = win.setTitleBarOverlay.mock.calls.length;
    win.handlers.unmaximize.forEach((handler) => handler());
    expect(win.setTitleBarOverlay.mock.calls.length).toBe(calls + 1);
    expect(win.setTitleBarOverlay.mock.calls.at(-1)?.[0]).toEqual({ color: '#010203', symbolColor: '#f0f0f0', height: 40 });
    expect(win.unmaximize).not.toHaveBeenCalled();
    expect(win.maximize).not.toHaveBeenCalled();
  });
});
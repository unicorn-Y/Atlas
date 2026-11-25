import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/** R2-1 regression: repeated renderer state reports (once per streamed delta in the old
 * App.tsx) must not rebuild the tray icon or its context menu every time. */

type TrayStub = {
  on: ReturnType<typeof vi.fn>;
  setContextMenu: ReturnType<typeof vi.fn>;
  setImage: ReturnType<typeof vi.fn>;
  setToolTip: ReturnType<typeof vi.fn>;
};

const mocks = vi.hoisted(() => ({
  app: {
    isPackaged: false, isReady: vi.fn(() => false), getAppPath: vi.fn(() => '/atlas-tray-test'),
    getPath: vi.fn(() => '/atlas-tray-test'), getVersion: vi.fn(() => '1.0.0'),
    requestSingleInstanceLock: vi.fn(() => true), whenReady: vi.fn(() => new Promise<void>(() => undefined)),
    on: vi.fn(), quit: vi.fn(), setLoginItemSettings: vi.fn(),
  },
  BrowserWindow: Object.assign(vi.fn(), {
    getAllWindows: vi.fn(() => []),
    getFocusedWindow: vi.fn(),
    fromWebContents: vi.fn(() => undefined),
  }),
  Tray: vi.fn(),
  ipcMain: { on: vi.fn(), handle: vi.fn() },
  protocol: { registerSchemesAsPrivileged: vi.fn(), handle: vi.fn(), unhandle: vi.fn() },
  Menu: { buildFromTemplate: vi.fn((items: unknown[]) => items), setApplicationMenu: vi.fn() },
  nativeImage: { createFromPath: vi.fn(() => ({ isEmpty: () => false })), createEmpty: vi.fn(), createFromDataURL: vi.fn(() => ({})) },
  dialog: { showMessageBox: vi.fn(async () => ({ response: 0 })), showErrorBox: vi.fn() },
  shell: { openExternal: vi.fn(async () => undefined), openPath: vi.fn(async () => '') },
  backend: {
    ensureBackendRunning: vi.fn(async () => ({ ready: true })), readRunningBackendPid: vi.fn(() => null), readRunningBackendPidAsync: vi.fn(async () => null),
    stopManagedBackend: vi.fn(async () => undefined), terminateBackendPid: vi.fn(async () => undefined),
  },
}));

vi.mock('electron', () => mocks);
vi.mock('./backendProcess.js', () => mocks.backend);
vi.mock('./stdoutSafety.js', () => ({}));

let tray: TrayStub;
let desktop: typeof import('./electron.js');
let runtimeHandler: ((event: unknown, state: unknown) => void) | undefined;

beforeEach(async () => {
  vi.resetModules();
  vi.clearAllMocks();
  vi.useFakeTimers();
  tray = { on: vi.fn(), setContextMenu: vi.fn(), setImage: vi.fn(), setToolTip: vi.fn() };
  mocks.Tray.mockImplementation(function mockTray() { return tray; } as never);
  vi.stubEnv('ATLAS_LOG_ROOT', '/atlas-tray-test');
  vi.stubEnv('ATLAS_SKILL_CENTER_TOKEN', 'test-token');
  vi.stubEnv('VITE_DEV_SERVER_URL', 'http://127.0.0.1:5173');
  desktop = await import('./electron.js');
  runtimeHandler = mocks.ipcMain.on.mock.calls.find(([channel]) => channel === 'runtime:set-state')?.[1];
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
});

function senderEvent(id = 1) {
  const mainFrame = { url: 'http://127.0.0.1:5173/index.html' };
  return { sender: { id, mainFrame }, senderFrame: mainFrame };
}

describe('tray runtime state idempotency', () => {
  it('applies each discrete state once and ignores a storm of identical reports', () => {
    desktop.createTray();
    expect(runtimeHandler).toBeTypeOf('function');
    const initialIcons = tray.setImage.mock.calls.length;
    const initialMenus = tray.setContextMenu.mock.calls.length;

    // First transition to running: one debounced apply.
    runtimeHandler?.(senderEvent(), 'running');
    vi.advanceTimersByTime(700);
    const iconsAfterRunning = tray.setImage.mock.calls.length;
    expect(iconsAfterRunning).toBeGreaterThan(initialIcons);
    expect(tray.setToolTip).toHaveBeenLastCalledWith('Atlas · 运行中');

    // 50 identical reports (what a per-delta renderer used to send) change nothing.
    for (let index = 0; index < 50; index += 1) runtimeHandler?.(senderEvent(), 'running');
    vi.advanceTimersByTime(700);
    expect(tray.setImage.mock.calls.length).toBe(iconsAfterRunning);
    expect(tray.setContextMenu.mock.calls.length).toBe(initialMenus);

    // A real transition still applies exactly once.
    runtimeHandler?.(senderEvent(), 'idle');
    vi.advanceTimersByTime(700);
    expect(tray.setImage.mock.calls.length).toBe(iconsAfterRunning + 1);
    expect(tray.setToolTip).toHaveBeenLastCalledWith('Atlas · 空闲');
  });

  it('debounces rapid state churn into the final aggregate state', () => {
    desktop.createTray();
    const before = tray.setImage.mock.calls.length;
    runtimeHandler?.(senderEvent(1), 'running');
    runtimeHandler?.(senderEvent(1), 'waiting');
    runtimeHandler?.(senderEvent(1), 'idle');
    vi.advanceTimersByTime(700);
    expect(tray.setImage.mock.calls.length).toBe(before);
    expect(tray.setToolTip).toHaveBeenLastCalledWith('Atlas · 空闲');
  });
});
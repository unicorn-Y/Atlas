import { beforeEach, describe, expect, it, vi } from 'vitest';

/** Resource Manager window: singleton, load target/options, close cleanup. Fake BrowserWindow only. */

const mocks = vi.hoisted(() => {
  type Handler = (...args: unknown[]) => void;

  function makeWindow() {
    const handlers = new Map<string, Handler[]>();
    let destroyed = false;
    let minimized = false;
    const win = {
      handlers,
      on: vi.fn((event: string, handler: Handler) => {
        const list = handlers.get(event) ?? [];
        list.push(handler);
        handlers.set(event, list);
      }),
      once: vi.fn((event: string, handler: Handler) => {
        const wrapped: Handler = (...args: unknown[]) => {
          handlers.set(event, (handlers.get(event) ?? []).filter((item) => item !== wrapped));
          handler(...args);
        };
        const list = handlers.get(event) ?? [];
        list.push(wrapped);
        handlers.set(event, list);
      }),
      isDestroyed: vi.fn(() => destroyed),
      isMinimized: vi.fn(() => minimized),
      restore: vi.fn(() => { minimized = false; }),
      show: vi.fn(),
      focus: vi.fn(),
      loadURL: vi.fn(async (..._args: unknown[]) => undefined),
      loadFile: vi.fn(async (..._args: unknown[]) => undefined),
      destroy: vi.fn(() => { destroyed = true; }),
      setMinimized(value: boolean) { minimized = value; },
      emit(event: string, ...args: unknown[]) {
        for (const handler of [...(handlers.get(event) ?? [])]) handler(...args);
      },
    };
    return win;
  }

  const instances: Array<ReturnType<typeof makeWindow>> = [];
  const BrowserWindow = Object.assign(vi.fn(function mockBrowserWindow(..._args: unknown[]) {
    const win = makeWindow();
    instances.push(win);
    return win;
  }), {});
  return { makeWindow, instances, BrowserWindow };
});

vi.mock('electron', () => ({ BrowserWindow: mocks.BrowserWindow }));

const rendererFile = 'C:/atlas/dist/index.html';
const preloadPath = 'C:/atlas/dist-electron/preload/index.cjs';
let resourceManager: typeof import('./resourceManagerWindow.js');

beforeEach(async () => {
  vi.resetModules();
  mocks.instances.length = 0;
  mocks.BrowserWindow.mockClear();
  resourceManager = await import('./resourceManagerWindow.js');
});

describe('resourceManagerWindow', () => {
  it('creates one normal 980x680 window and loads the renderer with ?sheet=resources', () => {
    const onCreated = vi.fn();
    const win = resourceManager.openResourceManagerWindow({
      devServerUrl: 'http://127.0.0.1:5173',
      rendererFile,
      preloadPath,
      onCreated,
    });

    expect(win).toBe(mocks.instances[0]);
    expect(mocks.instances).toHaveLength(1);
    const options = mocks.BrowserWindow.mock.calls[0][0] as Record<string, unknown>;
    expect(options).toMatchObject({
      width: 980,
      height: 680,
      minWidth: 720,
      minHeight: 480,
      show: false,
      title: 'Atlas 资源管理器',
    });
    // A normal framed, resizable, taskbar window (no frameless/skipTaskbar overrides).
    expect(options.frame).toBeUndefined();
    expect(options.skipTaskbar).toBeUndefined();
    expect(options.webPreferences).toMatchObject({
      preload: preloadPath,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    });
    expect(onCreated).toHaveBeenCalledWith(win);

    const fake = mocks.instances[0];
    const target = new URL(String(fake.loadURL.mock.calls[0][0]));
    expect(target.origin).toBe('http://127.0.0.1:5173');
    expect(target.searchParams.get('sheet')).toBe('resources');
    expect(fake.loadFile).not.toHaveBeenCalled();

    expect(win?.show).not.toHaveBeenCalled();
    win?.emit('ready-to-show');
    expect(win?.show).toHaveBeenCalledTimes(1);
    expect(win?.focus).toHaveBeenCalledTimes(1);
  });

  it('focuses and restores the existing singleton instead of creating another', () => {
    const first = resourceManager.openResourceManagerWindow({ devServerUrl: 'http://127.0.0.1:5173', rendererFile, preloadPath });
    first?.emit('ready-to-show');
    mocks.instances[0].setMinimized(true);

    const second = resourceManager.openResourceManagerWindow({ devServerUrl: 'http://127.0.0.1:5173', rendererFile, preloadPath });

    expect(second).toBe(first);
    expect(mocks.instances).toHaveLength(1);
    expect(first?.restore).toHaveBeenCalledTimes(1);
    expect(first?.show).toHaveBeenCalledTimes(2);
    expect(first?.focus).toHaveBeenCalledTimes(2);
  });

  it('clears the singleton when the window closes so it can be opened again', () => {
    const first = resourceManager.openResourceManagerWindow({ rendererFile, preloadPath });
    first?.emit('closed');
    const second = resourceManager.openResourceManagerWindow({ rendererFile, preloadPath });

    expect(second).not.toBe(first);
    expect(mocks.instances).toHaveLength(2);
    // A stale close event from the old window must not clear the new singleton.
    first?.emit('closed');
    expect(resourceManager.openResourceManagerWindow({ rendererFile, preloadPath })).toBe(second);
    expect(mocks.instances).toHaveLength(2);
  });

  it('loads the packaged file with a query when no dev server is configured', () => {
    const win = resourceManager.openResourceManagerWindow({ rendererFile, preloadPath });
    expect(win?.loadURL).not.toHaveBeenCalled();
    expect(win?.loadFile).toHaveBeenCalledWith(rendererFile, { query: { sheet: 'resources' } });
  });

  it('disposes the window and refuses to recreate it afterwards', () => {
    const win = resourceManager.openResourceManagerWindow({ rendererFile, preloadPath });
    resourceManager.disposeResourceManagerWindow();
    expect(win?.destroy).toHaveBeenCalledTimes(1);
    expect(resourceManager.openResourceManagerWindow({ rendererFile, preloadPath })).toBeNull();
    expect(mocks.instances).toHaveLength(1);
  });
});
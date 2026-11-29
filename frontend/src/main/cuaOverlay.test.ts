import { beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * cuaOverlay unit tests: state normalisation, text caps, HTML/script escaping and
 * singleton window lifecycle, all against a fake BrowserWindow. A real Electron
 * window is never created here.
 */

const mocks = vi.hoisted(() => {
  type Handler = (...args: unknown[]) => void;

  function makeWindow() {
    const handlers = new Map<string, Handler[]>();
    const webContentsHandlers = new Map<string, Handler[]>();
    let visible = false;
    let destroyed = false;
    const win = {
      handlers,
      webContentsHandlers,
      webContents: {
        setWindowOpenHandler: vi.fn(),
        executeJavaScript: vi.fn(async (..._args: unknown[]) => undefined),
        on: vi.fn((event: string, handler: Handler) => {
          const list = webContentsHandlers.get(event) ?? [];
          list.push(handler);
          webContentsHandlers.set(event, list);
        }),
        once: vi.fn((event: string, handler: Handler) => {
          const wrapped: Handler = (...args: unknown[]) => {
            webContentsHandlers.set(event, (webContentsHandlers.get(event) ?? []).filter((item) => item !== wrapped));
            handler(...args);
          };
          const list = webContentsHandlers.get(event) ?? [];
          list.push(wrapped);
          webContentsHandlers.set(event, list);
        }),
      },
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
      loadURL: vi.fn(async (..._args: unknown[]) => undefined),
      isDestroyed: vi.fn(() => destroyed),
      isVisible: vi.fn(() => visible),
      showInactive: vi.fn(() => { visible = true; }),
      hide: vi.fn(() => { visible = false; }),
      destroy: vi.fn(() => { destroyed = true; }),
      setIgnoreMouseEvents: vi.fn(),
      setAlwaysOnTop: vi.fn(),
      setBounds: vi.fn(),
      getBounds: vi.fn(() => ({ x: 0, y: 0, width: 360, height: 72 })),
      emit(event: string, ...args: unknown[]) {
        for (const handler of [...(handlers.get(event) ?? [])]) handler(...args);
      },
      emitWebContents(event: string, ...args: unknown[]) {
        for (const handler of [...(webContentsHandlers.get(event) ?? [])]) handler(...args);
      },
    };
    return win;
  }

  const instances: Array<ReturnType<typeof makeWindow>> = [];
  const BrowserWindow = Object.assign(vi.fn(function mockBrowserWindow(..._args: unknown[]) {
    const win = makeWindow();
    instances.push(win);
    return win;
  }), {
    getAllWindows: vi.fn(() => instances),
    fromWebContents: vi.fn(() => null),
  });
  const displayHandlers = new Map<string, Handler[]>();
  const screen = {
    getPrimaryDisplay: vi.fn(() => ({ workArea: { x: 0, y: 0, width: 1920, height: 1080 } })),
    on: vi.fn((event: string, handler: Handler) => {
      const list = displayHandlers.get(event) ?? [];
      list.push(handler);
      displayHandlers.set(event, list);
    }),
    removeListener: vi.fn(),
  };
  return { makeWindow, instances, BrowserWindow, screen, displayHandlers };
});

vi.mock('electron', () => ({
  BrowserWindow: mocks.BrowserWindow,
  screen: mocks.screen,
  desktopCapturer: { getSources: vi.fn(async () => []) },
}));

let overlay: typeof import('./cuaOverlay.js');

beforeEach(async () => {
  vi.resetModules();
  mocks.instances.length = 0;
  mocks.displayHandlers.clear();
  mocks.BrowserWindow.mockClear();
  mocks.screen.on.mockClear();
  mocks.screen.removeListener.mockClear();
  mocks.screen.getPrimaryDisplay.mockReturnValue({ workArea: { x: 0, y: 0, width: 1920, height: 1080 } });
  overlay = await import('./cuaOverlay.js');
});

describe('cuaOverlay text normalisation', () => {
  it('caps title at 120 and detail at 300 code points without splitting emoji', () => {
    const state = overlay.normalizeCuaOverlayContent({
      title: `  ${'😀'.repeat(140)}  `,
      detail: 'a'.repeat(400),
      status: 'running',
    });
    expect(Array.from(state.title)).toHaveLength(120);
    expect(state.title).toBe('😀'.repeat(120));
    expect(state.detail).toHaveLength(300);
    expect(state.status).toBe('running');
  });

  it('collapses whitespace/control characters and defaults a blank title', () => {
    expect(overlay.capCuaOverlayText('  a\n\tb\u0000\u001f c  ', 100)).toBe('a b c');
    expect(overlay.normalizeCuaOverlayContent({ title: '   ' }).title).toBe('电脑操控');
    expect(overlay.normalizeCuaOverlayContent(null).detail).toBe('');
  });

  it('normalises status aliases and falls back to running', () => {
    expect(overlay.normalizeCuaOverlayStatus('waiting')).toBe('waiting');
    expect(overlay.normalizeCuaOverlayStatus('pending')).toBe('waiting');
    expect(overlay.normalizeCuaOverlayStatus('completed')).toBe('done');
    expect(overlay.normalizeCuaOverlayStatus('failed')).toBe('error');
    expect(overlay.normalizeCuaOverlayStatus('denied')).toBe('error');
    expect(overlay.normalizeCuaOverlayStatus('something-else')).toBe('running');
    expect(overlay.normalizeCuaOverlayStatus(undefined)).toBe('running');
  });

  it('renders the status label and data-status attribute', () => {
    const waiting = overlay.buildCuaOverlayHtml({ title: '等待点击', status: 'waiting' });
    expect(waiting).toContain('data-status="waiting"');
    expect(waiting).toContain('等待确认');
    expect(overlay.buildCuaOverlayHtml({ status: 'done' })).toContain('完成');
    expect(overlay.buildCuaOverlayHtml({ status: 'error' })).toContain('失败');
  });
});

describe('cuaOverlay escaping', () => {
  it('escapes initial HTML text instead of interpolating raw markup', () => {
    const html = overlay.buildCuaOverlayHtml({
      title: '<img src=x onerror="alert(1)"> & \'q\'',
      detail: '</script><script>alert(2)</script>',
    });
    expect(html).not.toContain('<img src=x');
    expect(html).toContain('&lt;img src=x onerror=&quot;alert(1)&quot;&gt;');
    expect(html).not.toContain('<script>alert(2)</script>');
    expect(html).toContain('&lt;/script&gt;');
    // The dynamic values must go through textContent, not innerHTML.
    expect(html).toContain('node.textContent = text');
    expect(html).not.toContain('innerHTML');
  });

  it('escapes the injected render payload so it cannot break out of the script', () => {
    const script = overlay.buildCuaOverlayRenderScript({
      title: '</script><script>alert(1)</script>',
      detail: 'line\u2028separator\u2029next',
      status: 'error',
    });
    expect(script).not.toContain('<');
    expect(script).not.toContain('>');
    expect(script).toContain('\\u003c/script\\u003e');
    // U+2028/U+2029 are whitespace to the text normaliser, so they never reach
    // the injected script as raw line separators either.
    expect(script).not.toContain('\u2028');
    expect(script).not.toContain('\u2029');
    expect(script).toContain('失败');
  });
});

describe('cuaOverlay window lifecycle', () => {
  it('creates one click-through, focusless top-centre window and reuses it', () => {
    overlay.showCuaOverlay({ title: '点击发送', detail: '微信 · 发送按钮', status: 'running' });

    expect(mocks.instances).toHaveLength(1);
    const win = mocks.instances[0];
    const options = mocks.BrowserWindow.mock.calls[0][0] as Record<string, unknown>;
    expect(options).toMatchObject({
      width: 360,
      height: 72,
      x: 780,
      y: 8,
      show: false,
      frame: false,
      transparent: true,
      alwaysOnTop: true,
      skipTaskbar: true,
      focusable: false,
      hasShadow: false,
    });
    expect(options.webPreferences).toMatchObject({ contextIsolation: true, nodeIntegration: false, sandbox: true });
    expect(win.setIgnoreMouseEvents).toHaveBeenCalledWith(true, { forward: true });
    expect(win.setAlwaysOnTop).toHaveBeenCalledWith(true, 'screen-saver');

    const dataUrl = win.loadURL.mock.calls[0][0] as string;
    expect(dataUrl.startsWith('data:text/html;charset=utf-8,')).toBe(true);
    expect(decodeURIComponent(dataUrl.slice('data:text/html;charset=utf-8,'.length))).toContain('点击发送');
    // Nothing is shown before the page is ready, and the window is never focused.
    expect(win.showInactive).not.toHaveBeenCalled();

    win.emitWebContents('did-finish-load');
    expect(win.showInactive).toHaveBeenCalledTimes(1);
    expect(win.webContents.executeJavaScript).toHaveBeenCalledTimes(1);
    expect(String(win.webContents.executeJavaScript.mock.calls[0][0])).toContain('点击发送');

    overlay.showCuaOverlay({ title: '点击发送', detail: '微信 · 发送按钮', status: 'running' });
    expect(mocks.instances).toHaveLength(1);
    expect(win.showInactive).toHaveBeenCalledTimes(1);
    expect(win.webContents.executeJavaScript).toHaveBeenCalledTimes(2);
  });

  it('hides without destroying and re-shows the same window', () => {
    overlay.showCuaOverlay({ title: '第一步', status: 'running' });
    const win = mocks.instances[0];
    win.emitWebContents('did-finish-load');

    overlay.hideCuaOverlay();
    expect(win.hide).toHaveBeenCalledTimes(1);

    overlay.showCuaOverlay({ title: '第二步', status: 'waiting' });
    expect(mocks.instances).toHaveLength(1);
    expect(win.showInactive).toHaveBeenCalledTimes(2);
    expect(String(win.webContents.executeJavaScript.mock.calls.at(-1)?.[0])).toContain('等待确认');
  });

  it('repositions on display changes', () => {
    overlay.showCuaOverlay({ title: '拖动窗口', status: 'running' });
    const win = mocks.instances[0];
    win.emitWebContents('did-finish-load');
    expect(win.setBounds).toHaveBeenLastCalledWith({ width: 360, height: 72, x: 780, y: 8 });

    mocks.screen.getPrimaryDisplay.mockReturnValueOnce({ workArea: { x: 1920, y: 0, width: 2560, height: 1440 } });
    const reposition = mocks.displayHandlers.get('display-metrics-changed')?.[0];
    expect(reposition).toBeTypeOf('function');
    reposition?.();
    expect(win.setBounds).toHaveBeenLastCalledWith({ width: 360, height: 72, x: 3020, y: 8 });
  });

  it('disposes the singleton and refuses to recreate it afterwards', () => {
    overlay.showCuaOverlay({ title: '即将退出', status: 'running' });
    const win = mocks.instances[0];

    overlay.disposeCuaOverlay();
    expect(win.destroy).toHaveBeenCalledTimes(1);
    expect(mocks.screen.removeListener).toHaveBeenCalledTimes(3);

    overlay.showCuaOverlay({ title: '不应出现', status: 'running' });
    expect(mocks.instances).toHaveLength(1);
  });

  it('computes top-centre bounds, including negative-origin displays', () => {
    expect(overlay.computeCuaOverlayBounds({ x: 0, y: 0, width: 1920, height: 1040 }))
      .toEqual({ width: 360, height: 72, x: 780, y: 8 });
    expect(overlay.computeCuaOverlayBounds({ x: -1920, y: 0, width: 1280, height: 720 }))
      .toEqual({ width: 360, height: 72, x: -1460, y: 8 });
    // A display narrower than the card clamps the window instead of overflowing.
    expect(overlay.computeCuaOverlayBounds({ x: 0, y: 0, width: 320, height: 600 }))
      .toEqual({ width: 320, height: 72, x: 0, y: 8 });
  });
});
/**
 * Electron adapter for {@link BrowserHost}: owns real WebContentsViews, attaches
 * them to the main window's contentView and exposes the narrow IPC contract.
 *
 * Keeping the constructor/attach/destroy plumbing here (and all tab semantics in
 * `browserHost.ts`) means the lifecycle core runs headless in vitest while the
 * packaged app still uses genuine Chromium views.
 */

import { ipcMain, WebContentsView } from 'electron';
import type { BrowserWindow, IpcMainInvokeEvent, WebContents } from 'electron';
import {
  BrowserHost,
  inspectBrowserHostUrl,
  normalizeBrowserHostBounds,
  normalizeBrowserHostTabId,
  type BrowserHostDriver,
  type BrowserHostView,
  type BrowserHostViewEvent,
} from './browserHost.js';
import type {
  BrowserHostCreateInput,
  BrowserHostEvent,
  BrowserHostFailure,
  BrowserHostFindOptions as SharedFindOptions,
  BrowserHostFindResult,
  BrowserHostFindStopAction,
  BrowserHostOkResult,
  BrowserHostStateResult,
} from '../shared/ipc.js';

export interface ElectronBrowserHostOptions {
  /** The window whose content area hosts the views; null while the window is gone. */
  getWindow(): BrowserWindow | null;
  /** Persistent browser session (the panel's own partition, separate from the app session). */
  partition: string;
  onEvent(event: BrowserHostEvent): void;
  maxTabs?: number;
  residentLimit?: number;
}

interface ViewRecord {
  view: WebContentsView;
  contents: WebContents;
}

const viewRecords = new WeakMap<BrowserHostView, ViewRecord>();

function failure(code: BrowserHostFailure['code'], message: string): BrowserHostFailure {
  return { ok: false, code, message };
}

function invalidRequest(): BrowserHostFailure {
  return failure('invalid-request', '浏览器请求参数无效。');
}

function ownerWindow(options: ElectronBrowserHostOptions): BrowserWindow | null {
  const win = options.getWindow();
  return win && !win.isDestroyed() ? win : null;
}

/** 1-32 resident views from ATLAS_BROWSER_RESIDENT_TABS; invalid values fall back. */
function residentLimitFromEnv(): number | undefined {
  const raw = Number(process.env.ATLAS_BROWSER_RESIDENT_TABS);
  if (!Number.isInteger(raw) || raw < 1 || raw > 32) return undefined;
  return raw;
}

function createElectronDriver(options: ElectronBrowserHostOptions): BrowserHostDriver {
  return {
    createView({ onEvent }) {
      const view = new WebContentsView({
        webPreferences: {
          partition: options.partition,
          nodeIntegration: false,
          nodeIntegrationInWorker: false,
          nodeIntegrationInSubFrames: false,
          contextIsolation: true,
          sandbox: true,
          webSecurity: true,
          allowRunningInsecureContent: false,
          experimentalFeatures: false,
          webviewTag: false,
          navigateOnDragDrop: false,
        },
      });
      const contents = view.webContents;
      const record: ViewRecord = { view, contents };

      const emit = (event: BrowserHostViewEvent) => {
        try { onEvent(event); } catch { /* renderer delivery must not break navigation */ }
      };
      const blocked = (target: string, reason: 'invalid-url' | 'url-credentials') => {
        emit({ type: 'blocked', url: target, reason });
      };
      const safePageUrl = (target: string): string | undefined => {
        const checked = inspectBrowserHostUrl(target);
        return checked.ok ? checked.url : undefined;
      };
      /** Re-screen every navigation and redirect, not just the initial URL. */
      const guardNavigation = (event: Electron.Event, target: string) => {
        const checked = inspectBrowserHostUrl(target);
        if (checked.ok) return;
        event.preventDefault();
        blocked(target, checked.code);
      };

      contents.setWindowOpenHandler(({ url: target }) => {
        const checked = inspectBrowserHostUrl(target);
        if (!checked.ok) {
          blocked(target, checked.code);
          return { action: 'deny' };
        }
        // Keep the link in the panel, like the <webview> policy does.
        void contents.loadURL(checked.url).catch(() => undefined);
        return { action: 'deny' };
      });
      contents.on('will-navigate', guardNavigation);
      contents.on('will-redirect', guardNavigation);
      contents.on('did-start-loading', () => emit({ type: 'loading', loading: true }));
      contents.on('did-stop-loading', () => {
        const current = safePageUrl(contents.getURL());
        emit({
          type: 'loading',
          loading: false,
          ...(current ? { url: current } : {}),
          canGoBack: contents.canGoBack(),
          canGoForward: contents.canGoForward(),
        });
      });
      const navigated = (_event: Electron.Event, target: string) => {
        // The initial blank document must never overwrite the tab's real URL.
        const current = safePageUrl(target);
        if (!current) return;
        emit({
          type: 'navigated',
          url: current,
          canGoBack: contents.canGoBack(),
          canGoForward: contents.canGoForward(),
        });
      };
      contents.on('did-navigate', navigated);
      contents.on('did-navigate-in-page', navigated);
      contents.on('page-title-updated', (event, title) => {
        event.preventDefault();
        emit({ type: 'title', title: typeof title === 'string' ? title : '' });
      });
      contents.on('did-fail-load', (_event, code, description, validatedUrl, isMainFrame) => {
        if (!isMainFrame || code === -3) return;
        emit({ type: 'failed', code, description: description || `Chromium error ${code}`, url: validatedUrl || contents.getURL() });
      });
      contents.on('found-in-page', (_event, result) => {
        emit({ type: 'find', activeMatchOrdinal: result.activeMatchOrdinal, matches: result.matches });
      });
      contents.setZoomMode('manual');
      contents.on('before-input-event', (event, input) => {
        const owner = ownerWindow(options);
        if (!owner) return;
        if ((input.control || input.meta) && input.key.toLowerCase() === 'f') {
          event.preventDefault();
          owner.webContents.send('browser:find');
          return;
        }
        if (input.type === 'keyDown' && (input.control || input.meta)) {
          const key = input.key.toLowerCase();
          const action = key === '+' || key === '=' || key === 'add' ? 'in'
            : key === '-' || key === '_' || key === 'subtract' ? 'out'
              : key === '0' ? 'reset' : null;
          if (action) {
            event.preventDefault();
            owner.webContents.send('browser:zoom', { webContentsId: contents.id, action });
          }
        }
      });
      contents.on('zoom-changed', (event, direction) => {
        event.preventDefault();
        const owner = ownerWindow(options);
        if (owner) owner.webContents.send('browser:zoom', { webContentsId: contents.id, action: direction === 'in' ? 'in' : 'out' });
      });

      const handle: BrowserHostView = {
        webContentsId: contents.id,
        loadURL: (target: string) => contents.loadURL(target),
        goBack: () => contents.goBack(),
        goForward: () => contents.goForward(),
        reload: () => contents.reload(),
        stop: () => contents.stop(),
        canGoBack: () => contents.canGoBack(),
        canGoForward: () => contents.canGoForward(),
        getURL: () => contents.getURL(),
        setZoomFactor: (factor: number) => contents.setZoomFactor(factor),
        executeJavaScript: (code: string) => contents.executeJavaScript(code),
        capturePage: () => contents.capturePage(),
        findInPage: (query: string, findOptions?: SharedFindOptions) => contents.findInPage(query, findOptions),
        stopFindInPage: (action: BrowserHostFindStopAction) => contents.stopFindInPage(action),
        openDevTools: () => contents.openDevTools({ mode: 'detach' }),
        destroy: () => {
          try { if (!contents.isDestroyed()) contents.close({ waitForBeforeUnload: false }); } catch { /* window already gone */ }
        },
      };
      viewRecords.set(handle, record);
      return handle;
    },
    attachView(handle, bounds) {
      const record = viewRecords.get(handle);
      const win = ownerWindow(options);
      if (!record || !win || record.contents.isDestroyed()) return;
      record.view.setBounds(bounds);
      win.contentView.addChildView(record.view);
    },
    detachView(handle) {
      const record = viewRecords.get(handle);
      const win = ownerWindow(options);
      if (!record || !win) return;
      win.contentView.removeChildView(record.view);
    },
    setViewBounds(handle, bounds) {
      const record = viewRecords.get(handle);
      if (!record || record.contents.isDestroyed()) return;
      record.view.setBounds(bounds);
    },
  };
}

export function createElectronBrowserHost(options: ElectronBrowserHostOptions): BrowserHost {
  const residentLimit = options.residentLimit ?? residentLimitFromEnv();
  return new BrowserHost({
    driver: createElectronDriver(options),
    onEvent: options.onEvent,
    ...(options.maxTabs !== undefined ? { maxTabs: options.maxTabs } : {}),
    ...(residentLimit !== undefined ? { residentLimit } : {}),
  });
}

export interface BrowserHostIpcOptions {
  /** The active host, or null before the main window exists / after it closes. */
  getHost(): BrowserHost | null;
  /** Reject requests from untrusted or non-owner renderers. Must throw on failure. */
  assertTrustedSender(event: IpcMainInvokeEvent): void;
}

/** IPC channel names for the host namespace. Preload mirrors these as literals. */
export const BROWSER_HOST_CHANNELS = {
  create: 'browser-host:create',
  navigate: 'browser-host:navigate',
  back: 'browser-host:back',
  forward: 'browser-host:forward',
  reload: 'browser-host:reload',
  stop: 'browser-host:stop',
  close: 'browser-host:close',
  activate: 'browser-host:activate',
  bounds: 'browser-host:bounds',
  list: 'browser-host:list',
  execute: 'browser-host:execute',
  capture: 'browser-host:capture',
  find: 'browser-host:find',
  stopFind: 'browser-host:stop-find',
  openDevTools: 'browser-host:open-devtools',
  setZoom: 'browser-host:zoom',
} as const;

function asFindOptions(value: unknown): SharedFindOptions {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  const raw = value as Record<string, unknown>;
  return {
    ...(typeof raw.forward === 'boolean' ? { forward: raw.forward } : {}),
    ...(typeof raw.findNext === 'boolean' ? { findNext: raw.findNext } : {}),
    ...(typeof raw.matchCase === 'boolean' ? { matchCase: raw.matchCase } : {}),
  };
}

function asFindStopAction(value: unknown): BrowserHostFindStopAction | null {
  return value === 'clearSelection' || value === 'keepSelection' || value === 'activateSelection' ? value : null;
}

function asCreateInput(value: unknown): BrowserHostCreateInput | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  if (raw.url !== undefined && typeof raw.url !== 'string') return null;
  if (raw.id !== undefined && normalizeBrowserHostTabId(raw.id) === null) return null;
  if (raw.source !== undefined && raw.source !== 'user' && raw.source !== 'agent') return null;
  if (raw.activate !== undefined && typeof raw.activate !== 'boolean') return null;
  return {
    ...(typeof raw.id === 'string' ? { id: raw.id } : {}),
    ...(typeof raw.url === 'string' ? { url: raw.url } : {}),
    source: raw.source === 'agent' ? 'agent' : 'user',
    activate: raw.activate !== false,
  };
}

/**
 * Register the `browser-host:*` invoke channels. One host serves the main window;
 * the sender assertion in electron.ts rejects every other renderer, so a
 * conversation window keeps using the <webview> fallback instead of stealing the
 * main window's child views.
 */
export function registerBrowserHostIpc(options: BrowserHostIpcOptions): () => void {
  const handlers: string[] = [];
  const handle = (channel: string, run: (host: BrowserHost, args: unknown[]) => unknown): void => {
    ipcMain.handle(channel, (event, ...args: unknown[]) => {
      options.assertTrustedSender(event);
      const host = options.getHost();
      if (!host) return failure('host-unavailable', '浏览器宿主尚未就绪。');
      return run(host, args);
    });
    handlers.push(channel);
  };

  handle(BROWSER_HOST_CHANNELS.create, (host, args) => {
    const input = asCreateInput(args[0]);
    return input ? host.create(input) : invalidRequest();
  });
  handle(BROWSER_HOST_CHANNELS.navigate, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    if (!id || typeof args[1] !== 'string') return invalidRequest();
    return host.navigate(id, args[1]);
  });
  for (const [channel, method] of [
    [BROWSER_HOST_CHANNELS.back, 'back'],
    [BROWSER_HOST_CHANNELS.forward, 'forward'],
    [BROWSER_HOST_CHANNELS.reload, 'reload'],
    [BROWSER_HOST_CHANNELS.stop, 'stop'],
    [BROWSER_HOST_CHANNELS.close, 'close'],
    [BROWSER_HOST_CHANNELS.activate, 'activate'],
  ] as const) {
    handle(channel, (host, args) => {
      const id = normalizeBrowserHostTabId(args[0]);
      if (!id) return invalidRequest();
      return host[method](id);
    });
  }
  handle(BROWSER_HOST_CHANNELS.bounds, (host, args) => {
    const bounds = normalizeBrowserHostBounds(args[0]);
    if (!bounds) return invalidRequest();
    host.setBounds(bounds, args[1] !== false);
    return { ok: true } satisfies BrowserHostOkResult;
  });
  handle(BROWSER_HOST_CHANNELS.list, (host) => host.list() satisfies BrowserHostStateResult);
  handle(BROWSER_HOST_CHANNELS.execute, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    if (!id || typeof args[1] !== 'string') return invalidRequest();
    return host.execute(id, args[1]);
  });
  handle(BROWSER_HOST_CHANNELS.capture, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    return id ? host.capture(id) : Promise.resolve(invalidRequest());
  });
  handle(BROWSER_HOST_CHANNELS.find, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    if (!id || typeof args[1] !== 'string') return invalidRequest();
    return host.find(id, args[1], asFindOptions(args[2])) satisfies BrowserHostFindResult;
  });
  handle(BROWSER_HOST_CHANNELS.stopFind, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    const action = asFindStopAction(args[1]);
    if (!id || !action) return invalidRequest();
    return host.stopFind(id, action);
  });
  handle(BROWSER_HOST_CHANNELS.openDevTools, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    return id ? host.openDevTools(id) : invalidRequest();
  });
  handle(BROWSER_HOST_CHANNELS.setZoom, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    if (!id || typeof args[1] !== 'number') return invalidRequest();
    return host.setZoom(id, args[1]);
  });

  return () => {
    for (const channel of handlers) {
      try { ipcMain.removeHandler(channel); } catch { /* already removed */ }
    }
  };
}


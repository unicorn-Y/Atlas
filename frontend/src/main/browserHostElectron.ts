/**
 * Electron adapter for {@link BrowserHost}: owns real WebContentsViews, attaches
 * them to the main window's contentView and exposes the narrow IPC contract.
 *
 * Keeping the constructor/attach/destroy plumbing here (and all tab semantics in
 * `browserHost.ts`) means the lifecycle core runs headless in vitest while the
 * packaged app still uses genuine Chromium views.
 */

import { app, BrowserWindow, dialog, ipcMain, session, WebContentsView } from 'electron';
import type { IpcMainInvokeEvent, WebContents } from 'electron';
import { join } from 'node:path';
import { watch } from 'node:fs';
import type { FSWatcher } from 'node:fs';
import { readFile, stat, writeFile } from 'node:fs/promises';
import {
  BrowserHost,
  inspectBrowserHostUrl,
  normalizeBrowserHostBounds,
  normalizeBrowserHostTabId,
  type BrowserHostDriver,
  type BrowserHostShell,
  type BrowserHostView,
  type BrowserHostViewEvent,
} from './browserHost.js';
import { loadBrowserHostShells, saveBrowserHostShells } from './browserHostRecovery.js';
import type { BrowserTabResidencyLease } from './browserTabResidency.js';
import {
  browserExportFileName,
  exportDataUrlBody,
  inspectExportPayload,
  normalizeBrowserExportFormat,
  sanitizeBrowserExportFileName,
} from './browserPageExport.js';
import {
  BrowserDataManager,
  type BrowserDataSession,
} from './browserHostData.js';
import { BrowserWebmRecorder, type BrowserWebmRecorderWindow } from './browserWebmRecorder.js';
import {
  normalizeCdpSnapshotOptions,
  normalizeCdpViewport,
  type BrowserCdpTarget,
} from './browserCdpBridge.js';
import type {
  BrowserCdpSnapshotOptions,
  BrowserCdpTypeOptions,
  BrowserHostCreateInput,
  BrowserHostEvent,
  BrowserHostFailure,
  BrowserHostFindOptions as SharedFindOptions,
  BrowserHostFindResult,
  BrowserHostFindStopAction,
  BrowserHostOkResult,
  BrowserHostPdfOptions,
  BrowserHostState,
  BrowserHostStateResult,
  BrowserPageExportOptions,
  BrowserPageExportResult,
} from '../shared/ipc.js';

export interface ElectronBrowserHostOptions {
  /** The window whose content area hosts the views; null while the window is gone. */
  getWindow(): BrowserWindow | null;
  /** Persistent browser session (the panel's own partition, separate from the app session). */
  partition: string;
  onEvent(event: BrowserHostEvent): void;
  maxTabs?: number;
  residentLimit?: number;
  /** Override the tab-shell recovery file (tests / portable profiles). */
  recoveryPath?: string;
  /** Cross-window residency lease for this host (one per live window). */
  residency?: BrowserTabResidencyLease;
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

/**
 * Wrap this exact view's `webContents.debugger` in the bridge-facing interface.
 * The wrapper drops Electron's Event argument and keeps the detach listener
 * removable; no other WebContents is ever reachable from the CDP IPC surface.
 */
function asCdpTarget(contents: WebContents): BrowserCdpTarget {
  const debuggerApi = contents.debugger;
  const detachHandlers = new WeakMap<() => void, () => void>();
  return {
    attach: (protocolVersion?: string) => debuggerApi.attach(protocolVersion),
    detach: () => debuggerApi.detach(),
    isAttached: () => debuggerApi.isAttached(),
    sendCommand: (method: string, params?: Record<string, unknown>) => debuggerApi.sendCommand(method, params),
    on: (_event, listener) => {
      const wrapped = () => listener();
      detachHandlers.set(listener, wrapped);
      debuggerApi.on('detach', wrapped);
    },
    off: (_event, listener) => {
      const wrapped = detachHandlers.get(listener);
      if (!wrapped) return;
      detachHandlers.delete(listener);
      debuggerApi.off('detach', wrapped);
    },
  };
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
      contents.on('render-process-gone', (_event, details) => {
        // Rebuild this tab's WebContents in BrowserHost at its last committed URL.
        emit({ type: 'crashed', reason: details.reason || 'unknown', exitCode: details.exitCode });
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
        printToPDF: (pdfOptions?: BrowserHostPdfOptions) => contents.printToPDF({
          landscape: pdfOptions?.landscape === true,
          printBackground: pdfOptions?.printBackground !== false,
          pageSize: pdfOptions?.pageSize ?? 'A4',
        }),
        getWebContents: () => contents,
        findInPage: (query: string, findOptions?: SharedFindOptions) => contents.findInPage(query, findOptions),
        stopFindInPage: (action: BrowserHostFindStopAction) => contents.stopFindInPage(action),
        openDevTools: () => contents.openDevTools({ mode: 'detach' }),
        suspend: () => {
          try {
            contents.setBackgroundThrottling(true);
            record.view.setVisible(false);
          } catch { /* window/view already gone */ }
        },
        resume: () => {
          try {
            record.view.setVisible(true);
            contents.setBackgroundThrottling(false);
          } catch { /* window/view already gone */ }
        },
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
    debugTarget(handle) {
      const record = viewRecords.get(handle);
      if (!record || record.contents.isDestroyed()) return null;
      return asCdpTarget(record.contents);
    },
  };
}

function defaultBrowserHostRecoveryPath(): string | undefined {
  try {
    return join(app.getPath('userData'), 'browser-host-tabs.json');
  } catch {
    return undefined;
  }
}

function shellsFromState(state: BrowserHostState): BrowserHostShell[] {
  return state.tabs
    .filter((tab) => tab.url.startsWith('http:') || tab.url.startsWith('https:'))
    .slice(0, 32)
    .map((tab) => ({
      url: tab.url,
      ...(tab.title ? { title: tab.title } : {}),
      ...(tab.id === state.activeId ? { active: true } : {}),
    }));
}

export function createElectronBrowserHost(options: ElectronBrowserHostOptions): BrowserHost {
  const residentLimit = options.residentLimit ?? residentLimitFromEnv();
  const recoveryPath = options.recoveryPath ?? defaultBrowserHostRecoveryPath();
  const host = new BrowserHost({
    driver: createElectronDriver(options),
    onEvent: options.onEvent,
    ...(options.residency ? { residency: options.residency } : {}),
    ...(recoveryPath ? {
      onPersist: (state: BrowserHostState) => saveBrowserHostShells(recoveryPath, shellsFromState(state)),
    } : {}),
    ...(options.maxTabs !== undefined ? { maxTabs: options.maxTabs } : {}),
    ...(residentLimit !== undefined ? { residentLimit } : {}),
  });
  if (recoveryPath) {
    const shells = loadBrowserHostShells(recoveryPath);
    if (shells.length) host.restoreShells(shells);
  }
  return host;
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
  printPdf: 'browser-host:print-pdf',
  exportPage: 'browser-host:export-page',
  localFileRead: 'browser-host:local-file-read',
  localFileWatch: 'browser-host:local-file-watch',
  localFileUnwatch: 'browser-host:local-file-unwatch',
  dataProfiles: 'browser-host:data-profiles',
  dataImport: 'browser-host:data-import',
  dataClear: 'browser-host:data-clear',
  recordStart: 'browser-host:record-start',
  recordStop: 'browser-host:record-stop',
  recordStatus: 'browser-host:record-status',
  find: 'browser-host:find',
  stopFind: 'browser-host:stop-find',
  openDevTools: 'browser-host:open-devtools',
  setZoom: 'browser-host:zoom',
} as const;

/** IPC channel names for the bounded CDP namespace. Preload mirrors these as literals. */
export const BROWSER_CDP_CHANNELS = {
  attach: 'browser-cdp:attach',
  detach: 'browser-cdp:detach',
  snapshot: 'browser-cdp:snapshot',
  click: 'browser-cdp:click',
  type: 'browser-cdp:type',
  viewport: 'browser-cdp:viewport',
  viewportReset: 'browser-cdp:viewport-reset',
  state: 'browser-cdp:state',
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

const PDF_PAGE_SIZES = new Set(['A4', 'A3', 'Letter', 'Legal']);

function asPdfOptions(value: unknown): BrowserHostPdfOptions {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  const raw = value as Record<string, unknown>;
  return {
    ...(raw.landscape === true ? { landscape: true } : {}),
    ...(typeof raw.printBackground === 'boolean' ? { printBackground: raw.printBackground } : {}),
    ...(typeof raw.pageSize === 'string' && PDF_PAGE_SIZES.has(raw.pageSize)
      ? { pageSize: raw.pageSize as BrowserHostPdfOptions['pageSize'] }
      : {}),
  };
}

function asPageExportOptions(value: unknown): BrowserPageExportOptions | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const format = normalizeBrowserExportFormat(raw.format);
  if (!format) return null;
  if (raw.fileName !== undefined && typeof raw.fileName !== 'string') return null;
  return {
    format,
    ...(typeof raw.fileName === 'string' ? { fileName: raw.fileName.slice(0, 200) } : {}),
  };
}

/**
 * Capture or print the tab, then store it through the native save dialog.
 * `dialog.showSaveDialog` is mocked in tests; production uses the owner window
 * so the dialog is modal to the browser window.
 */
async function exportBrowserPage(
  host: BrowserHost,
  id: string,
  options: BrowserPageExportOptions,
): Promise<BrowserPageExportResult> {
  const tab = host.state().tabs.find((candidate) => candidate.id === id);
  const captured = options.format === 'png'
    ? await host.capture(id)
    : await host.printPdf(id);
  if (!captured.ok) return captured;
  const base64 = options.format === 'png'
    ? exportDataUrlBody((captured as { dataUrl: string }).dataUrl)
    : (captured as { dataBase64: string }).dataBase64;
  const inspected = inspectExportPayload(base64, options.format);
  if (!inspected) return failure('export-failed', '页面导出内容为空或超出大小限制。');
  const defaultName = sanitizeBrowserExportFileName(options.fileName, options.format)
    ?? browserExportFileName(tab?.url ?? '', options.format);
  const dialogOptions = {
    title: options.format === 'png' ? '导出页面截图' : '导出页面 PDF',
    defaultPath: join(app.getPath('downloads'), defaultName),
    filters: options.format === 'png'
      ? [{ name: 'PNG image', extensions: ['png'] }]
      : [{ name: 'PDF document', extensions: ['pdf'] }],
  };
  const choice = await dialog.showSaveDialog(dialogOptions);
  if (choice.canceled || !choice.filePath) return { ok: true, canceled: true };
  const target = choice.filePath.toLowerCase().endsWith(`.${options.format}`)
    ? choice.filePath
    : `${choice.filePath}.${options.format}`;
  try {
    await writeFile(target, Buffer.from(base64, 'base64'));
  } catch (error) {
    return failure('export-failed', error instanceof Error ? error.message : String(error));
  }
  return { ok: true, canceled: false, path: target, format: options.format, bytes: inspected.bytes };
}

/** Must match the partition BrowserPanel passes to `<webview>` and electron.ts uses. */
const BROWSER_PARTITION = 'persist:atlas-browser';

function asProfileSelection(value: unknown): { browser: string; profile: string } | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  if (raw.browser !== 'chrome' && raw.browser !== 'edge') return null;
  if (typeof raw.profile !== 'string' || !/^(Default|Profile \d{1,2})$/.test(raw.profile)) return null;
  return { browser: raw.browser, profile: raw.profile };
}

function browserDataManager(): BrowserDataManager {
  return new BrowserDataManager({
    // Electron's Session structurally satisfies BrowserDataSession.
    session: session.fromPartition(BROWSER_PARTITION) as unknown as BrowserDataSession,
    homeDir: app.getPath('home'),
  });
}

let sharedWebmRecorder: BrowserWebmRecorder | null = null;

interface RecorderWindowAdapter extends BrowserWebmRecorderWindow {
  window: BrowserWindow;
}

function browserWebmRecorderInstance(): BrowserWebmRecorder {
  if (sharedWebmRecorder) return sharedWebmRecorder;
  const windows = new WeakMap<BrowserWebmRecorderWindow, BrowserWindow>();
  sharedWebmRecorder = new BrowserWebmRecorder({
    createWindow: () => {
      const window = new BrowserWindow({
        show: false,
        width: 480,
        height: 320,
        webPreferences: {
          partition: `persist:atlas-recorder-${Date.now()}`,
          sandbox: true,
          contextIsolation: true,
          nodeIntegration: false,
          webviewTag: false,
        },
      });
      const adapter: RecorderWindowAdapter = {
        window,
        loadURL: (url: string) => window.loadURL(url),
        executeJavaScript: <T = unknown>(code: string) => window.webContents.executeJavaScript(code) as Promise<T>,
        destroy: () => { if (!window.isDestroyed()) window.destroy(); },
        isDestroyed: () => window.isDestroyed(),
      };
      windows.set(adapter, window);
      return adapter;
    },
    grantDisplayMedia: (source, recorderWindow) => {
      const window = windows.get(recorderWindow);
      if (!window) throw new Error('Recorder window is gone');
      // Grant exactly the tab's WebContents (main frame); never a system picker.
      window.webContents.session.setDisplayMediaRequestHandler((_request, callback) => {
        const contents = source as WebContents;
        callback({ video: contents.mainFrame });
      }, { useSystemPicker: false });
    },
    clearDisplayMedia: (recorderWindow) => {
      const window = windows.get(recorderWindow);
      try { window?.webContents.session.setDisplayMediaRequestHandler(null); } catch { /* session gone */ }
    },
  });
  return sharedWebmRecorder;
}

// One fs.watch per renderer/root file; bounded so a malicious renderer cannot
// exhaust file handles.  Events are forwarded to the renderer that registered.
const localFileWatchers = new Map<number, Map<string, FSWatcher>>();
const MAX_LOCAL_FILE_WATCHERS = 200;
const MAX_LOCAL_FILE_BYTES = 32 * 1024 * 1024;

function normalizeLocalFilePath(value: unknown): string | null {
  if (typeof value !== 'string' || !value || value.length > 4096) return null;
  // Absolute Windows drive or POSIX path only; the renderer never gets a
  // relative-path resolver here.
  if (!/^(?:[A-Za-z]:[\\/]|\/)/.test(value)) return null;
  if (value.includes('\u0000')) return null;
  return value;
}

function disposeLocalFileWatchers(): void {
  for (const perRenderer of localFileWatchers.values()) {
    for (const watcher of perRenderer.values()) {
      try { watcher.close(); } catch { /* already closed */ }
    }
  }
  localFileWatchers.clear();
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
  handle(BROWSER_HOST_CHANNELS.printPdf, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    if (!id) return Promise.resolve(invalidRequest());
    return host.printPdf(id, asPdfOptions(args[1]));
  });
  handle(BROWSER_HOST_CHANNELS.exportPage, async (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    const exportOptions = asPageExportOptions(args[1]);
    if (!id || !exportOptions) return invalidRequest();
    return exportBrowserPage(host, id, exportOptions);
  });
  handle(BROWSER_HOST_CHANNELS.dataProfiles, () => {
    const manager = browserDataManager();
    return { ok: true, profiles: manager.listProfiles() };
  });
  handle(BROWSER_HOST_CHANNELS.dataImport, async (_host, args) => {
    const requested = asProfileSelection(args[0]);
    if (!requested) return invalidRequest();
    const manager = browserDataManager();
    const profile = manager.listProfiles().find((item) =>
      item.browser === requested.browser && item.profile === requested.profile);
    if (!profile) return failure('invalid-request', '找不到所选 Chrome/Edge 配置文件。');
    return manager.importProfile(profile);
  });
  handle(BROWSER_HOST_CHANNELS.dataClear, async (_host, args) => {
    return browserDataManager().clear(args[0]);
  });
  handle(BROWSER_HOST_CHANNELS.recordStart, async (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    if (!id) return invalidRequest();
    const source = host.recordingSource(id);
    if (!source) return failure('not-resident', '浏览器标签当前没有活动视图，无法录制。');
    const recorder = browserWebmRecorderInstance();
    return recorder.start(source, args[1]);
  });
  handle(BROWSER_HOST_CHANNELS.recordStop, () => browserWebmRecorderInstance().stop());
  handle(BROWSER_HOST_CHANNELS.recordStatus, () => browserWebmRecorderInstance().state());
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

  // Local HTML preview helpers: read the source file and watch it on disk.
  const localChannels: string[] = [];
  ipcMain.handle(BROWSER_HOST_CHANNELS.localFileRead, async (event, rawPath: unknown) => {
    options.assertTrustedSender(event);
    const path = normalizeLocalFilePath(rawPath);
    if (!path) return invalidRequest();
    try {
      const info = await stat(path);
      if (!info.isFile()) return failure('invalid-request', '只能读取本地文件。');
      if (info.size > MAX_LOCAL_FILE_BYTES) return failure('invalid-request', '本地文件超出预览大小限制。');
      return { ok: true, dataBase64: (await readFile(path)).toString('base64'), bytes: info.size };
    } catch (error) {
      return failure('internal', error instanceof Error ? error.message : String(error));
    }
  });
  localChannels.push(BROWSER_HOST_CHANNELS.localFileRead);
  ipcMain.handle(BROWSER_HOST_CHANNELS.localFileWatch, (event, rawPath: unknown) => {
    options.assertTrustedSender(event);
    const path = normalizeLocalFilePath(rawPath);
    if (!path) return failure('invalid-request', '无效的本地文件路径。');
    const rendererId = event.sender.id;
    const perRenderer = localFileWatchers.get(rendererId) ?? new Map<string, FSWatcher>();
    if (!perRenderer.has(path) && perRenderer.size >= MAX_LOCAL_FILE_WATCHERS) {
      return failure('invalid-request', '本地文件监听数量已达上限。');
    }
    if (perRenderer.has(path)) return { ok: true, watching: true };
    try {
      const watcher = watch(path, { persistent: false }, (eventType) => {
        if (event.sender.isDestroyed()) return;
        event.sender.send('browser:local-file-change', { path, eventType });
      });
      watcher.on('error', () => { /* deleted files surface as a final change */ });
      perRenderer.set(path, watcher);
      localFileWatchers.set(rendererId, perRenderer);
      return { ok: true, watching: true };
    } catch (error) {
      return failure('internal', error instanceof Error ? error.message : String(error));
    }
  });
  localChannels.push(BROWSER_HOST_CHANNELS.localFileWatch);
  ipcMain.handle(BROWSER_HOST_CHANNELS.localFileUnwatch, (event, rawPath: unknown) => {
    options.assertTrustedSender(event);
    const path = normalizeLocalFilePath(rawPath);
    if (!path) return invalidRequest();
    const perRenderer = localFileWatchers.get(event.sender.id);
    const watcher = perRenderer?.get(path);
    if (watcher) {
      try { watcher.close(); } catch { /* already closed */ }
      perRenderer!.delete(path);
    }
    return { ok: true, watching: false };
  });
  localChannels.push(BROWSER_HOST_CHANNELS.localFileUnwatch);

  return () => {
    for (const channel of handlers) {
      try { ipcMain.removeHandler(channel); } catch { /* already removed */ }
    }
    for (const channel of localChannels) {
      try { ipcMain.removeHandler(channel); } catch { /* already removed */ }
    }
    disposeLocalFileWatchers();
  };
}

function asCdpSnapshotOptions(value: unknown): BrowserCdpSnapshotOptions | null {
  if (value === undefined || value === null) return {};
  if (typeof value !== 'object' || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  if (raw.maxNodes !== undefined && (typeof raw.maxNodes !== 'number' || !Number.isFinite(raw.maxNodes))) return null;
  if (raw.includeHidden !== undefined && typeof raw.includeHidden !== 'boolean') return null;
  return normalizeCdpSnapshotOptions(raw);
}

function asCdpTypeOptions(value: unknown): BrowserCdpTypeOptions | null {
  if (value === undefined || value === null) return {};
  if (typeof value !== 'object' || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  if (raw.submit !== undefined && typeof raw.submit !== 'boolean') return null;
  return raw.submit === true ? { submit: true } : {};
}

/**
 * Register the bounded `browser-cdp:*` invoke channels. The sender assertion is
 * the same main-window-only gate as the host itself: conversation windows and
 * auxiliary surfaces cannot attach a debugger to the embedded browser.
 */
export function registerBrowserCdpIpc(options: BrowserHostIpcOptions): () => void {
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

  handle(BROWSER_CDP_CHANNELS.attach, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    return id ? host.cdpAttach(id) : invalidRequest();
  });
  handle(BROWSER_CDP_CHANNELS.detach, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    return id ? host.cdpDetach(id) : invalidRequest();
  });
  handle(BROWSER_CDP_CHANNELS.snapshot, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    const snapshotOptions = asCdpSnapshotOptions(args[1]);
    if (!id || !snapshotOptions) return invalidRequest();
    return host.cdpSnapshot(id, snapshotOptions);
  });
  handle(BROWSER_CDP_CHANNELS.click, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    if (!id || typeof args[1] !== 'string') return invalidRequest();
    return host.cdpClick(id, args[1]);
  });
  handle(BROWSER_CDP_CHANNELS.type, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    const typeOptions = asCdpTypeOptions(args[3]);
    if (!id || typeof args[1] !== 'string' || typeof args[2] !== 'string' || !typeOptions) return invalidRequest();
    return host.cdpType(id, args[1], args[2], typeOptions);
  });
  handle(BROWSER_CDP_CHANNELS.viewport, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    if (!id || typeof args[1] !== 'number' || typeof args[2] !== 'number') return invalidRequest();
    if (!normalizeCdpViewport(args[1], args[2])) return failure('invalid-viewport', '视口尺寸超出允许范围。');
    return host.cdpSetViewport(id, args[1], args[2]);
  });
  handle(BROWSER_CDP_CHANNELS.viewportReset, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    return id ? host.cdpResetViewport(id) : invalidRequest();
  });
  handle(BROWSER_CDP_CHANNELS.state, (host, args) => {
    const id = normalizeBrowserHostTabId(args[0]);
    return id ? host.cdpState(id) : invalidRequest();
  });

  return () => {
    for (const channel of handlers) {
      try { ipcMain.removeHandler(channel); } catch { /* already removed */ }
    }
  };
}


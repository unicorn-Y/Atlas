/**
 * Independent Resource Manager window.
 *
 * The same renderer bundle opens with `?sheet=resources`, so App starts on the
 * settings parent "资源管理器" pane. One window only: reopening restores and
 * focuses the existing one; closing clears the singleton so it can be opened
 * again.
 */

import { BrowserWindow } from 'electron';

export const RESOURCE_MANAGER_WINDOW_WIDTH = 980;
export const RESOURCE_MANAGER_WINDOW_HEIGHT = 680;

export interface ResourceManagerWindowOptions {
  /** Vite dev server URL; when absent the packaged renderer file is loaded. */
  devServerUrl?: string | undefined;
  /** Absolute path to dist/index.html in packaged/source runs. */
  rendererFile: string;
  /** Absolute path to the preload bundle. */
  preloadPath: string;
  /** Attach the app's navigation/token guards before the first load. */
  onCreated?: (window: BrowserWindow) => void;
}

let resourceManagerWindow: BrowserWindow | null = null;
let resourceManagerDisposed = false;

/** Load target shared by both dev and packaged paths (`?sheet=resources`). */
function loadResourceManager(win: BrowserWindow, options: ResourceManagerWindowOptions): void {
  if (options.devServerUrl) {
    try {
      const target = new URL(options.devServerUrl);
      target.searchParams.set('sheet', 'resources');
      void win.loadURL(target.href).catch(() => undefined);
      return;
    } catch {
      // Fall through to the packaged file when the dev URL is malformed.
    }
  }
  void win.loadFile(options.rendererFile, { query: { sheet: 'resources' } }).catch(() => undefined);
}

/**
 * Open (or focus) the singleton Resource Manager window. Returns the window, or
 * null when creation failed or the process is shutting down.
 */
export function openResourceManagerWindow(options: ResourceManagerWindowOptions): BrowserWindow | null {
  if (resourceManagerDisposed) return null;
  const existing = resourceManagerWindow;
  if (existing && !existing.isDestroyed()) {
    if (existing.isMinimized()) existing.restore();
    existing.show();
    existing.focus();
    return existing;
  }
  let win: BrowserWindow;
  try {
    win = new BrowserWindow({
      width: RESOURCE_MANAGER_WINDOW_WIDTH,
      height: RESOURCE_MANAGER_WINDOW_HEIGHT,
      minWidth: 720,
      minHeight: 480,
      show: false,
      title: 'Atlas 资源管理器',
      backgroundColor: '#faf9f6',
      autoHideMenuBar: true,
      webPreferences: {
        preload: options.preloadPath,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
  } catch {
    return null;
  }
  resourceManagerWindow = win;
  options.onCreated?.(win);
  win.on('closed', () => {
    // Identity check: an older window's close must not clear a newer singleton.
    if (resourceManagerWindow === win) resourceManagerWindow = null;
  });
  win.once('ready-to-show', () => {
    if (win.isDestroyed()) return;
    win.show();
    win.focus();
  });
  loadResourceManager(win, options);
  return win;
}

/** Destroy the singleton (app quit). Later open calls are ignored. */
export function disposeResourceManagerWindow(): void {
  resourceManagerDisposed = true;
  const win = resourceManagerWindow;
  resourceManagerWindow = null;
  if (win && !win.isDestroyed()) win.destroy();
}
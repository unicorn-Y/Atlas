/**
 * Cross-window CUA (computer use) step overlay.
 *
 * Atlas' renderer already has `ComputerEdgeBar`, but it lives inside an Atlas
 * window. While CUA drives another application, the user is looking at that
 * application, so the current step must be visible above every normal window
 * without stealing focus or covering the input the user/bot is typing into.
 *
 * The overlay is one frameless, transparent, always-on-top, non-focusable,
 * click-through BrowserWindow that loads a single inline `data:text/html`
 * page. The page has no preload, `nodeIntegration: false` and
 * `contextIsolation: true`, so the renderer has no Atlas API at all. All text
 * is normalised to bounded strings in the main process and written with
 * `textContent` (never `innerHTML`), and the initial HTML is escaped.
 */

import { BrowserWindow, screen } from 'electron';
import type { CuaOverlayContent, CuaOverlayStatus } from '../shared/ipc.js';

export const CUA_OVERLAY_WIDTH = 360;
export const CUA_OVERLAY_HEIGHT = 72;
export const CUA_OVERLAY_TITLE_LIMIT = 120;
export const CUA_OVERLAY_DETAIL_LIMIT = 300;

const CUA_OVERLAY_DEFAULT_TITLE = '电脑操控';
const CUA_OVERLAY_TOP_MARGIN = 8;

export const CUA_OVERLAY_STATUS_LABELS: Record<CuaOverlayStatus, string> = {
  running: '执行中',
  waiting: '等待确认',
  done: '完成',
  error: '失败',
};

export interface CuaOverlayState {
  title: string;
  detail: string;
  status: CuaOverlayStatus;
}

export interface CuaOverlayWorkArea {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** Accepted wire values for `status`; anything else degrades to `running`. */
export function normalizeCuaOverlayStatus(value: unknown): CuaOverlayStatus {
  if (typeof value !== 'string') return 'running';
  const key = value.trim().toLowerCase();
  if (['waiting', 'pending', 'confirm', 'confirming', 'required', 'needs_approval'].includes(key)) return 'waiting';
  if (['done', 'success', 'succeeded', 'ok', 'complete', 'completed'].includes(key)) return 'done';
  if (['error', 'failed', 'failure', 'denied', 'cancelled', 'canceled'].includes(key)) return 'error';
  return 'running';
}

/**
 * Bound one text field: drop control characters, collapse whitespace, then cap
 * code points (not UTF-16 units) so an emoji is never split in half.
 */
export function capCuaOverlayText(value: unknown, limit: number): string {
  if (typeof value !== 'string') return '';
  const cleaned = value
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, ' ')
    .replace(/[\s\u00a0]+/g, ' ')
    .trim();
  const characters = Array.from(cleaned);
  return characters.length > limit ? characters.slice(0, limit).join('') : cleaned;
}

/** Normalise any IPC payload into the bounded, display-ready overlay state. */
export function normalizeCuaOverlayContent(
  input?: CuaOverlayContent | Record<string, unknown> | null,
): CuaOverlayState {
  const record = input && typeof input === 'object' ? input as Record<string, unknown> : {};
  return {
    title: capCuaOverlayText(record.title, CUA_OVERLAY_TITLE_LIMIT) || CUA_OVERLAY_DEFAULT_TITLE,
    detail: capCuaOverlayText(record.detail, CUA_OVERLAY_DETAIL_LIMIT),
    status: normalizeCuaOverlayStatus(record.status),
  };
}

const HTML_ENTITIES: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
};

/** Escape text that is embedded into the inline HTML document. */
export function escapeCuaOverlayHtml(value: unknown): string {
  return String(value ?? '').replace(/[&<>"']/g, (character) => HTML_ENTITIES[character] ?? character);
}

/**
 * The entire page is inline: no preload, no network, no fonts. Text is rendered
 * through `textContent`; CSP only allows the inline style/script above.
 */
export function buildCuaOverlayHtml(content?: CuaOverlayContent | null): string {
  const state = normalizeCuaOverlayContent(content);
  const title = escapeCuaOverlayHtml(state.title);
  const detail = escapeCuaOverlayHtml(state.detail);
  const statusLabel = escapeCuaOverlayHtml(CUA_OVERLAY_STATUS_LABELS[state.status]);
  return `<!doctype html>
<html lang="zh-CN" data-status="${state.status}">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'">
<style>
  html, body { margin: 0; width: 100%; height: 100%; overflow: hidden; background: transparent; }
  body { box-sizing: border-box; padding: 4px; font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif; }
  .card {
    box-sizing: border-box; display: flex; align-items: center; gap: 10px; width: 100%; height: 100%;
    padding: 6px 12px; color: #f4f6fb; background: rgba(17, 19, 24, 0.92);
    border: 1px solid rgba(255, 255, 255, 0.14); border-radius: 12px;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
  }
  .dot { width: 8px; height: 8px; flex: 0 0 auto; border-radius: 50%; background: #60a5fa; }
  html[data-status="waiting"] .dot { background: #fbbf24; animation: cua-pulse 1.2s ease-in-out infinite; }
  html[data-status="done"] .dot { background: #34d399; }
  html[data-status="error"] .dot { background: #f87171; }
  @keyframes cua-pulse { 50% { opacity: 0.35; } }
  @media (prefers-reduced-motion: reduce) { .dot { animation: none !important; } }
  .body { display: flex; min-width: 0; flex: 1 1 auto; flex-direction: column; gap: 1px; }
  .head { display: flex; align-items: baseline; gap: 8px; min-width: 0; }
  .title { min-width: 0; flex: 1 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13px; font-weight: 600; line-height: 17px; }
  .status { flex: 0 0 auto; font-size: 10.5px; line-height: 14px; color: #aab2c4; }
  html[data-status="waiting"] .status { color: #fbbf24; }
  html[data-status="done"] .status { color: #34d399; }
  html[data-status="error"] .status { color: #f87171; }
  .detail { display: -webkit-box; overflow: hidden; -webkit-box-orient: vertical; -webkit-line-clamp: 2; font-size: 11px; line-height: 14px; color: #aab2c4; word-break: break-word; }
</style>
</head>
<body>
  <div class="card" role="status" aria-live="polite" aria-label="Atlas 电脑操控进度">
    <span class="dot" aria-hidden="true"></span>
    <div class="body">
      <div class="head"><span id="title" class="title">${title}</span><span id="status" class="status">${statusLabel}</span></div>
      <div id="detail" class="detail">${detail}</div>
    </div>
  </div>
<script>
(function () {
  var LABELS = { running: '执行中', waiting: '等待确认', done: '完成', error: '失败' };
  function setText(id, value) {
    var node = document.getElementById(id);
    if (!node) return;
    var text = typeof value === 'string' ? value : '';
    node.textContent = text;
    if (id === 'detail') node.style.display = text ? '-webkit-box' : 'none';
  }
  window.__atlasCuaOverlay = {
    render: function (state) {
      state = state || {};
      var status = Object.prototype.hasOwnProperty.call(LABELS, state.status) ? state.status : 'running';
      document.documentElement.setAttribute('data-status', status);
      setText('title', state.title);
      setText('detail', state.detail);
      setText('status', typeof state.statusLabel === 'string' && state.statusLabel ? state.statusLabel : LABELS[status]);
    }
  };
})();
</script>
</body>
</html>`;
}

/**
 * Build the JS injected into the loaded page. The payload is JSON, never HTML,
 * and `<`, `>`, `&`, U+2028 and U+2029 are escaped so the payload can never
 * break out of the script string (defence in depth for logs/bundles too).
 */
export function buildCuaOverlayRenderScript(content?: CuaOverlayContent | null): string {
  const state = normalizeCuaOverlayContent(content);
  const payload = JSON.stringify({
    title: state.title,
    detail: state.detail,
    status: state.status,
    statusLabel: CUA_OVERLAY_STATUS_LABELS[state.status],
  })
    .replace(/</g, '\\u003c')
    .replace(/>/g, '\\u003e')
    .replace(/&/g, '\\u0026')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029');
  return `window.__atlasCuaOverlay && window.__atlasCuaOverlay.render(${payload});`;
}

/** Top-centre of the given work area (taskbar/dock and menu bar already excluded). */
export function computeCuaOverlayBounds(workArea: CuaOverlayWorkArea): Electron.Rectangle {
  const width = Math.max(1, Math.min(CUA_OVERLAY_WIDTH, Math.floor(workArea.width)));
  const height = Math.max(1, Math.min(CUA_OVERLAY_HEIGHT, Math.floor(workArea.height)));
  return {
    width,
    height,
    x: Math.round(workArea.x + (workArea.width - width) / 2),
    y: Math.round(workArea.y + Math.min(CUA_OVERLAY_TOP_MARGIN, Math.max(0, workArea.height - height))),
  };
}

let overlayWindow: BrowserWindow | null = null;
let overlayContent: CuaOverlayState | null = null;
let overlayVisible = false;
let overlayPageReady = false;
let overlayDisposed = false;
let displayListenersBound = false;

function primaryWorkArea(): CuaOverlayWorkArea {
  try {
    const { workArea } = screen.getPrimaryDisplay();
    if (workArea && Number.isFinite(workArea.width) && workArea.width > 0) {
      return workArea;
    }
  } catch {
    // `screen` is unavailable before app-ready; the overlay is only shown from a
    // live renderer, so this is a defensive fallback.
  }
  return { x: 0, y: 0, width: CUA_OVERLAY_WIDTH, height: CUA_OVERLAY_HEIGHT };
}

function positionOverlay(win: BrowserWindow): void {
  if (win.isDestroyed()) return;
  try {
    win.setBounds(computeCuaOverlayBounds(primaryWorkArea()));
  } catch {
    // A display can disappear between the query and the move; the next display
    // event (or show) positions the window again.
  }
}

function repositionOverlay(): void {
  if (overlayWindow && !overlayWindow.isDestroyed()) positionOverlay(overlayWindow);
}

function bindDisplayListeners(): void {
  if (displayListenersBound) return;
  displayListenersBound = true;
  // Primary display changes on hot-plug, resolution change and "make this my
  // main display"; re-centre on whichever display is primary afterwards.
  screen.on('display-added', repositionOverlay);
  screen.on('display-removed', repositionOverlay);
  screen.on('display-metrics-changed', repositionOverlay);
}

function unbindDisplayListeners(): void {
  if (!displayListenersBound) return;
  displayListenersBound = false;
  try {
    screen.removeListener('display-added', repositionOverlay);
    screen.removeListener('display-removed', repositionOverlay);
    screen.removeListener('display-metrics-changed', repositionOverlay);
  } catch {
    // Listener removal is best-effort during shutdown.
  }
}

function renderOverlayContent(win: BrowserWindow, state: CuaOverlayState): void {
  if (win.isDestroyed()) return;
  // `executeJavaScript` resolves after the page updates its textContent nodes.
  // Failures only mean the page is gone; the next show recreates it.
  void win.webContents.executeJavaScript(buildCuaOverlayRenderScript(state)).catch(() => undefined);
}

function createOverlayWindow(state: CuaOverlayState): BrowserWindow | null {
  const bounds = computeCuaOverlayBounds(primaryWorkArea());
  let win: BrowserWindow;
  try {
    win = new BrowserWindow({
      x: bounds.x,
      y: bounds.y,
      width: bounds.width,
      height: bounds.height,
      show: false,
      frame: false,
      transparent: true,
      backgroundColor: '#00000000',
      resizable: false,
      movable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      alwaysOnTop: true,
      focusable: false,
      hasShadow: false,
      title: 'Atlas 电脑操控',
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        devTools: false,
        spellcheck: false,
        backgroundThrottling: false,
      },
    });
  } catch {
    return null;
  }
  overlayWindow = win;
  overlayPageReady = false;
  bindDisplayListeners();
  // Never interactive: mouse move is forwarded so the application underneath
  // keeps hover state, and clicks land on that application too.
  win.setIgnoreMouseEvents(true, { forward: true });
  win.setAlwaysOnTop(true, 'screen-saver');
  // The overlay is a status surface, not an app page: no navigation, no popups.
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  win.webContents.on('will-navigate', (event) => event.preventDefault());
  win.webContents.on('render-process-gone', () => {
    if (overlayWindow !== win) return;
    overlayWindow = null;
    overlayPageReady = false;
    if (!win.isDestroyed()) win.destroy();
  });
  win.on('closed', () => {
    if (overlayWindow !== win) return;
    overlayWindow = null;
    overlayPageReady = false;
  });
  win.webContents.once('did-finish-load', () => {
    if (overlayWindow !== win || win.isDestroyed()) return;
    overlayPageReady = true;
    positionOverlay(win);
    if (overlayContent) renderOverlayContent(win, overlayContent);
    if (overlayVisible && !win.isVisible()) win.showInactive();
  });
  const dataUrl = `data:text/html;charset=utf-8,${encodeURIComponent(buildCuaOverlayHtml(state))}`;
  void win.loadURL(dataUrl).catch(() => undefined);
  return win;
}

/**
 * Show (or update) the single overlay with the current CUA step. Safe to call
 * on every `computer.step`; repeated calls reuse the window and never focus it.
 */
export function showCuaOverlay(content?: CuaOverlayContent | null): void {
  if (overlayDisposed) return;
  const state = normalizeCuaOverlayContent(content);
  overlayContent = state;
  overlayVisible = true;
  const win = overlayWindow && !overlayWindow.isDestroyed()
    ? overlayWindow
    : createOverlayWindow(state);
  if (!win || win.isDestroyed()) return;
  // Until the inline page finishes loading nothing is painted; the first show
  // waits for did-finish-load so no empty transparent window ever flashes.
  if (!overlayPageReady) return;
  positionOverlay(win);
  renderOverlayContent(win, state);
  if (!win.isVisible()) win.showInactive();
}

/** Hide without destroying the window so the next step appears without reload. */
export function hideCuaOverlay(): void {
  overlayVisible = false;
  overlayContent = null;
  if (overlayWindow && !overlayWindow.isDestroyed()) overlayWindow.hide();
}

/** Tear down the singleton. Called on app quit / main-window close. */
export function disposeCuaOverlay(): void {
  overlayDisposed = true;
  overlayVisible = false;
  overlayContent = null;
  overlayPageReady = false;
  unbindDisplayListeners();
  const win = overlayWindow;
  overlayWindow = null;
  if (win && !win.isDestroyed()) win.destroy();
}
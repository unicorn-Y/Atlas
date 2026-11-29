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

import { BrowserWindow, desktopCapturer, screen } from 'electron';
import type { CuaOverlayContent, CuaOverlayStatus } from '../shared/ipc.js';
import { CuaPipSessionTracker, computeCuaPipBounds, normalizeCuaPipContent, normalizeCuaPipTargetWindow, pickCuaPipCaptureSource, type CuaPipContent } from './cuaOverlayPip.js';
import { CuaFocusRouter, type CuaFocusRequest } from './cuaFocusRouter.js';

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
 * Small always-on-top PiP preview for the active CUA session.  It shares no
 * renderer with the indicator: the thumbnail is a bounded data URL injected as
 * an `img.src`, never HTML.
 */
let cuaPipWindow: BrowserWindow | null = null;
let cuaPipReady = false;
const cuaPipTracker = new CuaPipSessionTracker();
const cuaFocusRouter = new CuaFocusRouter();
let cuaFocusRequest: CuaFocusRequest = {};

// Live PiP frames come from a throttled screen thumbnail while CUA is active.
// The renderer only sends bounded text; it never has to ship image bytes over IPC.
const CUA_PIP_CAPTURE_INTERVAL_MS = 1500;
const CUA_PIP_CAPTURE_SIZE = { width: 320, height: 200 };
const CUA_PIP_SESSION_ID = 'active-cua';
let cuaPipCaptureTimer: ReturnType<typeof setInterval> | null = null;
let cuaPipCaptureBusy = false;
let cuaPipCaptureContent: CuaOverlayContent | null = null;

async function captureCuaPipFrame(): Promise<void> {
  if (cuaPipCaptureBusy || overlayDisposed) return;
  const capturer = desktopCapturer as typeof desktopCapturer | undefined;
  if (!capturer?.getSources) return;
  cuaPipCaptureBusy = true;
  try {
    // Prefer a window source for the app Atlas is driving: the window capture is
    // already cropped to that app. Without a target window, fall back to the
    // primary display exactly like a plain preview.
    const targetWindow = normalizeCuaPipTargetWindow(
      cuaPipTracker.current().targetWindow || cuaPipCaptureContent?.targetWindow,
    );
    const sources = await capturer.getSources({
      types: targetWindow ? ['window', 'screen'] : ['screen'],
      thumbnailSize: CUA_PIP_CAPTURE_SIZE,
    });
    if (overlayDisposed || !cuaPipCaptureContent) return;
    const display = screen.getPrimaryDisplay();
    const source = pickCuaPipCaptureSource(sources, { targetWindow, displayId: display.id });
    const thumbnail = source?.thumbnail?.toDataURL?.() ?? '';
    if (!thumbnail) return;
    updateCuaPip({
      ...cuaPipCaptureContent,
      pip: true,
      sessionId: cuaPipTracker.current().sessionId || CUA_PIP_SESSION_ID,
      ...(targetWindow ? { targetWindow } : {}),
      thumbnail,
    });
  } catch {
    // Capture can fail on a locked session or denied screen permission; the
    // text-only PiP remains useful and the next tick retries.
  } finally {
    cuaPipCaptureBusy = false;
  }
}

function startCuaPipCapture(content: CuaOverlayContent | null): void {
  cuaPipCaptureContent = content;
  if (cuaPipCaptureTimer !== null) return;
  // A step event often carries its own target-window thumbnail; keep it for the
  // first interval instead of immediately replacing it with a screen grab.
  if (!content?.thumbnail) void captureCuaPipFrame();
  cuaPipCaptureTimer = setInterval(() => { void captureCuaPipFrame(); }, CUA_PIP_CAPTURE_INTERVAL_MS);
  if (typeof cuaPipCaptureTimer === 'object' && 'unref' in cuaPipCaptureTimer) {
    (cuaPipCaptureTimer as { unref?: () => void }).unref?.();
  }
}

function stopCuaPipCapture(): void {
  cuaPipCaptureContent = null;
  if (cuaPipCaptureTimer === null) return;
  clearInterval(cuaPipCaptureTimer);
  cuaPipCaptureTimer = null;
}

/** Register the Atlas window lookup used when the PiP/indicator is clicked. */
export function setCuaFocusHandler(handler: (request: CuaFocusRequest) => boolean): void {
  cuaFocusRouter.setFocusCallback(handler);
}

/**
 * Return from the PiP to the owning session. Called on PiP focus (a real user
 * click) and available to the indicator for the same purpose.
 */
export function focusCuaSession(request: CuaFocusRequest = cuaFocusRequest): boolean {
  if (overlayDisposed) return false;
  const result = cuaFocusRouter.route(request);
  if (result.routed) hideCuaPip();
  return result.routed;
}

function buildCuaPipHtml(): string {
  return `<!doctype html><html><head><meta charset="utf-8"><style>
    html,body{margin:0;height:100%;background:#111;color:#f5f5f5;font:12px system-ui;overflow:hidden}
    #frame{position:relative;height:100%;width:100%}
    #thumb{height:100%;width:100%;object-fit:cover;display:none;background:#000}
    #empty{position:absolute;inset:0;display:grid;place-items:center;color:#888}
    #bar{position:absolute;left:0;right:0;bottom:0;padding:6px 8px;background:linear-gradient(transparent,rgba(0,0,0,.8))}
    #title{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    #detail{opacity:.75;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  </style></head><body><div id="frame">
    <img id="thumb" alt=""><div id="empty">电脑操控</div>
    <div id="bar"><div id="title"></div><div id="detail"></div></div>
  </div></body></html>`;
}

function positionCuaPip(win: BrowserWindow): void {
  const bounds = computeCuaPipBounds(screen.getPrimaryDisplay().workArea);
  win.setBounds(bounds);
}

function renderCuaPip(win: BrowserWindow, content: CuaPipContent): void {
  if (win.isDestroyed() || !cuaPipReady) return;
  const payload = JSON.stringify({
    title: content.title, detail: content.detail, status: content.status,
    thumbnail: content.thumbnail,
  });
  void win.webContents.executeJavaScript(`(() => {
    const data = ${payload};
    const thumb = document.getElementById('thumb');
    const empty = document.getElementById('empty');
    document.getElementById('title').textContent = data.title || '';
    document.getElementById('detail').textContent = data.detail || '';
    document.body.dataset.status = data.status;
    if (data.thumbnail) {
      thumb.src = data.thumbnail; thumb.style.display = 'block'; empty.style.display = 'none';
    } else {
      thumb.removeAttribute('src'); thumb.style.display = 'none'; empty.style.display = 'grid';
    }
    return true;
  })()`).catch(() => undefined);
}

function createCuaPipWindow(): BrowserWindow {
  const win = new BrowserWindow({
    width: 320, height: 200, frame: false, resizable: false, show: false,
    skipTaskbar: true, alwaysOnTop: true, focusable: true,
    webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false },
  });
  win.setAlwaysOnTop(true, 'floating');
  // Clicking the preview is an explicit "take me back" gesture; focus is
  // forwarded to the owning Atlas window instead of staying on the PiP.
  win.on('focus', () => { focusCuaSession(); });
  if (typeof (win as unknown as { setVisibleOnAllWorkspaces?: (value: boolean) => void }).setVisibleOnAllWorkspaces === 'function') {
    try { (win as unknown as { setVisibleOnAllWorkspaces: (value: boolean) => void }).setVisibleOnAllWorkspaces(true); } catch { /* platform */ }
  }
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  win.webContents.on('will-navigate', (event) => event.preventDefault());
  win.webContents.once('did-finish-load', () => {
    if (cuaPipWindow !== win || win.isDestroyed()) return;
    cuaPipReady = true;
    const current = cuaPipTracker.current();
    if (current.visible) renderCuaPip(win, current);
  });
  win.on('closed', () => { if (cuaPipWindow === win) { cuaPipWindow = null; cuaPipReady = false; } });
  void win.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(buildCuaPipHtml())}`).catch(() => undefined);
  return win;
}

/** Update the PiP preview from an overlay payload carrying `pip`/thumbnail fields. */
export function updateCuaPip(content?: CuaOverlayContent | null): void {
  if (overlayDisposed) return;
  const raw = (content ?? {}) as CuaOverlayContent & {
    pip?: boolean; thumbnail?: string; sessionId?: string; conversationId?: string;
  };
  if (!raw.pip && !raw.thumbnail && !raw.sessionId && !raw.conversationId && !raw.targetWindow) return;
  if (raw.sessionId || raw.conversationId) {
    cuaFocusRequest = {
      ...(raw.sessionId ? { sessionId: raw.sessionId } : {}),
      ...(raw.conversationId ? { conversationId: raw.conversationId } : {}),
    };
  }
  const next = cuaPipTracker.update(normalizeCuaPipContent(raw));
  if (!next.visible) { hideCuaPip(); return; }
  const win = cuaPipWindow && !cuaPipWindow.isDestroyed() ? cuaPipWindow : createCuaPipWindow();
  if (!win || win.isDestroyed()) return;
  cuaPipWindow = win;
  positionCuaPip(win);
  renderCuaPip(win, next);
  if (!win.isVisible()) win.showInactive();
}

export function hideCuaPip(): void {
  cuaPipTracker.end();
  stopCuaPipCapture();
  if (cuaPipWindow && !cuaPipWindow.isDestroyed()) cuaPipWindow.hide();
}

/** Show (or update) the single overlay with the current CUA step. Safe to call
 * on every `computer.step`; repeated calls reuse the window and never focus it.
 */
export function showCuaOverlay(content?: CuaOverlayContent | null): void {
  if (overlayDisposed) return;
  updateCuaPip(content);
  const state = normalizeCuaOverlayContent(content);
  overlayContent = state;
  overlayVisible = true;
  if (state.status === 'running' || state.status === 'waiting') {
    startCuaPipCapture(content && typeof content === 'object' ? content : null);
  } else {
    stopCuaPipCapture();
  }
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
  stopCuaPipCapture();
  if (overlayWindow && !overlayWindow.isDestroyed()) overlayWindow.hide();
  hideCuaPip();
}

/** Tear down the singleton. Called on app quit / main-window close. */
export function disposeCuaOverlay(): void {
  overlayDisposed = true;
  overlayVisible = false;
  overlayContent = null;
  overlayPageReady = false;
  unbindDisplayListeners();
  stopCuaPipCapture();
  const win = overlayWindow;
  overlayWindow = null;
  if (win && !win.isDestroyed()) win.destroy();
  const pip = cuaPipWindow;
  cuaPipWindow = null;
  cuaPipReady = false;
  cuaPipTracker.end();
  cuaFocusRouter.setFocusCallback(null);
  cuaFocusRequest = {};
  if (pip && !pip.isDestroyed()) pip.destroy();
}
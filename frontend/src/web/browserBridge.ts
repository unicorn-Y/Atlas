/**
 * Browser fallback for the Electron preload bridge.
 *
 * The renderer was written for Electron, but almost every desktop capability is
 * optional at the call site (`window.atlasDesktop?.openPath`).  The only thing
 * the app genuinely needs before it mounts is `apiBaseUrl`; the rest are window
 * chrome and OS integration that a normal browser cannot provide.  This module
 * installs a bridge that is as capable as the browser platform allows:
 *
 * - real browser implementations: external links, fullscreen, clipboard
 *   text/image read (and image write where the Clipboard API allows it),
 *   file pickers, blob downloads, `getDisplayMedia` screenshots/recordings,
 *   Notification API, service worker / manifest;
 * - honest degradations: a local path is copied or downloaded instead of
 *   pretending to launch a system program, and an IDE is handed a URL through
 *   the browser's external-protocol prompt instead of claiming it was started;
 * - explicit, user-visible notices everywhere else, dispatched as
 *   `atlas:web-bridge-notice` so the web entry can toast them;
 * - capability methods that the UI gates on (`selectDirectory`,
 *   `openMessageEditor`, `togglePetOverlay`, ...) are absent when they would
 *   only lie, letting the renderer fall back to prompts or hide the action.
 *
 * `apiBaseUrl` is the page origin: `atlas web` serves the build and the API from
 * the same address, so no cross-origin fetch or token ever reaches the renderer.
 *
 * Server-side capabilities (`/api/web/capabilities`) are fetched once at
 * startup.  Downloads go through `GET /api/web/download`, which only serves
 * files inside the Atlas data root, requires a same-origin confirmation header
 * and enforces a byte limit.  The bridge never sees the API token.
 */

import type {
  AtlasDesktopApi,
  CaptureWindowOption,
  ClipboardImageResult,
  PlatformEditorId,
  RecentScreenshot,
} from '../shared/ipc';

export const WEB_NOTICE_EVENT = 'atlas:web-bridge-notice';
export const WEB_VISIBILITY_EVENT = 'atlas:web-visibility';
export const DRAFT_WORKSPACE_KEY = 'atlas.conversations.draft-workspace';
export const EDITOR_URL_KEY = 'atlas.web.editor-url-template';
export const WEB_CAPABILITIES_ENDPOINT = '/api/web/capabilities';
export const WEB_DOWNLOAD_ENDPOINT = '/api/web/download';
export const WEB_DOWNLOAD_HEADER = 'x-atlas-web-download';
export const WEB_MANIFEST_URL = '/web-manifest.json';
export const SERVICE_WORKER_URL = '/service-worker.js';

/** Server-injected configuration (`/web-config.js`). Never contains the token. */
export interface AtlasWebConfig {
  origin: string;
  workspace: string | null;
  tokenRequired: boolean;
  desktop: false;
  /** Optional IDE URL template, e.g. `vscode://file/{path}`. */
  editorUrlTemplate?: string | null;
}

export interface WebNoticeAction {
  label: string;
  /** Invoked when the user activates the toast button. */
  onClick?: () => void;
  /** Optional link rendered as an anchor (http/https only). */
  href?: string;
}

export interface WebNoticeDetail {
  /** Short capability name shown in the toast, e.g. 打开本机文件. */
  feature: string;
  message: string;
  action?: WebNoticeAction;
  /** Auto-dismiss delay; 0 keeps the toast until the user dismisses it. */
  durationMs?: number;
  variant?: 'info' | 'warning';
}

/** What the browser (plus the Atlas server) can actually do in this session. */
export interface WebCapabilities {
  /** `<input type="file">` works (every mainstream browser). */
  fileInput: boolean;
  /** File System Access API open picker. */
  fileSystemAccess: boolean;
  /** Directory picker exists, though it never exposes an absolute path. */
  directoryPicker: boolean;
  /** File System Access API save picker. */
  saveFilePicker: boolean;
  /** Blob downloads through an anchor element. */
  blobDownload: boolean;
  /** `getDisplayMedia` can capture a screen or window. */
  screenCapture: boolean;
  /** `getDisplayMedia` + `MediaRecorder` can record. */
  screenRecording: boolean;
  notifications: boolean;
  notificationPermission: NotificationPermission | 'unsupported';
  fullscreen: boolean;
  clipboardText: boolean;
  clipboardImage: boolean;
  clipboardImageWrite: boolean;
  serviceWorker: boolean;
  manifest: boolean;
  beforeUnload: boolean;
  visibility: boolean;
  /** A configured editor URL template can be handed to the OS via the browser. */
  externalEditor: boolean;
  /** Page-scoped keyboard shortcuts are available (not OS-global). */
  pageShortcuts: boolean;
  /** The Atlas server exposes the guarded download endpoint. */
  serverDownload: boolean;
  /** Manifest + service worker are both present. */
  pwa: boolean;
}

export interface ServerDownloadCapabilities {
  enabled: boolean;
  maxBytes: number;
  header: string;
}

export interface ServerWebCapabilities {
  kind: 'atlas-web-capabilities';
  version: number;
  desktop: false;
  origin: string;
  workspace: string | null;
  tokenRequired: boolean;
  download: ServerDownloadCapabilities;
  editorUrlTemplate?: string | null;
  pwa?: { manifest: string; serviceWorker: string };
}

export interface BrowserBridgeOptions {
  /** Capabilities already fetched from `/api/web/capabilities`. */
  server?: ServerWebCapabilities | null;
  /** IDE URL template (user override or server-injected). */
  editorUrlTemplate?: string | null;
}

declare global {
  interface Window {
    __ATLAS_WEB__?: AtlasWebConfig;
    atlasDesktop?: AtlasDesktopApi;
    atlasWeb?: AtlasWebExtras;
  }
}

export function readWebConfig(): AtlasWebConfig | undefined {
  if (typeof window === 'undefined') return undefined;
  return window.__ATLAS_WEB__;
}

/** Apply server-side launch options before the store module is imported. */
export function applyWebConfig(config: AtlasWebConfig | undefined): void {
  const workspace = config?.workspace?.trim();
  if (workspace) {
    try {
      localStorage.setItem(DRAFT_WORKSPACE_KEY, workspace);
    } catch {
      // Private-mode storage may be unavailable; the backend remains usable.
    }
  }
  // Server templates are kept in memory (and re-read from capabilities), so a
  // rebuilt server can change them; only a user-entered template is persisted.
}

function notice(feature: string, message: string, extra: Partial<WebNoticeDetail> = {}): string {
  dispatchWebNotice({ feature, message, ...extra });
  return message;
}

export function dispatchWebNotice(detail: WebNoticeDetail): void {
  if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
    window.dispatchEvent(new CustomEvent<WebNoticeDetail>(WEB_NOTICE_EVENT, { detail }));
  }
  // eslint-disable-next-line no-console
  console.warn(`[atlas-web] ${detail.feature}: ${detail.message}`);
}

function unsupported(feature: string, detail?: string): string {
  return notice(
    feature,
    detail ?? `浏览器模式不支持「${feature}」；需要该能力时请使用 Atlas 桌面端。`,
  );
}

// ---------------------------------------------------------------------------
// capability detection
// ---------------------------------------------------------------------------

type FsOpenPicker = (options?: {
  multiple?: boolean;
  excludeAcceptAllOption?: boolean;
  types?: Array<{ description?: string; accept: Record<string, string[]> }>;
}) => Promise<Array<{ getFile(): Promise<File> }>>;

type FsSavePicker = (options?: {
  suggestedName?: string;
  types?: Array<{ description?: string; accept: Record<string, string[]> }>;
}) => Promise<{
  createWritable(): Promise<{ write(data: Blob): Promise<void>; close(): Promise<void> }>;
}>;

type FsDirectoryPicker = (options?: { mode?: 'read' | 'readwrite' }) => Promise<unknown>;

interface FileSystemWindow {
  showOpenFilePicker?: FsOpenPicker;
  showSaveFilePicker?: FsSavePicker;
  showDirectoryPicker?: FsDirectoryPicker;
}

function fsWindow(): FileSystemWindow | undefined {
  if (typeof window === 'undefined') return undefined;
  return window as unknown as FileSystemWindow;
}

export function detectWebCapabilities(
  options: { server?: ServerWebCapabilities | null; editorUrlTemplate?: string | null } = {},
): WebCapabilities {
  const win = typeof window === 'undefined' ? undefined : window;
  const doc = typeof document === 'undefined' ? undefined : document;
  const nav = typeof navigator === 'undefined' ? undefined : navigator;
  const fs = fsWindow();
  const media = nav?.mediaDevices;
  const notificationSupported = typeof Notification !== 'undefined';
  const clipboard = nav?.clipboard as
    | (Clipboard & { read?: () => Promise<unknown[]>; write?: (items: unknown[]) => Promise<void> })
    | undefined;
  const secure = win?.isSecureContext !== false;
  return {
    fileInput: Boolean(doc && typeof doc.createElement === 'function'),
    fileSystemAccess: typeof fs?.showOpenFilePicker === 'function',
    directoryPicker: typeof fs?.showDirectoryPicker === 'function',
    saveFilePicker: typeof fs?.showSaveFilePicker === 'function',
    blobDownload:
      typeof URL !== 'undefined'
      && typeof URL.createObjectURL === 'function'
      && Boolean(doc && typeof doc.createElement === 'function'),
    screenCapture: Boolean(media?.getDisplayMedia) && secure,
    screenRecording: Boolean(media?.getDisplayMedia) && typeof MediaRecorder !== 'undefined' && secure,
    notifications: notificationSupported,
    notificationPermission: notificationSupported ? Notification.permission : 'unsupported',
    fullscreen:
      Boolean(doc?.fullscreenEnabled)
      || typeof doc?.documentElement?.requestFullscreen === 'function',
    clipboardText: Boolean(clipboard?.writeText) && Boolean(clipboard?.readText),
    clipboardImage: Boolean(clipboard?.read),
    clipboardImageWrite: Boolean(clipboard?.write) && typeof ClipboardItem !== 'undefined',
    serviceWorker: Boolean(nav?.serviceWorker) && secure,
    manifest: Boolean(doc?.querySelector?.('link[rel="manifest"]')),
    beforeUnload: Boolean(win && typeof win.addEventListener === 'function'),
    visibility: Boolean(doc?.visibilityState),
    externalEditor: Boolean(options.editorUrlTemplate),
    pageShortcuts: Boolean(win && typeof win.addEventListener === 'function'),
    serverDownload: Boolean(options.server?.download?.enabled),
    pwa: Boolean(nav?.serviceWorker) && Boolean(doc?.querySelector?.('link[rel="manifest"]')) && secure,
  };
}

// ---------------------------------------------------------------------------
// clipboard
// ---------------------------------------------------------------------------

async function copyText(text: string): Promise<boolean> {
  try {
    const clipboard = navigator.clipboard;
    if (!clipboard?.writeText) return false;
    await clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

export const writeClipboardText = copyText;

export async function readClipboardText(): Promise<string | null> {
  try {
    const clipboard = navigator.clipboard;
    if (!clipboard?.readText) return null;
    const value = await clipboard.readText();
    return typeof value === 'string' ? value : null;
  } catch {
    return null;
  }
}

export async function writeClipboardImage(blob: Blob): Promise<boolean> {
  type ImageWriter = { write?: (items: unknown[]) => Promise<void> };
  const writer = (typeof navigator !== 'undefined' ? navigator.clipboard : undefined) as
    | ImageWriter
    | undefined;
  if (!writer?.write || typeof ClipboardItem === 'undefined') return false;
  try {
    await writer.write([new ClipboardItem({ [blob.type || 'image/png']: blob })]);
    return true;
  } catch {
    return false;
  }
}

function blobToDataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ''));
    reader.onerror = () => reject(reader.error ?? new Error('无法读取图片'));
    reader.readAsDataURL(blob);
  });
}

async function imageDimensions(blob: Blob): Promise<{ width: number; height: number }> {
  if (typeof createImageBitmap !== 'function') return { width: 0, height: 0 };
  const bitmap = await createImageBitmap(blob);
  try {
    return { width: bitmap.width, height: bitmap.height };
  } finally {
    bitmap.close();
  }
}

/**
 * Read a clipboard image through the browser Clipboard API.  The permission
 * prompt is user-gesture bound, unlike Electron's main-process read; when the
 * API or permission is missing the result says so instead of failing silently.
 */
async function readClipboardImage(): Promise<ClipboardImageResult> {
  type ClipboardReader = {
    read?: () => Promise<Array<{ types: readonly string[]; getType: (type: string) => Promise<Blob> }>>;
  };
  const reader = (typeof navigator !== 'undefined' ? navigator.clipboard : undefined) as
    | ClipboardReader
    | undefined;
  if (!reader?.read) {
    return { status: 'error', message: '浏览器不支持读取剪贴板图片；请直接在输入框按 Ctrl+V 粘贴。' };
  }
  try {
    const items = await reader.read();
    for (const item of items) {
      const type = item.types.find((candidate) => candidate === 'image/png' || candidate === 'image/jpeg');
      if (!type) continue;
      const blob = await item.getType(type);
      const [dataUrl, size] = await Promise.all([blobToDataUrl(blob), imageDimensions(blob)]);
      return {
        status: 'ok',
        format: type === 'image/png' ? 'png' : 'jpeg',
        width: size.width,
        height: size.height,
        byteLength: blob.size,
        dataUrl,
        resized: false,
      };
    }
    return { status: 'empty' };
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return { status: 'error', message: `浏览器拒绝了剪贴板读取：${message}` };
  }
}

// ---------------------------------------------------------------------------
// notifications
// ---------------------------------------------------------------------------

export function notificationPermission(): NotificationPermission | 'unsupported' {
  return typeof Notification === 'undefined' ? 'unsupported' : Notification.permission;
}

export async function requestNotificationPermission(): Promise<NotificationPermission | 'unsupported'> {
  if (typeof Notification === 'undefined') return 'unsupported';
  if (Notification.permission !== 'default') return Notification.permission;
  try {
    return await Notification.requestPermission();
  } catch {
    return Notification.permission;
  }
}

/**
 * Show a browser notification.  Unlike Electron this cannot wake the OS when
 * the browser is closed; it only works while a browser process is alive.
 */
export function showBrowserNotification(
  title: string,
  body: string,
  options: NotificationOptions = {},
): NotificationPermission | 'unsupported' {
  if (typeof Notification === 'undefined') return 'unsupported';
  if (Notification.permission !== 'granted') return Notification.permission;
  try {
    const notification = new Notification(title, { body, ...options });
    notification.onclick = () => {
      window.focus();
      notification.close();
    };
  } catch {
    // Some mobile browsers only allow service-worker notifications.
  }
  return 'granted';
}

// ---------------------------------------------------------------------------
// file pickers, downloads, server downloads
// ---------------------------------------------------------------------------

export interface PickFilesOptions {
  multiple?: boolean;
  /** `accept` tokens for the `<input type=file>` fallback, e.g. `['image/*', '.pdf']`. */
  accept?: string[];
  description?: string;
}

export function sanitizeFileName(name: string, fallback = 'atlas-download'): string {
  const cleaned = (name || '')
    .replace(/[\u0000-\u001f\u007f]/g, '')
    .replace(/[\\/]/g, '-')
    .replace(/^[-.\s]+/, '')
    .replace(/[-.\s]+$/, '')
    .trim()
    .slice(0, 180);
  return cleaned || fallback;
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException
    ? error.name === 'AbortError'
    : Boolean(error && typeof error === 'object' && (error as { name?: string }).name === 'AbortError');
}

/** Save a blob through an anchor; works in every browser without extra APIs. */
export function downloadBlob(blob: Blob, fileName: string): string {
  const safe = sanitizeFileName(fileName);
  if (typeof document === 'undefined' || typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') {
    return safe;
  }
  let url: string;
  try {
    url = URL.createObjectURL(blob);
  } catch {
    return safe;
  }
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = safe;
  anchor.rel = 'noopener';
  anchor.style.display = 'none';
  let attached = false;
  try {
    document.body.append(anchor);
    attached = true;
    anchor.click();
  } catch {
    // Happy-dom and very old browsers may not implement navigation.
  } finally {
    if (attached) anchor.remove();
    try {
      window.setTimeout(() => URL.revokeObjectURL(url), 0);
    } catch {
      // window-less test environments.
    }
  }
  return safe;
}

export async function saveBlobAs(blob: Blob, suggestedName: string): Promise<string> {
  const picker = fsWindow()?.showSaveFilePicker;
  if (typeof picker !== 'function') return downloadBlob(blob, suggestedName);
  try {
    const handle = await picker({ suggestedName: sanitizeFileName(suggestedName) });
    const writable = await handle.createWritable();
    await writable.write(blob);
    await writable.close();
    return sanitizeFileName(suggestedName);
  } catch (error) {
    if (isAbortError(error)) return '';
    return downloadBlob(blob, suggestedName);
  }
}

/** `<input type=file>` fallback; resolves an empty list when cancelled. */
function pickFilesWithInput(options: PickFilesOptions): Promise<File[]> {
  return new Promise((resolve) => {
    if (typeof document === 'undefined') {
      resolve([]);
      return;
    }
    const input = document.createElement('input');
    input.type = 'file';
    input.multiple = Boolean(options.multiple);
    if (options.accept?.length) input.accept = options.accept.join(',');
    input.style.display = 'none';
    let settled = false;
    const finish = (files: File[]): void => {
      if (settled) return;
      settled = true;
      input.remove();
      window.removeEventListener('focus', onFocus);
      resolve(files);
    };
    const onChange = (): void => finish(Array.from(input.files ?? []));
    const onCancel = (): void => finish([]);
    // Cancelling a native picker fires `cancel` in modern browsers; the focus
    // fallback covers older ones after the dialog closes.
    let focusArmed = false;
    const onFocus = (): void => {
      if (!focusArmed) {
        focusArmed = true;
        return;
      }
      window.setTimeout(() => finish([]), 0);
    };
    input.addEventListener('change', onChange, { once: true });
    input.addEventListener('cancel', onCancel, { once: true });
    window.addEventListener('focus', onFocus);
    document.body.append(input);
    input.click();
  });
}

/** Choose files with File System Access when available, otherwise an input. */
export async function pickFiles(options: PickFilesOptions = {}): Promise<File[]> {
  const picker = fsWindow()?.showOpenFilePicker;
  if (typeof picker !== 'function') return pickFilesWithInput(options);
  try {
    const handles = await picker({
      multiple: Boolean(options.multiple),
      excludeAcceptAllOption: false,
      types: options.accept?.length
        ? [{ description: options.description ?? '文件', accept: { '*/*': options.accept } }]
        : undefined,
    });
    const files: File[] = [];
    for (const handle of handles) files.push(await handle.getFile());
    return files;
  } catch (error) {
    if (isAbortError(error)) return [];
    notice('选择文件', `文件选择器不可用：${error instanceof Error ? error.message : String(error)}`);
    return pickFilesWithInput(options);
  }
}

export interface ServerDownloadResult {
  ok: boolean;
  fileName?: string;
  bytes?: number;
  status?: number;
  message?: string;
}

export function basenameOf(path: string): string {
  const value = path.replace(/\\/g, '/').replace(/\/+$/, '');
  const index = value.lastIndexOf('/');
  return index >= 0 ? value.slice(index + 1) : value;
}

export function parseContentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  const encoded = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header);
  if (encoded?.[1]) {
    try {
      return sanitizeFileName(decodeURIComponent(encoded[1].trim().replace(/^"|"$/g, '')));
    } catch {
      // fall through to the ASCII form.
    }
  }
  const plain = /filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)/i.exec(header);
  const value = plain?.[1] ?? plain?.[2];
  return value ? sanitizeFileName(value.trim()) : null;
}

async function responseErrorDetail(response: Response): Promise<string> {
  try {
    const type = response.headers.get('content-type') ?? '';
    if (type.includes('application/json')) {
      const payload = (await response.json()) as { detail?: unknown; message?: unknown };
      const detail = payload.detail ?? payload.message;
      if (typeof detail === 'string' && detail.trim()) return detail.trim();
    }
  } catch {
    // A non-JSON error body is still represented by the status text below.
  }
  return '';
}

function downloadErrorMessage(status: number, detail: string): string {
  if (detail) return detail;
  if (status === 401) return 'Atlas Web 会话已失效，请刷新页面并使用启动时打印的地址重新打开。';
  if (status === 403) return '只能下载 Atlas 数据目录内的普通文件。';
  if (status === 404) return '文件不存在，或不在允许下载的数据目录内。';
  if (status === 413) return '文件超过浏览器下载大小上限。';
  return `下载失败（HTTP ${status}）。`;
}

/**
 * Fetch a file through the guarded `/api/web/download` endpoint and hand it to
 * the browser's download UI.  The custom header makes cross-site form/navigation
 * attempts fail: a cross-origin page can neither set it nor pass a CORS preflight.
 */
export async function downloadServerFile(
  apiBaseUrl: string,
  path: string,
  options: { signal?: AbortSignal } = {},
): Promise<ServerDownloadResult> {
  if (typeof fetch !== 'function') {
    return { ok: false, message: '浏览器不支持下载请求。' };
  }
  const base = apiBaseUrl.replace(/\/$/, '');
  const requestUrl = `${base}${WEB_DOWNLOAD_ENDPOINT}?path=${encodeURIComponent(path)}`;
  let response: Response;
  try {
    response = await fetch(requestUrl, {
      method: 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: {
        [WEB_DOWNLOAD_HEADER]: '1',
        accept: 'application/octet-stream',
      },
      signal: options.signal,
    });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return { ok: false, message: `无法连接 Atlas 后端：${message}` };
  }
  if (!response.ok) {
    return {
      ok: false,
      status: response.status,
      message: downloadErrorMessage(response.status, await responseErrorDetail(response)),
    };
  }
  const blob = await response.blob();
  const fileName = parseContentDispositionFilename(response.headers.get('content-disposition'))
    ?? basenameOf(path)
    ?? 'atlas-download';
  const saved = downloadBlob(blob, fileName);
  return { ok: true, fileName: saved, bytes: blob.size };
}

/** Heuristic: only try a server download for path-shaped values, never directories. */
export function looksLikeFilePath(value: string): boolean {
  const trimmed = value.trim();
  if (!trimmed || /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed)) return false;
  const name = basenameOf(trimmed);
  return Boolean(name) && /\.[A-Za-z0-9]{1,12}$/.test(name) && !name.endsWith('.');
}

// ---------------------------------------------------------------------------
// screen capture / recording
// ---------------------------------------------------------------------------

export interface DisplayScreenshot {
  blob: Blob;
  dataUrl: string;
  width: number;
  height: number;
}

function waitForVideoFrame(video: HTMLVideoElement, timeoutMs: number): Promise<void> {
  if (video.videoWidth > 0) return Promise.resolve();
  return new Promise((resolve) => {
    let settled = false;
    const finish = (): void => {
      if (settled) return;
      settled = true;
      video.removeEventListener('loadedmetadata', finish);
      video.removeEventListener('resize', finish);
      window.clearTimeout(timer);
      resolve();
    };
    const timer = window.setTimeout(finish, timeoutMs);
    video.addEventListener('loadedmetadata', finish, { once: true });
    video.addEventListener('resize', finish, { once: true });
  });
}

function canvasToBlob(canvas: HTMLCanvasElement): Promise<Blob> {
  return new Promise((resolve, reject) => {
    if (typeof canvas.toBlob !== 'function') {
      reject(new Error('浏览器不支持画布导出。'));
      return;
    }
    canvas.toBlob((blob) => {
      if (blob) resolve(blob);
      else reject(new Error('无法导出截图。'));
    }, 'image/png');
  });
}

/**
 * Ask the OS for a screen/window through `getDisplayMedia` and capture one PNG
 * frame.  The browser chooser is the only window enumerator a web page gets.
 */
export async function captureDisplayScreenshot(
  options: { frameRate?: number; timeoutMs?: number; video?: MediaTrackConstraints } = {},
): Promise<DisplayScreenshot> {
  const media = typeof navigator === 'undefined' ? undefined : navigator.mediaDevices;
  if (!media?.getDisplayMedia) {
    throw new Error('当前浏览器不支持屏幕截图（缺少 getDisplayMedia）。');
  }
  const stream = await media.getDisplayMedia({
    video: options.video ?? {
      frameRate: { ideal: options.frameRate ?? 1, max: options.frameRate ?? 1 },
    },
    audio: false,
  });
  try {
    const video = document.createElement('video');
    video.muted = true;
    video.playsInline = true;
    video.srcObject = stream;
    try {
      await video.play();
    } catch {
      // Autoplay rejection is not fatal for a muted stream; the frame wait below
      // still resolves once metadata arrives.
    }
    await waitForVideoFrame(video, options.timeoutMs ?? 1500);
    const width = video.videoWidth;
    const height = video.videoHeight;
    if (!width || !height) throw new Error('系统没有提供可截取画面。');
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext('2d');
    if (!context) throw new Error('浏览器无法创建截图画布。');
    context.drawImage(video, 0, 0, width, height);
    const blob = await canvasToBlob(canvas);
    return { blob, dataUrl: await blobToDataUrl(blob), width, height };
  } finally {
    stream.getTracks().forEach((track) => track.stop());
  }
}

export interface ScreenRecordingOptions {
  frameRate?: number;
  videoBitsPerSecond?: number;
  maxDurationMs?: number;
  maxBytes?: number;
  /** Called when the OS or the duration/byte cap stops the recording. */
  onAutoStop?: (blob: Blob) => void;
}

export interface ScreenRecordingHandle {
  readonly mimeType: string;
  readonly state: 'recording' | 'stopped';
  stop(): Promise<Blob | null>;
  cancel(): void;
}

const RECORDING_MIME_CANDIDATES = ['video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm'];

/** Record the screen/window through `getDisplayMedia` + `MediaRecorder`. */
export async function startScreenRecording(
  options: ScreenRecordingOptions = {},
): Promise<ScreenRecordingHandle> {
  const media = typeof navigator === 'undefined' ? undefined : navigator.mediaDevices;
  if (!media?.getDisplayMedia) {
    throw new Error('当前浏览器不支持屏幕录制（缺少 getDisplayMedia）。');
  }
  if (typeof MediaRecorder === 'undefined') {
    throw new Error('当前浏览器不支持 MediaRecorder。');
  }
  const stream = await media.getDisplayMedia({
    video: { frameRate: { ideal: options.frameRate ?? 15, max: options.frameRate ?? 15 } },
    audio: false,
  });
  const mimeType = RECORDING_MIME_CANDIDATES.find((candidate) => MediaRecorder.isTypeSupported(candidate)) ?? '';
  const recorder = new MediaRecorder(stream, {
    ...(mimeType ? { mimeType } : {}),
    videoBitsPerSecond: options.videoBitsPerSecond ?? 2_000_000,
  });
  const maxBytes = options.maxBytes ?? 10 * 1024 * 1024;
  const chunks: Blob[] = [];
  let bytes = 0;
  let stopped = false;
  let cancelled = false;
  let explicitStop = false;
  let blob: Blob | null = null;
  let finishTimer: number | null = null;
  const listeners = new Set<(value: Blob | null) => void>();

  const cleanup = (): void => {
    if (finishTimer !== null) {
      window.clearTimeout(finishTimer);
      finishTimer = null;
    }
    stream.getTracks().forEach((track) => track.stop());
  };

  const finalize = (): void => {
    if (stopped) return;
    stopped = true;
    cleanup();
    if (!cancelled && chunks.length) {
      blob = new Blob(chunks, { type: recorder.mimeType || mimeType || 'video/webm' });
    }
    const value = blob;
    listeners.forEach((resolve) => resolve(value));
    listeners.clear();
    if (!cancelled && !explicitStop && value) options.onAutoStop?.(value);
  };

  const requestStop = (): void => {
    if (recorder.state !== 'inactive') {
      try {
        recorder.stop();
      } catch {
        finalize();
      }
    } else {
      finalize();
    }
  };

  recorder.ondataavailable = (event) => {
    if (!event.data?.size) return;
    bytes += event.data.size;
    chunks.push(event.data);
    if (bytes > maxBytes && recorder.state === 'recording') requestStop();
  };
  recorder.onstop = finalize;
  recorder.onerror = finalize;
  stream.getVideoTracks()[0]?.addEventListener('ended', requestStop, { once: true });
  if (options.maxDurationMs && options.maxDurationMs > 0) {
    finishTimer = window.setTimeout(requestStop, options.maxDurationMs);
  }

  const handle: ScreenRecordingHandle = {
    get mimeType(): string {
      return recorder.mimeType || mimeType || 'video/webm';
    },
    get state(): 'recording' | 'stopped' {
      return stopped ? 'stopped' : 'recording';
    },
    stop: () => {
      if (stopped) return Promise.resolve(blob);
      explicitStop = true;
      return new Promise<Blob | null>((resolve) => {
        listeners.add(resolve);
        requestStop();
      });
    },
    cancel: () => {
      if (stopped) return;
      cancelled = true;
      explicitStop = true;
      chunks.length = 0;
      requestStop();
    },
  };

  recorder.start(1000);
  return handle;
}

// ---------------------------------------------------------------------------
// external editor handoff
// ---------------------------------------------------------------------------

const EDITOR_SCHEMES = new Set([
  'http', 'https',
  'vscode', 'vscode-insiders', 'cursor', 'zed', 'fleet', 'subl',
  'idea', 'pycharm', 'webstorm', 'goland', 'rider', 'clion', 'phpstorm', 'rubymine', 'datagrip',
]);

export const DEFAULT_EDITOR_TEMPLATES: Record<PlatformEditorId, string> = {
  vscode: 'vscode://file/{path}',
  cursor: 'cursor://file/{path}',
  zed: 'zed://file/{path}',
  idea: 'idea://open?file={pathEncoded}',
  pycharm: 'pycharm://open?file={pathEncoded}',
  webstorm: 'webstorm://open?file={pathEncoded}',
  goland: 'goland://open?file={pathEncoded}',
  rider: 'rider://open?file={pathEncoded}',
  clion: 'clion://open?file={pathEncoded}',
  phpstorm: 'phpstorm://open?file={pathEncoded}',
  rubymine: 'rubymine://open?file={pathEncoded}',
  datagrip: 'datagrip://open?file={pathEncoded}',
};

/** Validate a user/server template; returns null when it could run a non-editor scheme. */
export function normalizeEditorUrlTemplate(template: string | null | undefined): string | null {
  const raw = template ?? '';
  if (/[\u0000-\u001f\u007f]/.test(raw)) return null;
  const value = raw.trim();
  if (!value || value.length > 512) return null;
  if (!value.includes('{path}') && !value.includes('{pathEncoded}')) return null;
  const scheme = /^([a-z][a-z0-9+.-]*):\/\//i.exec(value)?.[1]?.toLowerCase();
  if (!scheme || !EDITOR_SCHEMES.has(scheme)) return null;
  return value;
}

export function isAllowedEditorUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    return EDITOR_SCHEMES.has(parsed.protocol.replace(':', '').toLowerCase());
  } catch {
    return false;
  }
}

export function buildEditorUrl(template: string, filePath: string, editor: PlatformEditorId | string): string {
  const normalized = filePath.replace(/\\/g, '/');
  const encodedPath = encodeURI(normalized);
  const encoded = encodeURIComponent(normalized);
  const fileName = encodeURIComponent(basenameOf(normalized));
  return template
    .replaceAll('{pathEncoded}', encoded)
    .replaceAll('{path}', encodedPath)
    .replaceAll('{file}', fileName)
    .replaceAll('{editor}', String(editor));
}

function storedEditorTemplate(): string | null {
  try {
    return normalizeEditorUrlTemplate(localStorage.getItem(EDITOR_URL_KEY));
  } catch {
    return null;
  }
}

function openThroughBrowser(url: string): boolean {
  try {
    window.open(url, '_blank', 'noopener,noreferrer');
    return true;
  } catch {
    return false;
  }
}

/** Resolve a workspace-relative file without dropping the workspace prefix. */
export function joinWorkspacePath(workspacePath: string, filePath: string): string {
  const file = (filePath ?? '').trim();
  if (!file) return workspacePath;
  if (/^(?:[A-Za-z]:[\\/]|\\\\|\/)/.test(file)) return file;
  const base = (workspacePath ?? '').replace(/[\\/]+$/, '');
  if (!base) return file;
  if (file.startsWith(`${base}\\`) || file.startsWith(`${base}/`)) return file;
  return `${base}/${file.replace(/^[\\/]+/, '')}`;
}

// ---------------------------------------------------------------------------
// fullscreen, beforeunload, visibility
// ---------------------------------------------------------------------------

async function setFullScreen(enabled: boolean): Promise<boolean> {
  try {
    if (enabled) {
      if (!document.fullscreenElement && typeof document.documentElement.requestFullscreen === 'function') {
        await document.documentElement.requestFullscreen();
      }
    } else if (document.fullscreenElement && typeof document.exitFullscreen === 'function') {
      await document.exitFullscreen();
    }
    return Boolean(document.fullscreenElement);
  } catch (error) {
    notice('全屏窗口', `浏览器拒绝了全屏切换：${error instanceof Error ? error.message : String(error)}`);
    return Boolean(document.fullscreenElement);
  }
}

function watchFullScreen(callback: (fullScreen: boolean) => void): () => void {
  const handler = (): void => callback(Boolean(document.fullscreenElement));
  document.addEventListener('fullscreenchange', handler);
  return () => document.removeEventListener('fullscreenchange', handler);
}

let unloadGuardMessage: string | null = null;

/** Activate/deactivate the beforeunload confirmation (e.g. while recording). */
export function setUnloadGuard(enabled: boolean, message = 'Atlas 仍有未完成的操作，确定离开页面？'): void {
  unloadGuardMessage = enabled ? message : null;
}

export function isUnloadGuardActive(): boolean {
  return unloadGuardMessage !== null;
}

export function installUnloadGuard(): () => void {
  if (typeof window === 'undefined') return () => undefined;
  const handler = (event: Event): void => {
    if (!unloadGuardMessage) return;
    event.preventDefault();
    // Chrome requires returnValue to be set even though the text is ignored.
    (event as BeforeUnloadEvent).returnValue = unloadGuardMessage;
  };
  window.addEventListener('beforeunload', handler);
  return () => window.removeEventListener('beforeunload', handler);
}

export function installVisibilityTracking(): () => void {
  if (typeof document === 'undefined') return () => undefined;
  const emit = (): void => {
    const state = document.visibilityState ?? 'visible';
    document.documentElement.dataset.atlasVisibility = state;
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent(WEB_VISIBILITY_EVENT, { detail: { state } }));
    }
  };
  document.addEventListener('visibilitychange', emit);
  emit();
  return () => document.removeEventListener('visibilitychange', emit);
}

// ---------------------------------------------------------------------------
// page-scoped shortcuts
// ---------------------------------------------------------------------------

export interface WebShortcutHandlers {
  screenshot?: () => void | Promise<void>;
  toggleRecording?: () => void | Promise<void>;
  toggleFullscreen?: () => void | Promise<void>;
}

function isEditableTarget(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  if (!element || typeof element.tagName !== 'string') return false;
  const tag = element.tagName.toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return true;
  if (element.isContentEditable) return true;
  return typeof element.closest === 'function' && Boolean(element.closest('[contenteditable="true"]'));
}

/**
 * Page-scoped shortcuts.  They only fire while this tab has focus; a browser
 * cannot register an OS-wide hotkey (that stays desktop-only).  Digit combos
 * are used because browsers reserve most Ctrl+Shift+letters (e.g. Ctrl+Shift+R
 * is a hard reload).
 *
 * Ctrl/⌘+Shift+1  screenshot, Ctrl/⌘+Shift+2  toggle recording,
 * Ctrl/⌘+Shift+3  toggle fullscreen.
 */
export function installGlobalShortcuts(
  handlers: WebShortcutHandlers,
  target: Window = window,
): () => void {
  const onKeyDown = (event: KeyboardEvent): void => {
    if (!event.shiftKey || event.altKey) return;
    if (!event.ctrlKey && !event.metaKey) return;
    if (isEditableTarget(event.target)) return;
    const key = event.key;
    if (key === '1' && handlers.screenshot) {
      event.preventDefault();
      void handlers.screenshot();
      return;
    }
    if (key === '2' && handlers.toggleRecording) {
      event.preventDefault();
      void handlers.toggleRecording();
      return;
    }
    if (key === '3' && handlers.toggleFullscreen) {
      event.preventDefault();
      void handlers.toggleFullscreen();
    }
  };
  target.addEventListener('keydown', onKeyDown);
  return () => target.removeEventListener('keydown', onKeyDown);
}

// ---------------------------------------------------------------------------
// service worker / PWA
// ---------------------------------------------------------------------------

interface InstallPromptEvent extends Event {
  prompt(): Promise<void>;
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>;
}

export async function registerWebServiceWorker(): Promise<ServiceWorkerRegistration | null> {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return null;
  if (typeof window !== 'undefined' && window.isSecureContext === false) return null;
  try {
    const registration = await navigator.serviceWorker.register(SERVICE_WORKER_URL, { scope: '/' });
    registration.addEventListener('updatefound', () => {
      const installing = registration.installing;
      if (!installing) return;
      installing.addEventListener('statechange', () => {
        if (installing.state !== 'installed' || !navigator.serviceWorker.controller) return;
        notice('离线壳更新', '新版本已缓存；刷新页面即可使用。', {
          action: {
            label: '刷新更新',
            onClick: () => {
              installing.postMessage({ type: 'SKIP_WAITING' });
              window.location.reload();
            },
          },
          durationMs: 0,
          variant: 'info',
        });
      });
    });
    return registration;
  } catch (error) {
    // Offline support is optional; a failed registration must not break the app.
    // eslint-disable-next-line no-console
    console.warn('[atlas-web] service worker registration failed', error);
    return null;
  }
}

// ---------------------------------------------------------------------------
// bridge runtime
// ---------------------------------------------------------------------------

interface WebBridgeState {
  apiBaseUrl: string;
  server: ServerWebCapabilities | null;
  serverPromise: Promise<ServerWebCapabilities | null> | null;
  editorTemplate: string | null;
  installPrompt: InstallPromptEvent | null;
  serviceWorker: ServiceWorkerRegistration | null;
}

export interface AtlasWebExtras {
  capabilities(): WebCapabilities;
  serverCapabilities(): ServerWebCapabilities | null;
  refreshServerCapabilities(): Promise<ServerWebCapabilities | null>;
  pickFiles: typeof pickFiles;
  saveBlobAs: typeof saveBlobAs;
  downloadBlob: typeof downloadBlob;
  downloadFile(path: string): Promise<ServerDownloadResult>;
  captureScreenshot: typeof captureDisplayScreenshot;
  startRecording: typeof startScreenRecording;
  readClipboardText: typeof readClipboardText;
  writeClipboardText: typeof writeClipboardText;
  writeClipboardImage: typeof writeClipboardImage;
  notificationPermission(): NotificationPermission | 'unsupported';
  requestNotificationPermission: typeof requestNotificationPermission;
  notify: typeof showBrowserNotification;
  toggleFullscreen(enabled?: boolean): Promise<boolean>;
  setBusy(busy: boolean, reason?: string): void;
  editorUrlTemplate(): string | null;
  setEditorUrlTemplate(template: string | null): boolean;
  registerServiceWorker(): Promise<ServiceWorkerRegistration | null>;
  promptInstall(): Promise<'accepted' | 'dismissed' | 'unavailable'>;
  captureInstallPrompt(event: Event): void;
}

export interface WebBridgeRuntime {
  bridge: AtlasDesktopApi;
  extras: AtlasWebExtras;
}

const SCREEN_PICKER_THUMBNAIL = 'data:image/svg+xml;charset=utf-8,'
  + encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 180">'
    + '<rect width="320" height="180" fill="#1b2331"/>'
    + '<rect x="62" y="44" width="196" height="112" rx="8" fill="none" stroke="#d8a660" stroke-width="3"/>'
    + '<path d="M62 76h196M110 156v-20M210 156v-20" stroke="#d8a660" stroke-width="3"/>'
    + '<text x="160" y="112" fill="#f4f4f5" font-family="system-ui,sans-serif" font-size="15" text-anchor="middle">'
    + '选择屏幕或窗口</text></svg>',
  );

function dataUrlToBlob(dataUrl: string): Blob | null {
  const comma = dataUrl.indexOf(',');
  if (comma < 0) return null;
  const meta = dataUrl.slice(0, comma);
  const payload = dataUrl.slice(comma + 1);
  const mime = /data:([^;]+)/i.exec(meta)?.[1] || 'application/octet-stream';
  if (/;base64/i.test(meta)) {
    try {
      const binary = atob(payload);
      const bytes = new Uint8Array(binary.length);
      for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
      return new Blob([bytes], { type: mime });
    } catch {
      return null;
    }
  }
  try {
    return new Blob([decodeURIComponent(payload)], { type: mime });
  } catch {
    return null;
  }
}

function timestampSuffix(): string {
  return new Date().toISOString().replace(/[:.]/g, '-');
}

function createWebRuntime(origin = window.location.origin, options: BrowserBridgeOptions = {}): WebBridgeRuntime {
  const apiBaseUrl = origin.replace(/\/$/, '');
  const state: WebBridgeState = {
    apiBaseUrl,
    server: options.server ?? null,
    serverPromise: null,
    editorTemplate:
      storedEditorTemplate()
      ?? normalizeEditorUrlTemplate(options.editorUrlTemplate ?? options.server?.editorUrlTemplate),
    installPrompt: null,
    serviceWorker: null,
  };

  const ensureEditorTemplate = (editor: PlatformEditorId | string): string | null => {
    const template = state.editorTemplate ?? normalizeEditorUrlTemplate(DEFAULT_EDITOR_TEMPLATES[editor as PlatformEditorId]);
    if (!template) {
      unsupported(
        '在 IDE 中打开',
        '浏览器无法启动本机程序；请设置一个编辑器 URL 模板（例如 vscode://file/{path}）后重试。',
      );
      return null;
    }
    return template;
  };

  const refreshServerCapabilities = async (): Promise<ServerWebCapabilities | null> => {
    if (state.serverPromise) return state.serverPromise;
    if (typeof fetch !== 'function') return null;
    state.serverPromise = (async () => {
      try {
        const response = await fetch(`${apiBaseUrl}${WEB_CAPABILITIES_ENDPOINT}`, {
          method: 'GET',
          credentials: 'same-origin',
          cache: 'no-store',
          headers: { accept: 'application/json' },
        });
        if (!response.ok) return null;
        const payload = (await response.json()) as ServerWebCapabilities;
        if (payload?.kind !== 'atlas-web-capabilities' || payload.desktop !== false) return null;
        state.server = payload;
        if (!storedEditorTemplate() && payload.editorUrlTemplate) {
          state.editorTemplate = normalizeEditorUrlTemplate(payload.editorUrlTemplate);
        }
        return payload;
      } catch {
        return null;
      } finally {
        state.serverPromise = null;
      }
    })();
    return state.serverPromise;
  };

  const bridge: AtlasDesktopApi = {
    platform: 'browser',
    apiBaseUrl,
    minimize: () => {
      unsupported('最小化窗口', '浏览器不允许网页最小化窗口；请使用浏览器自己的最小化按钮。');
    },
    maximize: () => {
      unsupported('最大化窗口', '浏览器不允许网页最大化窗口；可使用 Ctrl/⌘+Shift+3 切换全屏。');
    },
    setWindowFullScreen: setFullScreen,
    onWindowFullScreenChange: watchFullScreen,
    close: () => {
      unsupported('关闭窗口', '浏览器不允许网页关闭自己打开的标签页；请关闭浏览器标签页。');
    },
    getSkillCenterToken: async () => undefined,
    selectDirectory: async (defaultPath?: string) => {
      // Browsers never expose absolute paths. The backend runs on this machine,
      // so a typed path is the only workable degradation (the App's own fallback
      // is the same prompt). File System Access can pick a directory without
      // revealing where it is, which the backend cannot open.
      const typed = window.prompt(
        '浏览器不会向网页暴露目录的绝对路径；请输入本机目录的完整路径',
        defaultPath ?? '',
      );
      const trimmed = typed?.trim();
      return trimmed ? trimmed : null;
    },
    openPath: async (path: string) => {
      const value = String(path ?? '').trim();
      if (!value) {
        return unsupported('打开本机文件', '路径为空。');
      }
      // A normal browser download is the closest real equivalent of handing a
      // file to the OS. Only attempt it for file-shaped paths inside the data
      // root; the server decides the rest.
      if (state.server?.download?.enabled && looksLikeFilePath(value)) {
        const download = await downloadServerFile(apiBaseUrl, value);
        if (download.ok) {
          return notice(
            '打开本机文件',
            `浏览器模式不能启动系统程序；已将文件下载为「${download.fileName}」。`,
          );
        }
        const copied = await copyText(value);
        return notice(
          '打开本机文件',
          `${download.message ?? '无法下载该文件'}；`
          + (copied ? `路径已复制到剪贴板：${value}` : `路径：${value}`),
        );
      }
      const copied = await copyText(value);
      const message = copied
        ? `浏览器模式无法用系统程序打开本机文件；路径已复制到剪贴板：${value}`
        : `浏览器模式无法用系统程序打开本机文件：${value}`;
      return notice('打开本机文件', message);
    },
    saveBugBundle: async (payload: string, fileName = `atlas-bug-bundle-${timestampSuffix()}.txt`) => {
      const saved = downloadBlob(new Blob([payload], { type: 'text/plain;charset=utf-8' }), fileName);
      notice('保存诊断包', `浏览器模式已将诊断包下载为「${saved}」。`);
      return saved;
    },
    saveScreenRecording: async (dataBase64: string, fileName: string) => {
      const blob = dataUrlToBlob(
        dataBase64.startsWith('data:') ? dataBase64 : `data:video/webm;base64,${dataBase64}`,
      );
      if (!blob) {
        notice('保存屏幕录制', '录制数据为空或损坏，浏览器无法保存。', { variant: 'warning' });
        return null;
      }
      const saved = downloadBlob(blob, fileName || `atlas-screen-${timestampSuffix()}.webm`);
      return saved;
    },
    deleteScreenRecording: async (path: string) => {
      notice(
        '删除屏幕录制',
        `浏览器无法删除已下载的文件；请在浏览器的下载列表中移除「${basenameOf(path)}」。`,
      );
      return false;
    },
    openFileInEditor: async (editor: PlatformEditorId, workspacePath: string, filePath: string) => {
      const template = ensureEditorTemplate(editor);
      if (!template) throw new Error('浏览器模式没有可用的编辑器 URL 模板。');
      const fullPath = joinWorkspacePath(workspacePath, filePath);
      const download = state.server?.download?.enabled && looksLikeFilePath(fullPath)
        ? await downloadServerFile(apiBaseUrl, fullPath)
        : { ok: false, message: '当前服务没有启用浏览器下载。' } as ServerDownloadResult;
      const editorUrl = buildEditorUrl(template, fullPath, editor);
      if (!isAllowedEditorUrl(editorUrl)) {
        notice('在 IDE 中打开', '编辑器 URL 模板不允许该协议，已取消。', { variant: 'warning' });
        throw new Error('编辑器 URL 模板不允许该协议。');
      }
      const opened = openThroughBrowser(editorUrl);
      if (!download.ok && !opened) {
        throw new Error('浏览器模式无法打开本机 IDE：文件无法下载，且浏览器拦截了编辑器链接。');
      }
      const downloaded = download.ok ? `文件已下载为「${download.fileName}」；` : '';
      notice(
        '在 IDE 中打开',
        `${downloaded}已请求浏览器把 ${editor} 链接交给本机协议处理器；`
        + '浏览器会弹出外部协议确认，网页无法确认编辑器是否真正收到文件。',
      );
    },
    openWorkspaceInEditor: async (editor: PlatformEditorId, workspacePath: string) => {
      const template = ensureEditorTemplate(editor);
      if (!template) throw new Error('浏览器模式没有可用的编辑器 URL 模板。');
      const editorUrl = buildEditorUrl(template, workspacePath, editor);
      if (!isAllowedEditorUrl(editorUrl)) throw new Error('编辑器 URL 模板不允许该协议。');
      const opened = openThroughBrowser(editorUrl);
      notice(
        '在 IDE 中打开工作区',
        opened
          ? `已请求浏览器把 ${editor} 链接交给本机协议处理器；浏览器会弹出外部协议确认。`
          : '浏览器拦截了编辑器链接；请在地址栏允许打开外部应用后重试。',
      );
    },
    toggleTaskHud: async () => {
      throw new Error('浏览器模式不能显示桌面任务悬浮窗；请使用 Atlas 桌面端。');
    },
    onMaximizeChange: () => () => undefined,
    onBackendStartupProgress: () => () => undefined,
    onBackendLifecycleEvent: () => () => undefined,
    openExternal: async (url: string) => {
      try {
        const parsed = new URL(url);
        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
          unsupported(`打开外部链接（${parsed.protocol}）`);
          return false;
        }
        const opened = window.open(parsed.toString(), '_blank', 'noopener,noreferrer');
        if (!opened) notice('打开外部链接', '浏览器拦截了弹出窗口；请允许此站点打开新标签页。');
        return Boolean(opened);
      } catch {
        notice('打开外部链接', `链接格式无效：${url}`);
        return false;
      }
    },
    readClipboardImage,
    listCaptureWindows: async (): Promise<CaptureWindowOption[]> => {
      if (!detectWebCapabilities().screenCapture) {
        notice(
          '窗口截图',
          '当前浏览器不支持 getDisplayMedia 屏幕截图；请使用桌面端，或直接从系统截图工具粘贴图片。',
          { variant: 'warning' },
        );
        return [];
      }
      return [{
        id: 'browser-display',
        title: '浏览器：选择屏幕或窗口',
        thumbnail: SCREEN_PICKER_THUMBNAIL,
      }];
    },
    captureWindow: async (_sourceId: string, _conversationId: string): Promise<RecentScreenshot> => {
      try {
        const shot = await captureDisplayScreenshot();
        return {
          id: `browser-shot-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
          title: '浏览器截图',
          capturedAt: Date.now(),
          dataUrl: shot.dataUrl,
        };
      } catch (error) {
        throw new Error(`浏览器截图失败：${error instanceof Error ? error.message : String(error)}`);
      }
    },
  };

  const extras: AtlasWebExtras = {
    capabilities: () => detectWebCapabilities({
      server: state.server,
      editorUrlTemplate: state.editorTemplate,
    }),
    serverCapabilities: () => state.server,
    refreshServerCapabilities,
    pickFiles,
    saveBlobAs,
    downloadBlob,
    async downloadFile(path: string) {
      return downloadServerFile(apiBaseUrl, path);
    },
    captureScreenshot: captureDisplayScreenshot,
    startRecording: startScreenRecording,
    readClipboardText,
    writeClipboardText,
    writeClipboardImage,
    notificationPermission,
    requestNotificationPermission,
    notify: showBrowserNotification,
    toggleFullscreen: async (enabled?: boolean) => setFullScreen(
      enabled ?? !document.fullscreenElement,
    ),
    setBusy: (busy: boolean, reason?: string) => setUnloadGuard(
      busy,
      reason ?? 'Atlas 仍有未完成的操作，确定离开页面？',
    ),
    editorUrlTemplate: () => state.editorTemplate,
    setEditorUrlTemplate: (template: string | null) => {
      if (template === null || template.trim() === '') {
        try {
          localStorage.removeItem(EDITOR_URL_KEY);
        } catch {
          // Storage may be unavailable in private mode.
        }
        state.editorTemplate = normalizeEditorUrlTemplate(state.server?.editorUrlTemplate);
        return true;
      }
      const normalized = normalizeEditorUrlTemplate(template);
      if (!normalized) return false;
      try {
        localStorage.setItem(EDITOR_URL_KEY, normalized);
      } catch {
        // The in-memory template still applies for this session.
      }
      state.editorTemplate = normalized;
      return true;
    },
    registerServiceWorker: async () => {
      const registration = await registerWebServiceWorker();
      state.serviceWorker = registration;
      return registration;
    },
    captureInstallPrompt: (event: Event) => {
      event.preventDefault();
      state.installPrompt = event as InstallPromptEvent;
    },
    promptInstall: async () => {
      const prompt = state.installPrompt;
      if (!prompt) return 'unavailable';
      try {
        await prompt.prompt();
        const choice = await prompt.userChoice;
        state.installPrompt = null;
        return choice.outcome;
      } catch {
        state.installPrompt = null;
        return 'unavailable';
      }
    },
  };

  return { bridge, extras };
}

export function createBrowserBridge(
  origin = window.location.origin,
  options: BrowserBridgeOptions = {},
): AtlasDesktopApi {
  return createWebRuntime(origin, options).bridge;
}

/** Create both the desktop-shaped bridge and the browser-only extras. */
export function createWebBridgeRuntime(
  origin = window.location.origin,
  options: BrowserBridgeOptions = {},
): WebBridgeRuntime {
  return createWebRuntime(origin, options);
}

export function installBrowserBridge(
  origin = window.location.origin,
  options: BrowserBridgeOptions = {},
): AtlasDesktopApi | null {
  if (typeof window === 'undefined') return null;
  if (window.atlasDesktop) return window.atlasDesktop;
  const runtime = createWebRuntime(origin, options);
  window.atlasDesktop = runtime.bridge;
  window.atlasWeb = runtime.extras;
  return runtime.bridge;
}

export function getWebExtras(): AtlasWebExtras | null {
  if (typeof window === 'undefined') return null;
  return window.atlasWeb ?? null;
}

// ---------------------------------------------------------------------------
// web runtime install (service worker, shortcuts, notifications, guards)
// ---------------------------------------------------------------------------

export interface WebRuntimeOptions extends BrowserBridgeOptions {
  origin?: string;
  installShortcuts?: boolean;
  unloadGuard?: boolean;
  visibility?: boolean;
  serviceWorker?: boolean;
  notificationPrompt?: boolean;
  fetchCapabilities?: boolean;
}

export interface WebRuntimeHandle {
  extras: AtlasWebExtras;
  dispose(): void;
}

const NOTIFICATION_PROMPT_KEY = 'atlas.web.notification-prompted';
const SHORTCUT_HINT_KEY = 'atlas.web.shortcut-hint';
let activeRuntimeDispose: (() => void) | null = null;

/**
 * Wire the browser-only behaviour that has no desktop bridge method:
 * page-scoped shortcuts, fullscreen/visibility tracking, the beforeunload
 * guard, service-worker registration and one-time notification permission
 * guidance.  Safe to call once from the web entry.
 */
export function installWebRuntime(options: WebRuntimeOptions = {}): WebRuntimeHandle | null {
  if (typeof window === 'undefined') return null;
  installBrowserBridge(options.origin, options);
  const extras = getWebExtras();
  if (!extras) return null;
  activeRuntimeDispose?.();
  const disposers: Array<() => void> = [];
  const notices: number[] = [];

  let recording: ScreenRecordingHandle | null = null;
  let recordingBusy = false;

  const finishRecording = (blob: Blob | null, automatic: boolean): void => {
    recording = null;
    if (recordingBusy) {
      recordingBusy = false;
      extras.setBusy(false);
    }
    if (!blob) return;
    const saved = extras.downloadBlob(blob, `atlas-screen-${timestampSuffix()}.webm`);
    notice(
      '屏幕录制',
      `${automatic ? '录制已自动结束' : '录制已停止'}，视频已下载为「${saved}」。`,
    );
  };

  const toggleRecording = async (): Promise<void> => {
    if (recording) {
      const active = recording;
      recording = null;
      const blob = await active.stop();
      finishRecording(blob, false);
      return;
    }
    try {
      recording = await extras.startRecording({
        maxDurationMs: 5 * 60 * 1000,
        onAutoStop: (blob) => finishRecording(blob, true),
      });
      recordingBusy = true;
      extras.setBusy(true, 'Atlas 正在录屏，确定离开页面？');
      notice('屏幕录制', '开始录制屏幕/窗口；再次按 Ctrl/⌘+Shift+2 停止。仅页面聚焦时有效。');
    } catch (error) {
      recording = null;
      notice(
        '屏幕录制',
        `无法开始录制：${error instanceof Error ? error.message : String(error)}`,
        { variant: 'warning' },
      );
    }
  };

  const shortcutScreenshot = async (): Promise<void> => {
    try {
      const shot = await extras.captureScreenshot();
      const copied = await extras.writeClipboardImage(shot.blob);
      const saved = extras.downloadBlob(shot.blob, `atlas-screenshot-${timestampSuffix()}.png`);
      notice(
        '屏幕截图',
        copied
          ? `截图已复制到剪贴板，并下载为「${saved}」。`
          : `截图已下载为「${saved}」；浏览器不允许写入剪贴板图片。`,
      );
    } catch (error) {
      notice(
        '屏幕截图',
        `截图失败：${error instanceof Error ? error.message : String(error)}`,
        { variant: 'warning' },
      );
    }
  };

  if (options.installShortcuts !== false) {
    disposers.push(installGlobalShortcuts({
      screenshot: () => void shortcutScreenshot(),
      toggleRecording: () => void toggleRecording(),
      toggleFullscreen: () => void extras.toggleFullscreen(),
    }));
    let hinted = false;
    try {
      hinted = sessionStorage.getItem(SHORTCUT_HINT_KEY) === '1';
    } catch {
      hinted = false;
    }
    if (!hinted) {
      notices.push(window.setTimeout(() => {
        try {
          sessionStorage.setItem(SHORTCUT_HINT_KEY, '1');
        } catch {
          // Private mode: the hint appears once per page load.
        }
        notice(
          '浏览器快捷键',
          '仅页面内有效：Ctrl/⌘+Shift+1 截图，+2 录屏，+3 全屏；焦点离开本页后快捷键无效。',
          { durationMs: 12000 },
        );
      }, 4500));
    }
  }
  if (options.unloadGuard !== false) disposers.push(installUnloadGuard());
  if (options.visibility !== false) disposers.push(installVisibilityTracking());

  const onInstallPrompt = (event: Event): void => extras.captureInstallPrompt(event);
  window.addEventListener('beforeinstallprompt', onInstallPrompt);
  disposers.push(() => window.removeEventListener('beforeinstallprompt', onInstallPrompt));

  if (options.serviceWorker !== false) {
    void extras.registerServiceWorker();
  }
  if (options.fetchCapabilities !== false) {
    void extras.refreshServerCapabilities();
  }
  if (options.notificationPrompt !== false) {
    const caps = extras.capabilities();
    let prompted = false;
    try {
      prompted = sessionStorage.getItem(NOTIFICATION_PROMPT_KEY) === '1';
    } catch {
      prompted = false;
    }
    if (caps.notifications && caps.notificationPermission === 'default' && !prompted) {
      notices.push(window.setTimeout(() => {
        try {
          sessionStorage.setItem(NOTIFICATION_PROMPT_KEY, '1');
        } catch {
          // Private mode: the prompt simply appears once per page load.
        }
        notice(
          '浏览器通知',
          '浏览器通知尚未授权。允许后，任务完成时可在后台收到提醒；浏览器关闭后不会送达。',
          {
            action: {
              label: '开启通知',
              onClick: () => {
                void requestNotificationPermission().then((permission) => {
                  if (permission === 'granted') {
                    notice('浏览器通知', '通知已开启。');
                  } else if (permission === 'denied') {
                    notice('浏览器通知', '通知已被拒绝；可在浏览器站点设置中重新允许。', {
                      variant: 'warning',
                    });
                  }
                });
              },
            },
            durationMs: 15000,
          },
        );
      }, 3000));
    }
  }

  const dispose = (): void => {
    notices.forEach((timer) => window.clearTimeout(timer));
    disposers.forEach((fn) => fn());
    if (recording) {
      recording.cancel();
      recording = null;
    }
    if (recordingBusy) {
      recordingBusy = false;
      extras.setBusy(false);
    }
    if (activeRuntimeDispose === dispose) activeRuntimeDispose = null;
  };
  activeRuntimeDispose = dispose;
  return { extras, dispose };
}
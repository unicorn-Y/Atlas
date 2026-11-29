/**
 * Embedded-browser WebM recording.
 *
 * ZCode records the active browser tab with a hidden recorder renderer using
 * `getDisplayMedia` + `MediaRecorder` (VP8/WebM).  Electron's display-media
 * request handler can grant one exact `WebContents` as the video source, so the
 * recorder never shows a system picker and never captures the whole desktop.
 *
 * This module keeps the state machine and the in-page recorder script
 * Electron-free so vitest can exercise the lifecycle.  `BrowserHostElectron`
 * injects the real window/session objects and stores the bytes through the
 * browser video-recording API.
 */

export const BROWSER_WEBM_MAX_DURATION_MS = 90_000;
export const BROWSER_WEBM_MIN_DURATION_MS = 1_000;
export const BROWSER_WEBM_DEFAULT_FPS = 15;
export const BROWSER_WEBM_MAX_BYTES = 256 * 1024 * 1024;

export interface BrowserWebmRecordingSettings {
  durationMs: number;
  fps: number;
  maxWidth: number;
}

/** Clamp caller-provided recording settings into ZCode's 90s / bounded shape. */
export function normalizeBrowserWebmSettings(value: unknown): BrowserWebmRecordingSettings {
  const raw = value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
  const duration = typeof raw.durationMs === 'number' && Number.isFinite(raw.durationMs)
    ? Math.round(raw.durationMs) : BROWSER_WEBM_MAX_DURATION_MS;
  const fps = typeof raw.fps === 'number' && Number.isFinite(raw.fps) ? Math.round(raw.fps) : BROWSER_WEBM_DEFAULT_FPS;
  const maxWidth = typeof raw.maxWidth === 'number' && Number.isFinite(raw.maxWidth)
    ? Math.round(raw.maxWidth) : 1920;
  return {
    durationMs: Math.max(BROWSER_WEBM_MIN_DURATION_MS, Math.min(BROWSER_WEBM_MAX_DURATION_MS, duration)),
    fps: Math.max(1, Math.min(30, fps)),
    maxWidth: Math.max(320, Math.min(3840, maxWidth)),
  };
}

export type BrowserWebmRecordingState = 'idle' | 'recording' | 'stopping' | 'completed' | 'failed' | 'canceled';

export interface BrowserWebmRecordingStatus {
  recordingId: string;
  state: BrowserWebmRecordingState;
  startedAt: number;
  settings: BrowserWebmRecordingSettings;
  bytes: number;
  mimeType: string;
  error: string;
  dataUrl?: string;
}

/**
 * Build the in-page recorder function. It is evaluated with
 * `executeJavaScript`, and returns a promise resolving to the WebM data URL
 * when recording stops (manual or after `durationMs`).
 */
export function buildBrowserWebmRecorderScript(settings: BrowserWebmRecordingSettings): string {
  return `(async () => {
    if (window.__atlasWebmRecording) throw new Error('A browser recording is already active');
    const durationMs = ${settings.durationMs};
    const fps = ${settings.fps};
    const maxWidth = ${settings.maxWidth};
    let stream;
    try {
      stream = await navigator.mediaDevices.getDisplayMedia({
        video: { frameRate: fps, width: { ideal: maxWidth } },
        audio: false,
      });
    } catch (error) {
      throw new Error('display-media-denied: ' + (error && error.message || error));
    }
    const track = stream.getVideoTracks()[0];
    if (!track) { stream.getTracks().forEach((item) => item.stop()); throw new Error('display-media-no-video-track'); }
    const mimeCandidates = ['video/webm;codecs=vp8', 'video/webm'];
    const mimeType = mimeCandidates.find((candidate) => MediaRecorder.isTypeSupported(candidate)) || '';
    if (!mimeType) { stream.getTracks().forEach((item) => item.stop()); throw new Error('webm-not-supported'); }
    const chunks = [];
    const recorder = new MediaRecorder(stream, { mimeType, videoBitsPerSecond: 4_000_000 });
    const finished = new Promise((resolve, reject) => {
      recorder.ondataavailable = (event) => { if (event.data && event.data.size) chunks.push(event.data); };
      recorder.onerror = (event) => reject(event.error || new Error('media-recorder-error'));
      recorder.onstop = async () => {
        try {
          stream.getTracks().forEach((item) => item.stop());
          const blob = new Blob(chunks, { type: 'video/webm' });
          if (!blob.size) throw new Error('webm-empty');
          if (blob.size > ${BROWSER_WEBM_MAX_BYTES}) throw new Error('webm-too-large');
          const buffer = await blob.arrayBuffer();
          let binary = '';
          const bytes = new Uint8Array(buffer);
          const step = 0x8000;
          for (let offset = 0; offset < bytes.length; offset += step) {
            binary += String.fromCharCode.apply(null, bytes.subarray(offset, offset + step));
          }
          resolve({ dataUrl: 'data:video/webm;base64,' + btoa(binary), bytes: blob.size, mimeType: 'video/webm' });
        } catch (error) { reject(error); }
      };
    });
    let timer = 0;
    window.__atlasWebmRecording = {
      stop: () => { try { if (recorder.state !== 'inactive') recorder.stop(); } catch {} },
      cancel: () => { try { if (recorder.state !== 'inactive') recorder.stop(); } catch {}; stream.getTracks().forEach((item) => item.stop()); },
    };
    recorder.start(250);
    timer = setTimeout(() => { try { recorder.stop(); } catch {} }, durationMs);
    try {
      return await finished;
    } finally {
      clearTimeout(timer);
      delete window.__atlasWebmRecording;
    }
  })()`;
}

export const BROWSER_WEBM_STOP_SCRIPT = `(() => { window.__atlasWebmRecording?.stop(); return true; })()`;
export const BROWSER_WEBM_CANCEL_SCRIPT = `(() => { window.__atlasWebmRecording?.cancel(); return true; })()`;

export interface BrowserWebmRecorderWindow {
  loadURL(url: string): Promise<void>;
  executeJavaScript<T = unknown>(code: string): Promise<T>;
  destroy(): void;
  isDestroyed(): boolean;
}

export interface BrowserWebmRecorderDeps {
  createWindow(): BrowserWebmRecorderWindow;
  /** Grant `sourceContents` as the display-media video source for this window. */
  grantDisplayMedia(sourceContents: unknown, window: BrowserWebmRecorderWindow): void;
  clearDisplayMedia(window: BrowserWebmRecorderWindow): void;
  now?: () => number;
  nextId?: () => string;
}

export interface BrowserWebmRecorderStartResult {
  ok: boolean;
  recordingId?: string;
  state?: BrowserWebmRecordingState;
  error?: string;
}

export interface BrowserWebmRecorderStopResult {
  ok: boolean;
  recordingId?: string;
  dataUrl?: string;
  bytes?: number;
  mimeType?: string;
  error?: string;
}

/** Lifecycle core for one browser-tab WebM capture at a time. */
export class BrowserWebmRecorder {
  private readonly deps: BrowserWebmRecorderDeps;
  private readonly now: () => number;
  private readonly nextId: () => string;
  private window: BrowserWebmRecorderWindow | null = null;
  private status: BrowserWebmRecordingStatus;
  private pending: Promise<{ dataUrl: string; bytes: number; mimeType: string }> | null = null;

  constructor(deps: BrowserWebmRecorderDeps) {
    this.deps = deps;
    this.now = deps.now ?? Date.now;
    this.nextId = deps.nextId ?? (() => `webm-${Math.random().toString(36).slice(2, 10)}`);
    this.status = {
      recordingId: '', state: 'idle', startedAt: 0,
      settings: normalizeBrowserWebmSettings(null), bytes: 0, mimeType: 'video/webm', error: '',
    };
  }

  state(): BrowserWebmRecordingStatus {
    return { ...this.status };
  }

  async start(sourceContents: unknown, request?: unknown): Promise<BrowserWebmRecorderStartResult> {
    if (this.status.state === 'recording') {
      return { ok: false, error: 'A browser recording is already active.', recordingId: this.status.recordingId };
    }
    const settings = normalizeBrowserWebmSettings(request);
    const recordingId = this.nextId();
    this.status = { recordingId, state: 'recording', startedAt: this.now(), settings,
      bytes: 0, mimeType: 'video/webm', error: '' };
    const win = this.deps.createWindow();
    this.window = win;
    try {
      this.deps.grantDisplayMedia(sourceContents, win);
      await win.loadURL('about:blank');
      const promise = win.executeJavaScript<{ dataUrl?: string; bytes?: number; mimeType?: string }>(
        buildBrowserWebmRecorderScript(settings),
      );
      this.pending = promise.then((result) => {
        if (!result || typeof result.dataUrl !== 'string' || !result.dataUrl.startsWith('data:video/webm')) {
          throw new Error('Recorder returned no WebM payload');
        }
        if (!Number.isFinite(result.bytes) || (result.bytes ?? 0) <= 0) throw new Error('Recorder returned an empty WebM');
        if ((result.bytes ?? 0) > BROWSER_WEBM_MAX_BYTES) throw new Error('Recording exceeds the size limit');
        return { dataUrl: result.dataUrl, bytes: result.bytes as number, mimeType: result.mimeType || 'video/webm' };
      });
      // Auto-completion updates status without requiring an explicit stop().
      void this.pending.then((result) => {
        if (this.status.state === 'recording' || this.status.state === 'stopping') {
          this.status = { ...this.status, state: 'completed', bytes: result.bytes,
            dataUrl: result.dataUrl, mimeType: result.mimeType };
        }
      }).catch((error: unknown) => {
        if (this.status.state === 'recording' || this.status.state === 'stopping') {
          this.status = { ...this.status, state: 'failed', error: String(error) };
        }
      });
      return { ok: true, recordingId, state: 'recording' };
    } catch (error) {
      this.status = { ...this.status, state: 'failed', error: String(error) };
      this.cleanup();
      return { ok: false, recordingId, error: String(error) };
    }
  }

  async stop(): Promise<BrowserWebmRecorderStopResult> {
    if (this.status.state !== 'recording' || !this.pending || !this.window) {
      return { ok: false, error: 'No browser recording is active.', recordingId: this.status.recordingId || undefined };
    }
    this.status = { ...this.status, state: 'stopping' };
    try {
      await this.window.executeJavaScript(BROWSER_WEBM_STOP_SCRIPT);
      const result = await this.pending;
      this.status = { ...this.status, state: 'completed', bytes: result.bytes,
        dataUrl: result.dataUrl, mimeType: result.mimeType };
      this.cleanup();
      return { ok: true, recordingId: this.status.recordingId, ...result };
    } catch (error) {
      this.status = { ...this.status, state: 'failed', error: String(error) };
      this.cleanup();
      return { ok: false, recordingId: this.status.recordingId, error: String(error) };
    }
  }

  async cancel(): Promise<{ ok: boolean }> {
    const win = this.window;
    if (win && this.status.state === 'recording') {
      try { await win.executeJavaScript(BROWSER_WEBM_CANCEL_SCRIPT); } catch { /* closing discards anyway */ }
      this.status = { ...this.status, state: 'canceled' };
    }
    this.cleanup();
    return { ok: true };
  }

  dispose(): void {
    this.cleanup();
    if (this.status.state === 'recording' || this.status.state === 'stopping') {
      this.status = { ...this.status, state: 'canceled' };
    }
  }

  private cleanup(): void {
    const win = this.window;
    this.window = null;
    if (!win) return;
    try { this.deps.clearDisplayMedia(win); } catch { /* session may already be gone */ }
    try { if (!win.isDestroyed()) win.destroy(); } catch { /* window already destroyed */ }
  }
}

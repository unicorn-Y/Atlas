/**
 * CUA PiP (picture-in-picture) indicator geometry and session state.
 *
 * ZCode shows a small always-on-top live preview while Computer Use drives
 * another application, separate from the top indicator.  Electron window
 * creation lives in `cuaOverlay.ts`; this module owns the pure layout and
 * bounded content normalisation so it can be tested without a GUI.
 */

export interface CuaPipWorkArea {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface CuaPipBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

export const CUA_PIP_WIDTH = 320;
export const CUA_PIP_HEIGHT = 200;
export const CUA_PIP_MARGIN = 12;

/** Bottom-right placement inside the display work area; never leaves the screen. */
export function computeCuaPipBounds(
  workArea: CuaPipWorkArea,
  size: { width: number; height: number } = { width: CUA_PIP_WIDTH, height: CUA_PIP_HEIGHT },
  margin = CUA_PIP_MARGIN,
): CuaPipBounds {
  const width = Math.max(120, Math.min(workArea.width, Math.round(size.width)));
  const height = Math.max(80, Math.min(workArea.height, Math.round(size.height)));
  const safeMargin = Math.max(0, Math.round(margin));
  return {
    x: Math.max(workArea.x, Math.round(workArea.x + workArea.width - width - safeMargin)),
    y: Math.max(workArea.y, Math.round(workArea.y + workArea.height - height - safeMargin)),
    width,
    height,
  };
}

export type CuaPipStatus = 'idle' | 'running' | 'waiting' | 'done' | 'error';

export interface CuaPipContent {
  sessionId: string;
  title: string;
  detail: string;
  status: CuaPipStatus;
  thumbnail: string;
  /** App/window title the live capture should crop to; empty falls back to the screen. */
  targetWindow: string;
  updatedAt: number;
}

const STATUS_ALIASES: Record<string, CuaPipStatus> = {
  running: 'running', started: 'running', active: 'running', executing: 'running',
  waiting: 'waiting', pending: 'waiting', approval: 'waiting', confirm: 'waiting',
  done: 'done', success: 'done', completed: 'done', ok: 'done',
  error: 'error', failed: 'error', denied: 'error', canceled: 'error', cancelled: 'error',
  idle: 'idle',
};

/** Accept only a bounded PNG/JPEG data URL; anything else is dropped. */
export function normalizeCuaPipThumbnail(value: unknown): string {
  if (typeof value !== 'string') return '';
  if (!/^data:image\/(?:png|jpeg|jpg|webp);base64,[A-Za-z0-9+/=]+$/i.test(value)) return '';
  return value.length <= 1_500_000 ? value : '';
}

export function normalizeCuaPipTargetWindow(value: unknown): string {
  if (typeof value !== 'string') return '';
  return value.replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 120);
}

export function normalizeCuaPipContent(value: unknown): CuaPipContent {
  const raw = value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
  const statusKey = String(raw.status ?? '').trim().toLowerCase();
  return {
    sessionId: String(raw.sessionId ?? raw.session_id ?? '').slice(0, 128),
    title: String(raw.title ?? '电脑操控').replace(/[\u0000-\u001f\u007f]/g, ' ').trim().slice(0, 120) || '电脑操控',
    detail: String(raw.detail ?? '').replace(/[\u0000-\u001f\u007f]/g, ' ').trim().slice(0, 300),
    status: STATUS_ALIASES[statusKey] ?? 'running',
    thumbnail: normalizeCuaPipThumbnail(raw.thumbnail ?? raw.thumbnailDataUrl),
    targetWindow: normalizeCuaPipTargetWindow(
      raw.targetWindow ?? raw.target_window ?? raw.windowTitle ?? raw.window_title,
    ),
    updatedAt: typeof raw.updatedAt === 'number' && Number.isFinite(raw.updatedAt) ? raw.updatedAt : 0,
  };
}

export interface CuaPipCaptureSource {
  id?: string;
  name?: string;
  display_id?: string | number;
}

/**
 * Pick the live-capture source for the PiP. A window source is already cropped
 * to the driven application, so it is preferred whenever its title matches;
 * otherwise the primary display (or the first source) is the fallback.
 */
export function pickCuaPipCaptureSource<T extends CuaPipCaptureSource>(
  sources: readonly T[],
  options: { targetWindow?: string; displayId?: string | number } = {},
): T | undefined {
  if (!sources.length) return undefined;
  const target = normalizeCuaPipTargetWindow(options.targetWindow).toLowerCase();
  if (target) {
    const names = sources.map((source) => ({
      source,
      name: normalizeCuaPipTargetWindow(source.name).toLowerCase(),
    }));
    const exact = names.find((entry) => entry.name === target);
    if (exact) return exact.source;
    const partial = names.find((entry) => entry.name && (entry.name.includes(target) || target.includes(entry.name)));
    if (partial) return partial.source;
  }
  if (options.displayId !== undefined && options.displayId !== null) {
    const onDisplay = sources.filter((source) => String(source.display_id ?? '') === String(options.displayId));
    const screen = onDisplay.find((source) => String(source.id ?? '').startsWith('screen:'));
    if (screen) return screen;
    if (onDisplay[0]) return onDisplay[0];
  }
  return sources.find((source) => String(source.id ?? '').startsWith('screen:')) ?? sources[0];
}

export interface CuaPipSessionState extends CuaPipContent {
  visible: boolean;
}

/**
 * Single PiP session tracker: one active CUA run at a time, a stale update from
 * an older session id is ignored, and ending a session hides the window.
 */
export class CuaPipSessionTracker {
  private state: CuaPipSessionState = {
    sessionId: '', title: '', detail: '', status: 'idle', thumbnail: '', targetWindow: '', updatedAt: 0, visible: false,
  };
  private readonly now: () => number;

  constructor(now: () => number = Date.now) {
    this.now = now;
  }

  begin(sessionId: string, title = '电脑操控'): CuaPipSessionState {
    const normalized = normalizeCuaPipContent({ sessionId, title, status: 'running' });
    this.state = { ...normalized, updatedAt: this.now(), visible: true };
    return this.current();
  }

  update(value: unknown): CuaPipSessionState {
    const next = normalizeCuaPipContent(value);
    const currentSession = this.state.sessionId;
    if (next.sessionId && currentSession && next.sessionId !== currentSession) {
      return this.current();
    }
    if (!this.state.visible && next.status === 'idle') return this.current();
    this.state = {
      ...this.state,
      ...next,
      sessionId: next.sessionId || currentSession,
      targetWindow: next.targetWindow || this.state.targetWindow,
      updatedAt: this.now(),
      visible: next.status !== 'idle',
    };
    return this.current();
  }

  end(sessionId?: string): CuaPipSessionState {
    if (sessionId && this.state.sessionId && sessionId !== this.state.sessionId) return this.current();
    this.state = { ...this.state, visible: false, status: 'idle' };
    return this.current();
  }

  current(): CuaPipSessionState {
    return { ...this.state };
  }
}

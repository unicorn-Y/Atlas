import type { TitlebarAppearance, TitlebarAppearanceState, TitlebarRole } from '../shared/ipc.js';

/** Windows window-controls overlay height, matching the DSH windows layout constant. */
export const TITLEBAR_HEIGHT = 40;

/** Default palette per window role. Explicit renderer colors override these. */
export const TITLEBAR_PALETTES: Record<TitlebarRole, TitlebarAppearance> = {
  main: { color: '#F4F3F0', symbolColor: '#1A1A19' },
  conversation: { color: '#FAF9F6', symbolColor: '#1A1A19' },
  'side-chat': { color: '#FAF9F6', symbolColor: '#1A1A19' },
};

const CSS_COLOR = /^(?:#[\da-f]{3,8}|rgba?\([\d.,%\s]+\))$/iu;
const boundTargets = new WeakSet<object>();
const lastApplied = new WeakMap<object, { role: TitlebarRole; appearance: TitlebarAppearance }>();

export function isTitlebarRole(value: unknown): value is TitlebarRole {
  return value === 'main' || value === 'conversation' || value === 'side-chat';
}

/** Accept the same CSS color shapes DSH accepts: #hex (3/4/6/8) or rgb()/rgba(). */
export function isTitlebarColor(value: unknown): value is string {
  return typeof value === 'string' && value.length <= 64 && CSS_COLOR.test(value);
}

/**
 * Resolve a role palette with optional renderer overrides. Unknown roles and malformed
 * colors are rejected rather than passed to Electron (which would silently ignore them).
 */
export function resolveTitlebarAppearance(role: string, requested?: Partial<TitlebarAppearance>): TitlebarAppearance {
  if (!isTitlebarRole(role)) throw new Error('未知的窗口角色。');
  const palette = TITLEBAR_PALETTES[role];
  const color = requested?.color ?? palette.color;
  const symbolColor = requested?.symbolColor ?? palette.symbolColor;
  if (!isTitlebarColor(color) || !isTitlebarColor(symbolColor)) throw new Error('标题栏颜色无效。');
  return { color, symbolColor };
}

export interface TitlebarTarget {
  setTitleBarOverlay?: (options: { color: string; symbolColor: string; height?: number }) => void;
  isDestroyed?: () => boolean;
}

/**
 * Apply the overlay colors to one window. This never maximizes, restores, minimizes or
 * hides the window, so the current window state is untouched.
 */
export function applyTitlebarAppearance(
  target: TitlebarTarget,
  role: string,
  requested?: Partial<TitlebarAppearance>,
): TitlebarAppearanceState {
  const appearance = resolveTitlebarAppearance(role, requested);
  const overlay = target.setTitleBarOverlay;
  let applied = false;
  if (typeof overlay === 'function') {
    try {
      overlay.call(target, { ...appearance, height: TITLEBAR_HEIGHT });
      lastApplied.set(target, { role: role as TitlebarRole, appearance });
      applied = true;
    } catch {
      // Electron exposes setTitleBarOverlay on every window but throws
      // "Titlebar overlay is not enabled" when the BrowserWindow was created
      // without titleBarOverlay. Atlas draws its own title bar, so report the
      // honest state (`applied:false`) instead of failing the IPC call; the
      // caller still gets the resolved role palette.
      applied = false;
    }
  }
  return { role: role as TitlebarRole, ...appearance, height: TITLEBAR_HEIGHT, applied };
}

/**
 * Re-apply the last colors after maximize/unmaximize/restore so Electron's overlay does
 * not lose the palette across window-state transitions. Binding alone does not enable
 * the overlay; a renderer must have applied colors first.
 */
export function bindTitlebarAppearance(target: TitlebarTarget, role: TitlebarRole): void {
  if (boundTargets.has(target)) return;
  boundTargets.add(target);
  const reapply = (): void => {
    const overlay = target.setTitleBarOverlay;
    if (typeof overlay !== 'function') return;
    if (target.isDestroyed?.()) return;
    const last = lastApplied.get(target);
    if (!last || last.role !== role) return;
    overlay.call(target, { ...last.appearance, height: TITLEBAR_HEIGHT });
  };
  const emitter = target as TitlebarTarget & { on?: (event: string, listener: () => void) => unknown };
  for (const event of ['restore', 'unmaximize', 'maximize']) emitter.on?.(event, reapply);
}
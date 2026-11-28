import { t } from '../services/i18n';
/**
 * App shell: resizable/collapsible left and right rails, persisted widths,
 * layout shortcuts and hash deep links.
 *
 * The rails are controlled by the caller so the app can feed the left width
 * into the Sidebar's panel and the right width into the Inspector wrapper.
 * Every function that decides a width or a shortcut is exported so the rules
 * can be tested without rendering the whole application.
 */
import { useEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type PointerEvent as ReactPointerEvent, type ReactNode } from 'react';
import { PanelLeft, PanelRight } from 'lucide-react';
import { cn } from '../ui/cn';
import { ESCAPE_PRIORITY, registerEscapeHandler } from '../ui/escapeLayers';

export const LAYOUT_STORAGE_KEY = 'atlas.layout.v1';
export const LEFT_WIDTH_MIN = 180;
export const LEFT_WIDTH_MAX = 430;
export const RIGHT_WIDTH_MIN = 260;
export const RIGHT_WIDTH_MAX = 760;
export const DEFAULT_LEFT_WIDTH = 256;
/** 0 keeps the Inspector's own responsive width until the user drags the right rail. */
export const DEFAULT_RIGHT_WIDTH = 0;
export const LAYOUT_DEEP_LINK_EVENT = 'atlas:navigate';

export type PanelSide = 'left' | 'right';

export interface LayoutState {
  leftWidth: number;
  rightWidth: number;
  leftCollapsed: boolean;
  rightCollapsed: boolean;
}

export const DEFAULT_LAYOUT_STATE: LayoutState = {
  leftWidth: DEFAULT_LEFT_WIDTH,
  rightWidth: DEFAULT_RIGHT_WIDTH,
  leftCollapsed: false,
  rightCollapsed: false,
};

/** Clamp a width to the side's range and to a fraction of the viewport. */
export function clampPanelWidth(side: PanelSide, width: number, viewportWidth: number): number {
  const viewport = Number.isFinite(viewportWidth) && viewportWidth > 0 ? viewportWidth : 1280;
  const min = side === 'left' ? LEFT_WIDTH_MIN : RIGHT_WIDTH_MIN;
  const max = Math.min(side === 'left' ? LEFT_WIDTH_MAX : RIGHT_WIDTH_MAX, Math.max(min, viewport * (side === 'left' ? 0.5 : 0.66)));
  const value = Number.isFinite(width) ? width : min;
  return Math.round(Math.min(max, Math.max(min, value)));
}

/** A drag of N pixels resizes the left rail rightwards and the right rail leftwards. */
export function resizePanelFromDrag(side: PanelSide, startWidth: number, startX: number, currentX: number, viewportWidth: number): number {
  if (![startWidth, startX, currentX].every(Number.isFinite)) return clampPanelWidth(side, startWidth, viewportWidth);
  const delta = side === 'left' ? currentX - startX : startX - currentX;
  return clampPanelWidth(side, startWidth + delta, viewportWidth);
}

const normalizeRightWidth = (value: unknown, viewportWidth: number): number => {
  const width = Number(value);
  return Number.isFinite(width) && width > 0 ? clampPanelWidth('right', width, viewportWidth) : DEFAULT_RIGHT_WIDTH;
};

export function readLayoutState(storage?: Pick<Storage, 'getItem'> | null): LayoutState {
  let backend: Pick<Storage, 'getItem'> | null = storage ?? null;
  if (!backend && typeof localStorage !== 'undefined') backend = localStorage;
  if (!backend) return { ...DEFAULT_LAYOUT_STATE };
  const viewport = typeof window !== 'undefined' ? window.innerWidth : 1280;
  try {
    const raw = backend.getItem(LAYOUT_STORAGE_KEY);
    if (!raw) return { ...DEFAULT_LAYOUT_STATE };
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return { ...DEFAULT_LAYOUT_STATE };
    const record = parsed as Record<string, unknown>;
    const width = (value: unknown, fallback: number) => value != null && Number.isFinite(Number(value)) ? Number(value) : fallback;
    return {
      leftWidth: clampPanelWidth('left', width(record.leftWidth, DEFAULT_LEFT_WIDTH), viewport),
      rightWidth: normalizeRightWidth(record.rightWidth, viewport),
      leftCollapsed: record.leftCollapsed === true,
      rightCollapsed: record.rightCollapsed === true,
    };
  } catch {
    return { ...DEFAULT_LAYOUT_STATE };
  }
}

export function writeLayoutState(state: LayoutState, storage?: Pick<Storage, 'setItem'> | null, key: string = LAYOUT_STORAGE_KEY): void {
  let backend: Pick<Storage, 'setItem'> | null = storage ?? null;
  if (!backend && typeof localStorage !== 'undefined') backend = localStorage;
  if (!backend) return;
  const viewport = typeof window !== 'undefined' ? window.innerWidth : 1280;
  try {
    backend.setItem(key, JSON.stringify({
      leftWidth: clampPanelWidth('left', state.leftWidth, viewport),
      rightWidth: normalizeRightWidth(state.rightWidth, viewport),
      leftCollapsed: Boolean(state.leftCollapsed),
      rightCollapsed: Boolean(state.rightCollapsed),
    }));
  } catch { /* storage unavailable */ }
}

/**
 * Ctrl/Cmd+B toggles the left rail; Ctrl/Cmd+Shift+B toggles the right rail.
 * Alt combinations and both-modifier presses are left to the OS/editor.
 */
export function layoutShortcutFor(event: Pick<KeyboardEvent, 'key' | 'ctrlKey' | 'metaKey' | 'shiftKey' | 'altKey'>): 'toggle-left' | 'toggle-right' | null {
  if (event.altKey) return null;
  if (event.ctrlKey === event.metaKey) return null;
  if (!(event.ctrlKey || event.metaKey)) return null;
  if ((event.key ?? '').toLocaleLowerCase() !== 'b') return null;
  return event.shiftKey ? 'toggle-right' : 'toggle-left';
}

/** Code editors and terminals keep their own Ctrl/Cmd+B (bold / page-up). */
export function shouldIgnoreLayoutShortcut(target: EventTarget | null): boolean {
  if (!target || typeof Element === 'undefined' || !(target instanceof Element)) return false;
  return Boolean(target.closest('[data-layout-shortcut-ignore], [contenteditable="true"], .monaco-editor, .cm-editor, .xterm, textarea[data-atlas-editor]'));
}

export interface DeepLinkTarget { conversationId: string; turnNumber?: number }

/** Parse `#/c/<conversationId>` and `#/c/<conversationId>/t/<turnNumber>`. */
export function parseDeepLinkHash(hash: string): DeepLinkTarget | null {
  const raw = (hash ?? '').trim().replace(/^#/, '').replace(/^\/+/, '');
  if (!raw) return null;
  const match = /^c\/([^/?#]+)(?:\/t\/(\d+))?\/?$/i.exec(raw);
  if (!match) return null;
  let conversationId = match[1];
  try { conversationId = decodeURIComponent(conversationId); } catch { /* keep raw */ }
  if (!/^[A-Za-z0-9_.:-]{1,128}$/.test(conversationId)) return null;
  const turn = match[2] ? Number(match[2]) : undefined;
  return turn && Number.isInteger(turn) && turn > 0 ? { conversationId, turnNumber: turn } : { conversationId };
}

export interface LayoutProps {
  left: ReactNode;
  right?: ReactNode | null;
  children: ReactNode;
  leftWidth: number;
  rightWidth: number;
  leftCollapsed: boolean;
  rightCollapsed: boolean;
  onLeftWidthChange: (width: number) => void;
  onRightWidthChange: (width: number) => void;
  onLeftCollapsedChange: (collapsed: boolean) => void;
  onRightCollapsedChange: (collapsed: boolean) => void;
  /** Avoid rendering the left restore rail when the current view hides the sidebar (focus mode). */
  leftAvailable?: boolean;
  /** Avoid rendering the right restore rail when the current view has no inspector. */
  rightAvailable?: boolean;
  /** When provided, deep links are handed over directly instead of emitted as `atlas:navigate`. */
  onDeepLink?: (target: DeepLinkTarget) => void;
  persistenceKey?: string;
  className?: string;
}

const RIGHT_FILL_CSS = `
  [data-atlas-right-panel] aside:not(.fixed) { max-width: 100%; }
  [data-atlas-right-sized] aside:not(.fixed) { width: 100% !important; }
  [data-atlas-right-panel]:has(aside.fixed) { width: 0 !important; }
  [data-atlas-right-panel]:has(aside.fixed) > [role=separator] { display: none; }
`;

export default function Layout({
  left, right, children, leftWidth, rightWidth, leftCollapsed, rightCollapsed,
  onLeftWidthChange, onRightWidthChange, onLeftCollapsedChange, onRightCollapsedChange,
  rightAvailable = true, leftAvailable = true, onDeepLink, persistenceKey = LAYOUT_STORAGE_KEY, className,
}: LayoutProps) {
  const collapsedRef = useRef({ leftCollapsed, rightCollapsed });
  collapsedRef.current = { leftCollapsed, rightCollapsed };
  const widthRef = useRef({ leftWidth, rightWidth });
  widthRef.current = { leftWidth, rightWidth };
  const rightPanelRef = useRef<HTMLDivElement | null>(null);
  /** Purely visual: the separator line only appears while that side is being dragged. */
  const [resizing, setResizing] = useState<PanelSide | null>(null);
  const resizeCleanup = useRef<(() => void) | null>(null);

  // Never leave the document unselectable if the shell unmounts mid-drag.
  useEffect(() => () => { resizeCleanup.current?.(); }, []);

  // Persist every layout change; writeLayoutState already swallows unavailable storage.
  useEffect(() => {
    writeLayoutState({ leftWidth, rightWidth, leftCollapsed, rightCollapsed }, null, persistenceKey);
  }, [leftWidth, rightWidth, leftCollapsed, rightCollapsed, persistenceKey]);

  // Ctrl/Cmd+B / Ctrl/Cmd+Shift+B. Capture phase + stopImmediatePropagation keeps the
  // legacy sidebar-mini shortcut from also firing on the same press.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (shouldIgnoreLayoutShortcut(event.target)) return;
      const action = layoutShortcutFor(event);
      if (!action) return;
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      const state = collapsedRef.current;
      if (action === 'toggle-left') onLeftCollapsedChange(!state.leftCollapsed);
      else onRightCollapsedChange(!state.rightCollapsed);
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [onLeftCollapsedChange, onRightCollapsedChange]);

  // Deep links: parse on mount (deferred one tick so App's navigate listener is attached)
  // and on every hash change.
  useEffect(() => {
    const handle = () => {
      const target = parseDeepLinkHash(window.location.hash);
      if (!target) return;
      if (onDeepLink) { onDeepLink(target); return; }
      window.dispatchEvent(new CustomEvent(LAYOUT_DEEP_LINK_EVENT, { detail: { target: 'chat-turn', ...target } }));
    };
    const timer = window.setTimeout(handle, 0);
    window.addEventListener('hashchange', handle);
    return () => { window.clearTimeout(timer); window.removeEventListener('hashchange', handle); };
  }, [onDeepLink]);

  const startResize = (side: PanelSide) => (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    resizeCleanup.current?.();
    setResizing(side);
    // Freeze selection for the duration of the drag so text does not highlight mid-resize.
    document.body.style.userSelect = 'none';
    const handle = event.currentTarget;
    const startX = event.clientX;
    const previousWidth = side === 'left' ? widthRef.current.leftWidth : widthRef.current.rightWidth;
    // The right rail starts from its natural width until the first drag stores an explicit one.
    const startWidth = side === 'left'
      ? widthRef.current.leftWidth
      : Math.round(rightPanelRef.current?.getBoundingClientRect().width ?? 0) || DEFAULT_RIGHT_WIDTH;
    const apply = side === 'left' ? onLeftWidthChange : onRightWidthChange;
    let moved = false;
    const move = (moveEvent: PointerEvent) => {
      if (!moved && Math.abs(moveEvent.clientX - startX) < 2) return;
      moved = true;
      apply(resizePanelFromDrag(side, startWidth, startX, moveEvent.clientX, window.innerWidth));
    };
    const end = () => {
      unregisterEscape();
      resizeCleanup.current = null;
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', end);
      window.removeEventListener('pointercancel', end);
      setResizing(null);
      document.body.style.userSelect = '';
      try { handle.releasePointerCapture?.(event.pointerId); } catch { /* capture already released */ }
    };
    const unregisterEscape = registerEscapeHandler('layout:resize', ESCAPE_PRIORITY.drag, () => { if (moved) apply(previousWidth); end(); });
    resizeCleanup.current = end;
    try { handle.setPointerCapture?.(event.pointerId); } catch { /* pointer capture unsupported */ }
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', end);
    window.addEventListener('pointercancel', end);
  };

  const resizeByKeyboard = (side: PanelSide, event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    const current = side === 'left'
      ? widthRef.current.leftWidth
      : widthRef.current.rightWidth || Math.round(rightPanelRef.current?.getBoundingClientRect().width ?? 0) || 340;
    const step = event.key === 'ArrowLeft' ? -20 : 20;
    const next = clampPanelWidth(side, current + step, window.innerWidth);
    (side === 'left' ? onLeftWidthChange : onRightWidthChange)(next);
  };

  const resetWidth = (side: PanelSide) => {
    (side === 'left' ? onLeftWidthChange : onRightWidthChange)(side === 'left' ? DEFAULT_LEFT_WIDTH : DEFAULT_RIGHT_WIDTH);
  };

  return <div className={cn('relative z-10 flex h-full min-h-0 gap-2 p-2', className)}>
    <style>{RIGHT_FILL_CSS}</style>
    {leftCollapsed
      ? leftAvailable
        ? <button type="button" aria-label={t("展开左侧栏")} title={t("展开左侧栏 (Ctrl+B)")} onClick={() => onLeftCollapsedChange(false)}
            className="my-auto grid h-16 w-5 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><PanelLeft size={13} /></button>
        : null
      : <div className="relative flex min-h-0 shrink-0">
          {left}
          {/* The 8px gap is the hit area; a 1px line only appears on hover or while dragging. */}
          <div role="separator" aria-orientation="vertical" aria-label={t("拖动调整左侧栏宽度")} tabIndex={0}
            title={t("拖动调整宽度，双击恢复默认")}
            onPointerDown={startResize('left')} onKeyDown={(event) => resizeByKeyboard('left', event)} onDoubleClick={() => resetWidth('left')}
            className={cn('absolute inset-y-0 -right-2 z-20 w-2 cursor-col-resize touch-none after:absolute after:inset-y-1.5 after:left-1/2 after:w-px after:-translate-x-1/2 after:rounded-full after:bg-brand/0 after:transition-colors after:duration-150 after:ease-[var(--ease-out)] hover:after:bg-brand/40 focus-visible:after:bg-brand', resizing === 'left' && 'after:bg-brand')} />
        </div>}
    <div className={cn('flex min-w-0 flex-1 flex-col', !rightCollapsed && right && 'min-w-[min(440px,42vw)]')}>{children}</div>
    {!rightCollapsed && right
      ? <div ref={rightPanelRef} data-atlas-right-panel="" data-atlas-right-sized={rightWidth > 0 ? '' : undefined}
          className="relative flex min-h-0 min-w-0 shrink" style={rightWidth > 0 ? { width: rightWidth } : undefined}>
          <div role="separator" aria-orientation="vertical" aria-label={t("拖动调整右侧栏宽度")} tabIndex={0}
            title={t("拖动调整宽度，双击恢复默认")}
            onPointerDown={startResize('right')} onKeyDown={(event) => resizeByKeyboard('right', event)} onDoubleClick={() => resetWidth('right')}
            className={cn('absolute inset-y-0 -left-2 z-20 w-2 cursor-col-resize touch-none after:absolute after:inset-y-1.5 after:left-1/2 after:w-px after:-translate-x-1/2 after:rounded-full after:bg-brand/0 after:transition-colors after:duration-150 after:ease-[var(--ease-out)] hover:after:bg-brand/40 focus-visible:after:bg-brand', resizing === 'right' && 'after:bg-brand')} />
          {right}
        </div>
      : null}
    {rightCollapsed && rightAvailable
      ? <button type="button" aria-label={t("展开右侧栏")} title={t("展开右侧栏 (Ctrl/Cmd+Shift+B)")} onClick={() => onRightCollapsedChange(false)}
          className="my-auto grid h-16 w-5 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><PanelRight size={13} /></button>
      : null}
  </div>;
}

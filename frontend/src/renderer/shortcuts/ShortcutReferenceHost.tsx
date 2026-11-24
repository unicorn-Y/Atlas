import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { loadBindings, matchShortcut, type ShortcutBindings } from '../services/shortcuts';
import { useAtlasStore } from '../store/useAtlasStore';
import { isReferenceShortcut } from './referenceKeys';
import { ShortcutReference } from './ShortcutReference';

const OWN_OVERLAY = '[data-shortcut-reference]';
// Radix's Dialog (used by Settings, Palette, and most Atlas modals) renders
// role="dialog" without aria-modal, so presence of the role is the modal signal.
const MODAL_SELECTOR = '[role="dialog"], [role="alertdialog"]';
const BLOCKED_MESSAGE = '已有其它对话框打开，快捷键参考被阻止（modal）。请先关闭它，或从设置 → 快捷键打开。';

/** Settings is the one modal the reference is allowed to stack on (DSH modals: ['settings','shortcuts']). */
export type ReferenceModalState = { settings: Element | null; other: Element | null };

function isSettingsDialog(element: Element): boolean {
  return element.querySelector('[aria-label="关闭设置"]') !== null;
}

/**
 * Inspect the live DOM for the DSH `modal` resolution input. The reference may
 * open on top of Settings; any other dialog blocks it with reason "modal".
 * Our own overlay is excluded so a second toggle is a close, not a block.
 */
export function inspectReferenceModals(root: ParentNode): ReferenceModalState {
  const state: ReferenceModalState = { settings: null, other: null };
  for (const element of root.querySelectorAll<Element>(MODAL_SELECTOR)) {
    if (element.closest(OWN_OVERLAY)) continue;
    if (!state.settings && isSettingsDialog(element)) state.settings = element;
    else if (!state.other) state.other = element;
  }
  return state;
}

/** True while a shortcut recorder owns the keyboard; the global toggle must never fire there. */
export function isShortcutRecorderTarget(target: EventTarget | null): boolean {
  return typeof Element !== 'undefined' && target instanceof Element && target.closest('[data-shortcut-recorder]') !== null;
}

/** The extra global keys App.tsx handles outside matchShortcut; a modal reference must not stack them. */
export function isAppGlobalKey(event: Pick<KeyboardEvent, 'key' | 'code' | 'ctrlKey' | 'metaKey' | 'altKey' | 'shiftKey'>): boolean {
  if ((event.ctrlKey || event.metaKey) && event.altKey && event.code === 'Space') return true;
  if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === 't') return true;
  if (event.key === '?' && !event.ctrlKey && !event.metaKey && !event.altKey) return true;
  if (event.ctrlKey && !event.shiftKey && event.key.toLowerCase() === 'p') return true;
  if (event.altKey && event.shiftKey && event.key.toLowerCase() === 'a') return true;
  return event.ctrlKey && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 't';
}

/**
 * Global entry point for the shortcut reference. Mounted once from main.tsx so
 * it is independent of App.tsx (owned by T6-10) and of the Settings sheet.
 *
 * - primary+/ toggles the reference; a second press closes the top modal.
 * - Other dialogs block the open and surface reason "modal"; Settings is
 *   allowed and the reference is portalled inside its dialog surface.
 * - A focused `[data-shortcut-recorder]` suppresses the toggle, and while the
 *   overlay is open every App-level shortcut is swallowed except inside a
 *   recorder, so the two modal surfaces cannot stack.
 */
export function ShortcutReferenceHost({ apiBaseUrl }: { apiBaseUrl?: string } = {}) {
  const storeApiBaseUrl = useAtlasStore((state) => state.apiBaseUrl);
  const baseUrl = apiBaseUrl ?? storeApiBaseUrl;
  const [open, setOpen] = useState(false);
  const [anchor, setAnchor] = useState<Element | null>(null);
  const [blocked, setBlocked] = useState(false);
  const openRef = useRef(open);
  openRef.current = open;
  const returnFocusRef = useRef<HTMLElement | null>(null);
  const anchorRef = useRef<Element | null>(null);
  anchorRef.current = anchor;
  const blockedTimer = useRef<number | null>(null);
  // Bindings are read from localStorage once per change event instead of once
  // per keystroke; the keyboard dispatcher below holds a stable listener, so a
  // re-render (or a stream of re-renders) never re-binds window handlers.
  const bindingsRef = useRef<ShortcutBindings | null>(null);

  const showBlocked = useCallback(() => {
    setBlocked(true);
    if (blockedTimer.current !== null) window.clearTimeout(blockedTimer.current);
    blockedTimer.current = window.setTimeout(() => { blockedTimer.current = null; setBlocked(false); }, 4200);
  }, []);

  const requestOpen = useCallback(() => {
    const modals = inspectReferenceModals(document);
    if (modals.other) { showBlocked(); return; }
    returnFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setAnchor(modals.settings);
    setOpen(true);
  }, [showBlocked]);

  const close = useCallback(() => {
    setOpen(false);
    setAnchor(null);
    const target = returnFocusRef.current;
    returnFocusRef.current = null;
    if (target?.isConnected) window.setTimeout(() => target.focus(), 0);
  }, []);

  useEffect(() => () => {
    if (blockedTimer.current !== null) window.clearTimeout(blockedTimer.current);
  }, []);

  useEffect(() => {
    const openFromSettings = () => requestOpen();
    window.addEventListener('atlas:open-shortcut-reference', openFromSettings);
    return () => window.removeEventListener('atlas:open-shortcut-reference', openFromSettings);
  }, [requestOpen]);

  useEffect(() => {
    // Seed the cache and keep it in sync with recorder saves from any surface.
    const refresh = () => { bindingsRef.current = loadBindings(); };
    window.addEventListener('atlas:shortcuts', refresh);
    refresh();
    return () => window.removeEventListener('atlas:shortcuts', refresh);
  }, []);

  /**
   * Stable dispatcher: the native listener is registered exactly once
   * (`[]` deps) and always calls the newest render's handler through a ref.
   * This is the fix for the audit's "global keydown listener without a
   * dependency array" churn: no render frequency can re-register it.
   */
  const handleKeyDownRef = useRef<(event: KeyboardEvent) => void>(() => undefined);
  handleKeyDownRef.current = (event: KeyboardEvent) => {
    if (event.defaultPrevented) return;
    // A live recorder captures every key, including the reference toggle.
    if (isShortcutRecorderTarget(event.target)) return;
    if (isReferenceShortcut(event)) {
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      if (openRef.current) close();
      else requestOpen();
      return;
    }
    if (!openRef.current) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      close();
      return;
    }
    // While the reference is the top modal, no other Atlas modal or global
    // shortcut may stack underneath/over it.
    const bindings = bindingsRef.current ?? loadBindings();
    if (matchShortcut(event, bindings) || isAppGlobalKey(event)) {
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
    }
  };

  useEffect(() => {
    const listener = (event: KeyboardEvent) => handleKeyDownRef.current(event);
    window.addEventListener('keydown', listener, true);
    return () => window.removeEventListener('keydown', listener, true);
  }, []);

  // If Settings closes while the reference is stacked inside it, the portal
  // anchor disappears; close the reference instead of leaving dead state.
  useEffect(() => {
    if (!open || !anchor) return;
    if (!anchor.isConnected) { close(); return; }
    const observer = new MutationObserver(() => { if (!anchor.isConnected) close(); });
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [anchor, close, open]);

  if (typeof document === 'undefined') return null;
  const container = anchor?.isConnected ? anchor : document.body;
  return <>
    {open && createPortal(
      <ShortcutReference
        apiBaseUrl={baseUrl}
        variant={anchor ? 'embedded' : 'standalone'}
        onClose={close}
      />,
      container,
    )}
    {blocked && <div
      role="status"
      data-reference-blocked="modal"
      className="pointer-events-none fixed left-1/2 top-4 z-[300] w-[min(560px,calc(100vw-32px))] -translate-x-1/2 rounded-xl border border-line bg-panel px-3 py-2 text-center text-[12px] text-fg shadow-xl"
    >{BLOCKED_MESSAGE}</div>}
  </>;
}
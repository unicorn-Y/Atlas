/**
 * 右栏/pane 焦点恢复（DSH UXCUR-RIGHTBAR-FOCUS-RECOVERY 的 Atlas 对应实现）。
 *
 * 面板重渲染会把正在编辑的节点换掉，浏览器把焦点丢回 <body>，用户下一次
 * 输入就落到页面而不是原来的输入框。这里在 pane 内记录焦点身份与文本选区；
 * 当被跟踪节点被移除、且焦点确实落回 body 时，按 data-focus-key → id →
 * role/aria-label → 标签名 的顺序找回新节点（找不到就聚焦 pane 容器），
 * 用 preventScroll 避免面板跳动，并恢复输入框选区。点击 pane 之外会清空记录，
 * 不会从别的区域抢焦点。
 */
import { useEffect, type RefObject } from 'react';

interface FocusSnapshot {
  /** 被跟踪的旧节点；仍连着就说明焦点不是被重渲染打断的。 */
  readonly element: Element;
  readonly key: string | null;
  readonly id: string | null;
  readonly role: string | null;
  readonly label: string | null;
  readonly tag: string;
  readonly selection: { start: number; end: number; direction: 'forward' | 'backward' | 'none' } | null;
  readonly range: Range | null;
}

function snapshotOf(element: HTMLElement): FocusSnapshot {
  const tag = element.tagName.toLowerCase();
  const key = element.getAttribute('data-focus-key');
  const id = element.id || null;
  const role = element.getAttribute('role');
  const label = element.getAttribute('aria-label');
  let selection: FocusSnapshot['selection'] = null;
  if (element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement) {
    const start = element.selectionStart;
    const end = element.selectionEnd;
    if (start !== null && end !== null) selection = { start, end, direction: element.selectionDirection ?? 'none' };
  }
  let range: Range | null = null;
  try {
    const current = window.getSelection();
    if (current?.rangeCount && current.toString()) {
      const candidate = current.getRangeAt(0);
      if (element.contains(candidate.startContainer) || element === document.activeElement) range = candidate.cloneRange();
    }
  } catch { range = null; }
  return { element, key, id, role, label, tag, selection, range };
}

function candidateFor(root: HTMLElement, snap: FocusSnapshot): HTMLElement | null {
  const within = (selector: string): HTMLElement | null => {
    try { return root.querySelector<HTMLElement>(selector); } catch { return null; }
  };
  if (snap.key) {
    const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(snap.key) : snap.key.replace(/["\\]/g, '\\$&');
    const found = within(`[data-focus-key="${escaped}"]`);
    if (found) return found;
  }
  if (snap.id) {
    const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(snap.id) : snap.id;
    const found = within(`#${escaped}`);
    if (found) return found;
  }
  if (snap.role && snap.label) {
    const found = within(`[role="${snap.role}"][aria-label="${snap.label.replace(/"/g, '\\"')}"]`);
    if (found) return found;
  }
  if (snap.label) {
    const found = within(`${snap.tag}[aria-label="${snap.label.replace(/"/g, '\\"')}"]`);
    if (found) return found;
  }
  // 同一 pane 里同标签的第一个可聚焦节点；比把焦点丢回 body 好。
  return within(`${snap.tag}[tabindex], ${snap.tag}:not([tabindex="-1"])`);
}

function visible(root: HTMLElement): boolean {
  return root.isConnected && root.closest('[hidden], [aria-hidden="true"]') === null;
}

/** 焦点后用户仍可能移动光标；移除发生时从旧节点再读一次，避免恢复成落点而不是原选区。 */
function refreshSelection(snap: FocusSnapshot): FocusSnapshot {
  if (!(snap.element instanceof HTMLInputElement || snap.element instanceof HTMLTextAreaElement)) return snap;
  const start = snap.element.selectionStart;
  const end = snap.element.selectionEnd;
  if (start === null || end === null) return snap;
  return { ...snap, selection: { start, end, direction: snap.element.selectionDirection ?? 'none' } };
}

function restoreSelection(element: HTMLElement, snap: FocusSnapshot): void {
  if (snap.selection && (element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement)) {
    try { element.setSelectionRange(snap.selection.start, snap.selection.end, snap.selection.direction); } catch { /* type may not support selection */ }
  }
  if (!snap.range) return;
  try {
    const selection = window.getSelection();
    if (!selection || !element.contains(snap.range.startContainer)) return;
    selection.removeAllRanges();
    selection.addRange(snap.range);
  } catch { /* the old range may point at removed nodes */ }
}

/**
 * 在 pane 容器上恢复被重渲染打断的焦点。
 * @param ref - pane 容器；放上 tabIndex={-1} 才能作为兜底焦点。
 * @param _paneKey - 面板身份（会话/标签变化时重新建立观察）。
 */
export function usePaneFocusRecovery(ref: RefObject<HTMLElement | null>, _paneKey: string): void {
  useEffect(() => {
    const root = ref.current;
    if (!root || typeof MutationObserver === 'undefined' || typeof document === 'undefined') return;
    let snapshot: FocusSnapshot | null = null;
    let scheduled = false;
    const observer = new MutationObserver(() => {
      if (scheduled) return;
      scheduled = true;
      queueMicrotask(() => {
        scheduled = false;
        const previous = snapshot;
        if (!previous || previous.element.isConnected) return;
        const refreshed = refreshSelection(previous);
        snapshot = null;
        if (document.activeElement !== document.body && document.activeElement !== null) return;
        if (!visible(root)) return;
        const target = candidateFor(root, refreshed) ?? root;
        try { target.focus({ preventScroll: true }); } catch { target.focus(); }
        restoreSelection(target, refreshed);
      });
    });

    const capture = () => {
      const active = document.activeElement;
      if (!(active instanceof HTMLElement) || active === root || !root.contains(active)) {
        snapshot = null;
        observer.disconnect();
        return;
      }
      snapshot = snapshotOf(active);
      observer.disconnect();
      observer.observe(root, { childList: true, subtree: true });
    };
    const onPointerDown = (event: PointerEvent) => {
      const path = event.composedPath();
      if (!path.includes(root)) { snapshot = null; observer.disconnect(); }
    };

    root.addEventListener('focusin', capture);
    document.addEventListener('pointerdown', onPointerDown, true);
    // 初次挂载时如果焦点已经在 pane 里（例如自动聚焦的输入框），也先记下来。
    capture();
    return () => {
      root.removeEventListener('focusin', capture);
      document.removeEventListener('pointerdown', onPointerDown, true);
      observer.disconnect();
    };
  }, [ref, _paneKey]);
}
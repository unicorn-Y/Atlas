/** Focus ownership for docked panels whose body DOM may be replaced during streamed updates. */

interface FocusRecord {
  element: HTMLElement;
  paneId?: string;
  occurrence?: string;
  focusKey?: string;
  id?: string;
  selection?: { start: number; end: number; direction: 'forward' | 'backward' | 'none' };
}

export interface DockFocusSelectors {
  pane: string;
  occurrence: string;
  focusKey: string;
}

const DEFAULT_SELECTORS: DockFocusSelectors = {
  pane: '[data-dock-pane], [data-dockkit-pane], [data-dockkit-float]',
  occurrence: '[data-dock-occurrence], [data-sidebar-right-occurrence], [data-dockkit-tab]',
  focusKey: '[data-dock-focus-key], [data-focus-key]',
};

/**
 * Observe a dock owner and restore focus after a focused child is replaced or moved between panes.
 * Restoration is abandoned when the user focuses or points outside the owner.
 */
export function observeDockFocus(owner: HTMLElement, selectors: DockFocusSelectors = DEFAULT_SELECTORS): () => void {
  const doc = owner.ownerDocument;
  const view = doc.defaultView;
  if (!view || typeof view.MutationObserver === 'undefined') return () => {};
  let record: FocusRecord | undefined;
  let active = true;
  let queued = false;
  const observer = new view.MutationObserver(() => {
    if (queued) return;
    queued = true;
    queueMicrotask(() => {
      queued = false;
      let previous = record;
      if (!active || !previous || previous.element.isConnected) return;
      if (isTextControl(previous.element)) {
        previous = { ...previous, selection: {
          start: previous.element.selectionStart ?? previous.selection?.start ?? 0,
          end: previous.element.selectionEnd ?? previous.selection?.end ?? 0,
          direction: previous.element.selectionDirection ?? previous.selection?.direction ?? 'none',
        } };
      }
      record = undefined;
      if (doc.activeElement !== doc.body && doc.activeElement !== null) return;
      if (!isVisible(owner)) return;
      const target = findTarget(owner, previous, selectors) ?? owner;
      try { target.focus({ preventScroll: true }); } catch { target.focus(); }
      if (previous.selection && isTextControl(target)) {
        try { target.setSelectionRange(previous.selection.start, previous.selection.end, previous.selection.direction); } catch { /* control cannot hold a selection */ }
      }
    });
  });

  const capture = () => {
    const element = doc.activeElement;
    if (!(element instanceof view.HTMLElement) || !owner.contains(element)) {
      record = undefined;
      observer.disconnect();
      return;
    }
    const pane = element.closest<HTMLElement>(selectors.pane);
    const occurrence = element.closest<HTMLElement>(selectors.occurrence);
    const focusKey = element.closest<HTMLElement>(selectors.focusKey);
    const target = isTextControl(element) ? {
      start: element.selectionStart ?? 0,
      end: element.selectionEnd ?? 0,
      direction: element.selectionDirection ?? 'none',
    } : undefined;
    record = {
      element,
      ...(pane?.dataset.dockPane ? { paneId: pane.dataset.dockPane } : pane?.dataset.dockkitPane ? { paneId: pane.dataset.dockkitPane } : pane?.dataset.dockkitFloat ? { paneId: pane.dataset.dockkitFloat } : {}),
      ...(occurrence?.dataset.dockOccurrence ? { occurrence: occurrence.dataset.dockOccurrence } : occurrence?.dataset.sidebarRightOccurrence ? { occurrence: occurrence.dataset.sidebarRightOccurrence } : occurrence?.dataset.dockkitTab ? { occurrence: occurrence.dataset.dockkitTab } : {}),
      ...(focusKey?.dataset.dockFocusKey ? { focusKey: focusKey.dataset.dockFocusKey } : focusKey?.dataset.focusKey ? { focusKey: focusKey.dataset.focusKey } : {}),
      ...(element.id ? { id: element.id } : {}),
      ...(target ? { selection: target } : {}),
    };
    observer.disconnect();
    observer.observe(owner, { childList: true, subtree: true });
    if (owner.parentElement) observer.observe(owner.parentElement, { childList: true });
  };
  const pointer = (event: PointerEvent) => {
    if (!event.composedPath().includes(owner)) { record = undefined; observer.disconnect(); }
  };
  const focusin = () => capture();
  const focusout = (event: FocusEvent) => {
    if (event.relatedTarget && !owner.contains(event.relatedTarget as Node)) { record = undefined; observer.disconnect(); }
  };
  doc.addEventListener('focusin', focusin);
  doc.addEventListener('focusout', focusout);
  doc.addEventListener('pointerdown', pointer, true);
  capture();
  return () => {
    active = false;
    record = undefined;
    observer.disconnect();
    doc.removeEventListener('focusin', focusin);
    doc.removeEventListener('focusout', focusout);
    doc.removeEventListener('pointerdown', pointer, true);
  };
}

function isTextControl(element: HTMLElement): element is HTMLInputElement | HTMLTextAreaElement {
  return element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement;
}

function isVisible(element: HTMLElement): boolean {
  return element.isConnected && element.closest('[hidden], [aria-hidden="true"]') === null;
}

function findTarget(owner: HTMLElement, record: FocusRecord, selectors: DockFocusSelectors): HTMLElement | null {
  if (record.occurrence) {
    const occurrence = [...owner.querySelectorAll<HTMLElement>(selectors.occurrence)]
      .find(element => element.dataset.dockOccurrence === record.occurrence
        || element.dataset.sidebarRightOccurrence === record.occurrence
        || element.dataset.dockkitTab === record.occurrence);
    const candidate = occurrence?.matches('input,textarea,button,select,a,[contenteditable="true"],[tabindex]:not([tabindex="-1"])')
      ? occurrence : occurrence?.querySelector<HTMLElement>('input,textarea,button,select,a,[contenteditable="true"],[tabindex]:not([tabindex="-1"])');
    if (candidate) return candidate;
  }
  if (record.focusKey) {
    const found = [...owner.querySelectorAll<HTMLElement>(selectors.focusKey)]
      .find(element => element.dataset.dockFocusKey === record.focusKey || element.dataset.focusKey === record.focusKey);
    if (found) return found;
  }
  if (record.id) {
    const found = [...owner.querySelectorAll<HTMLElement>('[id]')].find(element => element.id === record.id);
    if (found) return found;
  }
  if (record.paneId) {
    const pane = [...owner.querySelectorAll<HTMLElement>(selectors.pane)].find(element =>
      element.dataset.dockPane === record.paneId || element.dataset.dockkitPane === record.paneId || element.dataset.dockkitFloat === record.paneId);
    if (pane) return pane;
  }
  return null;
}

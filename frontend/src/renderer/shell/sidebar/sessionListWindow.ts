/**
 * Helpers shared by the sidebar history list.
 *
 * The sidebar keeps one scroll container for pinned, grouped and archived
 * sessions. Long histories (hundreds or thousands of sessions) must only mount
 * the rows inside the viewport, expand each group a page at a time, and keep the
 * scroll offset when the list is remounted or its grouping changes.
 */

/** Above this many loaded sessions the history list switches to windowed rows. */
export const SESSION_VIRTUALIZATION_THRESHOLD = 80;
/** Extra rows rendered above/below the viewport while scrolling. */
export const SESSION_VIRTUALIZATION_OVERSCAN = 12;
/** Session rows are a single truncated line, so a fixed estimate is accurate. */
export const SESSION_ROW_HEIGHT = 32;
/** Section headers are shorter than rows. */
export const SESSION_SECTION_HEADER_HEIGHT = 28;
/** "Show more" and empty hints. */
export const SESSION_LIST_FOOTER_HEIGHT = 26;
/** Every group starts with this many visible sessions. */
export const SESSION_GROUP_PAGE_SIZE = 5;

export function shouldVirtualizeSessionList(total: number): boolean {
  return Number.isFinite(total) && total > SESSION_VIRTUALIZATION_THRESHOLD;
}

/** Compute the visible range for a flat list of fixed-height entries. */
export function computeVirtualEntryWindow(
  heights: readonly number[],
  scrollTop: number,
  viewportHeight: number,
  overscanPx = SESSION_VIRTUALIZATION_OVERSCAN * SESSION_ROW_HEIGHT,
  listOffset = 0,
): { start: number; end: number; topSpacer: number; bottomSpacer: number } {
  const count = heights.length;
  if (!count) return { start: 0, end: 0, topSpacer: 0, bottomSpacer: 0 };
  const total = heights.reduce((sum, height) => sum + Math.max(0, height), 0);
  const safeScrollTop = Number.isFinite(scrollTop) ? Math.max(0, scrollTop) : 0;
  const safeViewport = Number.isFinite(viewportHeight) && viewportHeight > 0 ? viewportHeight : 640;
  const relativeStart = safeScrollTop - listOffset;
  const relativeEnd = relativeStart + safeViewport;
  const minOffset = relativeStart - overscanPx;
  const maxOffset = relativeEnd + overscanPx;
  const start = Math.min(count, indexAtOffset(heights, minOffset));
  let end = start;
  let cursor = offsetOf(heights, start);
  while (end < count && cursor < maxOffset) {
    cursor += Math.max(0, heights[end]);
    end += 1;
  }
  return {
    start,
    end: Math.max(start, end),
    topSpacer: offsetOf(heights, start),
    bottomSpacer: Math.max(0, total - offsetOf(heights, end)),
  };
}

/** First entry whose bottom edge is at/after `offset`; used for both window and anchor lookup. */
export function indexAtOffset(heights: readonly number[], offset: number): number {
  if (!heights.length) return 0;
  if (offset <= 0) return 0;
  let low = 0;
  let high = heights.length - 1;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (offsetOf(heights, middle + 1) <= offset) low = middle + 1;
    else high = middle;
  }
  return low;
}

function offsetOf(heights: readonly number[], index: number): number {
  let total = 0;
  for (let i = 0; i < index && i < heights.length; i += 1) total += Math.max(0, heights[i]);
  return total;
}

/** Append one page to a group's visible limit without exceeding its size. */
export function nextGroupLimit(current: number, total: number, pageSize = SESSION_GROUP_PAGE_SIZE): number {
  const normalizedCurrent = Number.isFinite(current) && current > 0 ? current : pageSize;
  return Math.min(total, normalizedCurrent + pageSize);
}

/**
 * The limit a group actually renders. The active session must always stay
 * visible even when it sits past the first page; searches show every match.
 */
export function effectiveGroupLimit(total: number, limit: number, activeIndex = -1, searching = false): number {
  if (searching) return total;
  const base = Number.isFinite(limit) && limit > 0 ? Math.min(total, limit) : Math.min(total, SESSION_GROUP_PAGE_SIZE);
  if (activeIndex < 0 || activeIndex < base) return base;
  return Math.min(total, activeIndex + 1);
}

export interface ArchivedWorkspaceGroup<T> {
  id: string;
  label: string;
  items: T[];
}

/** Group archived sessions by workspace while keeping the global sort inside each group. */
export function groupArchivedByWorkspace<T>(
  items: readonly T[],
  workspaceOf: (item: T) => string,
  emptyLabel = '无工作区',
): Array<ArchivedWorkspaceGroup<T>> {
  const groups = new Map<string, ArchivedWorkspaceGroup<T>>();
  for (const item of items) {
    const path = workspaceOf(item).trim();
    const id = path || '__no_workspace__';
    const label = path || emptyLabel;
    const group = groups.get(id) ?? { id, label, items: [] };
    group.items.push(item);
    groups.set(id, group);
  }
  return [...groups.values()].sort((left, right) => left.label.localeCompare(right.label, 'zh-CN'));
}

const SIDEBAR_SCROLL_MEMORY_KEY = 'atlas.sidebar.history-scroll';

/** Small in-memory store: survives unmount/remount inside one renderer session. */
const scrollMemory = new Map<string, number>();

export function rememberSessionScroll(value: number, key = SIDEBAR_SCROLL_MEMORY_KEY): void {
  if (Number.isFinite(value) && value >= 0) scrollMemory.set(key, value);
}

export function readSessionScroll(key = SIDEBAR_SCROLL_MEMORY_KEY): number {
  return scrollMemory.get(key) ?? 0;
}

export function clearSessionScroll(key = SIDEBAR_SCROLL_MEMORY_KEY): void {
  scrollMemory.delete(key);
}

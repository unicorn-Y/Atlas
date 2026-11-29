import type { TodoItem } from './runInsights';

export interface TodoFocusWindow {
  start: number;
  end: number;
}

/**
 * Return the small window around the current todo. A long list should show the
 * current task and its neighbours by default; the full list stays one click away.
 */
export function todoFocusWindow(
  list: readonly TodoItem[],
  maxVisible = 3,
): TodoFocusWindow | null {
  if (list.length <= 8 || maxVisible <= 0) return null;
  const current = list.findIndex((item) => item.status === 'in_progress');
  const index = current >= 0 ? current : list.findIndex((item) => item.status === 'pending');
  if (index < 0) return null;
  const half = Math.floor(maxVisible / 2);
  let start = Math.max(0, index - half);
  let end = Math.min(list.length, start + maxVisible);
  start = Math.max(0, end - maxVisible);
  return { start, end };
}

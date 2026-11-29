import { describe, expect, it } from 'vitest';
import { todoFocusWindow } from './todoFocus';
import type { TodoItem } from './runInsights';

const items = (count: number, current = 5): TodoItem[] =>
  Array.from({ length: count }, (_, index) => ({
    id: String(index + 1),
    text: `task ${index + 1}`,
    status: index === current ? 'in_progress' : 'pending',
  }));

describe('todoFocusWindow', () => {
  it('returns a three-item window around the current task for a long list', () => {
    const list = items(20, 10);
    const window = todoFocusWindow(list);
    expect(window).toEqual({ start: 9, end: 12 });
    expect([window!.start, window!.end]).toEqual([9, 12]);
  });

  it('clamps at the beginning and end and leaves short lists untouched', () => {
    expect(todoFocusWindow(items(20, 0))).toEqual({ start: 0, end: 3 });
    expect(todoFocusWindow(items(20, 19))).toEqual({ start: 17, end: 20 });
    expect(todoFocusWindow(items(5, 1))).toBeNull();
  });
});

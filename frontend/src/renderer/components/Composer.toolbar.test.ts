import { describe, expect, it } from 'vitest';
import { fitComposerToolIds, type ComposerToolItem } from './Composer';

const tool = (id: string, priority: number, pinned = false): ComposerToolItem => ({ id, priority, pinned, node: null });
const items: ComposerToolItem[] = [
  tool('workspace', 90),
  tool('permission', 100, true),
  tool('run-setup', 55),
  tool('reasoning', 45),
  tool('profile', 40),
  tool('worktree', 30),
  tool('computer-use', 20),
];
const widths: Record<string, number> = {
  workspace: 120,
  permission: 90,
  'run-setup': 60,
  reasoning: 55,
  profile: 70,
  worktree: 80,
  'computer-use': 90,
};

describe('composer toolbar width breakpoints', () => {
  it('keeps every control inline when the row is wide enough', () => {
    const fitted = fitComposerToolIds(1000, widths, items);
    expect(fitted.hidden).toEqual([]);
    expect(fitted.visible).toEqual(items.map((item) => item.id));
  });

  it('moves the lowest-priority actions into overflow first while keeping permission and workspace', () => {
    const fitted = fitComposerToolIds(430, widths, items, { gap: 6, overflowWidth: 30 });
    expect(fitted.visible).toContain('permission');
    expect(fitted.visible).toContain('workspace');
    expect(fitted.visible).not.toContain('computer-use');
    expect(fitted.visible).not.toContain('worktree');
    expect(fitted.hidden).toEqual(expect.arrayContaining(['profile', 'worktree', 'computer-use']));
  });

  it('drops project-only actions at a medium breakpoint', () => {
    const fitted = fitComposerToolIds(300, widths, items, { gap: 6, overflowWidth: 30 });
    expect(fitted.visible).toContain('permission');
    expect(fitted.visible).toContain('workspace');
    expect(fitted.hidden).toEqual(expect.arrayContaining(['profile', 'worktree', 'computer-use']));
  });

  it('always keeps the pinned permission control even when the row cannot fit it', () => {
    const fitted = fitComposerToolIds(0, widths, items, { gap: 6, overflowWidth: 30 });
    expect(fitted.visible).toEqual(['permission']);
    expect(fitted.hidden).toContain('workspace');
  });

  it('treats unmeasured items as visible for the first layout pass', () => {
    const fitted = fitComposerToolIds(1000, {}, items);
    expect(fitted.visible).toHaveLength(items.length);
  });
});

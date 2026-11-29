import { describe, expect, it } from 'vitest';
import { planModePatch, planShortcutArgument, resolvePlanShortcut, togglePlanMode } from './planShortcut';

describe('plan shortcut', () => {
  it('toggles Plan Mode when /plan has no task text', () => {
    expect(resolvePlanShortcut('')).toEqual({ kind: 'toggle' });
    expect(resolvePlanShortcut('   ')).toEqual({ kind: 'toggle' });
    expect(togglePlanMode('act')).toBe('plan');
    expect(togglePlanMode('plan')).toBe('act');
  });

  it('switches to Plan Mode with compare-and-set and carries the task text', () => {
    expect(resolvePlanShortcut('  plan this change  ')).toEqual({ kind: 'submit', text: 'plan this change' });
    expect(planModePatch('act')).toBe('plan');
    expect(planModePatch('plan')).toBeNull();
  });

  it('rejects the shortcut when attachments or files are present', () => {
    expect(resolvePlanShortcut('plan this', { attachments: 1 })).toEqual({ kind: 'reject-attachments' });
    expect(resolvePlanShortcut('plan this', { files: 1 })).toEqual({ kind: 'reject-attachments' });
    expect(resolvePlanShortcut('', { attachments: 1 })).toEqual({ kind: 'toggle' });
  });

  it('recognizes only the exact /plan spelling', () => {
    expect(planShortcutArgument('/plan')).toBe('');
    expect(planShortcutArgument('  /plan  do the thing ')).toBe('do the thing');
    expect(planShortcutArgument('/planning later')).toBeNull();
    expect(planShortcutArgument('please /plan')).toBeNull();
    expect(planShortcutArgument('/plan\nnext line')).toBe('next line');
  });
});

import { describe, expect, it } from 'vitest';
import { defaultBindings, type ShortcutBindings } from '../services/shortcuts';
import {
  bindingIssues,
  collectBindingConflicts,
  describeBindingIssue,
  findBindingIssue,
} from './bindingConflicts';

function bindingsWith(patch: Partial<ShortcutBindings>): ShortcutBindings {
  return { ...defaultBindings(), ...patch };
}

describe('bindingConflicts', () => {
  it('reports no conflicts for the shipped defaults', () => {
    expect(collectBindingConflicts(defaultBindings())).toEqual([]);
  });

  it('reports both owners of a duplicated chord', () => {
    const bindings = bindingsWith({ newTask: ['Ctrl+K'] });
    const palette = bindingIssues('palette', bindings);
    expect(palette).toEqual([{ kind: 'duplicate', combo: 'Ctrl+K', conflictsWith: 'newTask' }]);
    const newTask = bindingIssues('newTask', bindings);
    expect(newTask).toEqual([{ kind: 'duplicate', combo: 'Ctrl+K', conflictsWith: 'palette' }]);
    expect(collectBindingConflicts(bindings).map((conflict) => conflict.action).sort())
      .toEqual(['newTask', 'palette']);

    const description = describeBindingIssue(palette[0]);
    expect(description).toContain('Ctrl+K');
    expect(description).toContain('新任务');
  });

  it('detects OS-reserved chords regardless of casing', () => {
    expect(bindingIssues('palette', bindingsWith({ palette: ['alt+f4'] })))
      .toEqual([{ kind: 'reserved', combo: 'alt+f4' }]);
    const conflict = findBindingIssue('palette', bindingsWith({ palette: ['Super+L'] }));
    expect(conflict).toMatchObject({ kind: 'reserved' });
    if (conflict) expect(describeBindingIssue(conflict)).toContain('系统保留');
  });

  it('ignores empty bindings and actions that do not collide', () => {
    const bindings = bindingsWith({ palette: [] });
    expect(bindingIssues('palette', bindings)).toEqual([]);
    expect(findBindingIssue('palette', bindings)).toBeNull();
    expect(collectBindingConflicts(bindings)).toEqual([]);
  });

  it('only flags the first issue per row for the badge', () => {
    const bindings = bindingsWith({ palette: ['Alt+F4', 'Ctrl+K'], newTask: ['Ctrl+K'] });
    expect(bindingIssues('palette', bindings)).toHaveLength(2);
    expect(findBindingIssue('palette', bindings)).toMatchObject({ kind: 'reserved' });
  });
});
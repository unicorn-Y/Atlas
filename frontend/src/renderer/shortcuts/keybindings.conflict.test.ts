import { describe, expect, it } from 'vitest';
import { defaultBindings } from '../services/shortcuts';
import { bindingIssues, collectBindingConflicts } from './bindingConflicts';
import { transferShortcutBinding } from './shortcutRecording';

describe('shortcut conflicts and confirmed rebinding', () => {
  it('distinguishes system reserved keys from same-scope action collisions', () => {
    const bindings = defaultBindings();
    bindings.newTask = ['Ctrl+K'];
    expect(bindingIssues('newTask', bindings)[0]).toMatchObject({ kind: 'duplicate', combo: 'Ctrl+K', conflictsWith: 'palette' });
    expect(bindingIssues('closeTab', { ...bindings, closeTab: ['Alt+F4'] })[0]).toMatchObject({ kind: 'reserved', combo: 'Alt+F4' });
    expect(collectBindingConflicts(bindings)).toEqual(expect.arrayContaining([
      expect.objectContaining({ action: 'palette' }), expect.objectContaining({ action: 'newTask' }),
    ]));
  });

  it('transfers only the matching chord and preserves other bindings', () => {
    const bindings = defaultBindings();
    bindings.palette = ['Ctrl+K', 'Ctrl+Alt+P'];
    bindings.newTask = ['Ctrl+N', 'Ctrl+K'];
    const next = transferShortcutBinding({ action: 'newTask', bindingIndex: 0 }, 'Ctrl+K', 'palette', bindings);
    expect(next.palette).toEqual(['Ctrl+Alt+P']);
    expect(next.newTask).toEqual(['Ctrl+K', 'Ctrl+K']);
    expect(bindings.palette).toEqual(['Ctrl+K', 'Ctrl+Alt+P']);
  });
});

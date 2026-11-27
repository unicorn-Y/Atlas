import { describe, expect, it } from 'vitest';
import { defaultBindings, type ShortcutBindings } from '../services/shortcuts';
import { captureShortcut, isSystemReservedCombo, shortcutActionLabel, transferShortcutBinding } from './shortcutRecording';

type KeyInit = {
  key: string;
  ctrlKey?: boolean;
  metaKey?: boolean;
  altKey?: boolean;
  shiftKey?: boolean;
  isComposing?: boolean;
  keyCode?: number;
};

function key(init: KeyInit): KeyboardEvent {
  return {
    code: '',
    ctrlKey: false,
    metaKey: false,
    altKey: false,
    shiftKey: false,
    isComposing: false,
    keyCode: 0,
    ...init,
  } as unknown as KeyboardEvent;
}

function bindingsWith(patch: Partial<ShortcutBindings>): ShortcutBindings {
  return { ...defaultBindings(), ...patch };
}

describe('captureShortcut cancel / clear / ignore', () => {
  it('cancels on Escape even with modifiers held', () => {
    expect(captureShortcut(key({ key: 'Escape', ctrlKey: true }), { action: 'palette', bindingIndex: 0 }, defaultBindings()))
      .toEqual({ kind: 'cancel' });
  });

  it('ignores modifier-only presses and IME composition', () => {
    expect(captureShortcut(key({ key: 'Control', ctrlKey: true }), { action: 'palette', bindingIndex: 0 }, defaultBindings()))
      .toEqual({ kind: 'ignored' });
    expect(captureShortcut(
      key({ key: 'u', ctrlKey: true, altKey: true, isComposing: true }),
      { action: 'palette', bindingIndex: 0 },
      defaultBindings(),
    )).toEqual({ kind: 'ignored' });
    expect(captureShortcut(
      key({ key: 'u', ctrlKey: true, altKey: true, keyCode: 229 }),
      { action: 'palette', bindingIndex: 0 },
      defaultBindings(),
    )).toEqual({ kind: 'ignored' });
  });

  it('clears an existing combo with Backspace or Delete and removes the last binding', () => {
    const bindings = bindingsWith({ palette: ['Ctrl+K', 'Ctrl+Alt+K'] });
    const first = captureShortcut(key({ key: 'Backspace' }), { action: 'palette', bindingIndex: 0 }, bindings);
    expect(first).toMatchObject({
      kind: 'cleared',
      bindings: { palette: ['Ctrl+Alt+K'] },
      edit: { kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+K'] },
    });
    const last = captureShortcut(key({ key: 'Delete' }), { action: 'palette', bindingIndex: 0 }, bindingsWith({ palette: ['Ctrl+K'] }));
    expect(last).toMatchObject({
      kind: 'cleared',
      bindings: { palette: [] },
      edit: { kind: 'delete', action: 'palette' },
      message: '已清除最后一组按键，这个操作现在没有快捷键',
    });
  });

  it('refuses Backspace/Delete on the add-another-combo row', () => {
    const outcome = captureShortcut(key({ key: 'Backspace' }), { action: 'palette', bindingIndex: null }, defaultBindings());
    expect(outcome).toMatchObject({ kind: 'rejected' });
    if (outcome.kind === 'rejected') expect(outcome.message).toContain('已有按键');
  });

  it('does not treat Ctrl+Backspace as a clear request', () => {
    const outcome = captureShortcut(
      key({ key: 'Backspace', ctrlKey: true }),
      { action: 'palette', bindingIndex: 0 },
      defaultBindings(),
    );
    expect(outcome).toMatchObject({ kind: 'rejected' });
  });
});

describe('captureShortcut conflict handling', () => {
  it('keeps the recorder open when the combo is already on the edited row', () => {
    expect(captureShortcut(
      key({ key: 'k', ctrlKey: true }),
      { action: 'palette', bindingIndex: 0 },
      defaultBindings(),
    )).toEqual({ kind: 'unchanged' });
  });

  it('rejects a duplicate within the same action', () => {
    const outcome = captureShortcut(
      key({ key: 'k', ctrlKey: true }),
      { action: 'palette', bindingIndex: null },
      defaultBindings(),
    );
    expect(outcome).toMatchObject({ kind: 'rejected' });
    if (outcome.kind === 'rejected') expect(outcome.message).toContain('已经有 Ctrl+K');
  });

  it('offers confirmed transfer from the action that already owns the chord', () => {
    const outcome = captureShortcut(
      key({ key: 'k', ctrlKey: true }),
      { action: 'newTask', bindingIndex: 0 },
      defaultBindings(),
    );
    expect(outcome).toEqual({ kind: 'transfer', combo: 'Ctrl+K', target: { action: 'newTask', bindingIndex: 0 }, from: 'palette' });
    const next = transferShortcutBinding({ action: 'newTask', bindingIndex: 0 }, 'Ctrl+K', 'palette', defaultBindings());
    expect(next.palette).toEqual([]);
    expect(next.newTask).toEqual(['Ctrl+K']);
    expect(shortcutActionLabel('palette')).toBe('搜索与命令');
  });

  it('rejects OS-reserved chords with a system-specific message', () => {
    const outcome = captureShortcut(
      key({ key: 'F4', altKey: true }),
      { action: 'palette', bindingIndex: 0 },
      defaultBindings(),
    );
    expect(outcome).toMatchObject({ kind: 'rejected' });
    if (outcome.kind === 'rejected') expect(outcome.message).toContain('系统保留');
    expect(isSystemReservedCombo('Alt+F4')).toBe(true);
    expect(isSystemReservedCombo('Ctrl+Shift+K')).toBe(false);
  });

  it('rejects a chord without Ctrl/Alt', () => {
    const outcome = captureShortcut(key({ key: 'k' }), { action: 'palette', bindingIndex: 0 }, defaultBindings());
    expect(outcome).toMatchObject({ kind: 'rejected' });
    if (outcome.kind === 'rejected') expect(outcome.message).toContain('Ctrl');
  });
});

describe('captureShortcut acceptance', () => {
  it('replaces the recorded combo in place', () => {
    const outcome = captureShortcut(
      key({ key: 'u', ctrlKey: true, altKey: true }),
      { action: 'palette', bindingIndex: 0 },
      defaultBindings(),
    );
    expect(outcome).toMatchObject({
      kind: 'accepted',
      combo: 'Ctrl+Alt+U',
      bindings: { palette: ['Ctrl+Alt+U'] },
      edit: { kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+U'] },
    });
    if (outcome.kind === 'accepted') {
      // The original map is never mutated.
      expect(outcome.bindings.newTask).toEqual(['Ctrl+N']);
    }
  });

  it('appends a second combo on the add row', () => {
    const outcome = captureShortcut(
      key({ key: 'u', ctrlKey: true, altKey: true }),
      { action: 'palette', bindingIndex: null },
      defaultBindings(),
    );
    expect(outcome).toMatchObject({
      kind: 'accepted',
      bindings: { palette: ['Ctrl+K', 'Ctrl+Alt+U'] },
      edit: { kind: 'set', action: 'palette', bindings: ['Ctrl+K', 'Ctrl+Alt+U'] },
    });
  });
});

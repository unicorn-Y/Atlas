import { describe, expect, it } from 'vitest';
import { isReferenceShortcut, referenceShortcutLabel } from './referenceKeys';

const event = (parts: Partial<KeyboardEvent>): Pick<KeyboardEvent, 'key' | 'code' | 'ctrlKey' | 'metaKey' | 'altKey' | 'shiftKey'> => ({
  key: '/', code: 'Slash', ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...parts,
});

describe('reference shortcut trigger', () => {
  it('uses Ctrl+/ on Windows/Linux and Cmd+/ on macOS', () => {
    expect(referenceShortcutLabel(false)).toBe('Ctrl+/');
    expect(referenceShortcutLabel(true)).toBe('⌘/');
    expect(isReferenceShortcut(event({ ctrlKey: true }), false)).toBe(true);
    expect(isReferenceShortcut(event({ metaKey: true }), false)).toBe(false);
    expect(isReferenceShortcut(event({ metaKey: true }), true)).toBe(true);
    expect(isReferenceShortcut(event({ ctrlKey: true }), true)).toBe(false);
  });

  it('accepts the Slash code across keyboard layouts but not Alt/Shift variants', () => {
    expect(isReferenceShortcut(event({ ctrlKey: true, key: '÷', code: 'Slash' }), false)).toBe(true);
    expect(isReferenceShortcut(event({ ctrlKey: true, shiftKey: true }), false)).toBe(false);
    expect(isReferenceShortcut(event({ ctrlKey: true, altKey: true }), false)).toBe(false);
    expect(isReferenceShortcut(event({ ctrlKey: true, key: 'k', code: 'KeyK' }), false)).toBe(false);
  });
});
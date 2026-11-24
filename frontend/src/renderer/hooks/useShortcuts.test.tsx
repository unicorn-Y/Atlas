// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  ATLAS_SHORTCUT_ACTIONS, createShortcutRegistry, installShortcutListener, isEditableTarget,
  useGlobalShortcuts, type ShortcutBinding,
} from './useShortcuts';

function keyEvent(parts: Partial<KeyboardEvent>): KeyboardEvent {
  return {
    key: 'b', ctrlKey: false, metaKey: false, altKey: false, shiftKey: false,
    isComposing: false, keyCode: 66, defaultPrevented: false,
    target: { tagName: 'BODY' },
    preventDefault: vi.fn(),
    ...parts,
  } as unknown as KeyboardEvent;
}

function binding(id: string, combo: string, handler = vi.fn(), extra: Partial<ShortcutBinding> = {}): ShortcutBinding {
  return { id, combo, handler, ...extra };
}

afterEach(() => { vi.restoreAllMocks(); });

describe('shortcut registry', () => {
  it('registers, matches Ctrl/Meta aliases, and unregisters', () => {
    const registry = createShortcutRegistry();
    const handler = vi.fn();
    const registration = registry.register(binding('sidebar.toggle', 'Ctrl+B', handler));
    expect(registration.conflict).toBeNull();
    expect(registry.size).toBe(1);

    expect(registry.handle(keyEvent({ ctrlKey: true }), { tagName: 'BODY' })).toBe(true);
    expect(handler).toHaveBeenCalledTimes(1);
    // Cmd is the same physical chord on macOS.
    expect(registry.handle(keyEvent({ metaKey: true }), { tagName: 'BODY' })).toBe(true);
    expect(handler).toHaveBeenCalledTimes(2);

    registration.dispose();
    expect(registry.size).toBe(0);
    expect(registry.handle(keyEvent({ ctrlKey: true }), { tagName: 'BODY' })).toBe(false);
  });

  it('suppresses a later registration for the same combo and keeps the first handler', () => {
    const registry = createShortcutRegistry();
    const first = vi.fn();
    const second = vi.fn();
    registry.register(binding('terminal.toggle', 'Ctrl+`', first));
    const rejected = registry.register(binding('something.else', 'Ctrl+`', second));

    expect(rejected.conflict).toEqual({ id: 'something.else', combo: 'CTRL+`', existingId: 'terminal.toggle' });
    rejected.dispose();
    expect(registry.size).toBe(1);
    registry.handle(keyEvent({ key: '`', ctrlKey: true }), { tagName: 'BODY' });
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).not.toHaveBeenCalled();
    expect(registry.conflicts()).toHaveLength(1);
  });

  it('re-registering the same id replaces it without a conflict', () => {
    const registry = createShortcutRegistry();
    const oldHandler = vi.fn();
    const newHandler = vi.fn();
    registry.register(binding('terminal.toggle', 'Ctrl+`', oldHandler));
    const replacement = registry.register(binding('terminal.toggle', 'Ctrl+`', newHandler));
    expect(replacement.conflict).toBeNull();
    expect(registry.size).toBe(1);
    registry.handle(keyEvent({ key: '`', ctrlKey: true }), { tagName: 'BODY' });
    expect(oldHandler).not.toHaveBeenCalled();
    expect(newHandler).toHaveBeenCalledTimes(1);
  });

  it('skips bare keys inside editors but keeps Ctrl/Cmd combinations', () => {
    const registry = createShortcutRegistry();
    const bare = vi.fn();
    const ctrl = vi.fn();
    registry.register(binding('editor.next', 'F8', bare));
    registry.register(binding('sidebar.toggle', 'Ctrl+B', ctrl));

    const input = { tagName: 'INPUT' };
    expect(registry.handle(keyEvent({ key: 'F8' }), input)).toBe(false);
    expect(bare).not.toHaveBeenCalled();
    expect(registry.handle(keyEvent({ ctrlKey: true }), input)).toBe(true);
    expect(ctrl).toHaveBeenCalledTimes(1);
    expect(registry.handle(keyEvent({ key: 'F8' }), { tagName: 'BODY' })).toBe(true);
    expect(bare).toHaveBeenCalledTimes(1);
  });

  it('honours allowInEditable and detects nested contenteditable targets', () => {
    const registry = createShortcutRegistry();
    const handler = vi.fn();
    registry.register(binding('terminal.tab-cycle', 'Tab', handler, { allowInEditable: true }));
    const nested = { tagName: 'SPAN', closest: () => ({ tagName: 'DIV' }) };
    expect(isEditableTarget(nested)).toBe(true);
    expect(registry.handle(keyEvent({ key: 'Tab' }), nested)).toBe(true);
    expect(handler).toHaveBeenCalledTimes(1);

    const contentEditable = { tagName: 'DIV', isContentEditable: true };
    expect(isEditableTarget(contentEditable)).toBe(true);
    expect(isEditableTarget({ tagName: 'BODY' })).toBe(false);
  });

  it('ignores composing IME events and already-prevented events', () => {
    const registry = createShortcutRegistry();
    const handler = vi.fn();
    registry.register(binding('sidebar.toggle', 'Ctrl+B', handler));
    expect(registry.handle(keyEvent({ ctrlKey: true, isComposing: true }), { tagName: 'BODY' })).toBe(false);
    expect(registry.handle(keyEvent({ ctrlKey: true, defaultPrevented: true }), { tagName: 'BODY' })).toBe(false);
    expect(handler).not.toHaveBeenCalled();
  });

  it('exposes the wired terminal/sidebar/composer bindings', () => {
    const combos = Object.fromEntries(ATLAS_SHORTCUT_ACTIONS.map((item) => [item.id, item.combo]));
    expect(combos['terminal.toggle']).toEqual(['Ctrl+`']);
    expect(combos['terminal.new-tab']).toEqual(['Ctrl+Shift+T']);
    expect(combos['sidebar.toggle']).toEqual(['Ctrl+B']);
    expect(combos['composer.focus']).toEqual(['Ctrl+L']);
  });
});

describe('shortcut hook and listener', () => {
  it('registers on mount, updates handlers, and unregisters on unmount', async () => {
    const first = vi.fn();
    const second = vi.fn();
    let view: ReactTestRenderer | null = null;
    const registry = createShortcutRegistry();
    const listeners: Array<(event: KeyboardEvent) => void> = [];
    const target = {
      addEventListener: vi.fn((_type: string, listener: (event: KeyboardEvent) => void) => { listeners.push(listener); }),
      removeEventListener: vi.fn((_type: string, listener: (event: KeyboardEvent) => void) => {
        const index = listeners.indexOf(listener);
        if (index >= 0) listeners.splice(index, 1);
      }),
    };
    const Hooked = ({ handler }: { handler: () => void }) => {
      useGlobalShortcuts([{ id: 'terminal.toggle', combo: 'Ctrl+`', handler }], { registry, target });
      return null;
    };
    await act(async () => { view = create(<Hooked handler={first} />); });
    expect(registry.size).toBe(1);
    expect(listeners).toHaveLength(1);

    const event = keyEvent({ key: '`', ctrlKey: true });
    act(() => listeners[0](event));
    expect(first).toHaveBeenCalledTimes(1);
    expect(event.preventDefault).toHaveBeenCalledTimes(1);

    await act(async () => { view?.update(<Hooked handler={second} />); });
    act(() => listeners[0](keyEvent({ key: '`', ctrlKey: true })));
    expect(second).toHaveBeenCalledTimes(1);

    act(() => view?.unmount());
    expect(registry.size).toBe(0);
    expect(listeners).toHaveLength(0);
  });

  it('installShortcutListener only prevents default when a handler ran', () => {
    const registry = createShortcutRegistry();
    registry.register(binding('sidebar.toggle', 'Ctrl+B', vi.fn()));
    const listeners: Array<(event: KeyboardEvent) => void> = [];
    const target = {
      addEventListener: (_type: string, listener: (event: KeyboardEvent) => void) => { listeners.push(listener); },
      removeEventListener: () => undefined,
    };
    const dispose = installShortcutListener(registry, target);
    const handled = keyEvent({ ctrlKey: true });
    listeners[0](handled);
    expect(handled.preventDefault).toHaveBeenCalledTimes(1);
    const skipped = keyEvent({ key: 'x' });
    listeners[0](skipped);
    expect(skipped.preventDefault).not.toHaveBeenCalled();
    dispose();
  });
});
import { describe, expect, it, vi } from 'vitest';
import {
  ShortcutRegistry,
  acceleratorSignature,
  validateAccelerator,
  type GlobalShortcutAdapter,
} from './shortcutRegistry.js';

type AdapterHarness = {
  adapter: GlobalShortcutAdapter;
  registered: Map<string, () => void>;
  calls: string[];
  occupied: Set<string>;
};

function makeAdapter(occupied: string[] = []): AdapterHarness {
  const registered = new Map<string, () => void>();
  const calls: string[] = [];
  const blocked = new Set(occupied.map((value) => acceleratorSignature(value, 'win32')));
  const adapter: GlobalShortcutAdapter = {
    register(accelerator, handler) {
      calls.push(`register:${accelerator}`);
      const signature = acceleratorSignature(accelerator, 'win32');
      if (blocked.has(signature) || registered.has(signature)) return false;
      registered.set(signature, handler);
      return true;
    },
    unregister(accelerator) {
      calls.push(`unregister:${accelerator}`);
      registered.delete(acceleratorSignature(accelerator, 'win32'));
    },
  };
  return { adapter, registered, calls, occupied: blocked };
}

function makeRegistry(occupied: string[] = []): AdapterHarness & { registry: ShortcutRegistry } {
  const harness = makeAdapter(occupied);
  const registry = new ShortcutRegistry({ adapter: harness.adapter, platform: 'win32' });
  return { ...harness, registry };
}

describe('acceleratorSignature', () => {
  it('treats CommandOrControl and Control as the same chord off macOS', () => {
    expect(acceleratorSignature('CommandOrControl+K', 'win32')).toBe(acceleratorSignature('Control+K', 'win32'));
    expect(acceleratorSignature('CommandOrControl+K', 'linux')).toBe(acceleratorSignature('Control+K', 'linux'));
  });

  it('keeps Command and Control distinct on macOS', () => {
    expect(acceleratorSignature('CommandOrControl+K', 'darwin')).not.toBe(acceleratorSignature('Control+K', 'darwin'));
  });

  it('ignores modifier order and casing', () => {
    expect(acceleratorSignature('Shift+Alt+Control+X', 'win32')).toBe(acceleratorSignature('control+alt+shift+x', 'win32'));
  });
});

describe('validateAccelerator', () => {
  it('accepts the grammar the Settings row exposes', () => {
    expect(validateAccelerator('CommandOrControl+Shift+Space', { platform: 'win32' })).toMatchObject({ ok: true });
    expect(validateAccelerator('Control+Alt+F12', { platform: 'win32' })).toMatchObject({ ok: true });
    expect(validateAccelerator('Super+Comma', { platform: 'win32' })).toMatchObject({ ok: true });
  });

  it('canonicalizes modifier casing and key names', () => {
    const result = validateAccelerator('cTrL+AlT+k', { platform: 'win32' });
    expect(result).toMatchObject({ ok: true, accelerator: 'Control+Alt+K' });
  });

  it('rejects empty, overlong, malformed and modifier-only strings', () => {
    expect(validateAccelerator('', { platform: 'win32' })).toMatchObject({ ok: false, code: 'empty' });
    expect(validateAccelerator(`Control+${'A'.repeat(90)}`, { platform: 'win32' })).toMatchObject({ ok: false, code: 'too-long' });
    expect(validateAccelerator('K', { platform: 'win32' })).toMatchObject({ ok: false, code: 'format' });
    expect(validateAccelerator('Control+Hyper+K', { platform: 'win32' })).toMatchObject({ ok: false, code: 'format' });
    expect(validateAccelerator('Control+Control+K', { platform: 'win32' })).toMatchObject({ ok: false, code: 'format' });
    expect(validateAccelerator('Shift+K', { platform: 'win32' })).toMatchObject({ ok: false, code: 'modifier' });
    expect(validateAccelerator('Control+F25', { platform: 'win32' })).toMatchObject({ ok: false, code: 'key' });
  });

  it('rejects application and OS reserved chords', () => {
    expect(validateAccelerator('Alt+F4', { platform: 'win32' })).toMatchObject({ ok: false, code: 'reserved' });
    expect(validateAccelerator('CommandOrControl+W', { platform: 'win32' })).toMatchObject({ ok: false, code: 'reserved' });
    expect(validateAccelerator('Super+L', { platform: 'win32' })).toMatchObject({ ok: false, code: 'reserved' });
    expect(validateAccelerator('Command+Tab', { platform: 'darwin' })).toMatchObject({ ok: false, code: 'reserved' });
    // The same chord is free on another platform.
    expect(validateAccelerator('Command+Tab', { platform: 'win32' })).toMatchObject({ ok: true });
  });

  it('accepts caller-supplied extra reserved chords', () => {
    expect(validateAccelerator('Control+Alt+Z', { platform: 'win32', reserved: ['Control+Alt+Z'] }))
      .toMatchObject({ ok: false, code: 'reserved' });
  });
});

describe('ShortcutRegistry', () => {
  it('registers a valid accelerator exactly once', () => {
    const harness = makeRegistry();
    const handler = vi.fn();
    const result = harness.registry.register('voice', 'Control+Shift+V', handler);
    expect(result).toMatchObject({ id: 'voice', status: 'registered', previous: null });
    expect(harness.calls).toEqual(['register:Control+Shift+V']);
    expect(harness.registry.get('voice')).toEqual({ id: 'voice', accelerator: 'Control+Shift+V', registered: true });
    harness.registered.get('CONTROL+SHIFT+V')?.();
    expect(handler).toHaveBeenCalledTimes(1);
    harness.registry.dispose();
  });

  it('reports mutual exclusion instead of silently failing at the OS', () => {
    const harness = makeRegistry();
    expect(harness.registry.register('voice', 'Control+Shift+V', () => undefined).status).toBe('registered');
    const conflict = harness.registry.register('screenshot', 'CommandOrControl+Shift+V', () => undefined);
    expect(conflict).toMatchObject({ status: 'conflict', conflictingId: 'voice' });
    expect(harness.calls).toEqual(['register:Control+Shift+V']);
    expect(harness.registry.get('screenshot')).toBeNull();
    harness.registry.dispose();
  });

  it('reports invalid input without touching the OS table', () => {
    const harness = makeRegistry();
    const result = harness.registry.register('voice', 'Shift+V', () => undefined);
    expect(result).toMatchObject({ status: 'invalid', previous: null });
    expect(harness.calls).toEqual([]);
    expect(harness.registry.entriesSnapshot()).toEqual([]);
  });

  it('reports an OS-occupied accelerator as unavailable', () => {
    const harness = makeRegistry(['Control+Shift+V']);
    const result = harness.registry.register('voice', 'Control+Shift+V', () => undefined);
    expect(result).toMatchObject({ status: 'unavailable' });
    expect(result.error).toContain('其他应用');
    expect(harness.registry.get('voice')).toBeNull();
    harness.registry.dispose();
  });

  it('rebinds atomically: new key registered before the old one is released', () => {
    const harness = makeRegistry();
    harness.registry.register('voice', 'Control+Shift+V', () => undefined);
    harness.calls.length = 0;
    const result = harness.registry.rebind('voice', 'Control+Alt+V');
    expect(result).toMatchObject({ status: 'registered', previous: 'Control+Shift+V', accelerator: 'Control+Alt+V' });
    expect(harness.calls).toEqual(['register:Control+Alt+V', 'unregister:Control+Shift+V']);
    expect(harness.registry.get('voice')?.accelerator).toBe('Control+Alt+V');
    harness.registry.dispose();
  });

  it('keeps the previous key when a rebind is invalid, conflicting or unavailable', () => {
    const harness = makeRegistry(['Control+Alt+Q']);
    harness.registry.register('voice', 'Control+Shift+V', () => undefined);
    harness.registry.register('screenshot', 'Control+Shift+X', () => undefined);
    harness.calls.length = 0;

    expect(harness.registry.rebind('voice', 'Shift+V')).toMatchObject({ status: 'invalid' });
    expect(harness.registry.rebind('voice', 'Control+Shift+X')).toMatchObject({ status: 'conflict', conflictingId: 'screenshot' });
    expect(harness.registry.rebind('voice', 'Control+Alt+Q')).toMatchObject({ status: 'unavailable' });

    expect(harness.calls).toEqual(['register:Control+Alt+Q']);
    expect(harness.registry.get('voice')).toEqual({ id: 'voice', accelerator: 'Control+Shift+V', registered: true });
    harness.registered.get('CONTROL+SHIFT+V')?.();
    harness.registry.dispose();
  });

  it('re-passing the current accelerator only swaps the handler', () => {
    const harness = makeRegistry();
    const first = vi.fn();
    const second = vi.fn();
    harness.registry.register('voice', 'Control+Shift+V', first);
    harness.calls.length = 0;
    const result = harness.registry.rebind('voice', 'Control+Shift+V', second);
    expect(result.status).toBe('registered');
    expect(harness.calls).toEqual([]);
    harness.registered.get('CONTROL+SHIFT+V')?.();
    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);
    harness.registry.dispose();
  });

  it('reset re-applies defaults through rebind and keeps handlers', () => {
    const harness = makeRegistry();
    const handler = vi.fn();
    harness.registry.register('voice', 'Control+Alt+V', handler);
    const results = harness.registry.reset([
      { id: 'voice', accelerator: 'Control+Shift+V' },
      { id: 'missing', accelerator: 'Control+Alt+M' },
    ]);
    expect(results[0]).toMatchObject({ status: 'registered', previous: 'Control+Alt+V' });
    expect(results[1]).toMatchObject({ status: 'invalid' });
    harness.registered.get('CONTROL+SHIFT+V')?.();
    expect(handler).toHaveBeenCalledTimes(1);
    harness.registry.dispose();
  });

  it('unregister releases exactly one owner and dispose cleans the rest', () => {
    const harness = makeRegistry();
    harness.registry.register('voice', 'Control+Shift+V', () => undefined);
    harness.registry.register('screenshot', 'Control+Shift+X', () => undefined);
    expect(harness.registry.unregister('voice')).toBe(true);
    expect(harness.registry.unregister('voice')).toBe(false);
    expect([...harness.registered.keys()].sort()).toEqual(['CONTROL+SHIFT+X']);
    harness.registry.dispose();
    expect(harness.registered.size).toBe(0);
    harness.registry.dispose();
    expect(harness.calls.filter((call) => call.startsWith('unregister:'))).toEqual([
      'unregister:Control+Shift+V',
      'unregister:Control+Shift+X',
    ]);
  });

  it('conflictWith ignores the requesting owner and refuses invalid input', () => {
    const harness = makeRegistry();
    harness.registry.register('voice', 'Control+Shift+V', () => undefined);
    expect(harness.registry.conflictWith('Control+Shift+V')).toBe('voice');
    expect(harness.registry.conflictWith('CommandOrControl+Shift+V', 'voice')).toBeNull();
    expect(harness.registry.conflictWith('Shift+V')).toBeNull();
    harness.registry.dispose();
  });

  it('survives adapter exceptions and fails closed', () => {
    const errors: unknown[] = [];
    const registry = new ShortcutRegistry({
      platform: 'win32',
      onError: (error) => { errors.push(error); },
      adapter: {
        register: () => { throw new Error('os exploded'); },
        unregister: () => { throw new Error('os exploded'); },
      },
    });
    const result = registry.register('voice', 'Control+Shift+V', () => undefined);
    expect(result).toMatchObject({ status: 'unavailable' });
    expect(errors).toHaveLength(1);
    expect(registry.get('voice')).toBeNull();
    registry.dispose();
  });
});
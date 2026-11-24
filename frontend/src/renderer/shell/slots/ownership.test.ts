import { describe, expect, it, vi } from 'vitest';
import { SlotRegistry } from './ownership';

describe('SlotRegistry ownership', () => {
  it('orders by order then registration sequence and caches its snapshot', () => {
    const registry = new SlotRegistry<string>();
    registry.register('late', 'late', { owner: 'a', order: 200 });
    registry.register('first', 'first', { owner: 'a', order: 10 });
    registry.register('tie', 'tie', { owner: 'a', order: 10 });
    const snapshot = registry.snapshot();
    expect(snapshot.map((entry) => entry.key)).toEqual(['first', 'tie', 'late']);
    // useSyncExternalStore requires a stable identity until a mutation lands.
    expect(registry.snapshot()).toBe(snapshot);
  });

  it('refuses a different owner on the same key and lets the owner replace its own', () => {
    const registry = new SlotRegistry<string>();
    const disposeFirst = registry.register('seat', 'one', { owner: 'ext.a' });
    expect(() => registry.register('seat', 'two', { owner: 'ext.b' })).toThrow(/already owned by "ext.a"/);

    const disposeReplacement = registry.register('seat', 'two', { owner: 'ext.a' });
    disposeFirst();
    // The stale disposer must not remove the replacement.
    expect(registry.get('seat')?.value).toBe('two');
    disposeReplacement();
    expect(registry.has('seat')).toBe(false);
  });

  it('allows an intentional override in replace mode', () => {
    const registry = new SlotRegistry<string>({ duplicate: 'replace' });
    registry.register('seat', 'builtin', { owner: 'core' });
    const dispose = registry.register('seat', 'plugin', { owner: 'ext', order: 1 });
    expect(registry.get('seat')?.value).toBe('plugin');
    dispose();
    // Removing the override does not resurrect the shadowed entry.
    expect(registry.has('seat')).toBe(false);
  });

  it('rejects empty keys and owners', () => {
    const registry = new SlotRegistry<string>();
    expect(() => registry.register('', 'x', { owner: 'a' })).toThrow(/empty/);
    expect(() => registry.register('seat', 'x', { owner: '  ' })).toThrow(/owner/);
  });

  it('cleans every seat of one owner and notifies subscribers once per change', () => {
    const registry = new SlotRegistry<string>();
    const listener = vi.fn();
    const unsubscribe = registry.subscribe(listener);
    registry.register('a', 'a', { owner: 'ext' });
    registry.register('b', 'b', { owner: 'ext' });
    registry.register('c', 'c', { owner: 'other' });
    expect(listener).toHaveBeenCalledTimes(3);
    expect(registry.unregisterOwner('ext')).toBe(2);
    expect(listener).toHaveBeenCalledTimes(4);
    expect([...registry.snapshot()].map((entry) => entry.key)).toEqual(['c']);
    unsubscribe();
    registry.clear();
    expect(listener).toHaveBeenCalledTimes(4);
  });
});
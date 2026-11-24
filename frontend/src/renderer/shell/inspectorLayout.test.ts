import { afterEach, describe, expect, it } from 'vitest';
import { InspectorLayoutPersistence, inspectorLayoutKey, moveInspectorFloat, readInspectorLayout, writeInspectorLayout } from './inspectorLayout';

afterEach(() => { Reflect.deleteProperty(globalThis, 'localStorage'); });

describe('inspector per-session layout', () => {
  it('stores dock, split tab, and active tab separately for each conversation', () => {
    const values = new Map<string, string>();
    Object.defineProperty(globalThis, 'localStorage', {
      configurable: true,
      value: { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value) },
    });
    writeInspectorLayout('chat/one', { version: 1, tab: 'files', splitTab: 'overview', floating: true, floatPosition: null });

    expect(inspectorLayoutKey('chat/one')).not.toBe(inspectorLayoutKey('chat/two'));
    expect(readInspectorLayout('chat/one')).toEqual({ version: 1, tab: 'files', splitTab: 'overview', floating: true, floatPosition: null });
    expect(readInspectorLayout('chat/two')).toEqual({ version: 1, tab: 'artifacts', splitTab: null, floating: false, floatPosition: null });
  });

  it('persists a floating panel position independently for each conversation', () => {
    const values = new Map<string, string>();
    Object.defineProperty(globalThis, 'localStorage', {
      configurable: true,
      value: { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value) },
    });
    writeInspectorLayout('chat/one', { version: 1, tab: 'files', splitTab: null, floating: true, floatPosition: { left: 180, top: 72 } });

    expect(readInspectorLayout('chat/one').floatPosition).toEqual({ left: 180, top: 72 });
    expect(readInspectorLayout('chat/two').floatPosition).toBeNull();
  });

  it('keeps a dragged floating panel within the visible viewport', () => {
    expect(moveInspectorFloat({ left: 180, top: 72 }, { x: 55, y: -12 }, { width: 1200, height: 800 }))
      .toEqual({ left: 235, top: 60 });
    expect(moveInspectorFloat({ left: 1150, top: 790 }, { x: 100, y: 100 }, { width: 1200, height: 800 }))
      .toEqual({ left: 1080, top: 752 });
  });

  it('recovers safely from invalid or old layout data', () => {
    Object.defineProperty(globalThis, 'localStorage', {
      configurable: true,
      value: { getItem: () => '{bad json' },
    });
    expect(readInspectorLayout('chat/one')).toEqual({ version: 1, tab: 'artifacts', splitTab: null, floating: false, floatPosition: null });
  });

  it('ignores stale writes after the active conversation changes', () => {
    const values = new Map<string, string>();
    const storage = { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value) };
    const persistence = new InspectorLayoutPersistence(storage);
    const first = persistence.activate('chat/one');
    expect(persistence.persist(first, { version: 1, tab: 'files', splitTab: 'overview', floating: true, floatPosition: { left: 120, top: 48 } })).toBe(true);
    const second = persistence.activate('chat/two');
    expect(persistence.persist(first, { version: 1, tab: 'terminal', splitTab: null, floating: true, floatPosition: null })).toBe(false);
    expect(persistence.persist(second, { version: 1, tab: 'browser', splitTab: null, floating: false, floatPosition: null })).toBe(true);
    expect(readInspectorLayout('chat/one', undefined, undefined, storage).tab).toBe('files');
    expect(readInspectorLayout('chat/two', undefined, undefined, storage).tab).toBe('browser');
  });

  it('validates primary and split tabs against the active registry and removes duplicate splits', () => {
    const values = new Map([[inspectorLayoutKey('chat/one'), JSON.stringify({ version: 1, tab: 'removed-plugin-tab', splitTab: 'overview', floating: true })]]);
    const storage = { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value) };
    const valid = new Set(['artifacts', 'overview', 'plugin:known']);
    expect(readInspectorLayout('chat/one', valid, undefined, storage)).toEqual({ version: 1, tab: 'artifacts', splitTab: 'overview', floating: true, floatPosition: null });
    writeInspectorLayout('chat/one', { version: 1, tab: 'plugin:known', splitTab: 'plugin:known', floating: false, floatPosition: null }, valid, undefined, storage);
    expect(readInspectorLayout('chat/one', valid, undefined, storage).splitTab).toBeNull();
    expect(readInspectorLayout('chat/one', new Set(['artifacts', 'overview']), undefined, storage).tab).toBe('artifacts');
  });

  it('clamps a restored floating panel to the current viewport while retaining docked float ownership per conversation', () => {
    const values = new Map([[inspectorLayoutKey('chat/one'), JSON.stringify({ version: 1, tab: 'files', splitTab: null, floating: true, floatPosition: { left: 3000, top: 1800 } })]]);
    const storage = { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value) };
    expect(readInspectorLayout('chat/one', undefined, { width: 1000, height: 700 }, storage).floatPosition).toEqual({ left: 880, top: 652 });
    writeInspectorLayout('chat/one', { version: 1, tab: 'files', splitTab: null, floating: false, floatPosition: { left: 500, top: 300 } }, undefined, undefined, storage);
    expect(readInspectorLayout('chat/one', undefined, { width: 1000, height: 700 }, storage)).toMatchObject({ floating: false, floatPosition: { left: 500, top: 300 } });
    expect(readInspectorLayout('chat/two', undefined, undefined, storage).floatPosition).toBeNull();
  });
});

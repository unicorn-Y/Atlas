import { describe, expect, it, vi } from 'vitest';
import { createSessionDataView, DataViewTypeFilter, ProjectedSnapshot, type SnapshotSource } from './index';

describe('DataViewTypeFilter', () => {
  const rows = [
    { key: 'turn', depth: 0, disclosure: 'closed' as const },
    { key: 'step', parent: 'turn', depth: 1 },
    { key: 'tool', parent: 'step', depth: 2 },
    { key: 'other', depth: 0 },
  ];
  it('retains matching nested data and opens contextual ancestors', () => {
    const result = new DataViewTypeFilter(' *TOOL* ').apply(rows, key => ({ turn: 'Turn', step: 'AssistantStep', tool: 'ToolCall', other: 'Message' })[key]);
    expect(result.matches).toEqual(new Set(['tool']));
    expect(result.rows.map(row => row.key)).toEqual(['turn', 'step', 'tool']);
    expect(result.rows[0]?.disclosure).toBe('open');
  });
  it('suggests distinct types from the full row collection', async () => {
    expect(await new DataViewTypeFilter('mes').suggest(rows, key => ({ turn: 'Turn', step: 'Message', tool: 'Message', other: undefined })[key]))
      .toEqual(['Message']);
  });
  it('keeps an empty query unrestricted', () => {
    expect(new DataViewTypeFilter(' *** ').apply(rows, () => undefined).rows).toBe(rows);
  });
});

describe('session data view lifecycle', () => {
  function sourceWith(value: { id: number }) {
    let current = value;
    const listeners = new Set<() => void>();
    const unsubscribe = vi.fn(() => listeners.clear());
    const source: SnapshotSource<{ id: number }> = {
      getSnapshot: () => current,
      subscribe: listener => { listeners.add(listener); return () => listeners.delete(listener); },
    };
    return { source, listeners, unsubscribe, set: (next: { id: number }) => { current = next; for (const fn of listeners) fn(); } };
  }

  it('shares a page request and reports actual snapshot growth', async () => {
    const store = sourceWith({ id: 1 });
    let release!: () => void;
    const loadOlder = vi.fn(() => new Promise<void>(resolve => { release = resolve; }));
    const view = createSessionDataView({ source: store.source, state: () => ({ hasMore: true, loadingOlder: false }), loadOlder });
    const first = view.loadOlder();
    const second = view.loadOlder();
    expect(loadOlder).toHaveBeenCalledTimes(1);
    store.set({ id: 0 });
    release();
    await expect(first).resolves.toBe('grew');
    await expect(second).resolves.toBe('grew');
    view.close();
    expect(view.signal.aborted).toBe(true);
  });

  it('disposes its host subscription on close and treats no growth as retry/exhaustion', async () => {
    const store = sourceWith({ id: 1 });
    const dispose = vi.fn();
    const source = { ...store.source, subscribe: (listener: () => void) => { store.source.subscribe(listener); return dispose; } };
    let hasMore = true;
    const view = createSessionDataView({ source, state: () => ({ hasMore, loadingOlder: false }), loadOlder: async () => undefined });
    await expect(view.loadOlder()).resolves.toBe('retry');
    hasMore = false;
    await expect(view.loadOlder()).resolves.toBe('exhausted');
    view.close();
    view.close();
    expect(dispose).toHaveBeenCalledTimes(1);
  });

  it('projects once per source identity and preserves undefined', () => {
    const store = sourceWith({ id: 1 });
    const project = vi.fn(value => ({ label: String(value.id) }));
    const snapshot = new ProjectedSnapshot(store.source, project);
    expect(snapshot.getSnapshot()).toBe(snapshot.getSnapshot());
    expect(project).toHaveBeenCalledTimes(1);
    store.set({ id: 2 });
    expect(snapshot.getSnapshot()).toEqual({ label: '2' });
    expect(project).toHaveBeenCalledTimes(2);
  });
});

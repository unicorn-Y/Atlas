import { describe, expect, it, vi } from 'vitest';
import { boundedRows, createSessionDataView, DataViewTypeFilter, ProjectedSnapshot, type SnapshotSource } from './index';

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

  it('reports a pager failure to the host and stays retryable', async () => {
    const store = sourceWith({ id: 1 });
    const onError = vi.fn();
    const loadOlder = vi.fn<() => Promise<void>>()
      .mockRejectedValueOnce(new Error('offline'))
      .mockImplementationOnce(async () => { store.set({ id: 0 }); });
    const view = createSessionDataView({
      source: store.source,
      state: () => ({ hasMore: true, loadingOlder: false }),
      loadOlder,
      onError,
    });
    await expect(view.loadOlder()).resolves.toBe('retry');
    expect(onError).toHaveBeenCalledTimes(1);
    expect(String((onError.mock.calls[0] as [unknown])[0])).toContain('offline');
    await expect(view.loadOlder()).resolves.toBe('grew');
    expect(loadOlder).toHaveBeenCalledTimes(2);
    view.close();
  });

  it('does not report failures after the view is closed', async () => {
    const store = sourceWith({ id: 1 });
    let reject!: (error: Error) => void;
    const onError = vi.fn();
    const view = createSessionDataView({
      source: store.source,
      state: () => ({ hasMore: true, loadingOlder: false }),
      loadOlder: () => new Promise<void>((_resolve, fail) => { reject = fail; }),
      onError,
    });
    const pending = view.loadOlder();
    view.close();
    reject(new Error('late failure'));
    await expect(pending).resolves.toBe('retry');
    expect(onError).not.toHaveBeenCalled();
  });
});

describe('boundedRows', () => {
  it('returns the original list when it fits and a head slice with the remainder count otherwise', () => {
    const rows = [1, 2, 3];
    expect(boundedRows(rows, 5)).toEqual({ rows, hidden: 0, total: 3 });
    const bounded = boundedRows(rows, 2);
    expect(bounded.rows).toEqual([1, 2]);
    expect(bounded.hidden).toBe(1);
    expect(bounded.total).toBe(3);
  });

  it('treats a non-finite or negative limit as an empty window', () => {
    expect(boundedRows([1, 2], Number.NaN)).toEqual({ rows: [], hidden: 2, total: 2 });
    expect(boundedRows([1, 2], -4)).toEqual({ rows: [], hidden: 2, total: 2 });
  });
});

import { describe, expect, it } from 'vitest';
import {
  BrowserTabResidencyRegistry,
  type BrowserTabResidencyInputState,
} from './browserTabResidency.js';

function state(tabs: BrowserTabResidencyInputState['tabs'], activeId: string | null = null): BrowserTabResidencyInputState {
  return { tabs, activeId };
}

function tab(overrides: Partial<BrowserTabResidencyInputState['tabs'][number]> = {}): BrowserTabResidencyInputState['tabs'][number] {
  return {
    id: 'browser-1',
    url: 'https://example.test/',
    title: 'Example',
    live: true,
    residency: 'visible',
    webContentsId: 11,
    ...overrides,
  };
}

describe('BrowserTabResidencyRegistry cross-window records', () => {
  it('records each window independently and reports totals', () => {
    const registry = new BrowserTabResidencyRegistry(() => 1000);
    const first = registry.attach('window-1');
    const second = registry.attach('window-2');
    first.sync(state([tab({ id: 'browser-1', residency: 'visible' })]), 'created');
    second.sync(state([
      tab({ id: 'browser-1', residency: 'background', live: true }),
      tab({ id: 'browser-2', residency: 'suspended', live: false, webContentsId: 0, url: 'https://two.test/' }),
    ]), 'created');

    const snapshot = registry.snapshot();
    expect(snapshot.windows.map((entry) => entry.windowId)).toEqual(['window-1', 'window-2']);
    expect(snapshot.totals).toEqual({ windows: 2, tabs: 3, live: 2, suspended: 1 });
    expect(registry.recordsForWindow('window-1')[0]).toMatchObject({
      key: 'window-1:browser-1', state: 'live-visible', live: true, orphaned: false,
    });
    expect(registry.recordsForWindow('window-2')[0]).toMatchObject({ state: 'live-background' });
    expect(registry.recordsForWindow('window-2')[1]).toMatchObject({ state: 'suspended', live: false });
  });

  it('keeps a closed window’s tabs as suspended orphans and fences late updates', () => {
    const registry = new BrowserTabResidencyRegistry(() => 2000);
    const lease = registry.attach('window-1');
    lease.sync(state([tab()]), 'created');
    lease.close('window-destroyed');

    expect(lease.active).toBe(false);
    const [record] = registry.recordsForWindow('window-1');
    expect(record).toMatchObject({
      state: 'suspended', live: false, webContentsId: 0, orphaned: true,
    });
    expect(registry.snapshot().windows[0]).toMatchObject({ state: 'closed', generation: 1 });

    // A late callback from the destroyed host must not resurrect live state.
    lease.sync(state([tab({ live: true })]), 'late');
    expect(registry.recordsForWindow('window-1')[0]).toMatchObject({ state: 'suspended', orphaned: true });
  });

  it('adopts an orphaned shell into a new window with a fresh generation', () => {
    const registry = new BrowserTabResidencyRegistry(() => 3000);
    const oldLease = registry.attach('window-1');
    oldLease.sync(state([tab({ id: 'browser-7', url: 'https://adopt.test/' })]), 'created');
    oldLease.close();

    const nextLease = registry.attach('window-2');
    const adopted = nextLease.adopt('window-1:browser-7');
    expect(adopted).toMatchObject({
      key: 'window-2:browser-7', windowId: 'window-2', state: 'restoring', orphaned: false,
      generation: nextLease.generation,
    });
    expect(registry.recordsForWindow('window-2')).toHaveLength(1);
    expect(registry.recordsForWindow('window-1')).toHaveLength(0);
    expect(registry.orphans()).toEqual([]);
  });

  it('models the ZCode suspend-pending -> suspended transition for reclaimed views', () => {
    const registry = new BrowserTabResidencyRegistry(() => 4000);
    const lease = registry.attach('window-1');
    lease.sync(state([tab({ residency: 'background', live: true })]), 'created');
    // The view was reclaimed but the host has not published its final state yet.
    lease.sync(state([tab({ residency: 'suspended', live: false, webContentsId: 0 })]), 'evicted');
    expect(registry.recordsForWindow('window-1')[0].state).toBe('suspend-pending');
    lease.sync(state([tab({ residency: 'suspended', live: false, webContentsId: 0 })]), 'state');
    expect(registry.recordsForWindow('window-1')[0].state).toBe('suspended');
  });

  it('drops records for tabs the host closed instead of orphaning them', () => {
    const registry = new BrowserTabResidencyRegistry(() => 5000);
    const lease = registry.attach('window-1');
    lease.sync(state([tab({ id: 'browser-1' }), tab({ id: 'browser-2', webContentsId: 12 })]), 'created');
    lease.sync(state([tab({ id: 'browser-2', webContentsId: 12 })]), 'closed');
    expect(registry.recordsForWindow('window-1').map((record) => record.tabId)).toEqual(['browser-2']);
  });
});
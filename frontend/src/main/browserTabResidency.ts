/**
 * Cross-window browser tab residency records.
 *
 * A `BrowserHost` owns the WebContentsViews of one window. ZCode's desktop
 * runtime additionally keeps a coordinator-level record of where every tab
 * lives (`live-visible` / `live-background` / `suspend-pending` / `suspended` /
 * `restoring`), which lets a second window (or a later window after the first
 * closed) reason about which tabs are still resident and which only exist as
 * durable shells.
 *
 * This registry is the Atlas equivalent of that record keeping. It is a pure
 * main-process store: hosts attach a generation-fenced lease, publish their
 * state after every lifecycle change, and close the lease when their window is
 * gone. Records of a closed window become `suspended`/orphaned instead of
 * disappearing, so a new window can list or adopt them. No Electron or React
 * dependency lives here.
 */

export type BrowserTabResidencyState =
  | 'live-visible'
  | 'live-background'
  | 'suspend-pending'
  | 'suspended'
  | 'restoring';

export interface BrowserTabResidencyRecord {
  /** Stable cross-window key: `<windowId>:<tabId>`. */
  key: string;
  windowId: string;
  tabId: string;
  url: string;
  title: string;
  state: BrowserTabResidencyState;
  live: boolean;
  webContentsId: number;
  /** Window generation that produced this record; stale updates are ignored. */
  generation: number;
  /** True after the owning window closed (the record is kept as a shell). */
  orphaned: boolean;
  updatedAt: number;
}

export interface BrowserTabResidencyWindowRecord {
  windowId: string;
  state: 'open' | 'closed';
  generation: number;
  openedAt: number;
  closedAt: number | null;
  tabs: BrowserTabResidencyRecord[];
}

export interface BrowserTabResidencySnapshot {
  windows: BrowserTabResidencyWindowRecord[];
  totals: {
    windows: number;
    tabs: number;
    live: number;
    suspended: number;
  };
}

/** Minimal state shape the registry consumes (matches `BrowserHostState`). */
export interface BrowserTabResidencyInputTab {
  id: string;
  url: string;
  title: string;
  live: boolean;
  residency: 'visible' | 'background' | 'suspended';
  webContentsId: number;
}

export interface BrowserTabResidencyInputState {
  tabs: readonly BrowserTabResidencyInputTab[];
  activeId: string | null;
}

/** What a `BrowserHost` needs from the registry; one lease per live host. */
export interface BrowserTabResidencyLease {
  readonly windowId: string;
  readonly generation: number;
  readonly active: boolean;
  /** Publish the host's complete tab state. Reasons are audit labels only. */
  sync(state: BrowserTabResidencyInputState, reason?: string): void;
  /** Mark tabs as being rebuilt before their first live sync. */
  restoring(tabIds: readonly string[]): void;
  /** Adopt one orphaned record into this window (cross-window recovery). */
  adopt(tabKey: string): BrowserTabResidencyRecord | null;
  /** Mark this window closed; every record is retained as a suspended shell. */
  close(reason?: string): void;
}

interface WindowEntry {
  windowId: string;
  state: 'open' | 'closed';
  generation: number;
  openedAt: number;
  closedAt: number | null;
  tabs: Map<string, BrowserTabResidencyRecord>;
}

function recordKey(windowId: string, tabId: string): string {
  return `${windowId}:${tabId}`;
}

function stateFor(
  tab: BrowserTabResidencyInputTab,
  previous: BrowserTabResidencyState | undefined,
): BrowserTabResidencyState {
  if (tab.live) {
    return tab.residency === 'visible' ? 'live-visible' : 'live-background';
  }
  // Keep one ZCode-style `suspend-pending` observation before declaring a live
  // background tab fully suspended. It makes short-lived state changes visible
  // to observers without ever claiming a dead view is still live.
  if (previous === 'live-background') return 'suspend-pending';
  return 'suspended';
}

function normalizeUrl(value: unknown): string {
  if (typeof value !== 'string' || !value) return '';
  try {
    const parsed = new URL(value);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : '';
  } catch {
    return '';
  }
}

export class BrowserTabResidencyRegistry {
  private readonly windows = new Map<string, WindowEntry>();
  private nextGeneration = 1;

  constructor(private readonly now: () => number = Date.now) {}

  /** Register a live window and return the generation-fenced lease for its host. */
  attach(windowId: string): BrowserTabResidencyLease {
    const id = String(windowId || '').trim() || `window-${this.nextGeneration}`;
    const existing = this.windows.get(id);
    if (existing?.state === 'open') existing.state = 'closed';
    const generation = this.nextGeneration++;
    const entry: WindowEntry = {
      windowId: id,
      state: 'open',
      generation,
      openedAt: this.now(),
      closedAt: null,
      tabs: new Map(),
    };
    // A re-opened window keeps orphaned shells that were not adopted elsewhere.
    if (existing) {
      for (const [key, record] of existing.tabs) {
        if (record.orphaned) entry.tabs.set(key, record);
      }
    }
    this.windows.set(id, entry);
    return this.lease(entry);
  }

  /** Records for one window, including orphaned shells of a closed window. */
  recordsForWindow(windowId: string): BrowserTabResidencyRecord[] {
    const entry = this.windows.get(String(windowId || ''));
    return entry ? [...entry.tabs.values()].map((record) => ({ ...record })) : [];
  }

  /** Every orphaned record (a closed window's surviving tab shells). */
  orphans(): BrowserTabResidencyRecord[] {
    const records: BrowserTabResidencyRecord[] = [];
    for (const entry of this.windows.values()) {
      for (const record of entry.tabs.values()) if (record.orphaned) records.push({ ...record });
    }
    return records;
  }

  snapshot(): BrowserTabResidencySnapshot {
    const windows: BrowserTabResidencyWindowRecord[] = [];
    let tabs = 0;
    let live = 0;
    let suspended = 0;
    for (const entry of this.windows.values()) {
      const records = [...entry.tabs.values()].map((record) => ({ ...record }));
      windows.push({
        windowId: entry.windowId,
        state: entry.state,
        generation: entry.generation,
        openedAt: entry.openedAt,
        closedAt: entry.closedAt,
        tabs: records,
      });
      tabs += records.length;
      live += records.filter((record) => record.live && !record.orphaned).length;
      suspended += records.filter((record) => !record.live || record.orphaned).length;
    }
    return {
      windows,
      totals: { windows: windows.length, tabs, live, suspended },
    };
  }

  /** Test/lifecycle helper: drop all windows without touching live hosts. */
  reset(): void {
    this.windows.clear();
    this.nextGeneration = 1;
  }

  private lease(entry: WindowEntry): BrowserTabResidencyLease {
    const registry = this;
    let active = true;
    return {
      get windowId() { return entry.windowId; },
      get generation() { return entry.generation; },
      get active() { return active && entry.state === 'open'; },
      sync(state, reason = 'state') {
        if (!active || entry.state !== 'open') return;
        const seen = new Set<string>();
        for (const tab of state.tabs) {
          const tabId = String(tab.id || '');
          if (!tabId) continue;
          const key = recordKey(entry.windowId, tabId);
          seen.add(key);
          const previous = entry.tabs.get(key);
          const nextState = stateFor(tab, previous?.state);
          entry.tabs.set(key, {
            key,
            windowId: entry.windowId,
            tabId,
            url: normalizeUrl(tab.url) || previous?.url || '',
            title: String(tab.title || previous?.title || '').slice(0, 300),
            state: nextState,
            live: Boolean(tab.live),
            webContentsId: Number(tab.webContentsId) || 0,
            generation: entry.generation,
            orphaned: false,
            updatedAt: registry.now(),
          });
        }
        // A tab that disappeared from a live host was closed, not suspended.
        for (const key of [...entry.tabs.keys()]) {
          if (!seen.has(key)) entry.tabs.delete(key);
        }
        // `reason` is intentionally an audit-only label; the record state is
        // always derived from the authoritative host snapshot.
        void reason;
      },
      restoring(tabIds) {
        if (!active || entry.state !== 'open') return;
        for (const tabId of tabIds) {
          const id = String(tabId || '');
          if (!id) continue;
          const key = recordKey(entry.windowId, id);
          const previous = entry.tabs.get(key);
          entry.tabs.set(key, {
            key,
            windowId: entry.windowId,
            tabId: id,
            url: previous?.url ?? '',
            title: previous?.title ?? '',
            state: 'restoring',
            live: false,
            webContentsId: 0,
            generation: entry.generation,
            orphaned: false,
            updatedAt: registry.now(),
          });
        }
      },
      adopt(tabKey) {
        if (!active || entry.state !== 'open') return null;
        const key = String(tabKey || '');
        let source: BrowserTabResidencyRecord | undefined;
        for (const candidate of registry.windows.values()) {
          const record = candidate.tabs.get(key);
          if (record?.orphaned) {
            source = record;
            candidate.tabs.delete(key);
            break;
          }
        }
        if (!source) return null;
        const adopted: BrowserTabResidencyRecord = {
          ...source,
          key: recordKey(entry.windowId, source.tabId),
          windowId: entry.windowId,
          state: 'restoring',
          live: false,
          webContentsId: 0,
          generation: entry.generation,
          orphaned: false,
          updatedAt: registry.now(),
        };
        entry.tabs.set(adopted.key, adopted);
        return { ...adopted };
      },
      close(reason = 'window-closed') {
        if (!active) return;
        active = false;
        entry.state = 'closed';
        entry.closedAt = registry.now();
        for (const [key, record] of entry.tabs) {
          entry.tabs.set(key, {
            ...record,
            state: 'suspended',
            live: false,
            webContentsId: 0,
            orphaned: true,
            updatedAt: registry.now(),
          });
        }
        void reason;
      },
    };
  }
}

/** Process-wide registry used by the Electron main process. */
export const browserTabResidencyRegistry = new BrowserTabResidencyRegistry();

export function browserTabResidencySnapshot(): BrowserTabResidencySnapshot {
  return browserTabResidencyRegistry.snapshot();
}
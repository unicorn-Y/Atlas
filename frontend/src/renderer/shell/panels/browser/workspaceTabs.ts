/**
 * Per-workspace browser tab shells.
 *
 * The Inspector mounts one BrowserPanel for every conversation, while App keeps a
 * single global `browserUrl`. Persisting the tab list keyed by the active
 * workspace makes project A's tabs and address bar independent from project B's,
 * and restores them when the same project is opened again. Only HTTP(S) page
 * shells are stored: no cookies, DOM, local files, or design-mode state.
 */

export interface PersistedBrowserViewport {
  /** Preset id or `custom` (free-size). */
  id: string;
  width?: number;
  height?: number;
}

export interface PersistedBrowserTab {
  initialUrl: string;
  url: string;
  address: string;
  title: string;
  zoom: number;
  lastActivatedAt: number;
  /** Per-tab responsive viewport, restored with the tab. */
  viewport?: PersistedBrowserViewport;
}

const VIEWPORT_IDS = new Set(['fit', 'phone', 'tablet', 'laptop', 'desktop', 'custom']);

function sanitizeViewport(raw: unknown): PersistedBrowserViewport | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const value = raw as Record<string, unknown>;
  const id = typeof value.id === 'string' && VIEWPORT_IDS.has(value.id) ? value.id : '';
  if (!id) return undefined;
  if (id !== 'custom') return { id };
  const clamp = (item: unknown) => typeof item === 'number' && Number.isFinite(item)
    ? Math.max(320, Math.min(4096, Math.round(item)))
    : undefined;
  const width = clamp(value.width);
  const height = clamp(value.height);
  return width && height ? { id, width, height } : { id };
}

export interface BrowserWorkspaceSnapshot {
  version: 1;
  tabs: PersistedBrowserTab[];
  activeIndex: number;
}

const STORAGE_PREFIX = 'atlas.browser.tabs.v1:';
export const MAX_PERSISTED_BROWSER_TABS = 32;

/** Stable storage key for one workspace path. Windows paths are case-insensitive. */
export function browserWorkspaceKey(workspace: string | null | undefined): string | null {
  const raw = typeof workspace === 'string' ? workspace.trim() : '';
  if (!raw) return null;
  let normalized = raw.replace(/\\/g, '/').replace(/\/+$/, '');
  if (/^[a-z]:\//i.test(normalized)) normalized = normalized.toLowerCase();
  return normalized || null;
}

function storage(): Storage | null {
  try {
    return typeof window !== 'undefined' && window.localStorage ? window.localStorage : null;
  } catch {
    return null;
  }
}

function isHttpUrl(value: unknown): value is string {
  if (typeof value !== 'string' || !value) return false;
  try {
    const parsed = new URL(value);
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

function sanitizeTab(raw: unknown): PersistedBrowserTab | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const tab = raw as Record<string, unknown>;
  const initialUrl = isHttpUrl(tab.initialUrl) ? tab.initialUrl : '';
  const url = isHttpUrl(tab.url) ? tab.url : initialUrl;
  const address = isHttpUrl(tab.address) ? tab.address : url;
  if (!initialUrl || !url) return null;
  const viewport = sanitizeViewport(tab.viewport);
  return {
    initialUrl,
    url,
    address,
    title: typeof tab.title === 'string' ? tab.title.slice(0, 300) : '',
    zoom: typeof tab.zoom === 'number' && Number.isFinite(tab.zoom) ? Math.max(0.25, Math.min(5, tab.zoom)) : 1,
    lastActivatedAt: typeof tab.lastActivatedAt === 'number' && Number.isFinite(tab.lastActivatedAt)
      ? tab.lastActivatedAt
      : 0,
    ...(viewport ? { viewport } : {}),
  };
}

/** Load the saved snapshot for a workspace; null when there is none or it is invalid. */
export function loadWorkspaceTabs(workspace: string | null | undefined): BrowserWorkspaceSnapshot | null {
  const key = browserWorkspaceKey(workspace);
  const store = storage();
  if (!key || !store) return null;
  try {
    const parsed = JSON.parse(store.getItem(`${STORAGE_PREFIX}${encodeURIComponent(key)}`) || 'null') as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    const record = parsed as Record<string, unknown>;
    if (record.version !== 1 || !Array.isArray(record.tabs)) return null;
    const tabs = record.tabs.slice(0, MAX_PERSISTED_BROWSER_TABS)
      .map(sanitizeTab)
      .filter((tab): tab is PersistedBrowserTab => tab !== null);
    if (!tabs.length) return null;
    const activeIndex = typeof record.activeIndex === 'number' && Number.isInteger(record.activeIndex)
      ? Math.max(0, Math.min(tabs.length - 1, record.activeIndex))
      : 0;
    return { version: 1, tabs, activeIndex };
  } catch {
    return null;
  }
}

/** Save the current tabs for a workspace; an all-blank panel clears the snapshot. */
export function saveWorkspaceTabs(
  workspace: string | null | undefined,
  tabs: Array<PersistedBrowserTab & { id?: number }>,
  activeTabId?: number,
): void {
  const key = browserWorkspaceKey(workspace);
  const store = storage();
  if (!key || !store) return;
  const persistable = tabs
    .filter((tab) => isHttpUrl(tab.initialUrl))
    .slice(0, MAX_PERSISTED_BROWSER_TABS);
  if (!persistable.length) {
    try { store.removeItem(`${STORAGE_PREFIX}${encodeURIComponent(key)}`); } catch { /* storage unavailable */ }
    return;
  }
  const activeIndex = Math.max(0, persistable.findIndex((tab) => tab.id === activeTabId));
  const snapshot: BrowserWorkspaceSnapshot = {
    version: 1,
    tabs: persistable.map((tab) => sanitizeTab(tab)).filter((tab): tab is PersistedBrowserTab => tab !== null),
    activeIndex: Math.min(activeIndex, Math.max(0, persistable.length - 1)),
  };
  try {
    store.setItem(`${STORAGE_PREFIX}${encodeURIComponent(key)}`, JSON.stringify(snapshot));
  } catch {
    /* preferences are best effort; the panel keeps working without storage */
  }
}

/** Drop one workspace's saved tabs (used when every tab is closed). */
export function clearWorkspaceTabs(workspace: string | null | undefined): void {
  const key = browserWorkspaceKey(workspace);
  const store = storage();
  if (!key || !store) return;
  try { store.removeItem(`${STORAGE_PREFIX}${encodeURIComponent(key)}`); } catch { /* storage unavailable */ }
}

export type InspectorLayout = {
  version: 1;
  tab: string;
  splitTab: string | null;
  floating: boolean;
  floatPosition: { left: number; top: number } | null;
};

export interface InspectorLayoutSnapshot {
  readonly conversationId: string;
  /** Invalidates writes from effects created for an earlier conversation. */
  readonly revision: number;
  readonly layout: InspectorLayout;
}

export interface InspectorLayoutStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface InspectorLayoutViewport { width: number; height: number }

const STORAGE_PREFIX = 'atlas.inspector.layout.';
const DEFAULT_LAYOUT: InspectorLayout = { version: 1, tab: 'artifacts', splitTab: null, floating: false, floatPosition: null };
const BUILTIN_TABS = new Set(['tabs', 'overview', 'artifacts', 'deliverables', 'activity', 'trajectory', 'goals', 'stats', 'approvals', 'changes', 'rollout', 'android', 'files', 'treemap', 'preview', 'canvas', 'specs', 'terminal', 'browser', 'context', 'processes', 'dashboard']);
const TAB_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$/;

export function inspectorLayoutKey(conversationId: string): string {
  return `${STORAGE_PREFIX}${encodeURIComponent(conversationId)}`;
}

export function moveInspectorFloat(origin: { left: number; top: number }, delta: { x: number; y: number }, viewport: InspectorLayoutViewport) {
  return clampInspectorFloat({ left: origin.left + delta.x, top: origin.top + delta.y }, viewport);
}

/** Keep the draggable header reachable after restoring a layout on a smaller display. */
export function clampInspectorFloat(position: { left: number; top: number }, viewport: InspectorLayoutViewport) {
  const width = Number.isFinite(viewport.width) ? Math.max(120, viewport.width) : 120;
  const height = Number.isFinite(viewport.height) ? Math.max(48, viewport.height) : 48;
  return {
    left: Math.round(Math.max(0, Math.min(width - 120, Number.isFinite(position.left) ? position.left : 0))),
    top: Math.round(Math.max(0, Math.min(height - 48, Number.isFinite(position.top) ? position.top : 0))),
  };
}

/** Read and normalize persisted layout; callers pass the currently registered tab ids. */
export function readInspectorLayout(
  conversationId: string,
  validTabs: ReadonlySet<string> = BUILTIN_TABS,
  viewport?: InspectorLayoutViewport,
  storage: InspectorLayoutStorage | undefined = browserStorage(),
): InspectorLayout {
  try {
    const raw = storage?.getItem(inspectorLayoutKey(conversationId)) ?? null;
    const value: unknown = JSON.parse(raw ?? 'null');
    if (!isRecord(value) || value.version !== 1) return { ...DEFAULT_LAYOUT };
    const tab = validTab(value.tab, validTabs) ? value.tab : DEFAULT_LAYOUT.tab;
    const splitTab = validTab(value.splitTab, validTabs) && value.splitTab !== tab ? value.splitTab : null;
    const floatPosition = isPosition(value.floatPosition)
      ? viewport ? clampInspectorFloat(value.floatPosition, viewport) : clampInspectorFloat(value.floatPosition, { width: Number.MAX_SAFE_INTEGER, height: Number.MAX_SAFE_INTEGER })
      : null;
    return { version: 1, tab, splitTab, floating: value.floating === true, floatPosition };
  } catch { return { ...DEFAULT_LAYOUT }; }
}

export function writeInspectorLayout(
  conversationId: string,
  layout: InspectorLayout,
  validTabs?: ReadonlySet<string>,
  viewport?: InspectorLayoutViewport,
  storage: InspectorLayoutStorage | undefined = browserStorage(),
): void {
  const normalized = normalizeLayout(layout, validTabs, viewport);
  try { storage?.setItem(inspectorLayoutKey(conversationId), JSON.stringify(normalized)); } catch { /* layout storage unavailable */ }
}

/**
 * Owns the currently loaded conversation's snapshot so delayed React effects cannot write its stale layout
 * under a newly selected conversation key.
 */
export class InspectorLayoutPersistence {
  private revision = 0;
  private activeConversationId = '';

  constructor(private readonly storage: InspectorLayoutStorage | undefined = browserStorage()) {}

  activate(conversationId: string, validTabs: ReadonlySet<string> = BUILTIN_TABS, viewport?: InspectorLayoutViewport): InspectorLayoutSnapshot {
    this.activeConversationId = conversationId;
    this.revision += 1;
    return { conversationId, revision: this.revision, layout: readInspectorLayout(conversationId, validTabs, viewport, this.storage) };
  }

  /** Returns false for snapshots captured before the active conversation changed. */
  persist(snapshot: InspectorLayoutSnapshot, layout: InspectorLayout, validTabs?: ReadonlySet<string>, viewport?: InspectorLayoutViewport): boolean {
    if (snapshot.conversationId !== this.activeConversationId || snapshot.revision !== this.revision) return false;
    writeInspectorLayout(snapshot.conversationId, layout, validTabs, viewport, this.storage);
    return true;
  }
}

function normalizeLayout(layout: InspectorLayout, validTabs: ReadonlySet<string> | undefined, viewport?: InspectorLayoutViewport): InspectorLayout {
  if (!layout || layout.version !== 1) return { ...DEFAULT_LAYOUT };
  const tab = validTab(layout.tab, validTabs ?? BUILTIN_TABS) || (validTabs === undefined && isSafeTabId(layout.tab)) ? layout.tab : DEFAULT_LAYOUT.tab;
  const splitTab = (validTab(layout.splitTab, validTabs ?? BUILTIN_TABS) || (validTabs === undefined && isSafeTabId(layout.splitTab))) && layout.splitTab !== tab ? layout.splitTab : null;
  const floatPosition = isPosition(layout.floatPosition)
    ? viewport ? clampInspectorFloat(layout.floatPosition, viewport) : clampInspectorFloat(layout.floatPosition, { width: Number.MAX_SAFE_INTEGER, height: Number.MAX_SAFE_INTEGER })
    : null;
  return { version: 1, tab, splitTab, floating: layout.floating === true, floatPosition };
}

function validTab(value: unknown, validTabs: ReadonlySet<string>): value is string {
  return typeof value === 'string' && TAB_ID.test(value) && validTabs.has(value);
}

function isSafeTabId(value: unknown): value is string { return typeof value === 'string' && TAB_ID.test(value); }

function isPosition(value: unknown): value is { left: number; top: number } {
  return isRecord(value) && Number.isFinite(value.left) && Number.isFinite(value.top);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function browserStorage(): InspectorLayoutStorage | undefined {
  try { return typeof localStorage === 'undefined' ? undefined : localStorage; } catch { return undefined; }
}

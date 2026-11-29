/**
 * Main-conversation view memory, modelled after the side-pane full view:
 * a conversation can be docked, take the whole workspace ("conversation"),
 * or float above it in one of three states. The memory is keyed by
 * workspace + owner so returning to a conversation restores its own view.
 */
export type ConversationHostSurface = 'conversation' | 'floating';
export type ConversationFloating = 'collapsed' | 'expanded' | 'minimized';

export interface ConversationHostState {
  version: 1;
  surface: ConversationHostSurface;
  floating: ConversationFloating;
}

export const DRAFT_CONVERSATION_OWNER = '__draft__';
export const CONVERSATION_HOST_STORAGE_PREFIX = 'atlas.conversation-host.';

export interface ConversationHostStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem?(key: string): void;
}

export function conversationHostKey(workspace: string, owner: string): string {
  return `${CONVERSATION_HOST_STORAGE_PREFIX}${encodeURIComponent((workspace ?? '').trim())}.${encodeURIComponent(owner || DRAFT_CONVERSATION_OWNER)}`;
}

/** State used when entering the full-width conversation surface. */
export function conversationSurfaceState(floating: ConversationFloating = 'collapsed'): ConversationHostState {
  return { version: 1, surface: 'conversation', floating };
}

/** State used when entering the floating surface. */
export function floatingConversationState(floating: ConversationFloating = 'collapsed'): ConversationHostState {
  return { version: 1, surface: 'floating', floating };
}

/** Docked is represented by null; a single toggle enters/leaves the floating input bar. */
export function toggleConversationHost(state: ConversationHostState | null): ConversationHostState | null {
  return state ? null : floatingConversationState('collapsed');
}

export function setConversationHostSurface(state: ConversationHostState | null, surface: ConversationHostSurface): ConversationHostState {
  if (surface === 'conversation') return conversationSurfaceState();
  return floatingConversationState(state?.surface === 'floating' ? state.floating : 'collapsed');
}

/** Floating states are only meaningful on the floating surface; other surfaces normalize to collapsed. */
export function setConversationHostFloating(state: ConversationHostState | null, floating: ConversationFloating): ConversationHostState {
  if (!state || state.surface !== 'floating') return floatingConversationState(floating);
  return { ...state, floating };
}

export function conversationHostMode(state: ConversationHostState | null): 'docked' | ConversationHostSurface {
  return state?.surface ?? 'docked';
}

export function normalizeConversationHost(value: unknown): ConversationHostState | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  const surface = record.surface === 'conversation' || record.surface === 'floating' ? record.surface : null;
  if (!surface) return null;
  const floating = record.floating === 'expanded' || record.floating === 'minimized' || record.floating === 'collapsed'
    ? record.floating : 'collapsed';
  return { version: 1, surface, floating: surface === 'conversation' ? 'collapsed' : floating };
}

export function readConversationHost(
  workspace: string,
  owner: string,
  storage: ConversationHostStorage | undefined = browserStorage(),
): ConversationHostState | null {
  try {
    const raw = storage?.getItem(conversationHostKey(workspace, owner)) ?? null;
    return normalizeConversationHost(JSON.parse(raw ?? 'null'));
  } catch { return null; }
}

export function writeConversationHost(
  workspace: string,
  owner: string,
  state: ConversationHostState | null,
  storage: ConversationHostStorage | undefined = browserStorage(),
): void {
  const key = conversationHostKey(workspace, owner);
  try {
    if (!state) {
      if (storage?.removeItem) storage.removeItem(key);
      else storage?.setItem(key, 'null');
      return;
    }
    storage?.setItem(key, JSON.stringify(normalizeConversationHost(state)));
  } catch { /* view memory is optional */ }
}

function browserStorage(): ConversationHostStorage | undefined {
  try { return typeof localStorage === 'undefined' ? undefined : localStorage; } catch { return undefined; }
}

export interface Recommendation {
  /** Existing host-owned command or capability identifier. */
  readonly id: string;
  readonly capabilityId: string;
  readonly title: string;
  readonly description: string;
  readonly prompt: string;
  readonly context?: Readonly<Record<string, string>>;
}

export interface RecommendationChoice {
  recommendationId: string;
  capabilityId: string;
  prompt: string;
  /** Explicit new-session context; workspace is supplied by the host at selection time. */
  context: Readonly<Record<string, string>>;
  workspacePath?: string;
}

export interface RecommendationPreferences {
  pinned: readonly string[];
  hidden: readonly string[];
}

const STORAGE_KEY = 'atlas.recommendations.preferences.v1';
const MAX_PREFERENCES = 500;
const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$/;

/** Validate host supplied recommendation records; IDs are references only, never executable instructions. */
export function validateRecommendations(value: readonly Recommendation[]): Recommendation[] {
  const seen = new Set<string>();
  return value.filter(item => {
    const valid = Boolean(item && typeof item === 'object'
      && SAFE_ID.test(item.id) && SAFE_ID.test(item.capabilityId)
      && typeof item.title === 'string' && item.title.trim().length > 0
      && typeof item.description === 'string' && typeof item.prompt === 'string' && item.prompt.trim().length > 0
      && (!item.context || (typeof item.context === 'object' && Object.values(item.context).every(entry => typeof entry === 'string'))));
    if (!valid || seen.has(item.id)) return false;
    seen.add(item.id);
    return true;
  })
    .slice(0, 100).map(item => ({
      ...item, title: item.title.trim().slice(0, 160), description: item.description.trim().slice(0, 1000),
      prompt: item.prompt.trim().slice(0, 8000), context: Object.fromEntries(Object.entries(item.context ?? {}).slice(0, 20)
        .map(([key, entry]) => [key.slice(0, 80), entry.slice(0, 1000)])),
    }));
}

export class RecommendationPreferencesStore {
  private value: RecommendationPreferences;
  private readonly listeners = new Set<() => void>();
  constructor(private readonly storage: Pick<Storage, 'getItem' | 'setItem'> | undefined = browserStorage()) {
    this.value = this.read();
  }
  getSnapshot(): RecommendationPreferences { return { pinned: [...this.value.pinned], hidden: [...this.value.hidden] }; }

  /** Observe preference changes; the caller must return the disposer from an effect. */
  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  }

  isPinned(id: string): boolean { return this.value.pinned.includes(id); }
  isHidden(id: string): boolean { return this.value.hidden.includes(id); }
  togglePinned(id: string): void {
    const pinned = this.isPinned(id) ? this.value.pinned.filter(item => item !== id) : [id, ...this.value.pinned];
    this.save({ ...this.value, pinned: pinned.slice(0, MAX_PREFERENCES) });
  }
  setHidden(id: string, hidden: boolean): void {
    const ids = hidden ? [...this.value.hidden.filter(item => item !== id), id] : this.value.hidden.filter(item => item !== id);
    this.save({ ...this.value, hidden: ids.slice(-MAX_PREFERENCES) });
  }
  private read(): RecommendationPreferences {
    try {
      const parsed: unknown = JSON.parse(this.storage?.getItem(STORAGE_KEY) ?? '{}');
      const record = parsed && typeof parsed === 'object' ? parsed as Record<string, unknown> : {};
      const ids = (field: unknown) => Array.isArray(field) ? field.filter((id): id is string => typeof id === 'string' && SAFE_ID.test(id)).slice(-MAX_PREFERENCES) : [];
      return { pinned: ids(record.pinned), hidden: ids(record.hidden) };
    } catch { return { pinned: [], hidden: [] }; }
  }
  private save(value: RecommendationPreferences): void {
    this.value = value;
    try { this.storage?.setItem(STORAGE_KEY, JSON.stringify(value)); } catch { /* Preference persistence must not block current UI. */ }
    for (const listener of [...this.listeners]) {
      try { listener(); } catch { /* One UI subscriber must not block the rest. */ }
    }
  }
}

function browserStorage(): Pick<Storage, 'getItem' | 'setItem'> | undefined {
  try { return typeof localStorage === 'undefined' ? undefined : localStorage; } catch { return undefined; }
}

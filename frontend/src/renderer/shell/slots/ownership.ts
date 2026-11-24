/**
 * Slot ownership registry: the part React does not provide.
 *
 * An extension registers a render function for a named seat. Three failures
 * are possible without an owner model, and all three have been seen in this
 * repo:
 *
 * 1. unmount without unregistering leaks the render function forever;
 * 2. two owners registering the same key silently shadow each other;
 * 3. a stale disposer from an earlier registration removes a newer one.
 *
 * `SlotRegistry` makes the owner explicit, refuses cross-owner duplicates by
 * default, and only lets a disposer remove the exact value it registered.
 * `SlotErrorBoundary` (see `SlotErrorBoundary.tsx`) then keeps one broken
 * entry from taking down its neighbours.
 */

export interface SlotRegistration<T> {
  key: string;
  owner: string;
  order: number;
  /** Monotonic tie-breaker so equal orders keep registration order. */
  sequence: number;
  value: T;
}

export interface RegisterOptions {
  owner: string;
  order?: number;
}

export interface SlotRegistryOptions {
  /**
   * `throw` (default) refuses a key already held by another owner; `replace`
   * lets a later owner take the seat (used by the conversation node registry,
   * where a plugin may intentionally override a built-in).
   */
  duplicate?: 'throw' | 'replace';
}

const NO_ENTRIES: readonly SlotRegistration<never>[] = Object.freeze([]);

export class SlotRegistry<T> {
  private readonly entries = new Map<string, SlotRegistration<T>>();
  private readonly listeners = new Set<() => void>();
  private sequence = 0;
  private entriesSnapshot: readonly SlotRegistration<T>[] = NO_ENTRIES as readonly SlotRegistration<T>[];

  constructor(private readonly options: SlotRegistryOptions = {}) {}

  /**
   * Register one value under a key.
   * @returns a disposer that removes the value only while it is still the
   * registered one; disposing a replaced registration is a no-op.
   * @throws when the key is held by a different owner and duplicates are refused.
   */
  register(key: string, value: T, options: RegisterOptions): () => void {
    if (!key.trim()) throw new Error('slot key must not be empty');
    if (!options.owner.trim()) throw new Error(`slot "${key}" needs an owner`);
    const existing = this.entries.get(key);
    const duplicate = this.options.duplicate ?? 'throw';
    if (existing && existing.owner !== options.owner && duplicate === 'throw') {
      throw new Error(`slot "${key}" is already owned by "${existing.owner}"`);
    }
    const registration: SlotRegistration<T> = {
      key,
      owner: options.owner,
      order: options.order ?? 100,
      sequence: ++this.sequence,
      value,
    };
    this.entries.set(key, registration);
    this.publish();
    return () => {
      const current = this.entries.get(key);
      if (current?.value !== value) return;
      this.entries.delete(key);
      this.publish();
    };
  }

  /** Remove every entry owned by one extension; returns how many were removed. */
  unregisterOwner(owner: string): number {
    let removed = 0;
    for (const [key, entry] of this.entries) {
      if (entry.owner !== owner) continue;
      this.entries.delete(key);
      removed += 1;
    }
    if (removed) this.publish();
    return removed;
  }

  has(key: string): boolean {
    return this.entries.has(key);
  }

  get(key: string): SlotRegistration<T> | undefined {
    return this.entries.get(key);
  }

  /** Stable, cached, ordered snapshot for `useSyncExternalStore`. */
  snapshot = (): readonly SlotRegistration<T>[] => this.entriesSnapshot;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  clear(): void {
    if (!this.entries.size) return;
    this.entries.clear();
    this.publish();
  }

  private publish(): void {
    this.entriesSnapshot = Object.freeze([...this.entries.values()]
      .sort((left, right) => left.order - right.order || left.sequence - right.sequence));
    for (const listener of this.listeners) {
      try {
        listener();
      } catch (error) {
        console.error('[slots] subscriber threw:', error);
      }
    }
  }
}
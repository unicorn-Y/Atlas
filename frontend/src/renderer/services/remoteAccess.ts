/**
 * Client-side access snapshot and conditional capability mounting.
 *
 * Mirrors the public DSH `remoteAccess` client face: a baseline arrives from
 * the injected page snapshot or `follow()` stream, `source()` answers for one
 * (kind, id, action), and `whenAccess` keeps a callback's effects installed
 * exactly while the answer is true. This module is framework-free so it can be
 * unit tested; the renderer mount point is the remote page, which gates its
 * create and run controls on the same snapshot.
 */

export interface RemoteAccessResource {
  readonly kind: string;
  readonly id?: string;
}

export interface RemoteAccessGrant {
  readonly resource: RemoteAccessResource;
  readonly actions: readonly string[];
}

export type RemoteAccessBaseline =
  | { readonly type: 'baseline'; readonly owner: true }
  | { readonly type: 'baseline'; readonly owner: false; readonly grants: readonly RemoteAccessGrant[] };

export type RemoteAccessFrame =
  | RemoteAccessBaseline
  | { readonly type: 'upsert'; readonly grant: RemoteAccessGrant }
  | { readonly type: 'remove'; readonly resource: RemoteAccessResource };

export type AccessEffect = (() => void) | Iterable<() => void>;

export interface ObservableBoolean {
  getSnapshot(): boolean;
  subscribe(listener: () => void): () => void;
}

type Snapshot =
  | { readonly kind: 'closed' }
  | { readonly kind: 'owner' }
  | {
      readonly kind: 'granted';
      readonly global: ReadonlySet<string>;
      readonly resources: ReadonlyMap<string, ReadonlyMap<string, ReadonlySet<string>>>;
    };

type Granted = Extract<Snapshot, { kind: 'granted' }>;

const CLOSED: Snapshot = Object.freeze({ kind: 'closed' });
const OWNER: Snapshot = Object.freeze({ kind: 'owner' });
const GLOBAL_KEY = '\u0000global';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isResource(value: unknown): value is RemoteAccessResource {
  return isRecord(value) && typeof value['kind'] === 'string'
    && (value['kind'] === 'global' || typeof value['id'] === 'string');
}

function isGrant(value: unknown): value is RemoteAccessGrant {
  return isRecord(value) && isResource(value['resource'])
    && Array.isArray(value['actions'])
    && value['actions'].every((action) => typeof action === 'string');
}

/** Validate one page-injected baseline; undefined means "none injected". */
export function parseInjectedBaseline(value: unknown): RemoteAccessBaseline | undefined {
  if (value === undefined) return undefined;
  if (!isRecord(value) || value['type'] !== 'baseline') {
    throw new TypeError('remote access: the injected snapshot is not a baseline frame');
  }
  if (value['owner'] === true) return { type: 'baseline', owner: true };
  const grants = value['grants'];
  if (value['owner'] !== false || !Array.isArray(grants) || !grants.every(isGrant)) {
    throw new TypeError('remote access: the injected snapshot carries malformed grants');
  }
  return { type: 'baseline', owner: false, grants };
}

function sameResource(left: RemoteAccessResource, right: RemoteAccessResource): boolean {
  return left.kind === right.kind && left.id === right.id;
}

function answer(snapshot: Snapshot, kind: string, id: string, action: string): boolean {
  if (snapshot.kind === 'closed') return false;
  if (snapshot.kind === 'owner') return true;
  const actions = kind === GLOBAL_KEY ? snapshot.global : snapshot.resources.get(kind)?.get(id);
  return actions?.has(action) ?? false;
}

function withGrant(snapshot: Granted, grant: RemoteAccessGrant, remove = false): Granted {
  const resource = grant.resource;
  if (resource.kind === 'global') return { ...snapshot, global: new Set(grant.actions) };
  const resources = new Map(snapshot.resources);
  const grants = new Map(resources.get(resource.kind));
  if (remove) grants.delete(resource.id ?? '');
  else grants.set(resource.id ?? '', new Set(grant.actions));
  resources.set(resource.kind, grants);
  return { ...snapshot, resources };
}

function toDisposer(effect: AccessEffect): () => void {
  const disposers = typeof effect === 'function' ? [effect] : [...effect];
  return () => {
    for (const dispose of [...disposers].reverse()) dispose();
  };
}

/** Snapshot owner for one renderer generation. */
export class RemoteAccessState {
  private snapshot: Snapshot = CLOSED;
  private readonly listeners = new Set<() => void>();
  private readonly sources = new Map<string, ObservableBoolean>();

  constructor(initial?: RemoteAccessBaseline) {
    if (initial !== undefined) this.replace(initial);
  }

  get owner(): boolean {
    return this.snapshot.kind === 'owner';
  }

  /** Replace the snapshot from one generation's opening frame. */
  replace(frame: RemoteAccessBaseline): void {
    if (frame.owner) {
      this.publish(OWNER);
      return;
    }
    let global: ReadonlySet<string> = new Set();
    const resources = new Map<string, Map<string, ReadonlySet<string>>>();
    for (const { resource, actions } of frame.grants) {
      if (resource.kind === 'global') {
        global = new Set(actions);
        continue;
      }
      let grants = resources.get(resource.kind);
      if (grants === undefined) {
        grants = new Map();
        resources.set(resource.kind, grants);
      }
      grants.set(resource.id ?? '', new Set(actions));
    }
    this.publish({ kind: 'granted', global, resources });
  }

  /** Apply one upsert/remove of the current generation. */
  update(frame: Exclude<RemoteAccessFrame, RemoteAccessBaseline>): void {
    const current = this.snapshot;
    if (current.kind !== 'granted') return;
    if (frame.type === 'upsert') this.publish(withGrant(current, frame.grant));
    else this.publish(withGrant(current, { resource: frame.resource, actions: [] }, true));
  }

  /** The non-owner stream failed: every non-owner answer becomes false. */
  unavailable(): void {
    if (this.snapshot.kind !== 'owner') this.publish(CLOSED);
  }

  /** Answer for the global resource. */
  global(action: string): ObservableBoolean {
    return this.cached(GLOBAL_KEY, '', action);
  }

  /** Answer for one resource of a declared kind. */
  resource(kind: string, id: string, action: string): ObservableBoolean {
    return this.cached(kind, id, action);
  }

  /**
   * Keep `callback`'s effects installed while the answer is true: run it on
   * true, dispose in reverse order on false, and run it again on the next true.
   */
  whenAccess(action: string, callback: () => AccessEffect): () => void {
    return this.whenAllowed(this.global(action), callback);
  }

  whenResourceAccess(kind: string, id: string, action: string, callback: () => AccessEffect): () => void {
    return this.whenAllowed(this.resource(kind, id, action), callback);
  }

  private whenAllowed(source: ObservableBoolean, callback: () => AccessEffect): () => void {
    let dispose: (() => void) | undefined;
    let stopped = false;
    const run = (): void => {
      if (stopped) return;
      if (!source.getSnapshot()) {
        if (dispose !== undefined) {
          dispose();
          dispose = undefined;
        }
        return;
      }
      if (dispose !== undefined) return;
      try {
        dispose = toDisposer(callback());
      } catch (error) {
        stopped = true;
        unsubscribe();
        throw error;
      }
    };
    const unsubscribe = source.subscribe(run);
    run();
    return () => {
      if (stopped && dispose === undefined) return;
      stopped = true;
      unsubscribe();
      if (dispose !== undefined) {
        dispose();
        dispose = undefined;
      }
    };
  }

  private cached(kind: string, id: string, action: string): ObservableBoolean {
    const key = `${kind}\u0000${id}\u0000${action}`;
    let source = this.sources.get(key);
    if (source === undefined) {
      source = {
        getSnapshot: () => answer(this.snapshot, kind, id, action),
        subscribe: (listener) => {
          this.listeners.add(listener);
          return () => { this.listeners.delete(listener); };
        },
      };
      this.sources.set(key, source);
    }
    return source;
  }

  private publish(next: Snapshot): void {
    this.snapshot = next;
    for (const listener of [...this.listeners]) listener();
  }
}

export { sameResource };
/** Lifecycle-safe adapter for a session data view over an existing observable source. */
export interface SnapshotSource<T> {
  getSnapshot(): T;
  subscribe(listener: () => void): () => void;
}

export interface DataViewPageState {
  readonly hasMore: boolean;
  readonly loadingOlder: boolean;
}

export type LoadOlderResult = 'grew' | 'retry' | 'exhausted';

export interface SessionDataView<T> {
  readonly source: SnapshotSource<T>;
  readonly signal: AbortSignal;
  /** Shares one outstanding older-page operation for this view. */
  loadOlder(): Promise<LoadOlderResult>;
  /** Call when the view/tab is dismissed to release its subscription and cancel waiters. */
  close(): void;
}

/**
 * Creates a disposable view over the host's source. It does not fetch, persist,
 * or create a second event store. Callbacks must use the host's existing pager.
 */
export function createSessionDataView<T>(options: {
  source: SnapshotSource<T>;
  state(): DataViewPageState;
  loadOlder(): Promise<void>;
}): SessionDataView<T> {
  const controller = new AbortController();
  let pending: Promise<LoadOlderResult> | undefined;
  let closed = false;
  const listeners = new Set<() => void>();
  const unsubscribe = options.source.subscribe(() => {
    for (const listener of [...listeners]) listener();
  });
  const source: SnapshotSource<T> = {
    getSnapshot: () => options.source.getSnapshot(),
    subscribe: listener => {
      if (closed) return () => undefined;
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
  };
  return {
    source,
    signal: controller.signal,
    loadOlder: () => {
      if (closed || controller.signal.aborted) return Promise.resolve('retry');
      if (pending !== undefined) return pending;
      if (!options.state().hasMore) return Promise.resolve('exhausted');
      if (options.state().loadingOlder) return Promise.resolve('retry');
      const before = options.source.getSnapshot();
      const task: Promise<LoadOlderResult> = options.loadOlder().then<LoadOlderResult>(() => {
        if (closed || controller.signal.aborted) return 'retry';
        if (options.source.getSnapshot() !== before) return 'grew';
        return options.state().hasMore ? 'retry' : 'exhausted';
      }).catch((): LoadOlderResult => 'retry');
      const request = task.finally(() => { pending = undefined; });
      pending = request;
      return request;
    },
    close: () => {
      if (closed) return;
      closed = true;
      controller.abort();
      listeners.clear();
      unsubscribe();
    },
  };
}

/** Memoizes an expensive projection until its source value identity changes. */
export class ProjectedSnapshot<TSource, TView> implements SnapshotSource<TView | undefined> {
  private previous: TSource | undefined;
  private projected: TView | undefined;

  constructor(private readonly source: SnapshotSource<TSource | undefined>, private readonly project: (value: TSource) => TView) {}

  getSnapshot = (): TView | undefined => {
    const value = this.source.getSnapshot();
    if (value !== this.previous) {
      this.previous = value;
      this.projected = value === undefined ? undefined : this.project(value);
    }
    return this.projected;
  };

  subscribe = (listener: () => void): (() => void) => this.source.subscribe(listener);
}

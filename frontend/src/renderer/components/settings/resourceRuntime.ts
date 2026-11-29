/**
 * Per-host resource sampling runtime.
 *
 * ZCode's resource manager fans out one sample per registered Host, enforces a
 * short deadline (900 ms) so one unresponsive host cannot stall the window,
 * keeps a single in-flight request per host/path (single-flight), and rejects
 * late results after a cancel or a newer sampling generation.
 *
 * Atlas normally has one local host, but the contract is intentionally
 * host-shaped: the panel passes a list, and a future remote-host source can be
 * added without changing the UI. The module is pure (injectable fetch/clock) so
 * the deadline, sharing and late-result rules are unit-testable.
 */

export const RESOURCE_REQUEST_TIMEOUT_MS = 900;

export interface ResourceHost {
  readonly id: string;
  readonly label?: string;
  readonly apiBaseUrl: string;
}

export type ResourceResultStatus = 'ok' | 'error' | 'timeout' | 'cancelled' | 'stale';

export interface ResourceHostResult<T> {
  readonly hostId: string;
  readonly status: ResourceResultStatus;
  readonly value?: T;
  readonly error?: string;
  readonly durationMs: number;
  readonly generation: number;
}

export interface ResourceSample<T> {
  readonly generation: number;
  readonly results: ReadonlyArray<ResourceHostResult<T>>;
}

export interface ResourceFanOutOptions {
  readonly timeoutMs?: number;
  readonly fetchImpl?: typeof fetch;
  readonly now?: () => number;
}

interface PendingEntry {
  readonly promise: Promise<ResourceHostResult<unknown>>;
}

function messageOf(error: unknown): string {
  if (error instanceof Error) return error.message;
  return String(error);
}

/**
 * A fan-out sampler with per-host single-flight and generation-based
 * cancellation. `sample` resolves one result per host and never rejects:
 * failures/timeouts are values so a broken host does not take down the panel.
 */
export function createResourceFanOut(options: ResourceFanOutOptions = {}) {
  const defaultTimeout = Math.max(1, options.timeoutMs ?? RESOURCE_REQUEST_TIMEOUT_MS);
  const fetchImpl: typeof fetch = options.fetchImpl ?? ((...args) => fetch(...args));
  const now = options.now ?? (() => Date.now());
  const pending = new Map<string, PendingEntry>();
  const controllers = new Set<AbortController>();
  let generation = 0;

  function requestHost<T>(
    host: ResourceHost,
    path: string,
    timeoutMs: number,
    requestGeneration: number,
  ): Promise<ResourceHostResult<T>> {
    const key = `${host.id}|${path}`;
    const existing = pending.get(key);
    // Single-flight: a poll arriving while the same host/path is still running
    // shares the in-flight promise instead of adding a second request.
    if (existing) return existing.promise as Promise<ResourceHostResult<T>>;

    const controller = new AbortController();
    controllers.add(controller);
    const started = now();
    let timedOut = false;
    let promise!: Promise<ResourceHostResult<T>>;
    // Start in a microtask so `promise` is assigned before the first
    // synchronous throw/finally can inspect the pending map.
    const run: Promise<ResourceHostResult<T>> = Promise.resolve().then(async () => {
      const timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, Math.max(1, timeoutMs));
      try {
        const response = await fetchImpl(`${host.apiBaseUrl}${path}`, {
          signal: controller.signal,
          headers: { Accept: 'application/json' },
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const value = await response.json() as T;
        const durationMs = Math.max(0, now() - started);
        return {
          hostId: host.id,
          status: requestGeneration === generation ? 'ok' : 'stale',
          value,
          durationMs,
          generation: requestGeneration,
        };
      } catch (error) {
        const durationMs = Math.max(0, now() - started);
        // A result that settles after cancelAll/newer sample is stale even if
        // it also timed out: the caller already moved on.
        const status: ResourceResultStatus = requestGeneration !== generation
          ? 'stale'
          : timedOut ? 'timeout'
            : 'error';
        return {
          hostId: host.id,
          status,
          error: messageOf(error),
          durationMs,
          generation: requestGeneration,
        };
      } finally {
        clearTimeout(timer);
        controllers.delete(controller);
        if (pending.get(key)?.promise === promise) pending.delete(key);
      }
    });
    promise = run;
    pending.set(key, { promise });
    return promise;
  }

  async function sample<T>(
    hosts: readonly ResourceHost[],
    path: string,
    { timeoutMs = defaultTimeout }: { timeoutMs?: number } = {},
  ): Promise<ResourceSample<T>> {
    // The generation only advances on cancelAll: a newer poll must never
    // invalidate an older in-flight call (callers order their own results), but
    // a cancellation must reject everything that was already running.
    const requestGeneration = generation;
    const results = await Promise.all(
      hosts.map((host) => requestHost<T>(host, path, timeoutMs, requestGeneration)),
    );
    return {
      generation: requestGeneration,
      results: results.map((result) => (
        result.generation === generation
          ? result
          : { ...result, status: 'stale' as const }
      )),
    };
  }

  /** Abort every in-flight request and reject anything that settles later. */
  function cancelAll(): number {
    generation += 1;
    for (const controller of controllers) {
      try { controller.abort(); } catch { /* already settled */ }
    }
    controllers.clear();
    pending.clear();
    return generation;
  }

  return {
    sample,
    cancelAll,
    get generation(): number { return generation; },
  };
}

export type ResourceFanOut = ReturnType<typeof createResourceFanOut>;

/** First successful value of a local-host sample, or `null` when unusable. */
export function singleHostValue<T>(sample: ResourceSample<T>): T | null {
  const result = sample.results[0];
  return result?.status === 'ok' && result.value !== undefined ? result.value : null;
}

/** Human-readable reason for a failed sample (used in panel error states). */
export function sampleFailureMessage<T>(sample: ResourceSample<T>): string {
  const result = sample.results[0];
  if (!result) return '没有可用的资源采样主机';
  if (result.status === 'timeout') return `资源采样超时（${Math.round(result.durationMs)} ms）`;
  if (result.status === 'cancelled' || result.status === 'stale') return '资源采样已取消';
  return result.error || '资源采样失败';
}
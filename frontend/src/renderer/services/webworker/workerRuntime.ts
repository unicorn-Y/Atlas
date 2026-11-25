/**
 * Isolated worker lifecycle for a packed preview bundle.
 *
 * One runtime owns exactly one worker and allows one in-flight run. The
 * source URL is re-validated here (defense in depth behind the guard) before
 * `factory` is called, so a rejected URL never reaches `new Worker`. Every
 * terminal path — result, worker error, timeout, cancel, dispose — terminates
 * the worker exactly once, and frames that arrive after a terminal state are
 * ignored. Untrusted strings are only ever passed as data; nothing is eval'd.
 */
import type {
  ResolvedPreviewPolicy,
  WorkerFactory,
  WorkerInboundMessage,
  WorkerOutboundMessage,
  WorkerPort,
  WorkerProgressMessage,
  WorkerRunOptions,
  WorkerRunResult,
  WorkerRuntime,
  WorkerRuntimeOptions,
  WorkerRuntimeState,
} from './types';
import { WorkerRuntimeError, describeError } from './errors';
import { resolvePreviewPolicy, validatePreviewUrl } from './previewGuard';

/** Default timeout for one run; a hung worker must not hold the panel forever. */
export const DEFAULT_RUN_TIMEOUT_MS = 30_000;

/** Options for the browser `Worker` adapter. */
export interface BrowserWorkerFactoryOptions {
  readonly type?: 'module' | 'classic';
  readonly name?: string;
}

/**
 * Adapt the platform `Worker` constructor to {@link WorkerPort}.
 *
 * Kept behind a factory so tests never need a real worker implementation and
 * so the module can be imported where `Worker` does not exist.
 */
export function createBrowserWorkerFactory(options: BrowserWorkerFactoryOptions = {}): WorkerFactory {
  const type = options.type ?? 'module';
  return (url: string): WorkerPort => {
    const worker = new Worker(url, { type, name: options.name });
    return {
      postMessage: (message, transfer) => {
        worker.postMessage(message, transfer === undefined ? [] : [...transfer]);
      },
      onMessage: (handler) => {
        worker.addEventListener('message', (event: MessageEvent) => {
          handler(event.data);
        });
      },
      onError: (handler) => {
        worker.addEventListener('error', (event: ErrorEvent) => {
          handler(new Error(event.message || 'worker failed'));
        });
        worker.addEventListener('messageerror', () => {
          handler(new Error('worker message could not be deserialized'));
        });
      },
      terminate: () => {
        worker.terminate();
      },
    };
  };
}

/** Default browser factory; the constructor runs only when a runtime is created. */
export const DEFAULT_WORKER_FACTORY: WorkerFactory = createBrowserWorkerFactory();

/**
 * Validate one worker frame.
 * @param data - Raw `MessageEvent.data`.
 * @returns The frame, or `null` for anything malformed or unknown.
 */
export function parseWorkerOutboundMessage(data: unknown): WorkerOutboundMessage | null {
  if (!isRecord(data)) return null;
  const { type, id } = data;
  if (typeof type !== 'string' || typeof id !== 'string' || id.length === 0) return null;
  if (type === 'progress') {
    const completed = data.completed;
    const total = data.total;
    const message = data.message;
    if (!isCount(completed)) return null;
    if (total !== undefined && !isCount(total)) return null;
    if (message !== undefined && typeof message !== 'string') return null;
    return {
      type: 'progress',
      id,
      completed,
      ...total === undefined ? {} : { total },
      ...message === undefined ? {} : { message },
    };
  }
  if (type === 'result') {
    return { type: 'result', id, value: data.value };
  }
  if (type === 'error') {
    const { code, message } = data;
    if (typeof code !== 'string' || code.length === 0 || typeof message !== 'string') return null;
    return { type: 'error', id, code, message };
  }
  return null;
}

/**
 * Create a single-worker runtime.
 * @param options - Source URL, policy, factory, timeout, callback hooks.
 * @returns The runtime handle.
 * @throws {@link WorkerRuntimeError} when the source is rejected, the policy or
 * timeout is invalid, or the factory fails.
 */
export function createWorkerRuntime(options: WorkerRuntimeOptions): WorkerRuntime {
  if (typeof options.sourceUrl !== 'string' || options.sourceUrl.length === 0) {
    throw new WorkerRuntimeError('source-rejected', 'worker source URL must be a non-empty string');
  }

  let policy: ResolvedPreviewPolicy;
  try {
    policy = resolvePreviewPolicy(options.policy);
  } catch (error) {
    throw new WorkerRuntimeError('invalid-policy', describeError(error), { cause: error });
  }
  const sourceCheck = validatePreviewUrl({ url: options.sourceUrl, policy });
  if (!sourceCheck.ok) {
    throw new WorkerRuntimeError(
      'source-rejected',
      `worker source rejected (${sourceCheck.code}): ${sourceCheck.message}`,
    );
  }

  const defaultTimeout = options.timeoutMs ?? DEFAULT_RUN_TIMEOUT_MS;
  if (!isPositiveInteger(defaultTimeout)) {
    throw new WorkerRuntimeError('invalid-timeout', 'timeoutMs must be a positive safe integer');
  }

  const factory = options.factory ?? DEFAULT_WORKER_FACTORY;
  let port: WorkerPort;
  try {
    const created = factory(options.sourceUrl);
    if (!isWorkerPort(created)) throw new Error('worker factory did not return a WorkerPort');
    port = created;
  } catch (error) {
    throw new WorkerRuntimeError('factory-failed', `cannot create the worker: ${describeError(error)}`, { cause: error });
  }

  const idPrefix = typeof options.idPrefix === 'string' && options.idPrefix.length > 0 ? options.idPrefix : 'run-';
  let state: WorkerRuntimeState = 'idle';
  let active: ActiveRun | null = null;
  let terminated = false;
  let disposed = false;
  let sequence = 0;

  port.onMessage((data) => { handleMessage(data); });
  port.onError((error) => { handlePortError(error); });

  /** Terminate the underlying worker at most once. */
  function terminatePort(): void {
    if (terminated) return;
    terminated = true;
    try {
      port.terminate();
    } catch {
      // Termination is the last-resort teardown; a throwing port must not leave
      // the runtime believing the worker is still alive.
    }
  }

  function postQuietly(message: WorkerInboundMessage): void {
    try {
      port.postMessage(message);
    } catch {
      // A failing port cannot acknowledge cancellation; teardown follows anyway.
    }
  }

  function cleanupRun(run: ActiveRun): void {
    if (run.timer !== undefined) {
      clearTimeout(run.timer);
      run.timer = undefined;
    }
    run.cleanup?.();
    run.cleanup = undefined;
    if (active === run) active = null;
    if (state === 'running') state = 'idle';
  }

  function finishSuccess(run: ActiveRun, value: unknown): void {
    const progress = run.progress.slice();
    cleanupRun(run);
    terminatePort();
    state = 'terminated';
    run.resolve({ id: run.id, value, progress });
  }

  function finishFailure(run: ActiveRun, error: WorkerRuntimeError, cancelFirst: boolean): void {
    if (cancelFirst) postQuietly({ type: 'cancel', id: run.id });
    cleanupRun(run);
    terminatePort();
    state = 'terminated';
    run.reject(error);
  }

  function reportProtocolError(message: string): void {
    if (options.onProtocolError === undefined) return;
    try {
      options.onProtocolError(message);
    } catch {
      // Diagnostics must never change the run outcome.
    }
  }

  function handleMessage(data: unknown): void {
    if (disposed || terminated || state !== 'running') return;
    const run = active;
    if (run === null) return;

    const message = parseWorkerOutboundMessage(data);
    if (message === null) {
      reportProtocolError('ignored a malformed worker frame');
      return;
    }
    if (message.id !== run.id) {
      // A late frame from a previous run (or a foreign id) is not an error; the
      // run it belonged to is already settled.
      return;
    }
    if (message.type === 'progress') {
      run.progress.push(message);
      if (options.onProgress !== undefined) {
        try {
          options.onProgress(message);
        } catch {
          // A consumer callback must not corrupt the protocol state machine.
        }
      }
      return;
    }
    if (message.type === 'result') {
      finishSuccess(run, message.value);
      return;
    }
    finishFailure(
      run,
      new WorkerRuntimeError(
        'worker-error',
        `worker reported ${message.code}: ${message.message}`,
        { workerCode: message.code },
      ),
      false,
    );
  }

  function handlePortError(error: Error): void {
    if (disposed || terminated) return;
    const run = active;
    if (run !== null) {
      finishFailure(
        run,
        new WorkerRuntimeError('worker-error', `worker failed: ${error.message}`, { cause: error }),
        false,
      );
      return;
    }
    // The worker died while idle; close it so a later run cannot talk to a
    // broken instance.
    terminatePort();
    state = 'terminated';
  }

  function run(payload: unknown, runOptions: WorkerRunOptions = {}): Promise<WorkerRunResult> {
    if (disposed) return Promise.reject(new WorkerRuntimeError('disposed', 'worker runtime is disposed'));
    if (state === 'running') return Promise.reject(new WorkerRuntimeError('busy', 'a run is already in flight'));
    if (state === 'terminated') {
      return Promise.reject(new WorkerRuntimeError('run-after-terminate', 'the worker was terminated; create a new runtime'));
    }
    const timeoutMs = runOptions.timeoutMs ?? defaultTimeout;
    if (!isPositiveInteger(timeoutMs)) {
      return Promise.reject(new WorkerRuntimeError('invalid-timeout', 'run timeoutMs must be a positive safe integer'));
    }
    const signal = runOptions.signal;
    if (signal?.aborted === true) {
      return Promise.reject(new WorkerRuntimeError('cancelled', 'run was aborted before the worker started'));
    }

    return new Promise<WorkerRunResult>((resolve, reject) => {
      sequence += 1;
      const id = `${idPrefix}${sequence}`;
      const record: ActiveRun = {
        id,
        resolve,
        reject,
        progress: [],
        timer: undefined,
        cleanup: undefined,
      };
      active = record;
      state = 'running';

      if (signal !== undefined) {
        const onAbort = (): void => { cancel(); };
        signal.addEventListener('abort', onAbort, { once: true });
        record.cleanup = () => { signal.removeEventListener('abort', onAbort); };
      }

      record.timer = setTimeout(() => {
        finishFailure(
          record,
          new WorkerRuntimeError('timeout', `run ${id} timed out after ${timeoutMs} ms`),
          true,
        );
      }, timeoutMs);

      try {
        port.postMessage({ type: 'run', id, payload }, runOptions.transfer);
      } catch (error) {
        finishFailure(
          record,
          new WorkerRuntimeError('worker-error', `cannot post the run: ${describeError(error)}`, { cause: error }),
          false,
        );
      }
    });
  }

  function cancel(): boolean {
    if (disposed) return false;
    const runRecord = active;
    if (runRecord === null) return false;
    finishFailure(runRecord, new WorkerRuntimeError('cancelled', `run ${runRecord.id} was cancelled`), true);
    return true;
  }

  function dispose(): void {
    if (disposed) return;
    disposed = true;
    const runRecord = active;
    if (runRecord !== null) {
      postQuietly({ type: 'cancel', id: runRecord.id });
      cleanupRun(runRecord);
      runRecord.reject(new WorkerRuntimeError('disposed', 'worker runtime was disposed while a run was in flight'));
    }
    terminatePort();
    state = 'disposed';
  }

  return {
    sourceUrl: options.sourceUrl,
    get state(): WorkerRuntimeState { return state; },
    get disposed(): boolean { return disposed; },
    run,
    cancel,
    dispose,
  };
}

interface ActiveRun {
  readonly id: string;
  readonly resolve: (result: WorkerRunResult) => void;
  readonly reject: (error: unknown) => void;
  readonly progress: WorkerProgressMessage[];
  timer: ReturnType<typeof setTimeout> | undefined;
  cleanup: (() => void) | undefined;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

function isPositiveInteger(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0;
}

function isWorkerPort(value: unknown): value is WorkerPort {
  if (typeof value !== 'object' || value === null) return false;
  const candidate = value as Partial<WorkerPort>;
  return typeof candidate.postMessage === 'function'
    && typeof candidate.onMessage === 'function'
    && typeof candidate.onError === 'function'
    && typeof candidate.terminate === 'function';
}
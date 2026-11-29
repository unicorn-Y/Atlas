/**
 * Persistent renderer logger.
 *
 * The renderer has no filesystem access, so lines are kept in a bounded ring,
 * spooled to localStorage as a crash-safety net, and posted in batches to the
 * backend's `/api/diagnostics/renderer-logs` sink (which redacts and writes
 * `data/logs/renderer.log`). That file is what the diagnostics bundle picks up,
 * so a renderer error survives a reload even when the devtools console is gone.
 *
 * Only level/event/scalar fields are accepted: prompts, response bodies and
 * attachments never enter this logger. The module is dependency-free and
 * injectable so the batching and bounds are unit-testable.
 */

export type RendererLogLevel = 'debug' | 'info' | 'warn' | 'error';

export const RENDERER_LOG_RING = 200;
export const RENDERER_LOG_BATCH = 100;
export const RENDERER_LOG_STORAGE_KEY = 'atlas.renderer.logs';
const LEVEL_STORAGE_KEY = 'atlas.log.level';
const MAX_EVENT_CHARS = 120;
const MAX_STRING_CHARS = 300;
const MAX_FIELDS = 20;

const LEVEL_ORDER: Record<RendererLogLevel, number> = {
  debug: 10, info: 20, warn: 30, error: 40,
};

export interface RendererLogLine {
  readonly at: string;
  readonly level: RendererLogLevel;
  readonly event: string;
  readonly correlation_id: string;
  readonly fields: Record<string, string | number | boolean | null>;
}

export interface RendererLoggerOptions {
  readonly now?: () => Date;
  readonly sink?: (lines: readonly RendererLogLine[]) => Promise<boolean>;
  readonly storage?: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'> | null;
  readonly minLevel?: RendererLogLevel;
  readonly random?: () => number;
}

type Scalar = string | number | boolean | null;

function isScalar(value: unknown): value is Scalar {
  return value === null
    || typeof value === 'string'
    || typeof value === 'number'
    || typeof value === 'boolean';
}

/** Keep only bounded scalar fields; objects/arrays are dropped, not serialized. */
export function sanitizeLogFields(input: unknown): Record<string, Scalar> {
  if (!input || typeof input !== 'object' || Array.isArray(input)) return {};
  const output: Record<string, Scalar> = {};
  let count = 0;
  for (const [rawKey, rawValue] of Object.entries(input as Record<string, unknown>)) {
    if (count >= MAX_FIELDS) break;
    if (!isScalar(rawValue)) continue;
    const key = String(rawKey).slice(0, 60);
    if (!key) continue;
    output[key] = typeof rawValue === 'string'
      ? rawValue.slice(0, MAX_STRING_CHARS)
      : rawValue;
    count += 1;
  }
  return output;
}

function correlationId(random: () => number): string {
  return `rnd-${Math.floor(random() * 0xffffffff).toString(16).padStart(8, '0')}`;
}

function defaultStorage(): RendererLoggerOptions['storage'] {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

function defaultMinLevel(): RendererLogLevel {
  try {
    const stored = globalThis.localStorage?.getItem(LEVEL_STORAGE_KEY);
    if (stored === 'debug' || stored === 'info' || stored === 'warn' || stored === 'error') {
      return stored;
    }
  } catch { /* default below */ }
  return 'info';
}

/** Default sink: the backend's redacted renderer-log file. */
async function postRendererLogs(lines: readonly RendererLogLine[]): Promise<boolean> {
  try {
    const desktop = (globalThis as unknown as { atlasDesktop?: { apiBaseUrl?: string } }).atlasDesktop;
    const base = desktop?.apiBaseUrl
      || (typeof location !== 'undefined' ? location.origin : '');
    if (!base) return false;
    const response = await fetch(`${base}/api/diagnostics/renderer-logs`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lines }),
      keepalive: true,
    });
    return response.ok;
  } catch {
    return false;
  }
}

export function createRendererLogger(options: RendererLoggerOptions = {}) {
  const now = options.now ?? (() => new Date());
  const sink = options.sink ?? postRendererLogs;
  const storage = options.storage === undefined ? defaultStorage() : options.storage;
  const random = options.random ?? Math.random;
  const minimum = options.minLevel ?? defaultMinLevel();
  const ring: RendererLogLine[] = [];
  let flushing = false;
  let dropped = 0;

  const persist = (): void => {
    try {
      storage?.setItem(RENDERER_LOG_STORAGE_KEY, JSON.stringify(ring.slice(-RENDERER_LOG_BATCH)));
    } catch { /* storage may be full/disabled; the backend sink is primary */ }
  };

  const log = (
    level: RendererLogLevel,
    event: string,
    fields: Record<string, unknown> = {},
  ): void => {
    if (LEVEL_ORDER[level] < LEVEL_ORDER[minimum]) return;
    const line: RendererLogLine = {
      at: now().toISOString(),
      level,
      event: (String(event || 'renderer.event').trim() || 'renderer.event').slice(0, MAX_EVENT_CHARS),
      correlation_id: correlationId(random),
      fields: sanitizeLogFields(fields),
    };
    ring.push(line);
    while (ring.length > RENDERER_LOG_RING) {
      ring.shift();
      dropped += 1;
    }
    // Write-through every few lines keeps the unflushed tail recoverable
    // without a localStorage write per log call.
    if (ring.length % 10 === 0) persist();
  };

  const flush = async (): Promise<number> => {
    if (flushing || ring.length === 0) return 0;
    flushing = true;
    const batch = ring.slice(0, RENDERER_LOG_BATCH);
    try {
      const ok = await sink(batch);
      if (ok) {
        ring.splice(0, batch.length);
        persist();
        return batch.length;
      }
      // Failed flush leaves lines in the ring; the next interval retries.
      persist();
      return 0;
    } catch {
      persist();
      return 0;
    } finally {
      flushing = false;
    }
  };

  return {
    log,
    flush,
    lines: (): readonly RendererLogLine[] => [...ring],
    get dropped(): number { return dropped; },
    clear: (): void => {
      ring.length = 0;
      try { storage?.removeItem(RENDERER_LOG_STORAGE_KEY); } catch { /* ignore */ }
    },
  };
}

export type RendererLogger = ReturnType<typeof createRendererLogger>;

let installed = false;
let singleton: RendererLogger | null = null;

/** The process-wide renderer logger used by `installRendererLogging`. */
export function rendererLogger(): RendererLogger {
  singleton ??= createRendererLogger();
  return singleton;
}

/**
 * Install global error/rejection capture plus a periodic flush. Idempotent, so
 * HMR and repeated bootstrap paths cannot add duplicate listeners/intervals.
 */
export function installRendererLogging(logger: RendererLogger = rendererLogger()): void {
  if (installed) return;
  installed = true;
  try {
    globalThis.addEventListener('error', (event) => {
      const error = (event as ErrorEvent).error;
      logger.log('error', 'renderer.uncaught_error', {
        message: (event as ErrorEvent).message || (error instanceof Error ? error.message : ''),
        source: (event as ErrorEvent).filename || '',
        line: Number((event as ErrorEvent).lineno) || 0,
      });
      void logger.flush();
    });
    globalThis.addEventListener('unhandledrejection', (event) => {
      const reason = (event as PromiseRejectionEvent).reason;
      logger.log('error', 'renderer.unhandled_rejection', {
        message: reason instanceof Error ? reason.message : String(reason),
      });
      void logger.flush();
    });
    globalThis.addEventListener('pagehide', () => { void logger.flush(); });
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden') void logger.flush();
      });
    }
    const timer = setInterval(() => { void logger.flush(); }, 5_000);
    // Don't keep a Node test process alive on the logger interval.
    (timer as unknown as { unref?: () => void }).unref?.();
  } catch { /* logging installation must never block startup */ }
}

/** Test/HMR helper: allow re-installation after a full module reset. */
export function resetRendererLoggingForTests(): void {
  installed = false;
  singleton = null;
}
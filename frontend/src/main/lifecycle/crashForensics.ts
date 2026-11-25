import fs from 'node:fs'
import path from 'node:path'

export interface CrashForensicsTarget {
  on(event: 'uncaughtException' | 'unhandledRejection', listener: (value: unknown) => void): unknown
}

export interface CrashForensicsOptions {
  flush(): void
  log(message: string): void
  /** Consume a persisted intent exactly once at next process start. */
  consumeExpectedExit?(): string | null
  target?: CrashForensicsTarget
  /** Fatal exceptions should terminate after the report is flushed. */
  fatalExit?(code: number): void
}

const EXPECTED_TRANSITION_FLAG = '__atlasExpectedTransition'

export function describeCrashReason(reason: unknown): string {
  if (!(reason instanceof Error)) return `[${reason === null ? 'null' : typeof reason} rejection]`
  const label = reason.name.replace(/[^\w.-]/g, '').slice(0, 40) || 'Error'
  const frames = typeof reason.stack === 'string'
    ? reason.stack.split(/\r?\n/).slice(1, 9).map(frame => frame.replace(/\b[A-Z]:\\Users\\[^\\\s)]+/gi, '<user>').replace(/\b\/home\/[^/\s)]+/g, '<user>'))
    : []
  return [`[${label}]`, ...frames].join('\n')
}

export function markExpectedTransition<T extends Error>(error: T, persistExpectedExit?: (reason: string) => void): T {
  Object.defineProperty(error, EXPECTED_TRANSITION_FLAG, { value: true, configurable: true })
  persistExpectedExit?.('expected-transition')
  return error
}

export function isExpectedTransition(reason: unknown): reason is Error {
  return reason instanceof Error && (reason as unknown as Record<string, unknown>)[EXPECTED_TRANSITION_FLAG] === true
}

/** A persisted marker is one-shot: consume it during startup, never use it to mask a later crash. */
export function consumeExpectedExit(options: Pick<CrashForensicsOptions, 'consumeExpectedExit'>): string | null {
  try { return options.consumeExpectedExit?.() ?? null } catch { return null }
}

export function installCrashForensics(options: CrashForensicsOptions): void {
  const target = options.target ?? process
  const record = (label: string, fatal: boolean) => (reason: unknown) => {
    if (isExpectedTransition(reason)) {
      options.log(`[main] ${label}: expected app transition`)
      options.flush()
      return
    }
    options.log(`[main] ${label}: ${describeCrashReason(reason)}`)
    options.flush()
    if (fatal) (options.fatalExit ?? (code => process.exit(code)))(1)
  }
  target.on('uncaughtException', record('Uncaught exception', true))
  target.on('unhandledRejection', record('Unhandled rejection', false))
}

export type ExpectedExitReason = 'release-update' | 'source-update' | 'data-root-switch' | 'software-rendering'
const EXPECTED_EXIT_REASONS = new Set<ExpectedExitReason>(['release-update', 'source-update', 'data-root-switch', 'software-rendering'])
const EXPECTED_EXIT_MAX_AGE_MS = 10 * 60 * 1000
interface ExpectedExitRecord { reason: ExpectedExitReason; createdAt: number }

/** Atomic one-shot exit intent. A consumed marker is diagnostic context only and never masks a crash. */
export function createExpectedExitStore(userData: string): {
  mark(reason: ExpectedExitReason): void
  consume(): ExpectedExitReason | null
} {
  const file = path.join(userData, 'expected-exit.json')
  return {
    mark(reason) {
      if (!EXPECTED_EXIT_REASONS.has(reason)) return
      try {
        fs.mkdirSync(userData, { recursive: true })
        const temporary = `${file}.${process.pid}.${Date.now()}.tmp`
        fs.writeFileSync(temporary, JSON.stringify({ reason, createdAt: Date.now() } satisfies ExpectedExitRecord), { encoding: 'utf8', flag: 'wx' })
        fs.renameSync(temporary, file)
      } catch { /* Diagnostics must never prevent a transition. */ }
    },
    consume() {
      let raw: string
      try { raw = fs.readFileSync(file, 'utf8'); fs.unlinkSync(file) } catch { return null }
      try {
        const value = JSON.parse(raw) as Partial<ExpectedExitRecord>
        if (typeof value.reason !== 'string' || !EXPECTED_EXIT_REASONS.has(value.reason as ExpectedExitReason)) return null
        const age = Date.now() - Number(value.createdAt)
        if (!Number.isFinite(age) || age < 0 || age > EXPECTED_EXIT_MAX_AGE_MS) return null
        return value.reason as ExpectedExitReason
      } catch { return null }
    },
  }
}

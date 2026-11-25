const DEFAULT_TIMEOUT_MS = 10_000
type Timer = unknown
export interface QuitFinalizationOptions {
  isWindows: boolean; hardExit(code: number): void; timeoutMs?: number
  schedule?(callback: () => void, timeoutMs: number): Timer; cancel?(timer: Timer): void
}
export interface QuitFinalization { arm(): void; cancel(): void }

/** Windows last resort if Electron enters will-quit but never emits quit. */
export function createQuitFinalization(options: QuitFinalizationOptions): QuitFinalization {
  const schedule = options.schedule ?? ((callback, delay) => setTimeout(callback, delay))
  const cancelTimer = options.cancel ?? (timer => clearTimeout(timer as ReturnType<typeof setTimeout>))
  let timer: Timer | null = null
  let finished = false
  return {
    arm() {
      if (!options.isWindows || finished || timer !== null) return
      timer = schedule(() => { timer = null; if (!finished) { finished = true; options.hardExit(0) } }, options.timeoutMs ?? DEFAULT_TIMEOUT_MS)
    },
    cancel() { if (finished) return; finished = true; if (timer !== null) { cancelTimer(timer); timer = null } },
  }
}

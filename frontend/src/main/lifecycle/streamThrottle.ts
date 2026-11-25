export interface ThrottleWindowLike {
  isDestroyed?: () => boolean; isVisible?: () => boolean; isMinimized?: () => boolean
  webContents?: { isDestroyed?: () => boolean; setBackgroundThrottling?: (allowed: boolean) => void } | null
}
export type ThrottleWindowEvent = 'closed' | 'show' | 'hide' | 'minimize' | 'restore'
interface TimerApi { setTimeout(fn: () => void, ms: number): unknown; clearTimeout(handle: unknown): void }
export interface StreamThrottle {
  register(window: ThrottleWindowLike): void
  unregister(window: ThrottleWindowLike): void
  refresh(window: ThrottleWindowLike): void
  update(busy: boolean): void
  dispose(): void
  isUnthrottled(): boolean
}

/** Active streams keep visible chat windows painting. Idle state re-throttles after a settling delay. */
export function createStreamThrottle(timers: TimerApi = { setTimeout, clearTimeout }, delayMs = 5000): StreamThrottle {
  const windows = new Set<ThrottleWindowLike>()
  let busy = false
  let unthrottled = false
  let idleTimer: unknown = null
  let disposed = false
  const apply = (window: ThrottleWindowLike) => {
    if (window.isDestroyed?.()) { windows.delete(window); return }
    const contents = window.webContents
    if (!contents || !contents.setBackgroundThrottling || contents.isDestroyed?.()) return
    try {
      const visible = window.isVisible?.() === true
      const minimized = window.isMinimized?.() === true
      contents.setBackgroundThrottling(!(unthrottled && visible && !minimized))
    } catch { /* incomplete test double or native teardown race */ }
  }
  const applyAll = () => { for (const window of windows) apply(window) }
  const cancelIdle = () => { if (idleTimer !== null) timers.clearTimeout(idleTimer); idleTimer = null }
  return {
    register(window) {
      if (disposed) return
      windows.add(window)
      apply(window)
    },
    unregister(window) { windows.delete(window) },
    refresh(window) { if (windows.has(window)) apply(window) },
    update(active) {
      if (disposed) return
      busy = active
      if (active) {
        cancelIdle()
        unthrottled = true
        applyAll()
      } else if (unthrottled && idleTimer === null) {
        idleTimer = timers.setTimeout(() => { idleTimer = null; if (!busy) { unthrottled = false; applyAll() } }, delayMs)
      }
    },
    dispose() { disposed = true; cancelIdle(); busy = false; unthrottled = false; applyAll(); windows.clear() },
    isUnthrottled: () => unthrottled,
  }
}

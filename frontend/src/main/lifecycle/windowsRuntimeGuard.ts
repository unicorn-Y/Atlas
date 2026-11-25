/** Spawn helpers without a console window on Windows; preserve all caller options. */
export function hiddenWindowsChildOptions<T extends Record<string, unknown>>(options: T = {} as T, platform = process.platform): T | (T & { windowsHide: true }) {
  if (platform !== 'win32' || Object.prototype.hasOwnProperty.call(options, 'windowsHide')) return options
  return { ...options, windowsHide: true }
}

/** Prevent background or stale popup callbacks from taking foreground focus. */
export function shouldAllowWindowFocus(state: { appIsFocused: boolean; windowIsFocused: boolean; explicitUserAction?: boolean }): boolean {
  return state.explicitUserAction === true || state.appIsFocused || state.windowIsFocused
}

export interface SoftwareRenderRetryOptions {
  platform?: NodeJS.Platform | string; processType?: string; exitCode?: number | string; alreadyRetried?: boolean
}
const WINDOWS_BREAKPOINT = -2147483645
const WINDOWS_STACK_BUFFER_OVERRUN = -1073740791
export function shouldRetryWithSoftwareRendering(options: SoftwareRenderRetryOptions): boolean {
  if ((options.platform ?? process.platform) !== 'win32' || options.alreadyRetried || String(options.processType).toLowerCase() !== 'gpu') return false
  const code = Number(options.exitCode)
  return Number.isFinite(code) && (code === WINDOWS_BREAKPOINT || code >>> 0 === 0x80000003 || code === WINDOWS_STACK_BUFFER_OVERRUN || code >>> 0 === 0xc0000409)
}

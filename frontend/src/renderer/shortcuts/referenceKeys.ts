/**
 * Platform-adapted trigger for the shortcut reference overlay.
 *
 * DSH binds `shortcuts.open` to primary+Slash on every platform
 * (packages/client/ui-shortcuts/src/client/index.ts:47-57); Atlas's primary
 * modifier is Cmd on macOS and Ctrl elsewhere, which is also how the rest of
 * this codebase treats "Ctrl" (see services/shortcuts.ts).
 */
export function isMacPlatform(): boolean {
  if (typeof navigator === 'undefined') return false;
  const label = `${navigator.platform ?? ''} ${navigator.userAgent ?? ''}`;
  return /mac|iphone|ipad/i.test(label);
}

export function referenceShortcutLabel(mac = isMacPlatform()): string {
  return mac ? '⌘/' : 'Ctrl+/';
}

export type ReferenceKeyEvent = Pick<KeyboardEvent, 'key' | 'code' | 'ctrlKey' | 'metaKey' | 'altKey' | 'shiftKey'>;

/** True only for the primary+Slash toggle; Alt/Shift combinations stay usable for bindings. */
export function isReferenceShortcut(event: ReferenceKeyEvent, mac = isMacPlatform()): boolean {
  if (event.altKey || event.shiftKey) return false;
  const primary = mac ? event.metaKey : event.ctrlKey;
  if (!primary) return false;
  return event.key === '/' || event.code === 'Slash';
}
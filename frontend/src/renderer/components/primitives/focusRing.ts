/**
 * One focus-ring vocabulary for the primitives.
 *
 * `ui/` components predate this folder and each repeated its own
 * `focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-brand`.
 * New primitives must use this constant so a keyboard user sees the same ring
 * on every control and a theme can restyle it in one place.
 */

/** Ring shown only for keyboard focus (pointer clicks keep the surface clean). */
export const FOCUS_RING =
  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand focus-visible:ring-offset-0';

/** Ring for a control that sits on a sunken/panel surface and needs a gap. */
export const FOCUS_RING_INSET =
  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand focus-visible:ring-inset';

/** Whether an event target is a text-entry surface that must keep its own keys. */
export function isEditableTarget(target: EventTarget | null): boolean {
  return target instanceof HTMLElement
    && (target.isContentEditable
      || Boolean(target.closest('input, textarea, select, [contenteditable="true"]')));
}

/**
 * The keys that move a roving-tabindex group, per the WAI-ARIA tabs pattern.
 * Arrow keys wrap; Home/End jump to the ends.
 */
export type RovingKey = 'ArrowLeft' | 'ArrowRight' | 'ArrowUp' | 'ArrowDown' | 'Home' | 'End';

export function isRovingKey(key: string): key is RovingKey {
  return key === 'ArrowLeft' || key === 'ArrowRight' || key === 'ArrowUp'
    || key === 'ArrowDown' || key === 'Home' || key === 'End';
}

/**
 * Next enabled index for a roving group.
 * @param count - number of items.
 * @param from - currently focused index (may be -1).
 * @param key - the pressed navigation key.
 * @param enabled - optional predicate; disabled items are skipped, and if every
 * item is disabled the starting index is returned.
 */
export function rovingIndex(count: number, from: number, key: RovingKey, enabled?: (index: number) => boolean): number {
  if (count <= 0) return -1;
  const available = enabled ? Array.from({ length: count }, (_, index) => index).filter(enabled) : Array.from({ length: count }, (_, index) => index);
  if (!available.length) return Math.min(Math.max(from, 0), count - 1);
  if (key === 'Home') return available[0]!;
  if (key === 'End') return available[available.length - 1]!;
  const forward = key === 'ArrowRight' || key === 'ArrowDown';
  const safeFrom = available.includes(from) ? from : available[0]!;
  const position = available.indexOf(safeFrom);
  const next = available[(position + (forward ? 1 : -1) + available.length) % available.length]!;
  return next;
}

let mobileDevice: boolean | undefined;

/**
 * Identify phones/tablets from the current browser's device information.
 * Desktop-mode iPads report `MacIntel` with multiple touch points. The result
 * is cached for the page lifetime.
 */
export function isMobileDevice(): boolean {
  if (mobileDevice !== undefined) return mobileDevice;
  if (typeof navigator === 'undefined') return false;
  const { userAgent, platform, maxTouchPoints } = navigator;
  mobileDevice = /Android|iPhone|iPad|iPod/i.test(userAgent)
    || (platform === 'MacIntel' && maxTouchPoints > 1);
  return mobileDevice;
}

const releases = new WeakMap<HTMLElement, () => void>();
const NAVIGATION_KEYS = new Set(['Tab', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Home', 'End']);

/**
 * Focus a programmatic destination without painting the keyboard focus ring
 * until the user actually navigates. The theme suppresses outlines while
 * `data-dsh-automatic-focus` is present; Tab/arrow navigation or blur releases
 * it. Mirrors DSH's `focusWithoutRing`.
 */
export function focusWithoutRing(element: HTMLElement, options?: FocusOptions): void {
  releases.get(element)?.();
  const release = () => {
    element.removeAttribute('data-dsh-automatic-focus');
    element.removeEventListener('blur', release);
    element.removeEventListener('keydown', navigate, true);
    releases.delete(element);
  };
  const navigate = (event: KeyboardEvent) => {
    if (!event.isComposing && !event.ctrlKey && !event.altKey && !event.metaKey && NAVIGATION_KEYS.has(event.key)) release();
  };
  releases.set(element, release);
  element.setAttribute('data-dsh-automatic-focus', '');
  element.addEventListener('blur', release);
  element.addEventListener('keydown', navigate, true);
  element.focus(options);
  if (!element.matches(':focus')) release();
}
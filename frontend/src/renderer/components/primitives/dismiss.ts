import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';

/**
 * Dismiss on a pointerdown outside every allowed root. Escaping layers pass
 * the trigger and the bubble so a click inside either one is not "outside".
 * The listener runs in the capture phase so an inner menu closes before the
 * surface that opened it.
 */
export function useDismissOnOutsidePointer(
  anchor: RefObject<HTMLElement | null>,
  active: boolean,
  dismiss: () => void,
  ...others: Array<RefObject<HTMLElement | null>>
): void {
  useEffect(() => {
    if (!active) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target;
      if (!(target instanceof Node)) return;
      const roots = [anchor, ...others].map((ref) => ref.current).filter((node): node is HTMLElement => node !== null);
      if (roots.some((root) => root.contains(target))) return;
      dismiss();
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => document.removeEventListener('pointerdown', onPointerDown, true);
  }, [active, anchor, dismiss, others]);
}

/**
 * Max height for a bottom-anchored overlay: the space between its measured
 * bottom edge and the viewport top margin, never above the design cap. The
 * element grows upward, so only its top edge can collide.
 */
export function useAnchoredMaxHeight(
  ref: RefObject<HTMLElement | null>,
  cap: number,
  signal: unknown,
  margin = 12,
): number {
  const [maxHeight, setMaxHeight] = useState(cap);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    const fit = () => setMaxHeight(Math.max(0, Math.min(cap, element.getBoundingClientRect().bottom - margin)));
    fit();
    window.addEventListener('resize', fit);
    window.addEventListener('scroll', fit, true);
    return () => {
      window.removeEventListener('resize', fit);
      window.removeEventListener('scroll', fit, true);
    };
  }, [ref, cap, signal, margin]);
  return maxHeight;
}

/** Escape key handler that only fires for the topmost active layer. */
export function useEscapeToDismiss(active: boolean, dismiss: () => void): void {
  const latest = useRef(dismiss);
  useLayoutEffect(() => { latest.current = dismiss; }, [dismiss]);
  useEffect(() => {
    if (!active) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      latest.current();
    };
    document.addEventListener('keydown', onKeyDown, true);
    return () => document.removeEventListener('keydown', onKeyDown, true);
  }, [active]);
}
import { cloneElement, useCallback, useEffect, useLayoutEffect, useRef, useState, type FocusEvent, type MouseEvent, type PointerEvent, type ReactElement, type ReactNode, type Ref } from 'react';
import { createPortal } from 'react-dom';
import { cn } from '../../ui/cn';
import { placeOverlay, type OverlaySide } from './overlayPlacement';
import { useDismissOnOutsidePointer, useEscapeToDismiss } from './dismiss';

export interface HoverCardProps {
  /** Accessible name of the popup surface. */
  label: string;
  /** Card content; keep it presentational. */
  content: ReactNode;
  side?: OverlaySide;
  align?: 'start' | 'center' | 'end';
  /** Hover dwell before showing, in ms. */
  delayMs?: number;
  /** Allow clicking the anchor to pin the card (for copyable details). */
  openOnClick?: boolean;
  maxWidth?: number;
  className?: string;
  children: ReactElement<{
    ref?: Ref<HTMLElement>;
    onClick?: (event: MouseEvent) => void;
    onPointerEnter?: (event: PointerEvent) => void;
    onPointerLeave?: (event: PointerEvent) => void;
    onFocus?: (event: FocusEvent) => void;
    onBlur?: (event: FocusEvent) => void;
  }>;
}

/**
 * Hover/focus card used for details that do not fit a tooltip. The bubble is
 * portaled to the body so a clipping ancestor cannot cut it, measured after
 * mount and placed by the shared `placeOverlay` algorithm (flip + clamp).
 * Escape, an outside pointerdown, or leaving both anchor and card closes it.
 */
export function HoverCard({
  label, content, side = 'right', align = 'center', delayMs = 120, openOnClick = false,
  maxWidth = 360, className, children,
}: HoverCardProps) {
  const [open, setOpen] = useState(false);
  const [pinned, setPinned] = useState(false);
  const anchor = useRef<HTMLElement | null>(null);
  const bubble = useRef<HTMLDivElement | null>(null);
  const showTimer = useRef<number | null>(null);
  const hideTimer = useRef<number | null>(null);
  const childRef = (children as ReactElement & { ref?: Ref<HTMLElement> }).ref;
  const mergedRef = useCallback((element: HTMLElement | null) => {
    anchor.current = element;
    if (typeof childRef === 'function') childRef(element);
    else if (childRef != null) (childRef as { current: HTMLElement | null }).current = element;
  }, [childRef]);

  const cancelShow = useCallback(() => {
    if (showTimer.current !== null) window.clearTimeout(showTimer.current);
    showTimer.current = null;
  }, []);
  const cancelHide = useCallback(() => {
    if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
    hideTimer.current = null;
  }, []);
  const close = useCallback(() => {
    cancelShow();
    cancelHide();
    setOpen(false);
    setPinned(false);
  }, [cancelHide, cancelShow]);

  useEffect(() => () => { cancelShow(); cancelHide(); }, [cancelHide, cancelShow]);
  useDismissOnOutsidePointer(anchor, open, close, bubble);
  useEscapeToDismiss(open, close);

  const show = useCallback(() => {
    const element = anchor.current;
    if (!element) return;
    cancelHide();
    cancelShow();
    setOpen(true);
  }, [align, cancelHide, cancelShow, side]);

  // Re-fit once the bubble has a measured size, and while the window resizes.
  useLayoutEffect(() => {
    if (!open) return;
    const element = anchor.current;
    const card = bubble.current;
    if (!element || !card) return;
    let frame = 0;
    const fit = () => {
      const rect = element.getBoundingClientRect();
      const box = card.getBoundingClientRect();
      const placement = placeOverlay({
        anchor: rect,
        width: box.width,
        height: box.height,
        viewportWidth: window.innerWidth,
        viewportHeight: window.innerHeight,
        side,
        align,
        gap: 8,
      });
      card.style.left = `${placement.left}px`;
      card.style.top = `${placement.top}px`;
      card.style.visibility = 'visible';
      card.dataset.side = placement.side;
      card.dataset.overflow = placement.overflow ? 'true' : undefined;
    };
    frame = requestAnimationFrame(fit);
    window.addEventListener('resize', fit);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener('resize', fit);
    };
  }, [align, open, side]);

  const scheduleShow = () => {
    cancelHide();
    if (open) return;
    if (delayMs <= 0) { show(); return; }
    cancelShow();
    showTimer.current = window.setTimeout(show, delayMs);
  };
  const scheduleHide = () => {
    cancelShow();
    if (pinned) return;
    cancelHide();
    hideTimer.current = window.setTimeout(close, 90);
  };
  const togglePinned = () => {
    cancelShow();
    cancelHide();
    if (pinned) { close(); return; }
    setPinned(true);
    show();
  };

  return <>
    {cloneElement(children, {
      ref: mergedRef,
      onPointerEnter: (event) => { children.props.onPointerEnter?.(event); scheduleShow(); },
      onPointerLeave: (event) => { children.props.onPointerLeave?.(event); scheduleHide(); },
      onFocus: (event) => { children.props.onFocus?.(event); scheduleShow(); },
      onBlur: (event) => { children.props.onBlur?.(event); scheduleHide(); },
      onClick: (event) => {
        children.props.onClick?.(event);
        if (openOnClick) togglePinned();
      },
    })}
    {open && createPortal(
      <div
        ref={bubble}
        role="dialog"
        aria-label={label}
        data-hover-card=""
        onPointerEnter={cancelHide}
        onPointerLeave={scheduleHide}
        style={{ position: 'fixed', left: 0, top: 0, visibility: 'hidden', maxWidth: `min(${maxWidth}px, calc(100vw - 24px))` }}
        className={cn(
          'pop anim-pop z-[125] overflow-auto rounded-xl bg-panel p-3 text-[12.5px] leading-[1.55] text-fg-2',
          'shadow-[0_12px_36px_rgba(0,0,0,.2),inset_0_0_0_1px_var(--line)]', className,
        )}
      >{content}</div>,
      document.body,
    )}
  </>;
}

export default HoverCard;
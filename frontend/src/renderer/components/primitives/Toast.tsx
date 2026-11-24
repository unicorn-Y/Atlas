import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { CircleCheck, TriangleAlert, X } from 'lucide-react';
import { cn } from '../../ui/cn';
import { FOCUS_RING } from './focusRing';

export interface ToastAction {
  label: string;
  prefix?: string;
  onClick: () => void;
}

export interface ToastProps {
  /** Localized banner copy. */
  text: string;
  tone?: 'success' | 'warning' | 'neutral';
  /** Full-opacity hold before the fade, in ms. */
  holdMs?: number;
  /** Fade duration, in ms. Keep in sync with the visual transition. */
  fadeMs?: number;
  actions?: readonly ToastAction[];
  /** Element whose horizontal center the banner follows. */
  anchor?: HTMLElement | null;
  /** Called after the fade completes; the owner unmounts the toast. */
  onDone: () => void;
  /** Accessible dismiss label; closing early also calls `onDone`. */
  dismissLabel?: string;
  className?: string;
}

const HOLD_MS = 3000;
const FADE_MS = 600;

/**
 * Transient banner in a body portal. `role="alert"` announces once; the owner
 * keys it by a per-show sequence so repeating the same text restarts the
 * timer. Escape and the close button end it early.
 */
export function Toast({
  text, tone = 'neutral', holdMs = HOLD_MS, fadeMs = FADE_MS, actions, anchor,
  onDone, dismissLabel = '关闭通知', className,
}: ToastProps) {
  const done = useRef(onDone);
  useLayoutEffect(() => { done.current = onDone; }, [onDone]);
  useEffect(() => {
    const timer = window.setTimeout(() => done.current(), holdMs + fadeMs);
    return () => window.clearTimeout(timer);
  }, [holdMs, fadeMs]);
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.stopPropagation();
      done.current();
    };
    document.addEventListener('keydown', onKeyDown, true);
    return () => document.removeEventListener('keydown', onKeyDown, true);
  }, []);

  const [left, setLeft] = useState<number | null>(null);
  useLayoutEffect(() => {
    if (!anchor) return;
    const measure = () => {
      const rect = anchor.getBoundingClientRect();
      setLeft(rect.left + rect.width / 2);
    };
    measure();
    window.addEventListener('resize', measure);
    return () => window.removeEventListener('resize', measure);
  }, [anchor]);

  return createPortal(
    <div
      role="alert"
      aria-live="polite"
      data-tone={tone}
      style={{ left: left ?? undefined, animationDuration: `${fadeMs}ms` }}
      className={cn(
        'anim-fade fixed top-4 z-[130] flex max-w-[min(520px,calc(100vw-32px))] -translate-x-1/2 items-start gap-2 rounded-xl bg-panel px-3 py-2 text-[12.5px] text-fg shadow-xl',
        'shadow-[0_10px_30px_rgba(0,0,0,.18),inset_0_0_0_1px_var(--line)]',
        left === null && 'left-1/2', className,
      )}
    >
      <span aria-hidden className={cn('mt-0.5 shrink-0',
        tone === 'success' ? 'text-ok' : tone === 'warning' ? 'text-warn' : 'text-fg-3')}>
        {tone === 'success' ? <CircleCheck className="size-4" /> : tone === 'warning' ? <TriangleAlert className="size-4" /> : null}
      </span>
      <span className="min-w-0 flex-1 whitespace-pre-wrap leading-[1.5]">
        {text}
        {actions?.map((action) => <span key={action.label}>
          {action.prefix}
          <button type="button" className={cn('ml-1 rounded text-brand underline underline-offset-2', FOCUS_RING)}
            onClick={action.onClick}>{action.label}</button>
        </span>)}
      </span>
      <button type="button" aria-label={dismissLabel} onClick={() => done.current()}
        className={cn('grid size-5 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg', FOCUS_RING)}>
        <X aria-hidden className="size-3.5" />
      </button>
    </div>,
    document.body,
  );
}

export default Toast;
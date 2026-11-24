import { forwardRef, type InputHTMLAttributes, type ReactNode, type TextareaHTMLAttributes } from 'react';
import { cn } from '../../ui/cn';
import { FOCUS_RING } from './focusRing';

export interface InputProps extends InputHTMLAttributes<HTMLInputElement> {
  /** Optional leading icon shown inside the field chrome. */
  icon?: ReactNode;
  /** Compact 28px height instead of the default 32px. */
  compact?: boolean;
}

/** Single-line text input with shared field chrome and a keyboard-only focus ring. */
export const Input = forwardRef<HTMLInputElement, InputProps>(function Input(
  { icon, compact, className, ...rest }, ref,
) {
  return <span className={cn(
    'flex items-center gap-2 rounded-lg bg-sunken px-2.5 shadow-[inset_0_0_0_1px_var(--line)]',
    'focus-within:shadow-[inset_0_0_0_1px_var(--brand)]',
    compact ? 'h-7' : 'h-8', className,
  )}>
    {icon != null && <span aria-hidden className="grid shrink-0 place-items-center text-fg-3 [&_svg]:size-4">{icon}</span>}
    <input
      ref={ref}
      className={cn(
        'h-full min-w-0 flex-1 bg-transparent text-[13px] text-fg outline-none placeholder:text-fg-3',
        FOCUS_RING,
      )}
      {...rest}
    />
  </span>;
});

export interface TextareaProps extends TextareaHTMLAttributes<HTMLTextAreaElement> {
  /** Grow with content up to this many rows, then scroll. */
  maxRows?: number;
}

/** Multi-line input with the same chrome as {@link Input}. */
export const Textarea = forwardRef<HTMLTextAreaElement, TextareaProps>(function Textarea(
  { className, maxRows = 6, rows = 3, ...rest }, ref,
) {
  return <textarea
    ref={ref}
    rows={rows}
    style={{ maxHeight: `${maxRows * 1.55}em` }}
    className={cn(
      'w-full resize-y rounded-lg bg-sunken px-2.5 py-2 text-[13px] leading-[1.55] text-fg',
      'shadow-[inset_0_0_0_1px_var(--line)] outline-none placeholder:text-fg-3',
      'focus:shadow-[inset_0_0_0_1px_var(--brand)]', FOCUS_RING, className,
    )}
    {...rest}
  />;
});

export default Input;
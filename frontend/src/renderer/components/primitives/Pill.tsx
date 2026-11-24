import type { ButtonHTMLAttributes, ReactNode } from 'react';
import { cn } from '../../ui/cn';
import { FOCUS_RING } from './focusRing';

export interface PillProps extends Omit<ButtonHTMLAttributes<HTMLButtonElement>, 'onClick'> {
  active?: boolean;
  /** Providing a click handler renders a button; omitting it renders a static span. */
  onClick?: () => void;
  className?: string;
  children?: ReactNode;
}

const BASE = 'inline-flex h-6 items-center gap-1 rounded-full px-2.5 text-[12px] leading-none';
const ACTIVE = 'bg-brand-soft text-brand';

/**
 * Capsule chip at the 24px text-line size. Interactive when given `onClick`
 * (filters, view switchers) and a static span otherwise.
 */
export function Pill({ active = false, onClick, className, children, ...rest }: PillProps) {
  if (!onClick) return <span className={cn(BASE, active && ACTIVE, 'text-fg-2', className)} aria-current={active || undefined}>{children}</span>;
  return <button
    type="button"
    aria-pressed={active}
    onClick={onClick}
    className={cn(BASE, active ? ACTIVE : 'text-fg-2 hover:bg-hover hover:text-fg', FOCUS_RING, className)}
    {...rest}
  >{children}</button>;
}

export default Pill;
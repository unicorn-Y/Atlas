import type { ReactNode } from 'react';
import { cn } from '../../ui/cn';

/** Read-only badge tone. `outline` is the quiet default. */
export type TagTone =
  | 'outline' | 'solid' | 'neutral' | 'quiet'
  | 'success' | 'info' | 'warning' | 'danger';

export interface TagProps {
  tone?: TagTone;
  className?: string;
  children?: ReactNode;
  /** Optional machine-readable value (e.g. a status id) for tests and styling. */
  value?: string;
}

const TONE: Record<TagTone, string> = {
  outline: 'text-fg-3 shadow-[inset_0_0_0_1px_var(--line-strong)]',
  solid: 'bg-fg text-panel',
  neutral: 'bg-sunken text-fg-2',
  quiet: 'text-fg-3',
  success: 'bg-ok-soft text-ok',
  info: 'bg-brand-soft text-brand',
  warning: 'bg-warn-soft text-warn',
  danger: 'bg-danger-soft text-danger',
};

/**
 * Read-only capsule badge. Selectable chips are `Pill`; a tag takes no click
 * handler and no active state.
 */
export function Tag({ tone = 'outline', className, children, value }: TagProps) {
  return <span
    data-tone={tone}
    data-value={value}
    className={cn('inline-flex h-[18px] items-center rounded-full px-1.5 text-[10.5px] font-medium leading-none', TONE[tone], className)}
  >{children}</span>;
}

export default Tag;
import type { KeyboardEvent, ReactNode } from 'react';
import { ChevronDown, ChevronUp } from 'lucide-react';
import { cn } from '../../ui/cn';
import { FOCUS_RING } from './focusRing';

export interface DisclosureRowProps {
  title: string;
  open: boolean;
  expandable?: boolean;
  onToggle: () => void;
  icon?: ReactNode;
  /** Right-aligned accessory outside the disclosure target. */
  accessory?: ReactNode;
  /** Make the whole title row the disclosure target (default: leading chevron only). */
  expandOnRowClick?: boolean;
  /** Supporting line shown while collapsed. */
  collapsedContent?: ReactNode;
  /** Marks the row of a running operation. */
  running?: boolean;
  className?: string;
  children?: ReactNode;
}

/**
 * Controlled disclosure with a 24px header. Either the leading chevron or the
 * whole row is the button; both expose `aria-expanded` and activate on
 * Enter/Space. The content region is only mounted while open.
 */
export function DisclosureRow({
  title, open, expandable = true, onToggle, icon, accessory, expandOnRowClick = false,
  collapsedContent, running, className, children,
}: DisclosureRowProps) {
  const rowIsButton = expandable && expandOnRowClick;
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!rowIsButton || (event.key !== 'Enter' && event.key !== ' ')) return;
    event.preventDefault();
    onToggle();
  };
  return <div className={cn('grid gap-0.5', className)} data-open={open || undefined}>
    <div className="flex items-center gap-1">
      <div
        role={rowIsButton ? 'button' : undefined}
        tabIndex={rowIsButton ? 0 : undefined}
        aria-expanded={rowIsButton ? open : undefined}
        onClick={rowIsButton ? onToggle : undefined}
        onKeyDown={rowIsButton ? onKeyDown : undefined}
        className={cn('flex min-w-0 flex-1 items-center gap-1.5 text-[12.5px] text-fg-3', rowIsButton && cn('cursor-pointer rounded-md px-1 py-0.5 hover:text-fg', FOCUS_RING))}
      >
        {expandable
          ? <button type="button" aria-label={`${open ? '收起' : '展开'}：${title}`} aria-expanded={open}
            onClick={(event) => { event.stopPropagation(); onToggle(); }}
            className={cn('grid size-5 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg', FOCUS_RING)}>
            {open ? <ChevronUp aria-hidden className="size-3.5" /> : <ChevronDown aria-hidden className="size-3.5" />}
          </button>
          : <span aria-hidden className="grid size-5 shrink-0 place-items-center text-fg-3">{icon}</span>}
        <span className={cn('min-w-0 truncate', running && 'animate-pulse text-fg-2')} title={title}>{title}</span>
        {collapsedContent !== undefined && !open && <span className="shrink-0">{collapsedContent}</span>}
      </div>
      {accessory}
    </div>
    {open && <div data-disclosure-content className="min-w-0">{children}</div>}
  </div>;
}

export default DisclosureRow;
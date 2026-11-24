import type { ReactNode } from 'react';
import * as P from '@radix-ui/react-popover';
import { cn } from '../../ui/cn';

export const Popover = P.Root;
export const PopoverTrigger = P.Trigger;
export const PopoverAnchor = P.Anchor;

export interface PopoverContentProps {
  children: ReactNode;
  align?: 'start' | 'center' | 'end';
  side?: 'top' | 'right' | 'bottom' | 'left';
  sideOffset?: number;
  /** Space kept between the bubble and every viewport edge. */
  collisionPadding?: number;
  className?: string;
  /** Accessible name; Radix's content is a dialog, so this is its label. */
  label?: string;
}

/**
 * Portaled popover with collision-aware placement and viewport clamping.
 * Radix flips to the opposite side and shifts along the cross axis; the
 * available height is exposed as a CSS variable so the body scrolls instead of
 * overflowing the window.
 */
export function PopoverContent({
  children, align = 'start', side = 'bottom', sideOffset = 6,
  collisionPadding = 12, className, label,
}: PopoverContentProps) {
  return <P.Portal>
    <P.Content
      align={align}
      side={side}
      sideOffset={sideOffset}
      collisionPadding={collisionPadding}
      avoidCollisions
      sticky="partial"
      aria-label={label}
      className={cn(
        'pop anim-pop z-[70] max-h-[min(70vh,var(--radix-popover-content-available-height))] overflow-auto rounded-xl p-1.5 outline-none',
        'shadow-[0_12px_36px_rgba(0,0,0,.2),inset_0_0_0_1px_var(--line)]', className,
      )}
    >{children}</P.Content>
  </P.Portal>;
}

export default Popover;
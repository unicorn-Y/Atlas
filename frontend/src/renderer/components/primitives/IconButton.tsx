import { forwardRef, type ButtonHTMLAttributes, type ReactNode } from 'react';
import { cn } from '../../ui/cn';
import { Tip } from '../../ui/Tooltip';
import { FOCUS_RING } from './focusRing';

export interface IconButtonProps extends Omit<ButtonHTMLAttributes<HTMLButtonElement>, 'aria-label' | 'title'> {
  /** Accessible name; required so an icon-only control is never unlabeled. */
  label: string;
  icon: ReactNode;
  /** Tooltip text when it should differ from the accessible name. */
  tooltip?: string;
  size?: 'sm' | 'md';
  variant?: 'ghost' | 'secondary' | 'danger';
  /** Renders `aria-pressed`; pass the current toggle state. */
  pressed?: boolean;
  /** Tooltip placement; defaults to bottom for action rows. */
  side?: 'top' | 'bottom' | 'left' | 'right';
  shortcutKeys?: readonly string[];
}

const SIZE = {
  sm: 'size-7 rounded-lg [&_svg]:size-4',
  md: 'size-8 rounded-lg [&_svg]:size-[17px]',
} as const;

const VARIANT = {
  ghost: 'text-fg-3 hover:bg-hover hover:text-fg',
  secondary: 'bg-sunken text-fg-2 shadow-[inset_0_0_0_1px_var(--line)] hover:bg-hover hover:text-fg',
  danger: 'text-fg-3 hover:bg-danger-soft hover:text-danger',
} as const;

/**
 * Icon-only button with a required accessible name and a hover/focus hint.
 * The tooltip is a real `Tip`, so the anchor keeps `aria-describedby` and the
 * bubble follows the shared viewport-aware placement.
 */
export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton({
  label, icon, tooltip, size = 'sm', variant = 'ghost', pressed, side = 'bottom',
  shortcutKeys, className, disabled, type = 'button', ...rest
}, ref) {
  return <Tip label={tooltip ?? label} side={side} disabled={disabled} shortcutKeys={shortcutKeys}>
    <button
      ref={ref}
      type={type}
      aria-label={label}
      aria-pressed={pressed}
      title={tooltip ?? label}
      disabled={disabled}
      className={cn(
        'inline-grid shrink-0 place-items-center transition-colors disabled:pointer-events-none disabled:opacity-45',
        SIZE[size], VARIANT[variant], FOCUS_RING, className,
      )}
      {...rest}
    >{icon}</button>
  </Tip>;
});

export default IconButton;
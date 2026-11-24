import { cn } from '../../ui/cn';
import { FOCUS_RING } from './focusRing';

export interface SwitchProps {
  checked: boolean;
  onChange: (checked: boolean) => void;
  /** Accessible name; required so a toggle never ships unlabeled. */
  label: string;
  disabled?: boolean;
  /** Why the switch is locked or what it controls. */
  description?: string;
  id?: string;
  className?: string;
}

/**
 * Two-state toggle with `role="switch"` and `aria-checked`. A native button
 * gives Space/Enter activation without custom key handling.
 */
export function Switch({ checked, onChange, label, disabled, description, id, className }: SwitchProps) {
  const descriptionId = description === undefined ? undefined : `${id ?? 'switch'}-description`;
  return <button
    id={id}
    type="button"
    role="switch"
    aria-checked={checked}
    aria-label={label}
    aria-describedby={descriptionId}
    disabled={disabled}
    title={description}
    onClick={() => onChange(!checked)}
    className={cn(
      'relative inline-flex h-[22px] w-[38px] shrink-0 items-center rounded-full p-[2px] transition-colors',
      checked ? 'bg-brand' : 'bg-sunken shadow-[inset_0_0_0_1px_var(--line-strong)]',
      'disabled:pointer-events-none disabled:opacity-45', FOCUS_RING, className,
    )}
  >
    <span aria-hidden className={cn(
      'block size-[18px] rounded-full bg-white shadow-sm transition-transform',
      checked ? 'translate-x-[16px]' : 'translate-x-0',
    )} />
  </button>;
}

export default Switch;
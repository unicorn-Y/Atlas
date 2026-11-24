import { useEffect, useId, useRef, type ReactNode } from 'react';
import { Check, Minus } from 'lucide-react';
import { cn } from '../../ui/cn';
import { FOCUS_RING } from './focusRing';

export interface CheckboxProps {
  checked: boolean;
  onChange: (checked: boolean) => void;
  /** Visible and accessible label. */
  label: ReactNode;
  /** Optional second line under the label. */
  description?: ReactNode;
  disabled?: boolean;
  /** Neither checked nor unchecked: a partial selection in a group. */
  indeterminate?: boolean;
  id?: string;
  className?: string;
}

/**
 * Controlled checkbox with native keyboard semantics (Space toggles) and a
 * custom mark drawn over the native `appearance-none` input. The native input
 * keeps the focus ring and the label association.
 */
export function Checkbox({
  checked, onChange, label, description, disabled, indeterminate = false, id, className,
}: CheckboxProps) {
  const generated = useId();
  const inputId = id ?? `checkbox-${generated}`;
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (input.current) input.current.indeterminate = indeterminate;
  }, [indeterminate]);
  const descriptionId = description === undefined ? undefined : `${inputId}-description`;
  return <label htmlFor={inputId} className={cn(
    'group flex items-start gap-2.5 text-[13px] text-fg',
    disabled && 'cursor-not-allowed opacity-50', className,
  )}>
    <span className="relative mt-[1px] grid size-4 shrink-0 place-items-center">
      <input
        ref={input}
        id={inputId}
        type="checkbox"
        checked={checked}
        disabled={disabled}
        aria-describedby={descriptionId}
        onChange={(event) => onChange(event.currentTarget.checked)}
        className={cn(
          'peer size-4 cursor-pointer appearance-none rounded-[5px] bg-sunken shadow-[inset_0_0_0_1px_var(--line-strong)]',
          'checked:bg-brand checked:shadow-none indeterminate:bg-brand indeterminate:shadow-none disabled:cursor-not-allowed',
          FOCUS_RING,
        )}
      />
      {indeterminate
        ? <Minus aria-hidden className="pointer-events-none absolute size-3 text-on-primary" />
        : <Check aria-hidden className="pointer-events-none absolute size-3 text-on-primary opacity-0 peer-checked:opacity-100" />}
    </span>
    <span className="min-w-0">
      <span className="block leading-[1.5]">{label}</span>
      {description !== undefined && <span id={descriptionId} className="mt-0.5 block text-[11.5px] leading-[1.45] text-fg-3">{description}</span>}
    </span>
  </label>;
}

export default Checkbox;
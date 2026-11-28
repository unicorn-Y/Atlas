import { t } from '../../services/i18n';
import type { ReactNode } from 'react';
import { cn } from '../../ui/cn';

/** Id of the hint line for a field id. */
export const fieldHintId = (id: string): string => `${id}-hint`;
/** Id of the error line for a field id. */
export const fieldErrorId = (id: string): string => `${id}-error`;

/**
 * `aria-describedby` for a field: hint then error, omitting absent parts.
 * Error text is announced with the field rather than only painted red.
 */
export function fieldDescribedBy(id: string, options: { hint?: unknown; error?: unknown }): string | undefined {
  const ids = [
    options.hint != null && options.hint !== false ? fieldHintId(id) : null,
    options.error != null && options.error !== false && options.error !== '' ? fieldErrorId(id) : null,
  ].filter((value): value is string => value !== null);
  return ids.length ? ids.join(' ') : undefined;
}

export interface FieldProps {
  /** Field id; the caller also gives it to the control. */
  htmlFor: string;
  label: string;
  hint?: ReactNode;
  /** Non-empty makes the field invalid for assistive technology. */
  error?: ReactNode;
  required?: boolean;
  /** Hide the visible label but keep it for screen readers. */
  labelHidden?: boolean;
  children: ReactNode;
  className?: string;
}

/**
 * Label + hint + error wrapper. It does not clone the control: the caller owns
 * the control's `id`, `aria-describedby` (via {@link fieldDescribedBy}) and
 * `aria-invalid` (via {@link fieldInvalid}) so any control type works.
 */
export function Field({
  htmlFor, label, hint, error, required, labelHidden, children, className,
}: FieldProps) {
  const invalid = Boolean(error);
  return <div className={cn('grid gap-1.5', className)} data-field-invalid={invalid || undefined}>
    <label htmlFor={htmlFor} className={cn('text-[12px] font-medium text-fg-2', labelHidden && 'sr-only')}>
      {label}{required && <span aria-hidden className="ml-0.5 text-danger">*</span>}
      {required && <span className="sr-only">{t(`（必填）`)}</span>}
    </label>
    {children}
    {hint !== undefined && !invalid && <p id={fieldHintId(htmlFor)} className="m-0 text-[11.5px] leading-[1.45] text-fg-3">{hint}</p>}
    {invalid && <p id={fieldErrorId(htmlFor)} role="alert" className="m-0 text-[11.5px] leading-[1.45] text-danger">{error}</p>}
  </div>;
}

/** `aria-invalid` shorthand for the control inside a {@link Field}. */
export const fieldInvalid = (error: unknown): true | undefined => (error ? true : undefined);

export default Field;
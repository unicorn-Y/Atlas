import { t } from '../../services/i18n';
import { cn } from '../../ui/cn';
import { BUILT_IN_OUTPUT_STYLES, type OutputStyleDefinition, type OutputStyleId } from './outputStyles';

export interface OutputStyleSelectorProps {
  readonly value: OutputStyleId;
  readonly onChange: (value: OutputStyleId) => void;
  /** Extra user styles appended after the built-ins. */
  readonly styles?: readonly OutputStyleDefinition[];
  readonly disabled?: boolean;
  readonly className?: string;
}

/** Card grid for choosing an output style; pure controlled component. */
export default function OutputStyleSelector({
  value, onChange, styles = [], disabled = false, className,
}: OutputStyleSelectorProps) {
  const options = [...BUILT_IN_OUTPUT_STYLES, ...styles];
  return <fieldset className={cn('m-0 grid gap-2 border-0 p-0', className)} disabled={disabled}>
    <legend className="mb-1 text-[12.5px] font-medium text-fg">{t("选择风格")}</legend>
    <div className="grid gap-2 sm:grid-cols-2">
      {options.map((option) => <label key={option.id} data-output-style={option.id} className={cn(
        'grid cursor-pointer gap-1 rounded-xl p-3 shadow-[inset_0_0_0_1px_var(--line)] transition-colors',
        value === option.id ? 'bg-brand-soft shadow-[inset_0_0_0_1.5px_var(--brand)]' : 'bg-sunken hover:bg-hover',
        disabled && 'cursor-not-allowed opacity-60',
      )}>
        <span className="flex items-center gap-2 font-medium text-fg">
          <input type="radio" name="output-style" value={option.id} checked={value === option.id} disabled={disabled} onChange={() => onChange(option.id)} />
          {t(option.label)}
          <span className={cn('rounded-full px-1.5 py-0.5 text-[10px]', option.builtIn ? 'bg-surface text-fg-3' : 'bg-brand-soft text-brand')}>
            {option.builtIn ? t("内置") : t("自定义")}
          </span>
        </span>
        <span className="pl-6 text-[12px] leading-relaxed text-fg-3">{t(option.description)}</span>
      </label>)}
    </div>
  </fieldset>;
}

import { useEffect, useId, useRef, type KeyboardEvent } from 'react';
import { cn } from '../../ui/cn';
import { FOCUS_RING, isRovingKey, rovingIndex } from './focusRing';

export interface SegmentedOption<Value extends string> {
  value: Value;
  label: string;
  disabled?: boolean;
  title?: string;
}

export interface SegmentedControlProps<Value extends string> {
  /** Base id; each tab is `<id>-<value>` and controls `<id>-<value>-panel`. */
  id?: string;
  value: Value;
  options: readonly SegmentedOption<Value>[];
  onChange: (value: Value) => void;
  /** Accessible name of the tablist. */
  label: string;
  disabled?: boolean;
  className?: string;
}

/**
 * Controlled segmented control that follows the WAI-ARIA tabs pattern:
 * one tab stop, Arrow keys wrap (skipping disabled segments), Home/End jump,
 * and only the selected segment is `tabIndex=0`. The owner renders the panel
 * and labels it with the selected tab's id.
 */
export function SegmentedControl<Value extends string>({
  id, value, options, onChange, label, disabled = false, className,
}: SegmentedControlProps<Value>) {
  const generated = useId();
  const baseId = id ?? `segment-${generated}`;
  const root = useRef<HTMLDivElement>(null);
  const selected = options.findIndex((option) => option.value === value);

  useEffect(() => {
    const element = root.current;
    if (!element || !element.contains(document.activeElement)) return;
    element.querySelector<HTMLButtonElement>('[role="tab"][aria-selected="true"]')?.focus();
  }, [value]);

  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (!isRovingKey(event.key) || options.length === 0) return;
    event.preventDefault();
    const next = rovingIndex(options.length, selected < 0 ? 0 : selected, event.key, (index) => !disabled && !options[index]?.disabled);
    const option = options[next];
    if (!option || option.value === value) return;
    onChange(option.value);
  };

  return <div ref={root} role="tablist" aria-label={label} aria-disabled={disabled || undefined}
    className={cn('inline-flex items-center gap-0.5 rounded-lg bg-sunken p-0.5 shadow-[inset_0_0_0_1px_var(--line)]', className)}>
    {options.map((option) => {
      const active = option.value === value;
      const locked = disabled || option.disabled === true;
      return <button
        key={option.value}
        id={`${baseId}-${option.value}`}
        type="button"
        role="tab"
        aria-selected={active}
        aria-controls={`${baseId}-${option.value}-panel`}
        tabIndex={active ? 0 : -1}
        disabled={locked}
        title={option.title}
        onClick={() => { if (!active && !locked) onChange(option.value); }}
        onKeyDown={onKeyDown}
        className={cn(
          'inline-flex h-[26px] items-center rounded-[6px] px-2.5 text-[12.5px] transition-colors',
          active ? 'bg-panel font-medium text-fg shadow-sm' : 'text-fg-3 hover:text-fg',
          'disabled:pointer-events-none disabled:opacity-40', FOCUS_RING,
        )}
      >{option.label}</button>;
    })}
  </div>;
}

export default SegmentedControl;
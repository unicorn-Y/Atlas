import type { KeyboardEvent, ReactNode } from 'react';
import { cn } from '../../ui/cn';
import { FOCUS_RING, rovingIndex } from './focusRing';

export interface SegmentedTab<Value extends string = string> {
  value: Value;
  label: ReactNode;
  /** DOM id of the tab. */
  id: string;
  /** DOM id of the panel this tab controls. */
  panelId: string;
  disabled?: boolean;
}

export interface SegmentedTabsProps<Value extends string> {
  items: readonly [SegmentedTab<Value>, ...SegmentedTab<Value>[]];
  value: Value;
  onChange: (value: Value) => void;
  /** Accessible name of the tab list. */
  label: string;
  className?: string;
}

/**
 * Equal-width tabs with roving tabindex. Arrow keys move focus *and* select
 * (automatic activation), matching the DSH segmented tabs; Home/End jump.
 */
export function SegmentedTabs<Value extends string>({
  items, value, onChange, label, className,
}: SegmentedTabsProps<Value>) {
  const selectedIndex = items.findIndex((item) => item.value === value);

  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight'
      && event.key !== 'ArrowUp' && event.key !== 'ArrowDown'
      && event.key !== 'Home' && event.key !== 'End') return;
    event.preventDefault();
    event.stopPropagation();
    const next = rovingIndex(items.length, index, event.key, (candidate) => !items[candidate]?.disabled);
    const item = items[next];
    if (!item) return;
    const tablist = event.currentTarget.parentElement;
    tablist?.querySelectorAll<HTMLButtonElement>('[role="tab"]').item(next)?.focus();
    if (item.value !== value) onChange(item.value);
  };

  return <div role="tablist" aria-label={label}
    className={cn('inline-grid items-center gap-0.5 rounded-lg bg-sunken p-0.5 shadow-[inset_0_0_0_1px_var(--line)]', className)}
    style={{ gridTemplateColumns: `repeat(${items.length}, minmax(0, 1fr))` }}>
    {items.map((item, index) => {
      const active = item.value === value;
      return <button
        key={item.value}
        id={item.id}
        type="button"
        role="tab"
        aria-selected={active}
        aria-controls={item.panelId}
        tabIndex={active && selectedIndex >= 0 ? 0 : -1}
        disabled={item.disabled}
        onClick={() => { if (!active && !item.disabled) onChange(item.value); }}
        onKeyDown={(event) => onKeyDown(event, index)}
        className={cn(
          'inline-flex h-[28px] items-center justify-center rounded-[6px] px-3 text-[12.5px] transition-colors',
          active ? 'bg-panel font-medium text-fg shadow-sm' : 'text-fg-3 hover:text-fg',
          'disabled:pointer-events-none disabled:opacity-40', FOCUS_RING,
        )}
      >{item.label}</button>;
    })}
  </div>;
}

export default SegmentedTabs;
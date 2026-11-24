import { useSyncExternalStore } from 'react';
import { cn } from '../../ui/cn';
import { SlotErrorBoundary } from './SlotErrorBoundary';
import type { SlotRegistry } from './ownership';
import type { SlotRender } from './useSlotRegistration';

export interface SlotOutletProps<Context> {
  registry: SlotRegistry<SlotRender<Context>>;
  context: Context;
  /** Accessible name of the region; omit for a bare, unlabeled group. */
  label?: string;
  /** Per-entry name override, defaulting to the slot key. */
  nameOf?: (key: string) => string;
  className?: string;
}

/**
 * Render every entry in a slot registry, in declared order, each inside its own
 * `SlotErrorBoundary`. A crashing entry paints a recoverable card; its
 * neighbours still render. The region disappears entirely when the registry is
 * empty, so an unextended conversation keeps its exact old DOM.
 */
export function SlotOutlet<Context>({ registry, context, label, nameOf, className }: SlotOutletProps<Context>) {
  const entries = useSyncExternalStore(registry.subscribe, registry.snapshot, registry.snapshot);
  if (entries.length === 0) return null;
  return <section
    data-slot-outlet=""
    aria-label={label}
    className={cn('grid gap-2', className)}
  >
    {entries.map((entry) => <SlotErrorBoundary
      key={entry.key}
      slotName={nameOf?.(entry.key) ?? entry.key}
      owner={entry.owner}
      compact
    >
      <SlotContent render={entry.value} context={context} />
    </SlotErrorBoundary>)}
  </section>;
}

/**
 * Invoke the entry's render function inside its own component so a throw
 * happens in the boundary's subtree. Calling `entry.value(context)` directly
 * in `SlotOutlet`'s render would escape the boundary: the exception would be
 * thrown by the parent that owns it, not by a child.
 */
export function SlotContent<Context>({ render, context }: { render: SlotRender<Context>; context: Context }) {
  return <>{render(context)}</>;
}

export default SlotOutlet;
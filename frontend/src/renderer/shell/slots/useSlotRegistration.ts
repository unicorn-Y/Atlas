import { useCallback, useEffect, useRef, type ReactNode } from 'react';
import type { SlotRegistry } from './ownership';

/** A slot value is a render function so the outlet owns layout and context. */
export type SlotRender<Context> = (context: Context) => ReactNode;

/**
 * Register a render function while a component is mounted.
 *
 * The latest `render` is kept in a ref so an inline arrow does not re-register
 * on every parent render (which would churn the registry and the outlet), but
 * the outlet still calls the current closure. The returned disposer is what
 * `useEffect` runs on unmount, so the owner's seat disappears with it.
 */
export function useSlotRegistration<Context>(
  registry: SlotRegistry<SlotRender<Context>>,
  key: string,
  render: SlotRender<Context>,
  options: { owner: string; order?: number; enabled?: boolean },
): void {
  const { owner, order = 100, enabled = true } = options;
  const latest = useRef(render);
  // Assign during render (not in an effect): a sibling outlet that renders
  // after this component must see the new closure in the same commit.
  latest.current = render;
  const stable = useCallback<SlotRender<Context>>((context) => latest.current(context), []);
  useEffect(() => {
    if (!enabled) return;
    return registry.register(key, stable, { owner, order });
  }, [enabled, key, order, owner, registry, stable]);
}
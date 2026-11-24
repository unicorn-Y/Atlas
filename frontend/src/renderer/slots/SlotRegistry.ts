import { Fragment, createElement, useSyncExternalStore, type ComponentType, type ReactNode } from 'react';

/**
 * Minimal declarative component slots for the Atlas renderer.
 *
 * This mirrors the part of DSH B-F03-RENDER-02 that Atlas was missing: a slot is
 * declared with a kind + lifecycle scope, components register into it, and the
 * application renders the slot instead of hard-coding every extension point.
 *
 * Rules (deterministic, covered by the unit tests):
 * - `single`: first registration wins. A different id is rejected with an error;
 *   the same id may re-register in place so Vite HMR / an extension reload cannot
 *   duplicate the slot.
 * - `list`: every id renders; ordering is `order` ascending, then registration
 *   sequence. Re-registering the same id replaces the entry without moving it.
 * - Declarations outlive registrations; `unregisterScope(scope)` unloads every
 *   registration whose slot was declared in that scope (declarations remain, so
 *   the extension can register again).
 *
 * `renderSlot` is the imperative snapshot form used by the outlet and tests.
 * React components should render `<SlotOutlet name=... />` so registry changes
 * cause a re-render.
 */

export type SlotKind = 'single' | 'list';

export interface SlotOptions {
  kind: SlotKind;
  /** Lifecycle namespace used by unregisterScope. Defaults to "app". */
  scope?: string;
  description?: string;
}

export interface SlotDeclaration {
  kind: SlotKind;
  scope: string;
  description?: string;
}

export interface SlotRegistration {
  /** Stable owner id. Re-registering the same id replaces in place (HMR-safe). */
  id: string;
  component: ComponentType<any>;
  /** Lower values render first in a list slot. Defaults to 0. */
  order?: number;
}

interface StoredSlotRegistration extends SlotRegistration {
  order: number;
  sequence: number;
}

const declarations = new Map<string, SlotDeclaration>();
const registrations = new Map<string, StoredSlotRegistration[]>();
const listeners = new Set<() => void>();
let version = 0;
let nextSequence = 0;

function bump(): void {
  version += 1;
  for (const listener of [...listeners]) listener();
}

function requireDeclaration(name: string): SlotDeclaration {
  const declaration = declarations.get(name);
  if (!declaration) throw new Error(`Unknown slot "${name}"; call declareSlot first`);
  return declaration;
}

function orderedEntries(name: string): StoredSlotRegistration[] {
  const entries = registrations.get(name) ?? [];
  return [...entries].sort((left, right) => left.order - right.order || left.sequence - right.sequence);
}

/** Declare a slot once. Re-declaring the same kind/scope is a no-op; conflicts throw. */
export function declareSlot(name: string, options: SlotOptions): SlotDeclaration {
  if (!name.trim()) throw new Error('Slot name must not be empty');
  const next: SlotDeclaration = { kind: options.kind, scope: options.scope ?? 'app' };
  if (options.description) next.description = options.description;
  const current = declarations.get(name);
  if (current) {
    if (current.kind !== next.kind || current.scope !== next.scope) {
      throw new Error(`Slot "${name}" is already declared as ${current.kind}/${current.scope}, cannot redeclare as ${next.kind}/${next.scope}`);
    }
    return current;
  }
  declarations.set(name, next);
  registrations.set(name, []);
  return next;
}

export function getSlotDeclaration(name: string): SlotDeclaration | undefined {
  return declarations.get(name);
}

export interface SlotSnapshot {
  name: string;
  declaration: SlotDeclaration;
  registrations: ReadonlyArray<Readonly<StoredSlotRegistration>>;
}

export function slotSnapshot(name: string): SlotSnapshot {
  return { name, declaration: requireDeclaration(name), registrations: orderedEntries(name) };
}

export function listSlots(): SlotSnapshot[] {
  return [...declarations.keys()].sort().map((name) => slotSnapshot(name));
}

/** Register a component into a declared slot. Returns a disposer bound to that id. */
export function registerSlot(name: string, registration: SlotRegistration): () => void {
  if (!registration.id.trim()) throw new Error(`Slot "${name}" registration needs a non-empty id`);
  const declaration = requireDeclaration(name);
  const entries = registrations.get(name) ?? [];
  const existingIndex = entries.findIndex((entry) => entry.id === registration.id);
  const order = registration.order ?? 0;

  if (declaration.kind === 'single') {
    const occupant = entries[0];
    if (occupant && occupant.id !== registration.id) {
      throw new Error(`Slot "${name}" is single and already occupied by "${occupant.id}"; unregister it first`);
    }
    const sequence = occupant?.sequence ?? nextSequence++;
    registrations.set(name, [{ ...registration, order, sequence }]);
  } else {
    const sequence = existingIndex >= 0 ? entries[existingIndex].sequence : nextSequence++;
    const stored: StoredSlotRegistration = { ...registration, order, sequence };
    if (existingIndex >= 0) entries[existingIndex] = stored;
    else entries.push(stored);
    registrations.set(name, [...entries]);
  }

  bump();
  return () => {
    unregisterSlot(name, registration.id);
  };
}

/** Remove one registration. Unknown slots/ids return false so disposers stay idempotent. */
export function unregisterSlot(name: string, id: string): boolean {
  const entries = registrations.get(name);
  if (!entries) return false;
  const remaining = entries.filter((entry) => entry.id !== id);
  if (remaining.length === entries.length) return false;
  registrations.set(name, remaining);
  bump();
  return true;
}

/** Cascade-unload every registration whose slot was declared in `scope`. */
export function unregisterScope(scope: string): number {
  let removed = 0;
  for (const [name, declaration] of declarations) {
    if (declaration.scope !== scope) continue;
    const entries = registrations.get(name) ?? [];
    if (!entries.length) continue;
    removed += entries.length;
    registrations.set(name, []);
  }
  if (removed) bump();
  return removed;
}

/**
 * Imperative render of the current registration snapshot.
 * Throws for an undeclared slot (typo must fail loudly), returns null when empty.
 */
export function renderSlot(name: string, props: Record<string, unknown> = {}): ReactNode {
  const declaration = requireDeclaration(name);
  const entries = orderedEntries(name);
  if (!entries.length) return null;
  if (declaration.kind === 'single') {
    return createElement(entries[0].component, { ...props, key: entries[0].id });
  }
  return createElement(Fragment, null, entries.map((entry) => createElement(entry.component, { ...props, key: entry.id })));
}

export function subscribeSlots(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function slotsVersion(): number {
  return version;
}

/** Re-renders the caller whenever any slot registration changes. */
export function useSlotsVersion(): number {
  return useSyncExternalStore(subscribeSlots, slotsVersion, slotsVersion);
}

/** Convenience facade for callers that prefer a named service over free functions. */
export const SlotRegistry = {
  declare: declareSlot,
  register: registerSlot,
  unregister: unregisterSlot,
  unregisterScope,
  render: renderSlot,
  snapshot: slotSnapshot,
  list: listSlots,
  subscribe: subscribeSlots,
} as const;
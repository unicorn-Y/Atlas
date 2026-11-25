import { isImeComposing } from './inputModality';

/** Shared priority order for Escape handlers in one renderer window. */
export const ESCAPE_PRIORITY = { narrowOverlay: 10, layoutEdit: 20, zoneEditor: 30, overlay: 40, drag: 50 } as const;
export type EscapePriority = typeof ESCAPE_PRIORITY[keyof typeof ESCAPE_PRIORITY];
export type EscapeHandler = (event: KeyboardEvent) => void;
type EscapeLayer = { priority: EscapePriority; order: number; callback?: EscapeHandler };
type ActiveEscapeLayer = { id: string; layer: EscapeLayer };
const layers = new Map<string, EscapeLayer>();
let order = 0;
let registeredHandlerCount = 0;
let dispatcherInstalled = false;

function topLayer(): ActiveEscapeLayer | undefined {
  let top: ActiveEscapeLayer | undefined;
  for (const [id, layer] of layers) {
    if (!top || layer.priority > top.layer.priority || (layer.priority === top.layer.priority && layer.order > top.layer.order)) top = { id, layer };
  }
  return top;
}

function dispatchEscape(event: KeyboardEvent): void {
  dispatchEscapeLayer(event);
}

/** Dispatch an Escape to the active registered callback, when an earlier layer needs to delegate. */
export function dispatchEscapeLayer(event: KeyboardEvent): boolean {
  if (event.key !== 'Escape' || isImeComposing(event) || event.defaultPrevented) return false;
  const top = topLayer();
  if (!top?.layer.callback) return false;
  event.preventDefault();
  top.layer.callback(event);
  return true;
}

function ensureDispatcher(): void {
  if (dispatcherInstalled || typeof window === 'undefined') return;
  window.addEventListener('keydown', dispatchEscape);
  dispatcherInstalled = true;
}

function removeDispatcherIfUnused(): void {
  if (!dispatcherInstalled || registeredHandlerCount) return;
  window.removeEventListener('keydown', dispatchEscape);
  dispatcherInstalled = false;
}

/** Register an active Escape consumer. Cleanup is safe to call more than once. */
export function pushEscapeLayer(id: string, priority: EscapePriority, callback?: EscapeHandler): () => void {
  const entry = { priority, order: ++order, callback };
  layers.set(id, entry);
  return () => { if (layers.get(id) === entry) layers.delete(id); };
}

/** True only for the most recently registered layer at the highest priority. */
export function isTopEscapeLayer(priority: EscapePriority, id?: string): boolean {
  const top = topLayer();
  if (top?.layer.priority !== priority) return false;
  return id === undefined || top.id === id;
}

export function hasActiveEscapeLayer(): boolean { return layers.size > 0; }

/** Register a global Escape consumer; only the top layer receives the event. */
export function registerEscapeHandler(id: string, priority: EscapePriority, callback: EscapeHandler): () => void {
  const remove = pushEscapeLayer(id, priority, callback);
  registeredHandlerCount += 1;
  ensureDispatcher();
  let active = true;
  return () => {
    if (!active) return;
    active = false;
    registeredHandlerCount -= 1;
    remove();
    removeDispatcherIfUnused();
  };
}

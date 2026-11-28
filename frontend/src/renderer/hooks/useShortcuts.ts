import { localizeTable } from '../services/i18n';
import { useEffect, useRef } from 'react';
import { comboFromEvent, shortcutSignature } from '../services/shortcuts';

/**
 * Registrable global shortcuts.
 *
 * `services/shortcuts.ts` holds the user-facing defaults and rebinding storage.
 * This module adds the missing half: a registry components can register and
 * unregister against, plus the editor-safety rule.
 *
 * Editor safety: while an input, textarea, select, contenteditable or a
 * `role="textbox"` element (or a descendant of one) has focus, a global
 * binding without Ctrl/Cmd is skipped. Ctrl/Cmd combinations stay live, so
 * Ctrl+B / Ctrl+L keep working from the composer. A binding that genuinely
 * wants a bare key inside an editor opts in with `allowInEditable`.
 *
 * Conflicts: the first registration for a combo wins; a later registration for
 * the same signature is rejected (its disposer is a no-op) and reported in
 * `conflicts()`. Hooks re-registering their own id replace the previous one,
 * which keeps React StrictMode/effect churn from being a conflict.
 */

export type ShortcutHandler = (event: KeyboardEvent) => void;

export interface ShortcutBinding {
  id: string;
  combo: string | readonly string[];
  handler: ShortcutHandler;
  description?: string;
  /** Fire even when a text field has focus and the combo has no Ctrl/Cmd. */
  allowInEditable?: boolean;
}

export interface ShortcutConflict {
  id: string;
  combo: string;
  existingId: string;
}

export interface ShortcutRegistration {
  id: string;
  /** Always safe to call; a rejected registration disposes nothing. */
  dispose: () => void;
  /** Set when the registration lost a conflict and was not installed. */
  conflict: ShortcutConflict | null;
}

export interface ShortcutView {
  id: string;
  combo: string[];
  description?: string;
  allowInEditable: boolean;
}

export interface ShortcutRegistry {
  readonly size: number;
  register: (binding: ShortcutBinding) => ShortcutRegistration;
  unregister: (id: string) => boolean;
  bindings: () => ShortcutView[];
  conflicts: () => ShortcutConflict[];
  /** The binding a keydown would invoke, or null when skipped. */
  resolve: (event: KeyboardEvent, target?: unknown) => ShortcutBinding | null;
  /** Invoke the matching binding; true when a handler ran. */
  handle: (event: KeyboardEvent, target?: unknown) => boolean;
  clear: () => void;
}

function combosOf(binding: ShortcutBinding): string[] {
  return typeof binding.combo === 'string' ? [binding.combo] : [...binding.combo];
}

function signaturesOf(binding: ShortcutBinding): string[] {
  return [...new Set(combosOf(binding).map((combo) => shortcutSignature(combo)).filter(Boolean))];
}

/** True when typing in `target` should suppress bare global keys. */
export function isEditableTarget(target: unknown): boolean {
  if (!target || typeof target !== 'object') return false;
  const element = target as {
    tagName?: string;
    isContentEditable?: boolean;
    getAttribute?: (name: string) => string | null;
    closest?: (selector: string) => unknown;
  };
  const tag = (element.tagName ?? '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return true;
  if (element.isContentEditable) return true;
  if (element.getAttribute?.('role') === 'textbox' || element.getAttribute?.('role') === 'combobox') return true;
  if (typeof element.closest === 'function') {
    try {
      return Boolean(element.closest('input, textarea, select, [contenteditable="true"], [role="textbox"], [role="combobox"]'));
    } catch {
      return false;
    }
  }
  return false;
}

/** Ctrl on Windows/Linux or Cmd on macOS; the same physical chord. */
function hasCommandModifier(event: KeyboardEvent): boolean {
  return Boolean(event.ctrlKey || event.metaKey);
}

export function createShortcutRegistry(): ShortcutRegistry {
  const installed = new Map<string, ShortcutBinding>();
  const bySignature = new Map<string, string>();
  const conflictLog: ShortcutConflict[] = [];

  const detach = (id: string): void => {
    const binding = installed.get(id);
    if (!binding) return;
    installed.delete(id);
    for (const signature of signaturesOf(binding)) {
      if (bySignature.get(signature) === id) bySignature.delete(signature);
    }
  };

  const register = (binding: ShortcutBinding): ShortcutRegistration => {
    if (!binding.id || typeof binding.handler !== 'function') {
      throw new Error('shortcut binding needs an id and a handler');
    }
    if (installed.has(binding.id)) detach(binding.id);
    const signatures = signaturesOf(binding);
    for (const signature of signatures) {
      const owner = bySignature.get(signature);
      if (owner !== undefined) {
        const conflict: ShortcutConflict = {
          id: binding.id, combo: signature, existingId: owner,
        };
        conflictLog.push(conflict);
        return { id: binding.id, conflict, dispose: () => undefined };
      }
    }
    installed.set(binding.id, binding);
    for (const signature of signatures) bySignature.set(signature, binding.id);
    let disposed = false;
    return {
      id: binding.id,
      conflict: null,
      dispose: () => {
        if (disposed) return;
        disposed = true;
        detach(binding.id);
      },
    };
  };

  const find = (event: KeyboardEvent, target: unknown): ShortcutBinding | null => {
    if (event.defaultPrevented) return null;
    const signature = shortcutSignature(comboFromEvent(event));
    if (!signature) return null;
    const owner = bySignature.get(signature);
    if (!owner) return null;
    const binding = installed.get(owner);
    if (!binding) return null;
    if (isEditableTarget(target) && !hasCommandModifier(event) && !binding.allowInEditable) return null;
    return binding;
  };

  return {
    get size() { return installed.size; },
    register,
    unregister: (id: string) => {
      const existed = installed.has(id);
      detach(id);
      return existed;
    },
    bindings: () => [...installed.values()].map((binding) => ({
      id: binding.id,
      combo: combosOf(binding),
      description: binding.description,
      allowInEditable: Boolean(binding.allowInEditable),
    })),
    conflicts: () => [...conflictLog],
    resolve: (event, target) => find(event, target),
    handle: (event, target) => {
      const binding = find(event, target);
      if (!binding) return false;
      binding.handler(event);
      return true;
    },
    clear: () => {
      installed.clear();
      bySignature.clear();
      conflictLog.length = 0;
    },
  };
}

/** The registry the app mounts once; tests build isolated ones. */
export const globalShortcutRegistry = createShortcutRegistry();

interface ShortcutTarget {
  addEventListener: (type: string, listener: (event: KeyboardEvent) => void) => void;
  removeEventListener: (type: string, listener: (event: KeyboardEvent) => void) => void;
}

/** Attach the keydown dispatcher; returns the disposer. */
export function installShortcutListener(
  registry: ShortcutRegistry,
  target: ShortcutTarget = window as unknown as ShortcutTarget,
): () => void {
  const listener = (event: KeyboardEvent): void => {
    const handled = registry.handle(event, event.target);
    if (handled) event.preventDefault();
  };
  target.addEventListener('keydown', listener);
  return () => target.removeEventListener('keydown', listener);
}

/** The bindings this wave wires; ids are namespaced so callers can route them. */
export const ATLAS_SHORTCUT_ACTIONS = localizeTable([
  { id: 'terminal.toggle', combo: ['Ctrl+`'], description: '打开/关闭终端面板' },
  { id: 'terminal.new-tab', combo: ['Ctrl+Shift+T'], description: '新建终端标签' },
  { id: 'terminal.close-tab', combo: ['Ctrl+Shift+X'], description: '关闭当前终端标签' },
  { id: 'sidebar.toggle', combo: ['Ctrl+B'], description: '折叠/展开侧栏' },
  { id: 'composer.focus', combo: ['Ctrl+L'], description: '聚焦输入框' },
] as const);

export type AtlasShortcutId = (typeof ATLAS_SHORTCUT_ACTIONS)[number]['id'];

export function atlasShortcut(id: AtlasShortcutId): { id: AtlasShortcutId; combo: string[] } {
  const found = ATLAS_SHORTCUT_ACTIONS.find((item) => item.id === id);
  if (!found) throw new Error(`unknown atlas shortcut: ${id}`);
  return { id, combo: [...found.combo] };
}

/**
 * Register a set of bindings for the lifetime of the calling component.
 * Handlers are read through a ref, so an inline closure does not re-register
 * (which would churn the registry on every render).
 */
export function useShortcuts(
  bindings: ShortcutBinding | readonly ShortcutBinding[],
  options: { enabled?: boolean; registry?: ShortcutRegistry } = {},
): ShortcutRegistry {
  const registry = options.registry ?? globalShortcutRegistry;
  const enabled = options.enabled ?? true;
  const list = Array.isArray(bindings) ? [...bindings] : [bindings as ShortcutBinding];
  const handlers = useRef(new Map<string, ShortcutHandler>());
  handlers.current = new Map(list.map((binding) => [binding.id, binding.handler]));
  const key = list.map((binding) => `${binding.id}\u0000${combosOf(binding).join(',')}\u0000${Boolean(binding.allowInEditable)}`).join('\u0001');

  useEffect(() => {
    if (!enabled) return;
    const disposers = list.map((binding) => registry.register({
      id: binding.id,
      combo: binding.combo,
      description: binding.description,
      allowInEditable: binding.allowInEditable,
      handler: (event: KeyboardEvent) => handlers.current.get(binding.id)?.(event),
    }).dispose);
    return () => {
      for (const dispose of disposers) dispose();
    };
    // `key` captures id/combo identity; handler bodies live in the ref.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [registry, enabled, key]);

  return registry;
}

/** Register bindings and install the window dispatcher, for the app shell. */
export function useGlobalShortcuts(
  bindings: ShortcutBinding | readonly ShortcutBinding[],
  options: { enabled?: boolean; registry?: ShortcutRegistry; target?: ShortcutTarget } = {},
): ShortcutRegistry {
  const registry = useShortcuts(bindings, options);
  const enabled = options.enabled ?? true;
  const target = options.target;
  useEffect(() => {
    if (!enabled) return;
    const resolved = target ?? (typeof window === 'undefined' ? null : (window as unknown as ShortcutTarget));
    if (!resolved) return;
    return installShortcutListener(registry, resolved);
  }, [registry, enabled, target]);
  return registry;
}
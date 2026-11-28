import { t } from '../services/i18n';
import {
  comboFromEvent,
  findDuplicateBinding,
  findShortcutConflict,
  SHORTCUTS,
  shortcutRejection,
  shortcutSignature,
  type ShortcutAction,
  type ShortcutBindings,
} from '../services/shortcuts';

/**
 * Pure keyboard-capture reducer for the shortcut reference recorder.
 *
 * The inline recorder used to implement this as a long `if` ladder inside the
 * click handler. Extracting it keeps the three recording outcomes explicit
 * (capture / cancel / clear), makes the "system reserved" and "already used by
 * another action" rejections testable without React, and guarantees the
 * recorder never inserts an invalid accelerator into the binding map.
 */

export type ShortcutCaptureTarget = {
  /** Action whose row is recording. */
  readonly action: ShortcutAction;
  /** null = "add another combo" row; otherwise the index being replaced. */
  readonly bindingIndex: number | null;
};

export type ShortcutEdit =
  | { readonly kind: 'set'; readonly action: ShortcutAction; readonly bindings: string[] }
  | { readonly kind: 'delete'; readonly action: ShortcutAction };

export type ShortcutCapture =
  /** A modifier-only press or IME composition: keep waiting for a real key. */
  | { readonly kind: 'ignored' }
  /** Escape: leave the row as it was. */
  | { readonly kind: 'cancel' }
  /** Backspace/Delete on an existing combo: remove it. */
  | { readonly kind: 'cleared'; readonly bindings: ShortcutBindings; readonly edit: ShortcutEdit; readonly message: string }
  /** The same combo is already on the edited row: no write, close the recorder. */
  | { readonly kind: 'unchanged' }
  | { readonly kind: 'rejected'; readonly message: string }
  | { readonly kind: 'transfer'; readonly combo: string; readonly target: ShortcutCaptureTarget; readonly from: ShortcutAction }
  | { readonly kind: 'accepted'; readonly combo: string; readonly bindings: ShortcutBindings; readonly edit: ShortcutEdit };

/** Transfer a chord only after the user confirms the conflict prompt. */
export function transferShortcutBinding(
  target: ShortcutCaptureTarget, combo: string, from: ShortcutAction, bindings: ShortcutBindings,
): ShortcutBindings {
  const signature = shortcutSignature(combo);
  const next = { ...bindings };
  next[from] = bindings[from].filter((candidate) => shortcutSignature(candidate) !== signature);
  const own = [...bindings[target.action]];
  if (target.bindingIndex === null) own.push(combo);
  else own[target.bindingIndex] = combo;
  next[target.action] = own;
  return next;
}

export function shortcutActionLabel(action: ShortcutAction): string {
  return SHORTCUTS.find((item) => item.action === action)?.label ?? action;
}

/** OS-level chords the recorder must reject even though they parse. */
const SYSTEM_RESERVED_COMBOS = new Set([
  'ALT+F4',
  'CTRL+ALT+DELETE',
  'CTRL+SHIFT+ESCAPE',
  'SUPER+L',
  'SUPER+TAB',
  'SUPER+D',
  'SUPER+E',
].map((combo) => shortcutSignature(combo)));

/** True for chords the operating system owns (window close, lock, task switch). */
export function isSystemReservedCombo(combo: string): boolean {
  return SYSTEM_RESERVED_COMBOS.has(shortcutSignature(combo));
}

function isPlainClearKey(event: KeyboardEvent): boolean {
  if (event.key !== 'Backspace' && event.key !== 'Delete') return false;
  return !event.ctrlKey && !event.metaKey && !event.altKey && !event.shiftKey;
}

/**
 * Reduce one keydown from a focused recorder into a decision.
 *
 * Order matters: cancel and clear always work, an in-flight IME composition is
 * ignored, then the candidate combo is checked against itself, other actions,
 * OS-reserved chords and the global-shortcut grammar. Only an accepted capture
 * produces bindings the caller may persist.
 */
export function captureShortcut(
  event: KeyboardEvent,
  target: ShortcutCaptureTarget,
  bindings: ShortcutBindings,
): ShortcutCapture {
  if (event.key === 'Escape') return { kind: 'cancel' };

  if (isPlainClearKey(event)) {
    if (target.bindingIndex === null) {
      return { kind: 'rejected', message: t("请在已有按键上按 Backspace 或 Delete 清除该绑定") };
    }
    const current = [...bindings[target.action]];
    current.splice(target.bindingIndex, 1);
    return {
      kind: 'cleared',
      bindings: { ...bindings, [target.action]: current },
      edit: current.length
        ? { kind: 'set', action: target.action, bindings: current }
        : { kind: 'delete', action: target.action },
      message: current.length ? t("已清除这组按键") : t("已清除最后一组按键，这个操作现在没有快捷键"),
    };
  }

  const combo = comboFromEvent(event);
  if (!combo) return { kind: 'ignored' };

  const signature = combo.toUpperCase();
  const current = bindings[target.action];
  if (target.bindingIndex !== null && current[target.bindingIndex]?.toUpperCase() === signature) {
    return { kind: 'unchanged' };
  }
  if (findDuplicateBinding(target.action, combo, bindings)) {
    return { kind: 'rejected', message: t(`「${shortcutActionLabel(target.action)}」已经有 ${combo}`) };
  }
  if (isSystemReservedCombo(combo)) {
    return { kind: 'rejected', message: t(`${combo} 是系统保留快捷键，无法分配给 Atlas`) };
  }
  const rejection = shortcutRejection(combo);
  if (rejection) return { kind: 'rejected', message: rejection };
  const conflicting = findShortcutConflict(target.action, combo, bindings);
  if (conflicting) return { kind: 'transfer', combo, target, from: conflicting };

  const next = [...current];
  if (target.bindingIndex === null) next.push(combo);
  else next[target.bindingIndex] = combo;
  return {
    kind: 'accepted',
    combo,
    bindings: { ...bindings, [target.action]: next },
    edit: { kind: 'set', action: target.action, bindings: next },
  };
}

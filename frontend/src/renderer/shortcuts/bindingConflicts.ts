import {
  bindingsForAction,
  SHORTCUTS,
  shortcutSignature,
  type ShortcutAction,
  type ShortcutBindings,
} from '../services/shortcuts';
import { isSystemReservedCombo, shortcutActionLabel } from './shortcutRecording';

/**
 * Binding-map audit used by the shortcut reference to show inline conflict
 * badges and a footer summary.
 *
 * Two classes of problem are surfaced:
 *  - `duplicate`: two actions own the same chord. `matchShortcut` dispatches
 *    the first action in catalog order, so the other row is dead — users must
 *    see which rows collide.
 *  - `reserved`: the chord belongs to the OS (Alt+F4, Super+L, ...). It may
 *    still parse, but it can never reach Atlas while the OS owns it.
 */

export type BindingIssue =
  | { readonly kind: 'duplicate'; readonly combo: string; readonly conflictsWith: ShortcutAction }
  | { readonly kind: 'reserved'; readonly combo: string };

export type BindingConflict = {
  readonly action: ShortcutAction;
  readonly issue: BindingIssue;
};

/** Every chord of the action that collides with another action or the OS. */
export function bindingIssues(action: ShortcutAction, bindings: ShortcutBindings): BindingIssue[] {
  const own = bindingsForAction(bindings[action]);
  if (own.length === 0) return [];
  const issues: BindingIssue[] = [];
  for (const combo of own) {
    const signature = shortcutSignature(combo);
    if (!signature) continue;
    if (isSystemReservedCombo(combo)) {
      issues.push({ kind: 'reserved', combo });
      continue;
    }
    const owner = SHORTCUTS.find((item) => item.action !== action
      && bindingsForAction(bindings[item.action]).some((candidate) => shortcutSignature(candidate) === signature));
    if (owner) issues.push({ kind: 'duplicate', combo, conflictsWith: owner.action });
  }
  return issues;
}

/** First issue for one action (used for the row badge). */
export function findBindingIssue(action: ShortcutAction, bindings: ShortcutBindings): BindingIssue | null {
  return bindingIssues(action, bindings)[0] ?? null;
}

/** All conflicting rows, one entry per action with any issue. */
export function collectBindingConflicts(bindings: ShortcutBindings): BindingConflict[] {
  const conflicts: BindingConflict[] = [];
  for (const item of SHORTCUTS) {
    const issues = bindingIssues(item.action, bindings);
    if (issues.length > 0) conflicts.push({ action: item.action, issue: issues[0] });
  }
  return conflicts;
}

/** Human-readable badge/tooltip text for a row issue. */
export function describeBindingIssue(issue: BindingIssue): string {
  return issue.kind === 'duplicate'
    ? `${issue.combo} 与「${shortcutActionLabel(issue.conflictsWith)}」重复，快捷键会派发给前者`
    : `${issue.combo} 是系统保留快捷键，Atlas 无法接收`;
}
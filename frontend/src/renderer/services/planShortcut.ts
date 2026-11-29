/**
 * `/plan` shortcut semantics used by the composer and the App command table:
 * - empty argument toggles Plan Mode for the next run;
 * - text after `/plan` switches the next run to Plan Mode (compare-and-set, so
 *   an already-plan mode is not rewritten) and submits that text;
 * - attachments own their own draft lifecycle, so the shortcut refuses them
 *   instead of silently dropping or re-sending them.
 */
export type PlanShortcutDecision =
  | { kind: 'toggle' }
  | { kind: 'submit'; text: string }
  | { kind: 'reject-attachments' };

export function resolvePlanShortcut(
  argument: string,
  context: { attachments?: number; files?: number } = {},
): PlanShortcutDecision {
  const text = argument.trim();
  if (!text) return { kind: 'toggle' };
  if ((context.attachments ?? 0) > 0 || (context.files ?? 0) > 0) return { kind: 'reject-attachments' };
  return { kind: 'submit', text };
}

/** Compare-and-set: null means the stored mode already matches and must not be written again. */
export function planModePatch(current: 'act' | 'plan', requested: 'plan' = 'plan'): 'plan' | null {
  return current === requested ? null : requested;
}

export function togglePlanMode(current: 'act' | 'plan'): 'act' | 'plan' {
  return current === 'plan' ? 'act' : 'plan';
}

/** Recognize the exact `/plan` / `/plan <text>` shortcut when the picker is dismissed. */
export function planShortcutArgument(value: string): string | null {
  const match = /^\s*\/plan(?:\s+([\s\S]*))?\s*$/.exec(value);
  return match ? (match[1] ?? '').trim() : null;
}

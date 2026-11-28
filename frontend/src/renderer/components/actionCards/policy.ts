import { t } from '../../services/i18n';
/**
 * Host-owned whitelist for action card execution.
 *
 * A card is untrusted display data: it may declare any `action` and `verb`.
 * Without a policy entry for that action, no control can dispatch, and an
 * undeclared verb/payload is rejected before the host callback runs. The same
 * validator is used by the component and is safe to reuse in a host adapter.
 */
import type { ActionCardFields, ActionCardProposal } from './contracts.js';

export type ActionCardFieldType = 'string' | 'number' | 'boolean';

export interface ActionCardFieldRule {
  readonly type: ActionCardFieldType;
  readonly required?: boolean;
  readonly allowedValues?: readonly (string | number | boolean)[];
  readonly maxLength?: number;
  readonly minimum?: number;
  readonly maximum?: number;
}

export interface ActionCardActionPolicy {
  /** Explicit verbs the host agrees to run for this action id. */
  readonly verbs: readonly string[];
  /** Verbs that need a second visible confirmation before dispatch. */
  readonly confirm?: readonly string[];
  /** Payload schema. Keys not declared here are rejected. */
  readonly fields?: Readonly<Record<string, ActionCardFieldRule>>;
}

export interface ActionCardPolicy {
  /** Action-kind whitelist; ids absent from this map are never executable. */
  readonly actions: Readonly<Record<string, ActionCardActionPolicy>>;
}

export interface ActionCardCheck {
  readonly ok: boolean;
  readonly reason?: string;
}

const ALLOWED: ActionCardCheck = { ok: true };
const MAX_PAYLOAD_KEYS = 32;

export function policyForAction(policy: ActionCardPolicy | undefined, action: string): ActionCardActionPolicy | undefined {
  if (!policy || !Object.prototype.hasOwnProperty.call(policy.actions, action)) return undefined;
  return policy.actions[action];
}

/** A card can only dispatch verbs its action kind declared and the host allows. */
export function checkActionVerb(policy: ActionCardPolicy | undefined, card: ActionCardProposal, verb: string): ActionCardCheck {
  if (!policy) return { ok: false, reason: '此卡片尚未配置受信任的动作策略。' };
  const action = policyForAction(policy, card.action);
  if (!action) return { ok: false, reason: '此卡片声明的动作不在受信任列表中。' };
  if (!action.verbs.includes(verb)) return { ok: false, reason: `未授权的操作：${verb}。` };
  if (!card.actions.some(candidate => candidate.verb === verb)) return { ok: false, reason: `此卡片未声明操作：${verb}。` };
  return ALLOWED;
}

/** Reject undeclared keys, wrong types, missing required fields and out-of-range values. */
export function checkActionPayload(
  policy: ActionCardPolicy | undefined,
  card: ActionCardProposal,
  verb: string,
  payload: ActionCardFields | undefined,
): ActionCardCheck {
  const verbCheck = checkActionVerb(policy, card, verb);
  if (!verbCheck.ok) return verbCheck;
  const action = policyForAction(policy, card.action);
  const fields = action?.fields;
  if (!fields) {
    return payload && Object.keys(payload).length > 0
      ? { ok: false, reason: '此操作不接受参数。' }
      : ALLOWED;
  }
  const supplied = payload ?? {};
  const keys = Object.keys(supplied);
  if (keys.length > MAX_PAYLOAD_KEYS) return { ok: false, reason: '参数数量超出限制。' };
  for (const key of keys) {
    if (!Object.prototype.hasOwnProperty.call(fields, key)) return { ok: false, reason: `未声明的参数：${key}。` };
  }
  for (const [name, rule] of Object.entries(fields)) {
    const value = supplied[name];
    const missing = value === undefined;
    if (missing) {
      if (rule.required) return { ok: false, reason: `缺少必填参数：${name}。` };
      continue;
    }
    const invalid = validateValue(rule, value);
    if (invalid) return { ok: false, reason: `参数 ${name} ${invalid}` };
  }
  return ALLOWED;
}

export function actionNeedsConfirmation(policy: ActionCardPolicy | undefined, card: ActionCardProposal, verb: string): boolean {
  const action = policyForAction(policy, card.action);
  return action?.confirm?.includes(verb) === true;
}

function validateValue(rule: ActionCardFieldRule, value: unknown): string | undefined {
  if (rule.type === 'string') {
    if (typeof value !== 'string') return t("必须是字符串。");
    if (rule.required && value.trim() === '') return t("不能为空。");
    if (rule.maxLength !== undefined && value.length > rule.maxLength) return t(`超过 ${rule.maxLength} 字符上限。`);
  } else if (rule.type === 'number') {
    if (typeof value !== 'number' || !Number.isFinite(value)) return t("必须是有限数字。");
    if (rule.minimum !== undefined && value < rule.minimum) return t(`不得小于 ${rule.minimum}。`);
    if (rule.maximum !== undefined && value > rule.maximum) return t(`不得大于 ${rule.maximum}。`);
  } else if (typeof value !== 'boolean') {
    return t("必须是布尔值。");
  }
  if (rule.allowedValues !== undefined && !rule.allowedValues.includes(value as string | number | boolean)) {
    return t("不在允许的取值范围内。");
  }
  return undefined;
}
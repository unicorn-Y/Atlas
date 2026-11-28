import { t } from '../../services/i18n';
import { useEffect, useRef, useState } from 'react';
import type { ActionCardAction, ActionCardDispatch, ActionCardFields, ActionCardProposal } from './contracts.js';
import type { ActionCardPolicy } from './policy.js';
import { actionNeedsConfirmation, checkActionPayload, checkActionVerb } from './policy.js';

/**
 * Author-visible card whose controls dispatch only through a host whitelist.
 *
 * Safety contract:
 *  - no policy/dispatcher means every control is inert with an accessible reason;
 *  - the card's `action` id must exist in the policy, and each verb in that
 *    action policy; payload keys/types are schema-checked before dispatch;
 *  - actions marked for confirmation require a second visible click;
 *  - a verb is dispatched at most once per mounted card, including double
 *    clicks, retries after failure, and resolves after unmount.
 */
export function ActionCard({ card, dispatch, policy }: {
  card: ActionCardProposal;
  dispatch?: ActionCardDispatch;
  policy?: ActionCardPolicy;
}) {
  const [busyVerb, setBusyVerb] = useState<string>();
  const [confirmVerb, setConfirmVerb] = useState<string>();
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const attempted = useRef<Set<string>>(new Set());
  const generation = useRef(0);

  useEffect(() => {
    generation.current += 1;
    attempted.current = new Set();
    setBusyVerb(undefined);
    setConfirmVerb(undefined);
    setMessage('');
    setError('');
    return () => { generation.current += 1; };
  }, [card.cardId]);

  const execute = async (action: ActionCardAction): Promise<void> => {
    if (!dispatch || busyVerb !== undefined || attempted.current.has(action.verb)) return;
    const verbCheck = checkActionVerb(policy, card, action.verb);
    const payloadCheck = checkActionPayload(policy, card, action.verb, action.payload);
    if (!verbCheck.ok || !payloadCheck.ok) {
      setError(verbCheck.reason ?? payloadCheck.reason ?? t("操作未通过安全校验。"));
      return;
    }
    attempted.current.add(action.verb);
    setConfirmVerb(undefined);
    setBusyVerb(action.verb);
    setMessage(t("正在执行…"));
    setError('');
    const run = generation.current;
    try {
      const payload: ActionCardFields | undefined = action.payload;
      await dispatch({ cardId: card.cardId, action: card.action, verb: action.verb, ...(payload ? { payload } : {}) });
      if (run !== generation.current) return;
      setMessage(t("操作已提交"));
    } catch (cause) {
      if (run !== generation.current) return;
      setError(cause instanceof Error ? cause.message : t("操作未能提交"));
      setMessage('');
    } finally {
      if (run === generation.current) setBusyVerb(undefined);
    }
  };

  const activate = (action: ActionCardAction): void => {
    if (busyVerb !== undefined || attempted.current.has(action.verb)) return;
    if (actionNeedsConfirmation(policy, card, action.verb)) {
      setError('');
      setConfirmVerb(action.verb);
      return;
    }
    void execute(action);
  };

  const confirmedAction = confirmVerb === undefined ? undefined : card.actions.find(action => action.verb === confirmVerb);

  return <section aria-labelledby={`action-card-${card.cardId}-title`} className="my-3 overflow-hidden rounded-xl border border-line bg-panel" data-action-card={card.action}>
    <header className="border-b border-line px-3.5 py-2.5">
      <h3 id={`action-card-${card.cardId}-title`} className="m-0 text-[13px] font-semibold text-fg">{card.title}</h3>
      <p className="mb-0 mt-1 text-[12px] text-fg-2">{card.brief}</p>
    </header>
    {Object.keys(card.details).length > 0 && <dl className="m-0 grid gap-1.5 px-3.5 py-3 text-[12px]">
      {Object.entries(card.details).slice(0, 16).map(([key, value]) => <div key={key} className="grid grid-cols-[minmax(5rem,0.35fr)_1fr] gap-2">
        <dt className="text-fg-3">{key.slice(0, 80)}</dt><dd className="m-0 break-words text-fg-2">{displayValue(value)}</dd>
      </div>)}
    </dl>}
    <div className="flex flex-wrap items-center gap-2 border-t border-line px-3.5 py-2.5">
      {card.phase && <span className="mr-auto text-[11px] text-fg-3">{card.phase}</span>}
      {card.actions.map(action => {
        const verbCheck = checkActionVerb(policy, card, action.verb);
        const payloadCheck = checkActionPayload(policy, card, action.verb, action.payload);
        const attemptedAlready = attempted.current.has(action.verb);
        const reason = disabledReason(card, action, {
          hasDispatch: dispatch !== undefined,
          verbReason: verbCheck.reason,
          payloadReason: payloadCheck.reason,
        });
        const disabled = reason !== undefined || busyVerb !== undefined || attemptedAlready;
        const label = busyVerb === action.verb ? t("处理中…") : attemptedAlready ? t("已执行") : action.label;
        return <span key={action.verb} className="inline-flex" title={disabled && reason ? reason : undefined}>
          <button type="button" disabled={disabled} aria-describedby={disabled && reason ? `action-card-${card.cardId}-${action.verb}-reason` : undefined}
            className="rounded-lg border border-line bg-surface px-3 py-1.5 text-[12px] text-fg hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:cursor-not-allowed disabled:opacity-50"
            onClick={() => activate(action)}>{label}</button>
          {disabled && reason && <span className="sr-only" id={`action-card-${card.cardId}-${action.verb}-reason`}>{reason}</span>}
        </span>;
      })}
    </div>
    {confirmedAction && <div role="group" aria-label={t("确认执行操作")} className="grid gap-2 border-t border-warn bg-warn-soft px-3.5 py-2.5">
      <p className="m-0 text-[12px] text-fg">{t(`确认执行“${confirmedAction.label}”？此操作只提交一次。`)}</p>
      <div className="flex flex-wrap gap-2">
        <button type="button" disabled={busyVerb !== undefined} onClick={() => void execute(confirmedAction)}
          className="rounded-lg bg-brand px-3 py-1.5 text-[12px] font-medium text-on-primary hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-50">{t("确认执行")}</button>
        <button type="button" disabled={busyVerb !== undefined} onClick={() => setConfirmVerb(undefined)}
          className="rounded-lg border border-line px-3 py-1.5 text-[12px] text-fg hover:bg-hover">{t("取消")}</button>
      </div>
    </div>}
    {error && <p role="alert" className="m-0 border-t border-line px-3.5 py-2 text-[12px] text-danger">{t(`执行失败：${error}`)}</p>}
    <span className={error ? 'sr-only' : 'px-3.5 pb-2 text-[11px] text-fg-3'} role="status" aria-live="polite">{message}</span>
  </section>;
}

function disabledReason(card: ActionCardProposal, action: ActionCardAction, checks: {
  hasDispatch: boolean;
  verbReason?: string;
  payloadReason?: string;
}): string | undefined {
  if (card.disabledReason) return card.disabledReason;
  if (action.disabled === true) return action.unavailableReason ?? `${action.label} 当前不可用。`;
  if (!checks.hasDispatch) return t("此卡片尚未连接到可用操作。");
  if (checks.verbReason) return checks.verbReason;
  if (checks.payloadReason) return checks.payloadReason;
  return action.unavailableReason;
}

function displayValue(value: unknown): string {
  if (typeof value === 'string') return value.slice(0, 1000);
  if (value === null || typeof value === 'number' || typeof value === 'boolean') return String(value);
  try { return JSON.stringify(value).slice(0, 1000); } catch { return t("[无法显示]"); }
}
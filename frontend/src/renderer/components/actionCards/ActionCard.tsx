import { useState } from 'react';
import type { ActionCardDispatch, ActionCardProposal } from './contracts.js';

/** Generic author visible card. Every control is inert without a host supplied dispatcher. */
export function ActionCard({ card, dispatch }: { card: ActionCardProposal; dispatch?: ActionCardDispatch }) {
  const [busyVerb, setBusyVerb] = useState<string>();
  const [message, setMessage] = useState('');
  const unavailable = Boolean(card.disabledReason) || dispatch === undefined;
  const activate = async (action: ActionCardProposal['actions'][number]) => {
    if (unavailable || action.disabled || busyVerb || !dispatch) return;
    setBusyVerb(action.verb);
    setMessage('正在提交…');
    try {
      await dispatch({ cardId: card.cardId, action: card.action, verb: action.verb, ...(action.payload ? { payload: action.payload } : {}) });
      setMessage('操作已提交');
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '操作未能提交');
    } finally { setBusyVerb(undefined); }
  };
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
        const disabled = unavailable || action.disabled === true || busyVerb !== undefined;
        const reason = card.disabledReason ?? action.unavailableReason ?? (dispatch === undefined ? '此卡片尚未连接到可用操作。' : undefined);
        return <span key={action.verb} className="inline-flex" title={disabled ? reason : undefined}>
          <button type="button" disabled={disabled} aria-describedby={disabled && reason ? `action-card-${card.cardId}-${action.verb}-reason` : undefined}
            className="rounded-lg border border-line bg-surface px-3 py-1.5 text-[12px] text-fg hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:cursor-not-allowed disabled:opacity-50"
            onClick={() => void activate(action)}>{busyVerb === action.verb ? '处理中…' : action.label}</button>
          {disabled && reason && <span className="sr-only" id={`action-card-${card.cardId}-${action.verb}-reason`}>{reason}</span>}
        </span>;
      })}
      <span className="sr-only" role="status" aria-live="polite">{message}</span>
    </div>
  </section>;
}

function displayValue(value: unknown): string {
  if (typeof value === 'string') return value.slice(0, 1000);
  if (value === null || typeof value === 'number' || typeof value === 'boolean') return String(value);
  try { return JSON.stringify(value).slice(0, 1000); } catch { return '[无法显示]'; }
}

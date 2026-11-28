import { t } from '../../services/i18n';
import { isSubmitEnter } from '../../ui/inputModality';
import { useState } from 'react';
import { AlertTriangle, MessageSquarePlus, Send, X } from 'lucide-react';
import { cn } from '../../ui/cn';
import {
  reviewComposerAvailability, type ReviewPublishMode, type ReviewQueueState,
} from './reviewQueue';

/**
 * Review composer for the Changes/Diff panel: draft one comment, either queue
 * it for later or publish the whole queue in one batch. The queue/phase/error
 * state lives in the reducer; this component owns only the draft text.
 */
export default function ReviewComposer({ state, disabledReason, onAdd, onRemove, onClear, onModeChange, onPublishQueue, onPublishNow, onDismissError }: {
  state: ReviewQueueState;
  disabledReason?: string;
  onAdd: (text: string) => void;
  onRemove: (id: string) => void;
  onClear: () => void;
  onModeChange: (mode: ReviewPublishMode) => void;
  onPublishQueue: () => void;
  onPublishNow: (draftText: string) => void;
  onDismissError: () => void;
}) {
  const [draft, setDraft] = useState('');
  const busy = state.phase === 'publishing';
  const availability = reviewComposerAvailability(state, draft, disabledReason);
  const submit = () => {
    if (!availability.canSubmit) return;
    if (state.mode === 'queue') { onAdd(draft); setDraft(''); }
    else { onPublishNow(draft); setDraft(''); }
  };
  const reason = availability.reason ?? disabledReason;
  return <section aria-label={t("代码评审评论")} data-review-composer aria-busy={busy}
    className="mt-2 grid gap-2 rounded-xl bg-sunken p-2.5">
    <div className="flex flex-wrap items-center gap-2">
      <MessageSquarePlus size={14} className="shrink-0 text-brand" />
      <b className="text-[12.5px] font-medium text-fg">{t(`代码评审评论`)}</b>
      <span className="rounded-full bg-overlay px-1.5 py-0.5 text-[10.5px] tabular-nums text-fg-3">{t(`${state.items.length} 条待发布`)}</span>
      <div role="tablist" aria-label={t("评审评论发布方式")} className="ml-auto flex items-center gap-0.5 rounded-lg bg-overlay p-0.5">
        {([['queue', '排队'], ['publish', '立即发布']] as const).map(([mode, label]) =>
          <button key={mode} type="button" role="tab" aria-selected={state.mode === mode} disabled={busy}
            onClick={() => onModeChange(mode)}
            className={cn('rounded-md px-2 py-0.5 text-[11px] disabled:opacity-50', state.mode === mode ? 'bg-selected text-fg' : 'text-fg-3 hover:text-fg')}>{label}</button>)}
      </div>
    </div>

    {state.items.length > 0 && <ul aria-label={t("待发布评审评论队列")} className="m-0 grid max-h-40 list-none gap-1 overflow-auto p-0">
      {state.items.map((item, index) => <li key={item.id} className="flex items-start gap-2 rounded-lg bg-overlay px-2 py-1.5 text-[12px] text-fg">
        <span className="shrink-0 tabular-nums text-fg-3">{index + 1}.</span>
        <span className="min-w-0 flex-1">
          <code className="mr-1 font-mono text-[11px] text-brand" title={item.path}>{item.path}{item.line ? `:${item.line}` : ''}</code>
          <span className="break-words text-fg-2">{item.text}</span>
        </span>
        <button type="button" aria-label={t(`移除评审评论 ${index + 1}`)} disabled={busy} onClick={() => onRemove(item.id)}
          className="shrink-0 text-fg-3 hover:text-danger disabled:opacity-50"><X size={12} /></button>
      </li>)}
    </ul>}

    <textarea value={draft} rows={2} aria-label={t("评审意见")} disabled={busy}
      onChange={(event) => setDraft(event.target.value)}
      onKeyDown={(event) => {
        if (isSubmitEnter(event) && (event.ctrlKey || event.metaKey)) { event.preventDefault(); submit(); }
      }}
      placeholder={state.mode === 'queue' ? '写一条评审意见，加入待发布队列…（Ctrl+Enter 加入）' : '写一条评审意见并立即发布…（Ctrl+Enter 发布）'}
      className="w-full resize-y rounded-lg bg-overlay px-2.5 py-1.5 text-[12.5px] leading-[1.55] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)] disabled:opacity-60" />

    <div className="flex flex-wrap items-center gap-2 text-[11.5px]">
      {reason && <span role="status" className="min-w-0 flex-1 text-fg-3">{reason}</span>}
      {!reason && <span className="min-w-0 flex-1 text-fg-3">{state.mode === 'queue' ? t("先排队，检查完再一次性发布。") : t("发布后会作为一条消息发给 Atlas。")}</span>}
      {state.items.length > 0 && <button type="button" disabled={busy} onClick={onClear}
        className="rounded-md px-1.5 py-0.5 text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-50">{t("清空")}</button>}
      {state.items.length > 0 && <button type="button" aria-label={t(`发布队列（${state.items.length}）`)} disabled={!availability.canPublishQueue}
        onClick={onPublishQueue}
        className="rounded-md bg-overlay px-2 py-1 text-fg-2 hover:bg-hover hover:text-fg disabled:cursor-not-allowed disabled:opacity-45">{t(`发布队列（${state.items.length}）`)}</button>}
      <button type="button" data-review-submit disabled={!availability.canSubmit} onClick={submit}
        className="primary-fill inline-flex h-7 items-center gap-1 rounded-lg px-2.5 disabled:cursor-not-allowed disabled:opacity-45">
        {busy ? <span className="spin" aria-hidden="true">◌</span> : <Send size={12} />}
        {busy ? t("正在发布…") : state.mode === 'queue' ? t("加入队列") : t("立即发布")}
      </button>
    </div>

    {state.error && <div role="alert" className="inspector-error flex items-center gap-2 px-2.5 py-1.5 text-[11.5px]">
      <AlertTriangle size={13} className="shrink-0" />
      <span className="min-w-0 flex-1">{t(`评注未发布，内容仍保留：${state.error}`)}</span>
      {state.items.length > 0 && <button type="button" disabled={busy} onClick={onPublishQueue}
        className="shrink-0 underline underline-offset-2 disabled:opacity-50">{t("重试发布")}</button>}
      <button type="button" aria-label={t("关闭评审错误")} onClick={onDismissError}
        className="shrink-0 text-fg-3 hover:text-fg"><X size={12} /></button>
    </div>}
  </section>;
}
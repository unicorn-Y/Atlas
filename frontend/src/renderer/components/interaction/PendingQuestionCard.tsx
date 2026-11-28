import { localizeTable, t } from '../../services/i18n';
import { useEffect, useMemo, useState } from 'react';
import { Check, CircleAlert } from 'lucide-react';
import { Button } from '../../ui/Button';
import { Checkbox } from '../primitives/Checkbox';
import { Input } from '../primitives/Input';
import { Tag } from '../primitives/Tag';
import {
  answerText, hasDraftAnswers, isDraftComplete, type PendingAnswer, type PendingQuestion, type PendingQuestionAction, type PendingQuestionState,
} from './pendingQuestion';

export interface PendingQuestionCardProps {
  state: PendingQuestionState;
  dispatch: (action: PendingQuestionAction) => void;
  /** Called when the user submits a complete draft; the host serializes it. */
  onSubmit?: () => void;
  /** Called after the local draft has been cancelled and cleared. */
  onCancel?: () => void;
  /** Optional second action: stop the waiting run instead of leaving it parked. */
  onStopRun?: () => void;
  /** Title override, e.g. a plan-review flavor. */
  title?: string;
  /** Structured request projection; supports answerDrafts/currentQuestionIndex recovery. */
  request?: Record<string, unknown>;
  /** Absolute epoch milliseconds for an optional auto-continue timer. */
  autoContinueAt?: number;
  /** Pause/snooze the pending auto-resolution timer. */
  onSnoozeAutoResolution?: () => void;
}

const STATUS_TAG = localizeTable({
  idle: { tone: 'info' as const, label: t("等待回答") },
  submitting: { tone: 'neutral' as const, label: t("提交中") },
  submitted: { tone: 'success' as const, label: t("已回答") },
  failed: { tone: 'danger' as const, label: t("提交失败") },
  cancelled: { tone: 'quiet' as const, label: t("已取消") },
});

/**
 * Structured question card for `input.required`.
 *
 * Single-select questions use a native radio group, multi-select a checkbox
 * group, and every question has a free-text answer and an explicit skip. The
 * card renders three terminal states: an answered summary, a cancelled note
 * with a fresh-draft action, and a failure alert with retry.
 */
export function PendingQuestionCard({
  state, dispatch, onSubmit, onCancel, onStopRun, title = t("Atlas 需要你的回答"), request,
  autoContinueAt, onSnoozeAutoResolution,
}: PendingQuestionCardProps) {
  const viewState = useMemo(() => restoreStructuredDraft(state, request), [state, request]);
  const completed = isDraftComplete(viewState);
  const busy = viewState.status === 'submitting';
  const tag = STATUS_TAG[viewState.status];
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (autoContinueAt === undefined || onSnoozeAutoResolution === undefined) return undefined;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [autoContinueAt, onSnoozeAutoResolution]);
  const secondsLeft = autoContinueAt === undefined ? null : Math.max(0, Math.ceil((autoContinueAt - now) / 1000));

  return <article
    data-pending-question
    data-status={viewState.status}
    aria-label={title}
    className="my-4 overflow-hidden rounded-xl card-surface"
  >
    <div className="flex gap-3.5 border-l-[3px] border-brand px-4 py-3.5">
      <div className="min-w-0 flex-1">
        <header className="flex flex-wrap items-center gap-2">
          <h3 className="m-0 flex items-center gap-2 text-[14px] font-semibold text-heading"><CircleAlert aria-hidden className="size-4 text-brand" />{title}</h3>
          <Tag tone={tag.tone}>{tag.label}</Tag>
          {viewState.questions.length > 1 && <span className="text-[11.5px] text-fg-3">{t(`${viewState.questions.length} 个问题`)}</span>}
          {secondsLeft !== null && <span role="timer" aria-live="polite" className="text-[11.5px] text-fg-3">
            {secondsLeft > 0 ? t(`${secondsLeft} 秒后自动继续`) : t("即将自动继续")}
            {onSnoozeAutoResolution && <button type="button" onClick={onSnoozeAutoResolution}
              className="ml-1 underline underline-offset-2 hover:text-fg">{t("暂停倒计时")}</button>}
          </span>}
        </header>

        {viewState.status === 'submitted'
          ? <ul className="mt-3 grid list-none gap-1.5 p-0 text-[13px]">
            {viewState.questions.map((question) => <li key={question.id} className="flex items-start gap-1.5 text-fg-2">
              <Check aria-hidden className="mt-0.5 size-3.5 shrink-0 text-ok" />
              <span><span className="text-fg-3">{question.header || question.question}：</span>{answerText(question, viewState.answers[question.id])}</span>
            </li>)}
          </ul>
          : viewState.status === 'cancelled'
            ? <div className="mt-3 grid gap-2">
              <p className="m-0 text-[13px] text-fg-2">{t(`已取消回答，草稿已清理。任务仍在等待，重新打开即可继续填写。`)}</p>
              <div className="flex gap-2">
                <Button size="sm" onClick={() => dispatch({ type: 'reset' })}>{t(`重新打开`)}</Button>
                {onStopRun && <Button size="sm" variant="ghost" onClick={onStopRun}>{t(`停止任务`)}</Button>}
              </div>
            </div>
            : <QuestionForm state={viewState} dispatch={dispatch} completed={completed} busy={busy}
              onSubmit={onSubmit} onCancel={onCancel} onStopRun={onStopRun} />}
      </div>
    </div>
  </article>;
}

/** Recover an unsubmitted structured request draft without overwriting newer edits. */
function restoreStructuredDraft(state: PendingQuestionState, request?: Record<string, unknown>): PendingQuestionState {
  if (!request || hasDraftAnswers(state)) return state;
  const rawDrafts = request.answerDrafts ?? request.answer_drafts;
  const drafts = rawDrafts && typeof rawDrafts === 'object' && !Array.isArray(rawDrafts)
    ? rawDrafts as Record<string, unknown> : {};
  const answers: Record<string, PendingAnswer> = { ...state.answers };
  for (const question of state.questions) {
    const raw = drafts[question.id];
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) continue;
    const draft = raw as Record<string, unknown>;
    const selectedRaw = draft.selected ?? draft.selectedOptions ?? draft.selected_options;
    const selected = Array.isArray(selectedRaw) ? selectedRaw.filter((item): item is string => typeof item === 'string')
      : typeof selectedRaw === 'string' ? [selectedRaw] : [];
    const custom = draft.custom ?? draft.customAnswer ?? draft.custom_answer;
    answers[question.id] = {
      selected,
      custom: typeof custom === 'string' ? custom : '',
      skipped: draft.skipped === true,
    };
  }
  const indexRaw = request.currentQuestionIndex ?? request.current_question_index;
  const index = Number.isInteger(indexRaw) ? Math.max(0, Math.min(Number(indexRaw), state.questions.length - 1)) : -1;
  return {
    ...state,
    answers,
    activeId: index >= 0 ? state.questions[index]?.id ?? state.activeId : state.activeId,
  };
}

function QuestionForm({
  state, dispatch, completed, busy, onSubmit, onCancel, onStopRun,
}: {
  state: PendingQuestionState;
  dispatch: (action: PendingQuestionAction) => void;
  completed: boolean;
  busy: boolean;
  onSubmit?: () => void;
  onCancel?: () => void;
  onStopRun?: () => void;
}) {
  return <form
    className="mt-3 grid gap-3"
    onSubmit={(event) => { event.preventDefault(); if (completed && !busy) onSubmit?.(); }}
  >
    {state.status === 'failed' && state.error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">{state.error}</p>}

    {state.questions.map((question) => <QuestionField
      key={question.id}
      question={question}
      state={state}
      dispatch={dispatch}
      focused={state.activeId === question.id}
      disabled={busy}
    />)}

    <div className="flex flex-wrap items-center justify-between gap-2">
      <span className="text-[11.5px] text-fg-3">{completed ? t("已全部回答，可以提交") : t("每题选择一项、填写补充，或明确跳过")}</span>
      <span className="flex gap-2">
        <Button type="button" variant="ghost" disabled={busy} onClick={() => onCancel?.()}>{t(`取消并清理草稿`)}</Button>
        {onStopRun && <Button type="button" variant="ghost" disabled={busy} onClick={onStopRun}>{t(`停止任务`)}</Button>}
        <Button type="submit" variant="primary" disabled={!completed || busy}>{busy ? t("提交中…") : t("提交回答")}</Button>
      </span>
    </div>
  </form>;
}

function QuestionField({
  question, state, dispatch, focused, disabled,
}: {
  question: PendingQuestion;
  state: PendingQuestionState;
  dispatch: (action: PendingQuestionAction) => void;
  focused: boolean;
  disabled: boolean;
}) {
  const answer = state.answers[question.id];
  const groupName = `pending-${question.id}`;
  const titleId = `pending-title-${question.id}`;
  return <section
    data-question-id={question.id}
    aria-labelledby={titleId}
    onFocus={() => dispatch({ type: 'focus', questionId: question.id })}
    className={`grid gap-2 rounded-lg p-3 ${focused ? 'bg-sunken' : 'bg-sunken/60'}`}
  >
    {question.header && <span className="text-[11px] font-semibold uppercase tracking-wide text-brand">{question.header}</span>}
    <p id={titleId} className="m-0 text-[14px] font-semibold whitespace-pre-wrap text-heading">{question.question}</p>

    {question.options.length > 0 && <div
      role={question.multiSelect ? 'group' : 'radiogroup'}
      aria-labelledby={titleId}
      className="grid gap-1.5"
    >
      {question.options.map((option) => {
        const checked = answer?.selected.includes(option.label) ?? false;
        return question.multiSelect
          ? <Checkbox
            key={option.label}
            checked={checked}
            disabled={disabled}
            onChange={() => dispatch({ type: 'toggle', questionId: question.id, option: option.label })}
            label={<span className="block font-medium text-heading">{option.label}</span>}
            description={option.description || undefined}
          />
          : <label key={option.label} className="flex cursor-pointer items-start gap-2.5 rounded-lg px-2 py-1.5 text-[13px] text-fg-2 hover:bg-hover">
            <input
              type="radio"
              name={groupName}
              value={option.label}
              checked={checked}
              disabled={disabled}
              onChange={() => dispatch({ type: 'select', questionId: question.id, option: option.label })}
              className="mt-[3px] size-3.5 accent-[var(--brand)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand"
            />
            <span className="min-w-0">
              <span className="block font-medium text-heading">{option.label}</span>
              {option.description && <span className="mt-0.5 block text-[11.5px] text-fg-3">{option.description}</span>}
            </span>
          </label>;
      })}
    </div>}

    <Input
      aria-label={t(`其他回答：${question.question}`)}
      placeholder={question.options.length ? '其他（自填）' : '写下你的回答'}
      value={answer?.custom ?? ''}
      disabled={disabled}
      onChange={(event) => dispatch({ type: 'custom', questionId: question.id, text: event.currentTarget.value })}
    />

    <div className="flex items-center justify-between gap-2">
      <button
        type="button"
        aria-pressed={answer?.skipped === true}
        disabled={disabled}
        onClick={() => dispatch({ type: answer?.skipped ? 'unskip' : 'skip', questionId: question.id })}
        className="justify-self-start rounded-md px-1.5 py-0.5 text-[11.5px] text-fg-3 hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand"
      >{answer?.skipped ? t("已跳过 · 点此撤销") : t("跳过这题")}</button>
      {answer?.skipped && <span className="text-[11px] text-fg-3">{t(`模型会收到“已跳过”`)}</span>}
    </div>
  </section>;
}

export default PendingQuestionCard;

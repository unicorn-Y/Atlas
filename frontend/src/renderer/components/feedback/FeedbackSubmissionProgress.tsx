import { t } from '../../services/i18n';
import { AlertCircle, CheckCircle2, LoaderCircle, X } from 'lucide-react';
import { cn } from '../../ui/cn';
import {
  canCancelSubmission, submissionPhaseLabel, type FeedbackSubmissionState,
} from './feedbackSubmission';

export interface FeedbackSubmissionProgressProps {
  readonly state: FeedbackSubmissionState;
  readonly onCancel?: () => void;
  readonly onRetry?: () => void;
  readonly onDismiss?: () => void;
  readonly className?: string;
}

/** Background submit progress with phase label, determinate bar and cancel/retry actions. */
export default function FeedbackSubmissionProgress({
  state, onCancel, onRetry, onDismiss, className,
}: FeedbackSubmissionProgressProps) {
  if (state.phase === 'idle') return null;
  const busy = canCancelSubmission(state);
  const failed = state.phase === 'failed';
  return <section
    data-feedback-submission
    data-submission-phase={state.phase}
    aria-label={t("反馈提交进度")}
    role="status"
    aria-live={failed ? 'assertive' : 'polite'}
    className={cn('grid gap-1.5 rounded-xl border border-line bg-surface px-3 py-2.5 text-[12px]', className)}
  >
    <div className="flex flex-wrap items-center gap-2">
      {busy ? <LoaderCircle size={13} className="spin text-brand" aria-hidden="true" />
        : failed ? <AlertCircle size={13} className="text-danger" aria-hidden="true" />
          : <CheckCircle2 size={13} className="text-ok" aria-hidden="true" />}
      <b className={cn('font-medium', failed ? 'text-danger' : 'text-fg')}>{t(submissionPhaseLabel(state.phase))}</b>
      <span className="text-[11px] tabular-nums text-fg-3">{state.progress}%</span>
      <span className="flex-1" />
      {busy && onCancel ? <button type="button" onClick={onCancel} className="inline-flex items-center gap-1 rounded-md border border-line px-2 py-0.5 text-[11px] text-fg-2 hover:bg-hover"><X size={10} />{t("取消提交")}</button> : null}
      {failed && onRetry ? <button type="button" onClick={onRetry} className="rounded-md border border-line px-2 py-0.5 text-[11px] text-fg-2 hover:bg-hover">{t("重试")}</button> : null}
      {!busy && onDismiss ? <button type="button" onClick={onDismiss} aria-label={t("关闭提交进度")} className="rounded-md p-0.5 text-fg-3 hover:bg-hover hover:text-fg"><X size={11} /></button> : null}
    </div>
    <div className="h-1.5 overflow-hidden rounded-full bg-line" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={state.progress}>
      <div className={cn('h-full rounded-full transition-[width]', failed ? 'bg-danger' : 'bg-brand')} style={{ width: `${state.progress}%` }} />
    </div>
    {state.error ? <p className="m-0 break-words text-[11.5px] text-danger">{state.error}</p> : null}
  </section>;
}

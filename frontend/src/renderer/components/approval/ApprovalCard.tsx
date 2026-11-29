import { localizeTable, t } from '../../services/i18n';
/** 一张审批卡片的纯展示组件：数据进、回调出，不直接发请求或走 IPC。 */
import { type KeyboardEvent, type ReactNode, useState } from 'react';
import { Check, Clock3, ShieldAlert, X } from 'lucide-react';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { ApprovalWarning } from './ApprovalWarning';
import WorkflowConfirmation, { type WorkflowPreview } from '../workflow/WorkflowConfirmation';
import type {
  ApprovalSubject, ApprovalWarningContent, PendingApprovalStatus,
} from './pendingApproval';

const STATUS_LABEL: Readonly<Record<PendingApprovalStatus, string>> = localizeTable({
  idle: '等待审批',
  pending: '等待审批',
  approved: '已允许',
  denied: '已拒绝',
  cancelled: '已取消',
  expired: '已过期',
});

const STATUS_TONE: Readonly<Record<PendingApprovalStatus, string>> = {
  idle: 'bg-warn-soft',
  pending: 'bg-warn-soft',
  approved: 'bg-ok-soft',
  denied: 'bg-danger-soft',
  cancelled: 'bg-sunken',
  expired: 'bg-sunken',
};

const STATUS_ICON_TONE: Readonly<Record<PendingApprovalStatus, string>> = {
  idle: 'text-warn',
  pending: 'text-warn',
  approved: 'text-ok',
  denied: 'text-danger',
  cancelled: 'text-fg-3',
  expired: 'text-fg-3',
};

function StatusIcon({ status }: { status: PendingApprovalStatus }) {
  if (status === 'approved') return <Check aria-hidden size={14} className="shrink-0" />;
  if (status === 'denied') return <X aria-hidden size={14} className="shrink-0" />;
  if (status === 'cancelled' || status === 'expired') return <Clock3 aria-hidden size={14} className="shrink-0" />;
  return <ShieldAlert aria-hidden size={14} className="shrink-0" />;
}

export interface ApprovalCardProps {
  /** 一次请求的稳定身份；变化时由调用方重新挂载。 */
  readonly requestKey: string;
  /** 本地化的问题。 */
  readonly title: string;
  /** 决策的范围或后果。 */
  readonly description?: string;
  /** 调用方给出的风险提示。 */
  readonly warning?: ApprovalWarningContent;
  /** 请求主体的展示信息；不参与授权判断。 */
  readonly subject?: ApprovalSubject;
  /** 关联的工具调用详情（由调用方渲染）。 */
  readonly detail?: ReactNode;
  /** 当前状态；默认 pending。 */
  readonly status?: PendingApprovalStatus;
  readonly allowLabel?: string;
  readonly rejectLabel?: string;
  readonly allowAlwaysLabel?: string;
  /** 允许一次。 */
  readonly onAllow: () => void;
  /** 拒绝。 */
  readonly onReject: () => void;
  /** Optional provider-visible explanation for a rejection. */
  readonly onRejectFeedback?: (feedback: string) => void;
  /** 始终允许；只有调用方能保存持久授权时才传入。 */
  readonly onAlways?: () => void;
  /** Workflow confirmation: phase timeline, settings and collapsed script. */
  readonly workflow?: WorkflowPreview;
  /** Refine: deny with feedback the model reads (workflow asks only). */
  readonly onRefine?: (feedback: string) => void;
  readonly refineLabel?: string;
  readonly refinePlaceholder?: string;
}

/**
 * 展示一次审批并上行用户的决定。
 * @param props 请求身份、文案、状态与回调。
 * @returns 与既有卡片一致的风险条 + 操作行。
 */
export function ApprovalCard({
  requestKey, title, description, warning, subject, detail, status = 'pending',
  allowLabel, rejectLabel, allowAlwaysLabel, onAllow, onReject, onRejectFeedback, onAlways,
  workflow, onRefine, refineLabel, refinePlaceholder,
}: ApprovalCardProps) {
  const [feedback, setFeedback] = useState('');
  const answerable = status === 'pending';
  const workflowMode = workflow !== undefined && onRefine !== undefined;
  const risky = warning !== undefined && (status === 'pending' || status === 'idle');
  const answer = (send: () => void) => {
    if (!answerable) return;
    send();
  };
  const keydown = (event: KeyboardEvent<HTMLDivElement>): void => {
    if (!answerable || event.defaultPrevented) return;
    const target = event.target as Element;
    if (target.closest('input, textarea, select, [contenteditable="true"], [contenteditable=""]') !== null) return;
    if (event.key !== 'Enter' && event.key !== 'Escape') return;
    // Enter 落在按钮/链接上时保留它们自己的激活行为，避免重复触发。
    if (event.key === 'Enter' && target.closest('button, a[href], [role="button"]') !== null) return;
    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || event.repeat) return;
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    event.stopPropagation();
    answer(event.key === 'Enter' ? onAllow : onReject);
  };
  return <div className={cn('w-full overflow-hidden rounded-2xl bg-card ring-1 shadow-[inset_0_1px_0_var(--surface-edge),0_1px_2px_rgba(0,0,0,.05),0_10px_24px_-18px_rgba(0,0,0,.22)]',
    risky ? 'ring-danger/35' : 'ring-line')} data-approval-key={requestKey}
    data-approval-status={status} onKeyDown={keydown}>
    <div role="status" className={cn('flex items-center gap-2 border-b border-line px-4 py-2 text-[12px] font-medium text-fg', STATUS_TONE[status])}>
      <span className={cn('inline-flex shrink-0', STATUS_ICON_TONE[status])}><StatusIcon status={status} /></span>{STATUS_LABEL[status]}
    </div>
    <div className="flex flex-col gap-2 px-4 pt-3 pb-3" role="group" aria-label={t("审批详情")}>
      {subject !== undefined && <div className="flex items-start gap-2.5 text-[15px] text-heading">
        {subject.icon !== undefined && <img src={subject.icon} alt="" width={40} height={40}
          draggable={false} className="size-10 shrink-0 rounded-lg object-contain" />}
        <strong className="min-w-0 font-medium [overflow-wrap:anywhere]">{subject.name}</strong>
      </div>}
      <p className="m-0 [overflow-wrap:anywhere] text-[15px] font-medium leading-6 text-heading">{title}</p>
      {warning !== undefined && <ApprovalWarning warning={warning} />}
      {workflow !== undefined && <WorkflowConfirmation preview={workflow} amend={workflow.predecessor != null} />}
      {description !== undefined && <p className="m-0 [overflow-wrap:anywhere] text-[13px] leading-5 text-fg-2">{description}</p>}
      {detail !== undefined && <div className="scroll-contain overflow-x-auto rounded-lg bg-code px-3 py-2.5 font-mono text-[12.5px] leading-[1.6] text-fg-2 ring-1 ring-line ring-inset">{detail}</div>}
      {workflowMode && <label className="grid gap-1 text-[11.5px] text-fg-3">
        <span>{refinePlaceholder ?? t('描述这个工作流应该怎么改…')}</span>
        <textarea aria-label={t('工作流改进建议')} rows={2} value={feedback} disabled={!answerable}
          onChange={(event) => setFeedback(event.currentTarget.value)}
          placeholder={refinePlaceholder ?? t('描述这个工作流应该怎么改…')}
          className="w-full resize-y rounded-md border border-line bg-card px-2.5 py-1.5 text-[12px] text-fg outline-none focus-visible:ring-2 focus-visible:ring-brand" />
      </label>}
    </div>
    <div role="group" aria-label={t("审批操作")} className="flex flex-wrap justify-end gap-2 border-t border-line bg-sunken/40 px-4 py-2.5">
      {!workflowMode && onRejectFeedback !== undefined && <label className="mr-auto flex min-w-[12rem] flex-1 items-center gap-2 text-[12px] text-fg-3">
        <span className="sr-only">{t(`拒绝反馈（可选）`)}</span>
        <input aria-label={t("拒绝反馈（可选）")} value={feedback} disabled={!answerable}
          onChange={(event) => setFeedback(event.currentTarget.value)} placeholder={t("补充拒绝原因（可选）")}
          className="w-full rounded-md border border-line bg-card px-2.5 py-1.5 text-[12px] text-fg outline-none focus-visible:ring-2 focus-visible:ring-brand" />
      </label>}
      <Button variant="danger" disabled={!answerable} onClick={() => {
        if (!workflowMode && onRejectFeedback !== undefined) answer(() => onRejectFeedback(feedback.trim()));
        else answer(onReject);
      }}>{rejectLabel ?? t("拒绝")}</Button>
      {workflowMode && <Button variant="secondary" disabled={!answerable || !feedback.trim()}
        onClick={() => answer(() => onRefine?.(feedback.trim()))}>{refineLabel ?? t('改进…')}</Button>}
      <Button variant={risky || onAlways === undefined ? 'primary' : 'secondary'} disabled={!answerable}
        onClick={() => { answer(onAllow); }}>{allowLabel ?? t("允许一次")}</Button>
      {onAlways !== undefined && <Button variant={risky ? 'secondary' : 'primary'} disabled={!answerable}
        onClick={() => { answer(onAlways); }}>{allowAlwaysLabel ?? t("始终允许")}</Button>}
    </div>
  </div>;
}

/** 审批风险提示的纯展示块：标签、标题与按空行分段的正文。 */
import { TriangleAlert } from 'lucide-react';
import { cn } from '../../ui/cn';
import type { ApprovalWarningContent } from './pendingApproval';

export interface ApprovalWarningProps {
  readonly warning: ApprovalWarningContent;
  readonly className?: string;
}

/**
 * 展示调用方给出的风险说明。
 * @param props 风险文案；段落之间用空行分隔。
 * @returns 无状态、无副作用的风险提示块。
 */
export function ApprovalWarning({ warning, className }: ApprovalWarningProps) {
  const paragraphs = warning.detail.split('\n\n')
    .map((paragraph) => paragraph.trim())
    .filter((paragraph) => paragraph !== '');
  return <div role="note" aria-label={warning.label}
    className={cn('rounded-lg border border-warn/30 bg-warn-soft px-3 py-2', className)}>
    <div className="flex items-center gap-1.5 text-[12px] font-medium text-warn">
      <TriangleAlert aria-hidden size={14} className="shrink-0" />{warning.label}
    </div>
    <p className="mb-0 mt-1 text-[13px] font-medium leading-5 text-fg [overflow-wrap:anywhere]">{warning.title}</p>
    {paragraphs.map((paragraph, index) => <p key={`${String(index)}:${paragraph}`}
      className="mb-0 mt-1 text-[12.5px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{paragraph}</p>)}
  </div>;
}
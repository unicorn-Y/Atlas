/** 待审批列表：把多条请求排成可读的卡片栈；状态与决定全部由调用方持有。 */
import { cn } from '../../ui/cn';
import { ApprovalCard } from './ApprovalCard';
import type { ApprovalPrompt } from './pendingApproval';

export interface ApprovalPanelProps {
  /** 当前待展示的审批；空数组时显示空态。 */
  readonly approvals: readonly ApprovalPrompt[];
  /** 允许一次；参数是请求身份。 */
  readonly onAllow: (requestKey: string) => void;
  /** 拒绝；参数是请求身份。 */
  readonly onReject: (requestKey: string) => void;
  /** 始终允许；不传则不渲染该按钮。 */
  readonly onAlways?: (requestKey: string) => void;
  /** 列表标题。 */
  readonly title?: string;
  /** 空态文案；传 null 时整块不渲染。 */
  readonly emptyLabel?: string | null;
  /** 允许一次按钮文案。 */
  readonly allowLabel?: string;
  /** 拒绝按钮文案（例如“拒绝并说明”）。 */
  readonly rejectLabel?: string;
  /** 本会话/始终允许按钮文案。 */
  readonly allowAlwaysLabel?: string;
  readonly className?: string;
}

/**
 * 渲染待审批卡片栈。
 * @param props 审批数据与上行回调。
 * @returns 无副作用的面板；单条卡片通过 requestKey 绑定回调。
 */
export function ApprovalPanel({
  approvals, onAllow, onReject, onAlways, title = '待审批操作', emptyLabel = '没有待审批的操作',
  allowLabel, rejectLabel, allowAlwaysLabel, className,
}: ApprovalPanelProps) {
  if (approvals.length === 0 && emptyLabel === null) return null;
  return <section className={cn('flex w-full flex-col gap-2.5', className)} data-approval-panel="">
    <header className="flex items-baseline justify-between gap-2 px-1">
      <h2 className="m-0 text-[13px] font-semibold text-heading">{title}</h2>
      <span className="text-[12px] text-fg-3">{approvals.length} 项</span>
    </header>
    {approvals.length === 0
      ? <p className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12.5px] text-fg-3">{emptyLabel}</p>
      : approvals.map((approval) => <ApprovalCard key={approval.requestKey}
        requestKey={approval.requestKey}
        title={approval.title ?? `工具 ${approval.toolName} 请求越权执行`}
        description={approval.description}
        warning={approval.warning}
        subject={approval.subject}
        status={approval.status ?? 'pending'}
        allowLabel={approval.allowLabel ?? allowLabel}
        rejectLabel={approval.rejectLabel ?? rejectLabel}
        allowAlwaysLabel={approval.allowAlwaysLabel ?? allowAlwaysLabel}
        onAllow={() => onAllow(approval.requestKey)}
        onReject={() => onReject(approval.requestKey)}
        onAlways={onAlways === undefined || approval.allowAlwaysAvailable === false
          ? undefined
          : () => onAlways(approval.requestKey)} />)}
  </section>;
}
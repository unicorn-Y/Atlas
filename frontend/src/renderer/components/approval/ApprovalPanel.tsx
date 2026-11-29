import { t } from '../../services/i18n';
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
  readonly onReject: (requestKey: string, feedback?: string) => void;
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
  /** Refine a workflow ask with feedback the model reads. */
  readonly onRefine?: (requestKey: string, feedback: string) => void;
  /** Optional explicit permission-mode change initiated from the approval UI. */
  readonly permissionMode?: 'read_only' | 'ask_writes' | 'ask_each' | 'full_access';
  readonly onChangePermissionMode?: (mode: 'read_only' | 'ask_writes' | 'ask_each' | 'full_access', rememberFullAccess: boolean) => void;
  readonly className?: string;
}

/**
 * 渲染待审批卡片栈。
 * @param props 审批数据与上行回调。
 * @returns 无副作用的面板；单条卡片通过 requestKey 绑定回调。
 */
export function ApprovalPanel({
  approvals, onAllow, onReject, onAlways, title = t("待审批操作"), emptyLabel = '没有待审批的操作',
  allowLabel, rejectLabel, allowAlwaysLabel, onRefine, permissionMode, onChangePermissionMode, className,
}: ApprovalPanelProps) {
  if (approvals.length === 0 && emptyLabel === null) return null;
  return <section className={cn('flex w-full flex-col gap-2.5', className)} data-approval-panel="">
    <header className="flex items-baseline justify-between gap-2 px-1">
      <h2 className="m-0 text-[13px] font-semibold text-heading">{title}</h2>
      <span className="text-[12px] text-fg-3">{t(`${approvals.length} 项`)}</span>
    </header>
    {onChangePermissionMode !== undefined && <div className="flex flex-wrap items-center gap-2 rounded-lg bg-sunken px-3 py-2 text-[12px]">
      <label className="flex items-center gap-2 text-fg-2">
        {t("权限模式")}
        <select aria-label={t("审批期间切换权限模式")} value={permissionMode ?? 'ask_writes'}
          onChange={(event) => onChangePermissionMode(event.currentTarget.value as NonNullable<ApprovalPanelProps['permissionMode']>, false)}
          className="rounded-md border border-line bg-card px-2 py-1 text-fg">
          <option value="read_only">{t(`只读`)}</option><option value="ask_writes">{t(`写入时询问`)}</option>
          <option value="ask_each">{t(`每次询问`)}</option><option value="full_access">{t(`完全访问`)}</option>
        </select>
      </label>
      <label className="flex items-center gap-1.5 text-fg-2">
        <input type="checkbox" aria-label={t("记住 Full Access")} onChange={(event) => {
          if (event.currentTarget.checked) onChangePermissionMode('full_access', true);
        }} />
        {t("记住 Full Access")}
      </label>
    </div>}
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
        onRejectFeedback={(feedback) => {
          if (feedback) onReject(approval.requestKey, feedback);
          else onReject(approval.requestKey);
        }}
        onAlways={onAlways === undefined || approval.allowAlwaysAvailable === false
          ? undefined
          : () => onAlways(approval.requestKey)}
        workflow={approval.workflow}
        onRefine={approval.workflow !== undefined && onRefine !== undefined
          ? (feedback) => onRefine(approval.requestKey, feedback)
          : undefined} />)}
  </section>;
}

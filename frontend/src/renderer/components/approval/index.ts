/** 审批展示组件与 composer 状态机的公开入口。 */
export {
  ApprovalCard, type ApprovalCardProps,
} from './ApprovalCard';
export {
  ApprovalPanel, type ApprovalPanelProps,
} from './ApprovalPanel';
export {
  ApprovalWarning, type ApprovalWarningProps,
} from './ApprovalWarning';
export {
  ApprovalInspectorPanel, type ApprovalAuditRecord,
} from './ApprovalInspectorPanel';
export {
  IDLE_PENDING_APPROVAL,
  IllegalApprovalTransition,
  PendingApproval,
  approvalWarningForRisk,
  beginPendingApproval,
  isPendingApproval,
  isSettledApproval,
  settlePendingComposer,
  type ApprovalPrompt,
  type ApprovalSubject,
  type ApprovalWarningContent,
  type PendingApprovalRequest,
  type PendingApprovalSettlement,
  type PendingApprovalState,
  type PendingApprovalStatus,
} from './pendingApproval';
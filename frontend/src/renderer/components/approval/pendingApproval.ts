import { t } from '../../services/i18n';
import type { WorkflowPreview } from '../workflow/WorkflowConfirmation';
/**
 * 一次审批在 composer 里的纯状态机。
 *
 * 状态只允许按 idle -> pending -> approved/denied/cancelled/expired 推进：
 * - 只有 idle 能开始新审批，重复开始是非法转移；
 * - 只有 pending 能结算，已结算的状态原样返回（重复点击、迟到的超时/取消事件
 *   都不会改写第一次的结果）；
 * - 组件只读这份状态，事件通过回调交回调用方，不在这里发起请求或 IPC。
 */

/** 审批的生命周期状态。 */
export type PendingApprovalStatus = 'idle' | 'pending' | 'approved' | 'denied' | 'cancelled' | 'expired';

/** 能让 pending 落定的四种结局。 */
export type PendingApprovalSettlement = 'approved' | 'denied' | 'cancelled' | 'expired';

/** 待审批请求的最小展示信息；`requestKey` 用作 React key 与回调身份。 */
export interface PendingApprovalRequest {
  /** 一次请求的稳定身份，变化时卡片重置。 */
  readonly requestKey: string;
  /** 请求审批的工具名。 */
  readonly toolName: string;
  /** 已展示的工具调用 id，用于关联详情。 */
  readonly callId?: string;
  /** 请求方给出的人类可读原因。 */
  readonly reason?: string;
}

/** 风险提示：标签、标题与用空行分段的正文。 */
export interface ApprovalWarningContent {
  readonly label: string;
  readonly title: string;
  readonly detail: string;
}

/**
 * 把后端的风险等级转成强制展示的风险提示。
 *
 * high / critical 必须显示警告条；medium / low 返回 undefined。文案不依赖调用方
 * 是否传 description，因此即使后端只给等级，用户也能看到警示。
 * @param risk 后端风险等级（大小写不敏感）。
 * @param description 后端给出的操作说明，可选。
 * @returns 高风险提示，或 undefined（无需警告）。
 */
export function approvalWarningForRisk(
  risk: string | null | undefined,
  description?: string,
): ApprovalWarningContent | undefined {
  const level = String(risk ?? '').toLowerCase();
  if (level !== 'high' && level !== 'critical') return undefined;
  const critical = level === 'critical';
  const context = (description ?? '').trim();
  return {
    label: critical ? t("严重风险") : t("高风险"),
    title: critical ? t("这次操作可能涉及凭据、权限或系统级改动。") : t("这次操作可能越出工作区或造成不可逆改动。"),
    detail: [context, critical ? t("除非你清楚后果，否则建议拒绝。") : t("请确认目标与影响范围后再允许。")]
      .filter((part) => part !== '').join('\n\n'),
  };
}

/** 请求主体（例如某个文件、某个账号）的展示信息；不参与授权判断。 */
export interface ApprovalSubject {
  readonly name: string;
  readonly icon?: string;
}

/** 一张待审批卡片的完整展示数据。 */
export interface ApprovalPrompt extends PendingApprovalRequest {
  /** 本地化的问题；缺省时由工具名生成。 */
  readonly title?: string;
  /** 决策的范围或后果说明。 */
  readonly description?: string;
  readonly warning?: ApprovalWarningContent;
  readonly subject?: ApprovalSubject;
  /** 当前状态；缺省按 pending 展示。 */
  readonly status?: PendingApprovalStatus;
  /** 调用方自定义的允许按钮文案。 */
  readonly allowLabel?: string;
  /** 调用方自定义的拒绝按钮文案（例如“拒绝并说明”）。 */
  readonly rejectLabel?: string;
  /** 调用方自定义的本会话/持久授权按钮文案。 */
  readonly allowAlwaysLabel?: string;
  /** 本请求是否允许“本会话允许”粒度；缺省视为允许。 */
  readonly allowAlwaysAvailable?: boolean;
  /** Workflow confirmation payload: phase timeline and collapsed script. */
  readonly workflow?: WorkflowPreview;
}

/** 状态机的不可变快照。 */
export interface PendingApprovalState {
  readonly status: PendingApprovalStatus;
  readonly request: PendingApprovalRequest | null;
  readonly settlement: PendingApprovalSettlement | null;
}

/** 初始的 idle 快照；作为默认值共享，内容冻结。 */
export const IDLE_PENDING_APPROVAL: PendingApprovalState = Object.freeze({
  status: 'idle',
  request: null,
  settlement: null,
});

const SETTLEMENTS: readonly PendingApprovalSettlement[] = ['approved', 'denied', 'cancelled', 'expired'];

const SETTLEMENT_STATUS: Readonly<Record<PendingApprovalSettlement, PendingApprovalStatus>> = {
  approved: 'approved',
  denied: 'denied',
  cancelled: 'cancelled',
  expired: 'expired',
};

/** 非法状态转移；调用方应把它当成程序错误，而不是可恢复的审批结果。 */
export class IllegalApprovalTransition extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'IllegalApprovalTransition';
  }
}

/** 是否正在等待用户回答。 */
export function isPendingApproval(state: PendingApprovalState): boolean {
  return state.status === 'pending';
}

/** 是否已经落定（approved/denied/cancelled/expired 之一）。 */
export function isSettledApproval(state: PendingApprovalState): boolean {
  return state.status !== 'idle' && state.status !== 'pending';
}

/**
 * 从 idle 进入 pending。
 * @param state 当前快照。
 * @param request 本次请求的展示信息。
 * @returns 新的 pending 快照。
 * @throws IllegalApprovalTransition 当状态不是 idle。
 */
export function beginPendingApproval(
  state: PendingApprovalState,
  request: PendingApprovalRequest,
): PendingApprovalState {
  if (state.status !== 'idle') {
    throw new IllegalApprovalTransition(`cannot begin an approval from status ${state.status}`);
  }
  if (request.requestKey.trim() === '') throw new TypeError('requestKey must be a non-empty string');
  if (request.toolName.trim() === '') throw new TypeError('toolName must be a non-empty string');
  return { status: 'pending', request, settlement: null };
}

/**
 * 结算一次 pending 审批；已结算的状态原样返回，保证幂等。
 * @param state 当前快照。
 * @param settlement 本次结局。
 * @returns 新的已结算快照，或原快照（重复结算时）。
 * @throws IllegalApprovalTransition 当状态是 idle，或结局不在词表内。
 */
export function settlePendingComposer(
  state: PendingApprovalState,
  settlement: PendingApprovalSettlement,
): PendingApprovalState {
  if (!SETTLEMENTS.includes(settlement)) {
    throw new IllegalApprovalTransition(`unknown approval settlement: ${String(settlement)}`);
  }
  if (state.status === 'idle') {
    throw new IllegalApprovalTransition('cannot settle an idle approval');
  }
  // 幂等：第一次结算之后，重复或互相矛盾的结算都不再改变状态。
  if (state.status !== 'pending') return state;
  return { status: SETTLEMENT_STATUS[settlement], request: state.request, settlement };
}

/** 持有状态机快照的小型控制器，方便在 store/组件外独立驱动和测试。 */
export class PendingApproval {
  #state: PendingApprovalState;

  constructor(initial: PendingApprovalState = IDLE_PENDING_APPROVAL) {
    this.#state = initial;
  }

  /** 当前快照。 */
  get state(): PendingApprovalState {
    return this.#state;
  }

  /** 当前状态字面量。 */
  get status(): PendingApprovalStatus {
    return this.#state.status;
  }

  /** 从 idle 开始一次审批。 */
  begin(request: PendingApprovalRequest): PendingApprovalState {
    this.#state = beginPendingApproval(this.#state, request);
    return this.#state;
  }

  /** 结算当前审批；重复调用保持第一次的结局。 */
  settle(settlement: PendingApprovalSettlement): PendingApprovalState {
    this.#state = settlePendingComposer(this.#state, settlement);
    return this.#state;
  }

  /** 会话结束或面板卸下时取消。 */
  cancel(): PendingApprovalState {
    return this.settle('cancelled');
  }

  /** 等待超时时标记过期。 */
  expire(): PendingApprovalState {
    return this.settle('expired');
  }
}
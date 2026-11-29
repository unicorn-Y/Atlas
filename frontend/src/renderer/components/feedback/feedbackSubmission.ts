/**
 * Recoverable feedback submission job.
 *
 * Ticket creation is local and synchronous today; this state machine is the
 * UI contract for a future background submit (prepare attachments → upload →
 * submit → done) with progress and cancellation. It is intentionally pure so
 * the panel, tests and a future API client share one source of truth.
 */

export type FeedbackSubmissionPhase =
  | 'idle'
  | 'preparing'
  | 'uploading'
  | 'submitting'
  | 'done'
  | 'failed'
  | 'cancelled';

export interface FeedbackSubmissionState {
  readonly phase: FeedbackSubmissionPhase;
  readonly jobId: string;
  /** 0–100; monotonic until reset. */
  readonly progress: number;
  readonly error: string;
  readonly startedAt: number | null;
  readonly finishedAt: number | null;
}

export type FeedbackSubmissionAction =
  | { readonly type: 'begin'; readonly jobId: string; readonly at?: number }
  | { readonly type: 'progress'; readonly progress: number; readonly phase?: FeedbackSubmissionPhase }
  | { readonly type: 'succeed'; readonly at?: number }
  | { readonly type: 'fail'; readonly error: string; readonly at?: number }
  | { readonly type: 'cancel'; readonly at?: number }
  | { readonly type: 'reset' };

export const EMPTY_SUBMISSION: FeedbackSubmissionState = {
  phase: 'idle',
  jobId: '',
  progress: 0,
  error: '',
  startedAt: null,
  finishedAt: null,
};

export function createFeedbackSubmissionJob(jobId: string, at = Date.now()): FeedbackSubmissionState {
  return { phase: 'preparing', jobId, progress: 0, error: '', startedAt: at, finishedAt: null };
}

export function canCancelSubmission(state: FeedbackSubmissionState): boolean {
  return state.phase === 'preparing' || state.phase === 'uploading' || state.phase === 'submitting';
}

export function submissionPhaseLabel(phase: FeedbackSubmissionPhase): string {
  switch (phase) {
    case 'idle': return '未提交';
    case 'preparing': return '准备提交…';
    case 'uploading': return '上传附件…';
    case 'submitting': return '提交工单…';
    case 'done': return '已提交';
    case 'failed': return '提交失败';
    case 'cancelled': return '已取消';
  }
}

function clampProgress(value: number, floor: number): number {
  if (!Number.isFinite(value)) return floor;
  return Math.min(100, Math.max(floor, Math.round(value)));
}

/** Pure reducer; progress never moves backwards and terminal phases stop accepting progress. */
export function submissionReducer(
  state: FeedbackSubmissionState,
  action: FeedbackSubmissionAction,
): FeedbackSubmissionState {
  switch (action.type) {
    case 'begin':
      return createFeedbackSubmissionJob(action.jobId, action.at ?? Date.now());
    case 'progress': {
      if (!canCancelSubmission(state)) return state;
      return {
        ...state,
        phase: action.phase ?? state.phase,
        progress: clampProgress(action.progress, state.progress),
      };
    }
    case 'succeed': {
      if (!canCancelSubmission(state)) return state;
      return { ...state, phase: 'done', progress: 100, error: '', finishedAt: action.at ?? Date.now() };
    }
    case 'fail': {
      if (!canCancelSubmission(state)) return state;
      return { ...state, phase: 'failed', error: action.error, finishedAt: action.at ?? Date.now() };
    }
    case 'cancel': {
      if (!canCancelSubmission(state)) return state;
      return { ...state, phase: 'cancelled', error: '', finishedAt: action.at ?? Date.now() };
    }
    case 'reset':
      return EMPTY_SUBMISSION;
  }
}

/** Progress step per attachment, capped at 90% until the final submit succeeds. */
export function uploadProgressFor(index: number, total: number): number {
  const safeTotal = Math.max(1, Math.floor(total));
  const safeIndex = Math.min(safeTotal, Math.max(0, Math.floor(index)));
  return Math.min(90, Math.round((safeIndex / safeTotal) * 90));
}

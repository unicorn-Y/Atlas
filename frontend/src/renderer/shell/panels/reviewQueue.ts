import { t } from '../../services/i18n';
/**
 * Forge-style review queue for the Changes/Diff panel.
 *
 * Every transition the composer needs is a pure reducer step, so the queue →
 * publish → error → recovery cycle can be tested without React or the network.
 * Comments are only ever created from what the user typed or clicked; no
 * synthetic review result is inserted here.
 */

export type ReviewPublishMode = 'queue' | 'publish';
export type ReviewQueuePhase = 'idle' | 'publishing' | 'error';

/** Mirrors the line-comment shape ChangesPanel has always used. */
export interface ReviewCommentDraft {
  id: string;
  path: string;
  line: number | null;
  side: 'new' | 'old';
  code: string;
  text: string;
}

export interface ReviewQueueState {
  items: ReviewCommentDraft[];
  mode: ReviewPublishMode;
  phase: ReviewQueuePhase;
  error: string | null;
}

export const emptyReviewQueue: ReviewQueueState = {
  items: [],
  mode: 'publish',
  phase: 'idle',
  error: null,
};

export type ReviewQueueAction =
  | { type: 'add'; item: ReviewCommentDraft }
  | { type: 'edit'; id: string; text: string }
  | { type: 'remove'; id: string }
  | { type: 'clear' }
  | { type: 'setMode'; mode: ReviewPublishMode }
  | { type: 'publish' }
  | { type: 'published' }
  | { type: 'failed'; message: string }
  | { type: 'dismissError' }
  | { type: 'reset' };

function isEditable(state: ReviewQueueState): boolean {
  return state.phase !== 'publishing';
}

export function reviewQueueReducer(state: ReviewQueueState, action: ReviewQueueAction): ReviewQueueState {
  switch (action.type) {
    case 'add': {
      if (!isEditable(state) || !action.item.text.trim()) return state;
      return { ...state, items: [...state.items, action.item] };
    }
    case 'edit': {
      if (!isEditable(state) || !action.text.trim()) return state;
      return { ...state, items: state.items.map((item) => item.id === action.id ? { ...item, text: action.text } : item) };
    }
    case 'remove': {
      if (!isEditable(state)) return state;
      return { ...state, items: state.items.filter((item) => item.id !== action.id) };
    }
    case 'clear': {
      if (!isEditable(state)) return state;
      return { ...state, items: [] };
    }
    case 'setMode': {
      if (!isEditable(state) || action.mode === state.mode) return state;
      return { ...state, mode: action.mode, error: null, phase: state.phase === 'error' ? 'idle' : state.phase };
    }
    case 'publish': {
      if (state.phase === 'publishing' || state.items.length === 0) return state;
      return { ...state, phase: 'publishing', error: null };
    }
    case 'published':
      return { ...state, items: [], phase: 'idle', error: null };
    case 'failed':
      // The queue survives a failed publish so the user can retry with the same content.
      return { ...state, phase: 'error', error: action.message || '发布评审评论失败。' };
    case 'dismissError':
      return state.phase === 'error' ? { ...state, phase: 'idle', error: null } : state;
    case 'reset':
      return { ...state, items: [], phase: 'idle', error: null };
    default:
      return state;
  }
}

export interface ReviewComposerAvailability {
  canSubmit: boolean;
  canPublishQueue: boolean;
  reason?: string;
}

/**
 * Which action buttons may fire. Empty content and a busy queue disable the
 * submit path; a non-empty queue can always be published on its own.
 */
export function reviewComposerAvailability(state: ReviewQueueState, draftText: string, disabledReason?: string): ReviewComposerAvailability {
  if (disabledReason) return { canSubmit: false, canPublishQueue: false, reason: disabledReason };
  if (state.phase === 'publishing') return { canSubmit: false, canPublishQueue: false, reason: '正在发布评论…' };
  const hasDraft = draftText.trim().length > 0;
  const canPublishQueue = state.items.length > 0;
  const canSubmit = state.mode === 'queue' ? hasDraft : hasDraft || canPublishQueue;
  return { canSubmit, canPublishQueue };
}

/** The exact chat message sent to Atlas for a batch of review comments. */
export function formatReviewPrompt(items: readonly ReviewCommentDraft[]): string {
  const body = items.map((comment, index) => {
    const location = `${comment.path}${comment.line ? `:${comment.line}` : ''}`;
    return t(`${index + 1}. \`${location}\`${comment.side === 'old' ? '（删掉的那行）' : ''}\n   代码：\`${(comment.code || '').trim().slice(0, 200)}\`\n   意见：${comment.text.trim()}`);
  }).join('\n');
  return t(`我看了这次的改动，有 ${items.length} 处要调整：\n\n${body}\n\n按这些意见修改，改完说明每一处怎么处理的。`);
}

let commentSequence = 0;

/** Stable-enough id for a composer/line comment inside one renderer session. */
export function createReviewComment(input: Omit<ReviewCommentDraft, 'id'>, now = Date.now()): ReviewCommentDraft {
  commentSequence += 1;
  return { ...input, id: `${now}-${commentSequence}` };
}
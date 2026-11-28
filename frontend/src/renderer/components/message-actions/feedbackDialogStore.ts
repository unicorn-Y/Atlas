import { t } from '../../services/i18n';
import { useSyncExternalStore } from 'react';
import { feedbackState } from './feedbackState';
import { trajectoryPayload, type TrajectorySummary } from './trajectorySnapshot';
import type { FeedbackRating } from './feedbackClient';

export interface FeedbackTarget {
  apiBaseUrl: string;
  conversationId: string;
  messageId: string;
  rating: FeedbackRating;
  runId?: string | null;
}

export interface FeedbackToast {
  /** Monotonic sequence; the owner keys the Toast by it so repeated text restarts. */
  seq: number;
  text: string;
  tone: 'success' | 'warning';
}

export interface FeedbackDialogView {
  target: FeedbackTarget | null;
  /** Selected reason ids (negative ratings only). */
  reasons: readonly string[];
  note: string;
  /** Whether the negative rating carries the desensitized turn summary. */
  includeTrajectory: boolean;
  submitting: boolean;
  error: string | null;
  toast: FeedbackToast | null;
}

const NOTE_LIMIT = 2000;

const INITIAL: FeedbackDialogView = Object.freeze({
  target: null, reasons: Object.freeze([]), note: '', includeTrajectory: false,
  submitting: false, error: null, toast: null,
});

/**
 * Dialog + toast state for structured message feedback. One instance for the
 * whole app: the buttons live in every message row, the dialog is mounted once
 * by the thread host, and only one can be open at a time.
 */
export class FeedbackDialogStore {
  private view: FeedbackDialogView = INITIAL;
  private readonly listeners = new Set<() => void>();
  private toastSeq = 0;

  getSnapshot = (): FeedbackDialogView => this.view;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  open(target: FeedbackTarget): void {
    this.publish({
      target,
      // A like carries no reasons; keep the draft empty either way.
      reasons: [],
      note: '',
      // The desensitized snapshot is strictly opt-in, even for a negative rating.
      includeTrajectory: false,
      submitting: false,
      error: null,
    });
  }

  close(): void {
    if (!this.view.target) return;
    this.publish({ ...INITIAL, toast: this.view.toast });
  }

  toggleReason(id: string): void {
    if (!this.view.target || this.view.target.rating !== 'negative' || this.view.submitting) return;
    const reasons = this.view.reasons.includes(id)
      ? this.view.reasons.filter((reason) => reason !== id)
      : [...this.view.reasons, id];
    this.publish({ reasons });
  }

  setNote(note: string): void {
    if (!this.view.target || this.view.submitting) return;
    this.publish({ note: note.slice(0, NOTE_LIMIT) });
  }

  setIncludeTrajectory(include: boolean): void {
    if (!this.view.target || this.view.target.rating !== 'negative') return;
    this.publish({ includeTrajectory: include });
  }

  dismissToast(seq: number): void {
    if (this.view.toast?.seq !== seq) return;
    this.publish({ toast: null });
  }

  /**
   * Submit the open draft.
   * @param trajectory - structural summary of the rated turn, computed by the
   * host from the run's events. Only attached for a negative rating with the
   * opt-in checkbox on; a positive rating never sends it.
   */
  async submit(trajectory?: TrajectorySummary | null): Promise<boolean> {
    const target = this.view.target;
    if (!target || this.view.submitting) return false;
    if (target.rating === 'negative' && this.view.includeTrajectory && !trajectory) {
      this.publish({ error: '这一轮的轨迹摘要还不可用，可以先取消勾选再提交。' });
      return false;
    }
    this.publish({ submitting: true, error: null });
    const attach = target.rating === 'negative' && this.view.includeTrajectory && trajectory;
    const result = await feedbackState.rate(target.apiBaseUrl, {
      conversation_id: target.conversationId,
      message_id: target.messageId,
      rating: target.rating,
      reasons: target.rating === 'negative' ? [...this.view.reasons] : [],
      note: this.view.note.trim(),
      run_id: target.runId ?? null,
      expected_version: feedbackState.item(target.conversationId, target.messageId)?.version ?? null,
      ...(attach ? trajectoryPayload(attach) : {}),
    });
    if (result.ok) {
      this.showToast(t("已记录反馈，谢谢"), 'success');
      this.publish({ ...INITIAL, toast: this.view.toast });
      return true;
    }
    if (result.code === 'version-conflict') {
      this.showToast(result.message, 'warning');
      this.publish({ ...INITIAL, toast: this.view.toast });
      return false;
    }
    this.publish({ submitting: false, error: result.message });
    return false;
  }

  /** Test hook: drop the draft and any toast. */
  reset(): void {
    this.view = INITIAL;
    for (const listener of this.listeners) {
      try { listener(); } catch (error) { console.error('[feedback-dialog] subscriber threw:', error); }
    }
  }

  private showToast(text: string, tone: FeedbackToast['tone']): void {
    this.toastSeq += 1;
    this.publish({ toast: { seq: this.toastSeq, text, tone } });
  }

  private publish(patch: Partial<FeedbackDialogView>): void {
    this.view = Object.freeze({ ...this.view, ...patch });
    for (const listener of this.listeners) {
      try { listener(); } catch (error) { console.error('[feedback-dialog] subscriber threw:', error); }
    }
  }
}

export const feedbackDialog = new FeedbackDialogStore();

export function useFeedbackDialog(): FeedbackDialogView {
  return useSyncExternalStore(feedbackDialog.subscribe, feedbackDialog.getSnapshot, feedbackDialog.getSnapshot);
}

export const feedbackNoteLimit = NOTE_LIMIT;
import { useEffect, useReducer } from 'react';
import { PendingQuestionCard } from './PendingQuestionCard';
import {
  clearQuestionDraft, hasDraftAnswers, loadQuestionDraft, migrateLegacyQuestionDraft, parsePendingQuestions,
  pendingQuestionReducer, questionDraftKey, legacyQuestionDraftKey, saveQuestionDraft,
  serializeAnswers, type DraftStorage, type PendingQuestionState,
} from './pendingQuestion';

export interface PendingQuestionBoundProps {
  runId: string;
  eventId: string;
  data: Record<string, unknown>;
  storage: DraftStorage;
  /**
   * Send the serialized answer through the existing `input.response` channel.
   * Return `false` when the channel did not accept it (the store refuses to
   * record an answer it could not send), so the card can show its failed state.
   */
  onAnswer: (value: string) => boolean | void;
  onStopRun: () => void;
  allowStop?: boolean;
  title?: string;
}

/**
 * Stateful bridge between one `input.required` event and the draft reducer:
 * draft persistence (including a one-time migration of Wave 7's inline
 * `atlas.question-draft.*`), submit/failed/cancel transitions, and the
 * stop-run escape hatch. Used by both the standalone host and the production
 * `TimelineRow` question node.
 */
export function PendingQuestionBound({
  runId, eventId, data, storage, onAnswer, onStopRun, allowStop = true, title,
}: PendingQuestionBoundProps) {
  const questions = parsePendingQuestions(data);
  const key = questionDraftKey(runId, eventId);
  const [state, dispatch] = useReducer(
    pendingQuestionReducer,
    { questions, key, storage, runId, eventId },
    (init): PendingQuestionState => {
      const existing = loadQuestionDraft(init.storage, init.key, init.questions);
      if (hasDraftAnswers(existing)) return existing;
      return migrateLegacyQuestionDraft(
        init.storage,
        legacyQuestionDraftKey(init.runId, init.eventId),
        init.key,
        init.questions,
      ) ?? existing;
    },
  );

  // Persist every editable state; a terminal card never restores as fillable.
  useEffect(() => {
    if (state.status === 'idle' || state.status === 'failed') saveQuestionDraft(storage, key, state);
    else clearQuestionDraft(storage, key);
  }, [key, state, storage]);

  const submit = () => {
    const value = serializeAnswers(state);
    dispatch({ type: 'submit' });
    try {
      const accepted = onAnswer(value);
      if (accepted === false) {
        dispatch({ type: 'failed', error: '回答没有送达后端，连接可能已断开。草稿已保留，可以重试。' });
        return;
      }
      dispatch({ type: 'submitted' });
      clearQuestionDraft(storage, key);
    } catch (error) {
      dispatch({ type: 'failed', error: error instanceof Error ? error.message : '提交失败，请重试。' });
    }
  };

  const cancel = () => {
    clearQuestionDraft(storage, key);
    dispatch({ type: 'cancel' });
  };

  return <PendingQuestionCard
    state={state}
    dispatch={dispatch}
    title={title}
    onSubmit={submit}
    onCancel={cancel}
    onStopRun={allowStop ? () => { clearQuestionDraft(storage, key); onStopRun(); } : undefined}
  />;
}

export default PendingQuestionBound;
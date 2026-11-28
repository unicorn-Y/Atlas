import { t } from '../../services/i18n';
import { useMemo } from 'react';
import { useAtlasStore } from '../../store/useAtlasStore';
import { PendingQuestionCard } from './PendingQuestionCard';
import { PendingQuestionBound } from './PendingQuestionBound';
import { browserStorage } from './PendingInteractionHost';
import {
  answersFromSerialized, parsePendingQuestions, pendingAnswerKey, type PendingQuestion, type PendingQuestionState,
} from './pendingQuestion';
import type { AgentEvent } from '../../../types/runtime';

const TERMINAL = new Set(['completed', 'failed', 'cancelled']);
const NOOP_DISPATCH = () => undefined;

/**
 * Production node for one `input.required` user question inside the timeline.
 *
 * The row owns exactly one card for its own event (never the newest pending
 * question, so multiple question rows cannot duplicate a card):
 *
 * - unanswered + run alive → the editable `PendingQuestionBound` card, which
 *   persists a draft, submits through `answerInput`/`input.response`, and can
 *   cancel with cleanup or stop the run;
 * - already answered (store `answers[event.id]`) → the submitted summary;
 * - unanswered + run finished → the old read-only “任务已经结束” note, so a
 *   replayed history turn does not offer an answer that can never arrive.
 *
 * `proposal` / `plan-review` events never reach this component; their branches
 * stay in the ConversationActivity registry.
 */
export function PendingQuestionRow({ event, onStopRun }: {
  event: AgentEvent;
  /** Host override for the stop action; defaults to the store's active-run stop. */
  onStopRun?: () => void;
}) {
  const questions = useMemo(() => parsePendingQuestions(event.data), [event]);
  const answerKey = pendingAnswerKey(event);
  const answer = useAtlasStore((state) => state.answers[answerKey]);
  const runStatus = useAtlasStore((state) => state.runs.find((run) => run.id === event.runId)?.status);
  const stopTask = useAtlasStore((state) => state.stopTask);

  if (answer !== undefined) {
    return <PendingQuestionCard
      title={t("Atlas 的问题已回答")}
      state={submittedState(questions, answer)}
      dispatch={NOOP_DISPATCH}
    />;
  }
  if (runStatus && TERMINAL.has(runStatus)) {
    return <FinishedQuestionNote questions={questions} />;
  }
  return <PendingQuestionBound
    runId={event.runId}
    eventId={answerKey}
    data={event.data}
    storage={browserStorage()}
    onAnswer={(value) => {
      useAtlasStore.getState().answerInput(event.runId, answerKey, value);
      // `answerInput` records the answer only after the socket accepted it; a
      // missing entry means the response never left, which the card shows as
      // its failed state (draft retained for retry).
      return useAtlasStore.getState().answers[answerKey] !== undefined;
    }}
    onStopRun={() => { (onStopRun ?? stopTask)(); }}
  />;
}

function submittedState(questions: readonly PendingQuestion[], answer: string): PendingQuestionState {
  return {
    questions,
    answers: answersFromSerialized(questions, answer),
    activeId: null,
    status: 'submitted',
    error: null,
  };
}

function FinishedQuestionNote({ questions }: { questions: readonly PendingQuestion[] }) {
  return <div className="my-4 rounded-xl card-surface px-4 py-3 text-[13px]">
    <p className="m-0 text-[13.5px] font-medium text-fg-2">
      {questions.length ? questions.map((question) => question.header || question.question).join(' / ') : t("Atlas 的提问")}
    </p>
    <p className="m-0 mt-1 text-[12.5px] text-fg-3">{t(`任务已经结束，这个问题不再需要回答。`)}</p>
  </div>;
}

export default PendingQuestionRow;
import { useAtlasStore } from '../../store/useAtlasStore';
import { PendingQuestionBound } from './PendingQuestionBound';
import {
  findPendingQuestionEvent, parsePendingQuestions, runAcceptsAnswers, type DraftStorage,
} from './pendingQuestion';
import type { AgentEvent } from '../../../types/runtime';

const EMPTY_EVENTS: AgentEvent[] = [];
const EMPTY_ANSWERS: Record<string, string | undefined> = {};

export interface PendingInteractionHostProps {
  /** Overrides for tests and embedded surfaces; omitted values come from the store. */
  runId?: string;
  events?: readonly AgentEvent[];
  answers?: Readonly<Record<string, string | undefined>>;
  runStatus?: string;
  storage?: DraftStorage;
  onAnswer?: (value: string) => void;
  onStopRun?: () => void;
  /** Hide the "停止任务" escape hatch. */
  allowStop?: boolean;
}

/**
 * Standalone host for the newest unanswered `input.required` on a run.
 *
 * The production timeline uses {@link PendingQuestionRow} instead, so each
 * question row owns exactly its own card (a host mounted per row would render
 * the newest pending question in every row). This host remains the domain
 * entry point for surfaces that show one pending prompt outside the thread.
 */
export function PendingInteractionHost({
  runId, events, answers, runStatus, storage, onAnswer, onStopRun, allowStop = true,
}: PendingInteractionHostProps) {
  const storeRun = useAtlasStore((state) => state.runs.find((run) => run.id === state.activeRunId));
  const storeAnswers = useAtlasStore((state) => state.answers);
  const answerInput = useAtlasStore((state) => state.answerInput);
  const stopTask = useAtlasStore((state) => state.stopTask);

  const effectiveRunId = runId ?? storeRun?.id ?? '';
  const effectiveEvents = events ?? storeRun?.events ?? EMPTY_EVENTS;
  const effectiveAnswers = answers ?? storeAnswers ?? EMPTY_ANSWERS;
  const effectiveStatus = runStatus ?? storeRun?.status;
  const draftStorage = storage ?? browserStorage();

  const pending = findPendingQuestionEvent(effectiveEvents, effectiveAnswers);
  const accepts = runAcceptsAnswers(effectiveStatus);

  if (!pending || !effectiveRunId || !accepts) return null;
  return <PendingQuestionBound
    key={`${effectiveRunId}:${pending.id}`}
    runId={effectiveRunId}
    eventId={pending.answerKey}
    data={pending.data}
    storage={draftStorage}
    onAnswer={(value) => {
      if (onAnswer) { onAnswer(value); return true; }
      answerInput(effectiveRunId, pending.answerKey, value);
      return useAtlasStore.getState().answers[pending.answerKey] !== undefined;
    }}
    onStopRun={() => {
      if (onStopRun) onStopRun();
      else stopTask();
    }}
    allowStop={allowStop}
  />;
}

export function browserStorage(): DraftStorage {
  try {
    if (typeof window !== 'undefined' && window.localStorage) return window.localStorage;
  } catch { /* storage can be disabled by policy */ }
  return { getItem: () => null, setItem: () => undefined, removeItem: () => undefined };
}

/** Questions parsed from one event; a row uses it for its read-only state. */
export const questionsOf = (data: Record<string, unknown>) => parsePendingQuestions(data);

export default PendingInteractionHost;
import { t } from '../../services/i18n';
/**
 * Pending `user-question` domain (Atlas's `input.required` channel).
 *
 * The backend pauses a run and waits for one string (see
 * `run_drive.input_callback`); a `request_user_input` call may carry up to
 * three questions, each with options, multi-select and free text. This module
 * owns the part that was previously inline state in `ConversationActivity`:
 *
 * - one normalized question shape regardless of how the event was built;
 * - a reducer with explicit `submit`, `fail`, `cancel` and `skip` states, so a
 *   cancelled draft cannot be mistaken for an answered one;
 * - serialization that matches the kernel's expectations (a bare string for a
 *   single text answer, a JSON array for multi-select, a JSON object for a
 *   batch of questions);
 * - draft persistence with a key per run+event, plus cleanup on submit/cancel.
 */

export interface PendingQuestionOption {
  label: string;
  description: string;
}

export interface PendingQuestion {
  id: string;
  header: string;
  question: string;
  multiSelect: boolean;
  options: PendingQuestionOption[];
}

export interface PendingAnswer {
  selected: readonly string[];
  custom: string;
  skipped: boolean;
}

export type PendingStatus = 'idle' | 'submitting' | 'submitted' | 'failed' | 'cancelled';

export interface PendingQuestionState {
  questions: readonly PendingQuestion[];
  answers: Readonly<Record<string, PendingAnswer>>;
  activeId: string | null;
  status: PendingStatus;
  error: string | null;
}

export type PendingQuestionAction =
  | { type: 'select'; questionId: string; option: string }
  | { type: 'toggle'; questionId: string; option: string }
  | { type: 'custom'; questionId: string; text: string }
  | { type: 'skip'; questionId: string }
  | { type: 'unskip'; questionId: string }
  | { type: 'focus'; questionId: string }
  | { type: 'submit' }
  | { type: 'submitted' }
  | { type: 'failed'; error: string }
  | { type: 'cancel' }
  | { type: 'reset' };

const EMPTY_ANSWER: PendingAnswer = Object.freeze({ selected: Object.freeze([]), custom: '', skipped: false });

function optionList(value: unknown): PendingQuestionOption[] {
  if (!Array.isArray(value)) return [];
  const output: PendingQuestionOption[] = [];
  for (const raw of value) {
    if (typeof raw === 'string') {
      const label = raw.trim();
      if (label) output.push({ label, description: '' });
      continue;
    }
    if (!raw || typeof raw !== 'object') continue;
    const item = raw as { label?: unknown; description?: unknown };
    const label = typeof item.label === 'string' ? item.label.trim() : '';
    if (!label) continue;
    const description = typeof item.description === 'string' ? item.description.trim() : '';
    output.push({ label, description });
  }
  return output;
}

/**
 * Normalize the payload of one `input.required` event. Supports both the batch
 * form (`data.questions`) and the single form (`data.question` + `data.options`)
 * the kernel emits per question.
 */
export function parsePendingQuestions(data: Record<string, unknown>): PendingQuestion[] {
  const raw = Array.isArray(data.questions) ? data.questions : [data];
  const output: PendingQuestion[] = [];
  raw.forEach((value, index) => {
    if (!value || typeof value !== 'object') return;
    const item = value as Record<string, unknown>;
    const question = typeof item.question === 'string' ? item.question.trim() : '';
    if (!question) return;
    const id = typeof item.id === 'string' && item.id.trim() ? item.id.trim() : `question-${index + 1}`;
    output.push({
      id,
      header: typeof item.header === 'string' ? item.header.trim() : '',
      question,
      multiSelect: item.multi_select === true || item.multiSelect === true,
      options: optionList(item.options),
    });
  });
  return output;
}

/** Fresh draft for a question set; nothing selected and nothing skipped. */
export function createQuestionDraft(questions: readonly PendingQuestion[]): PendingQuestionState {
  const answers: Record<string, PendingAnswer> = {};
  for (const question of questions) answers[question.id] = EMPTY_ANSWER;
  return {
    questions,
    answers,
    activeId: questions[0]?.id ?? null,
    status: 'idle',
    error: null,
  };
}

function answerOf(state: PendingQuestionState, questionId: string): PendingAnswer {
  return state.answers[questionId] ?? EMPTY_ANSWER;
}

function withAnswer(state: PendingQuestionState, questionId: string, answer: PendingAnswer): PendingQuestionState {
  return { ...state, answers: { ...state.answers, [questionId]: answer }, error: null };
}

/** Pure state machine for one pending question card. */
export function pendingQuestionReducer(state: PendingQuestionState, action: PendingQuestionAction): PendingQuestionState {
  if (state.status === 'submitted' && action.type !== 'reset') return state;
  if (state.status === 'submitting' && action.type !== 'submitted' && action.type !== 'failed' && action.type !== 'cancel') return state;
  switch (action.type) {
    case 'select': {
      const answer = answerOf(state, action.questionId);
      return withAnswer(state, action.questionId, {
        ...answer,
        selected: [action.option],
        skipped: false,
      });
    }
    case 'toggle': {
      const answer = answerOf(state, action.questionId);
      const selected = answer.selected.includes(action.option)
        ? answer.selected.filter((value) => value !== action.option)
        : [...answer.selected, action.option];
      return withAnswer(state, action.questionId, { ...answer, selected, skipped: false });
    }
    case 'custom': {
      const answer = answerOf(state, action.questionId);
      return withAnswer(state, action.questionId, {
        ...answer,
        custom: action.text,
        skipped: false,
        // A free-text answer replaces a single-choice selection, mirroring the
        // "其他（自填）" input; multi-select keeps its checkboxes.
        selected: state.questions.find((question) => question.id === action.questionId)?.multiSelect
          ? answer.selected
          : [],
      });
    }
    case 'skip': {
      const answer = answerOf(state, action.questionId);
      return withAnswer(state, action.questionId, { ...answer, selected: [], custom: '', skipped: true });
    }
    case 'unskip': {
      const answer = answerOf(state, action.questionId);
      return withAnswer(state, action.questionId, { ...answer, skipped: false });
    }
    case 'focus':
      return { ...state, activeId: action.questionId };
    case 'submit':
      return { ...state, status: 'submitting', error: null };
    case 'submitted':
      return { ...state, status: 'submitted', error: null };
    case 'failed':
      return { ...state, status: 'failed', error: action.error };
    case 'cancel':
      return {
        ...createQuestionDraft(state.questions),
        status: 'cancelled',
      };
    case 'reset':
      return createQuestionDraft(state.questions);
    default:
      return state;
  }
}

/** Whether one question has an answer (selected option, custom text, or skip). */
export function isQuestionAnswered(_question: PendingQuestion, answer: PendingAnswer | undefined): boolean {
  if (!answer) return false;
  if (answer.skipped) return true;
  if (answer.custom.trim()) return true;
  return answer.selected.length > 0;
}

/** Whether the whole draft can be submitted. */
export function isDraftComplete(state: PendingQuestionState): boolean {
  return state.questions.length > 0
    && state.questions.every((question) => isQuestionAnswered(question, state.answers[question.id]));
}

/** Human-readable answer for one question (used by the answered summary). */
export function answerText(_question: PendingQuestion, answer: PendingAnswer | undefined): string {
  if (!answer || answer.skipped) return t("已跳过");
  const values = [...answer.selected];
  const custom = answer.custom.trim();
  if (custom && !values.includes(custom)) values.push(custom);
  return values.join('、') || '已跳过';
}

/**
 * Value the backend should receive.
 *
 * - one question, multi-select → JSON array of selected labels (+ custom)
 * - one question, single/text → the bare answer string (the kernel stores a
 *   string for single questions; a multi-select single question is decoded by
 *   the kernel when it is valid JSON)
 * - several questions → JSON object of `id → answer`
 */
export function serializeAnswers(state: PendingQuestionState): string {
  const entry = (question: PendingQuestion): string | string[] => {
    const answer = answerOf(state, question.id);
    if (answer?.skipped) return question.multiSelect ? [] : '';
    const custom = answer?.custom.trim() ?? '';
    if (question.multiSelect) {
      const values = [...(answer?.selected ?? [])];
      if (custom && !values.includes(custom)) values.push(custom);
      return values;
    }
    return custom || answer?.selected[0] || '';
  };
  if (state.questions.length === 1) {
    const value = entry(state.questions[0]!);
    return Array.isArray(value) ? JSON.stringify(value) : value;
  }
  const payload: Record<string, string | string[]> = {};
  for (const question of state.questions) payload[question.id] = entry(question);
  return JSON.stringify(payload);
}

export const legacyQuestionDraftKey = (runId: string, eventId: string): string => `atlas.question-draft.${runId}.${eventId}`;

export const questionDraftKey = (runId: string, eventId: string): string => `atlas.pending-question.${runId}.${eventId}`;

export interface DraftStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

/** Persisted draft shape: answers only; status is never restored as submitted. */
interface StoredDraft {
  answers: Record<string, { selected?: unknown; custom?: unknown; skipped?: unknown }>;
}

export function saveQuestionDraft(storage: DraftStorage, key: string, state: PendingQuestionState): void {
  const answers: StoredDraft['answers'] = {};
  for (const question of state.questions) {
    const answer = answerOf(state, question.id);
    answers[question.id] = { selected: [...answer.selected], custom: answer.custom, skipped: answer.skipped };
  }
  try { storage.setItem(key, JSON.stringify({ answers })); } catch { /* storage may be disabled */ }
}

export function loadQuestionDraft(storage: DraftStorage, key: string, questions: readonly PendingQuestion[]): PendingQuestionState {
  const base = createQuestionDraft(questions);
  let raw: string | null = null;
  try { raw = storage.getItem(key); } catch { return base; }
  if (!raw) return base;
  try {
    const parsed = JSON.parse(raw) as StoredDraft;
    const answers = { ...base.answers };
    for (const question of questions) {
      const stored = parsed.answers?.[question.id];
      if (!stored) continue;
      answers[question.id] = {
        selected: Array.isArray(stored.selected)
          ? stored.selected.filter((value): value is string => typeof value === 'string')
          : [],
        custom: typeof stored.custom === 'string' ? stored.custom : '',
        skipped: stored.skipped === true,
      };
    }
    return { ...base, answers };
  } catch {
    return base;
  }
}

export function clearQuestionDraft(storage: DraftStorage, key: string): void {
  try { storage.removeItem(key); } catch { /* storage may be disabled */ }
}

/** The key `answers`/`input.response` use: the backend's `data.event_id`, not the envelope id. */
export function pendingAnswerKey(event: { id: string; data: Record<string, unknown> }): string {
  const explicit = event.data.event_id;
  return typeof explicit === 'string' && explicit.trim() ? explicit.trim() : event.id;
}

/**
 * Find the newest unanswered `input.required` still waiting on a run.
 * Plan-review questions and background-session proposals use their own cards,
 * so they are not pending questions here. `answerKey` is the id the store and
 * the backend correlate on.
 */
export function findPendingQuestionEvent(
  events: readonly { type: string; id: string; data: Record<string, unknown> }[],
  answers: Readonly<Record<string, string | undefined>>,
): { id: string; data: Record<string, unknown>; answerKey: string } | null {
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index]!;
    if (event.type !== 'input.required') continue;
    if (event.data.proposal === true || event.data.intent === 'plan-review') continue;
    const answerKey = pendingAnswerKey(event);
    if (answers[answerKey] !== undefined || answers[event.id] !== undefined) continue;
    return { ...event, answerKey };
  }
  return null;
}

/** Whether a run is still able to accept an answer. */
export function runAcceptsAnswers(status: string | undefined): boolean {
  return status !== undefined && !['completed', 'failed', 'cancelled'].includes(status);
}
/** Whether a draft carries anything the user typed/selected/skipped. */
export function hasDraftAnswers(state: PendingQuestionState): boolean {
  return state.questions.some((question) => {
    const answer = state.answers[question.id];
    return Boolean(answer && (answer.skipped || answer.custom.trim() || answer.selected.length));
  });
}

/**
 * Rebuild answer state from the string the store recorded after a successful
 * `input.response` (or from a replayed history payload), so a submitted card
 * can show its summary after a re-render.
 *
 * Accepts the three wire shapes produced by {@link serializeAnswers}: a bare
 * string, a JSON array for one multi-select question, and a JSON object for a
 * batch. Anything unparsable is treated as the first question's free text.
 */
export function answersFromSerialized(
  questions: readonly PendingQuestion[],
  value: string,
): Record<string, PendingAnswer> {
  const empty = () => Object.fromEntries(questions.map((question) => [question.id, EMPTY_ANSWER])) as Record<string, PendingAnswer>;
  const output = empty();
  if (!value) return output;
  let parsed: unknown = null;
  try { parsed = JSON.parse(value); } catch { parsed = null; }

  const fromValue = (_question: PendingQuestion, raw: unknown): PendingAnswer => {
    if (Array.isArray(raw)) {
      const selected = raw.filter((item): item is string => typeof item === 'string');
      return { selected, custom: '', skipped: false };
    }
    if (typeof raw === 'string') {
      return { selected: [], custom: raw, skipped: raw.trim() === '已跳过' };
    }
    return EMPTY_ANSWER;
  };

  if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
    const record = parsed as Record<string, unknown>;
    for (const question of questions) {
      if (question.id in record) output[question.id] = fromValue(question, record[question.id]);
    }
    return output;
  }
  const first = questions[0];
  if (!first) return output;
  output[first.id] = fromValue(first, parsed ?? value);
  return output;
}

/**
 * Wave 7's inline question card stored drafts as `{texts, selected}` under
 * `atlas.question-draft.<run>.<event>`. Read that once, translate it into the
 * new answer shape, and remove the old key so an upgrade does not lose an
 * in-progress answer (and does not leave two draft ledgers behind).
 */
export function migrateLegacyQuestionDraft(
  storage: DraftStorage,
  legacyKey: string,
  developmentKey: string,
  questions: readonly PendingQuestion[],
): PendingQuestionState | null {
  let raw: string | null = null;
  try { raw = storage.getItem(legacyKey); } catch { return null; }
  if (!raw) return null;
  type LegacyDraft = { texts?: Record<string, unknown>; selected?: Record<string, unknown> };
  let parsed: LegacyDraft | null = null;
  try { parsed = JSON.parse(raw) as LegacyDraft; } catch { parsed = null; }
  if (!parsed) {
    clearQuestionDraft(storage, legacyKey);
    return null;
  }
  const answers: Record<string, PendingAnswer> = {};
  for (const question of questions) {
    const selectedRaw = parsed.selected?.[question.id];
    const selected = Array.isArray(selectedRaw)
      ? selectedRaw.filter((item): item is string => typeof item === 'string')
      : [];
    const custom = typeof parsed.texts?.[question.id] === 'string' ? String(parsed.texts[question.id]) : '';
    answers[question.id] = { selected, custom, skipped: false };
  }
  const state: PendingQuestionState = {
    questions,
    answers,
    activeId: questions[0]?.id ?? null,
    status: 'idle',
    error: null,
  };
  if (!hasDraftAnswers(state)) {
    clearQuestionDraft(storage, legacyKey);
    return null;
  }
  saveQuestionDraft(storage, developmentKey, state);
  clearQuestionDraft(storage, legacyKey);
  return state;
}

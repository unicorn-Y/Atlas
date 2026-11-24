import { describe, expect, it } from 'vitest';
import {
  answerText, createQuestionDraft, findPendingQuestionEvent, isDraftComplete, isQuestionAnswered,
  answersFromSerialized, hasDraftAnswers, loadQuestionDraft, legacyQuestionDraftKey,
  migrateLegacyQuestionDraft, parsePendingQuestions, pendingAnswerKey, pendingQuestionReducer,
  questionDraftKey, runAcceptsAnswers, saveQuestionDraft, clearQuestionDraft, serializeAnswers,
  type DraftStorage,
} from './pendingQuestion';

const SINGLE = {
  id: 'q1', header: '目标', question: '这次要改哪个模块？',
  options: [{ label: '前端', description: '渲染层' }, { label: '后端' }],
};
const MULTI = {
  id: 'q2', header: '范围', question: '要跑哪些检查？', multi_select: true,
  options: ['lint', 'test', { label: 'typecheck', description: '严格类型' }],
};

function memoryStorage(): DraftStorage & { data: Map<string, string> } {
  const data = new Map<string, string>();
  return {
    data,
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => { data.set(key, value); },
    removeItem: (key) => { data.delete(key); },
  };
}

describe('parsePendingQuestions', () => {
  it('normalizes the single-question and batch forms', () => {
    const single = parsePendingQuestions({ question: '  选哪个？ ', options: ['A', { label: 'B', description: ' 说明 ' }, '', { nope: 1 }], header: ' 标题 ' });
    expect(single).toEqual([{
      id: 'question-1', header: '标题', question: '选哪个？', multiSelect: false,
      options: [{ label: 'A', description: '' }, { label: 'B', description: '说明' }],
    }]);

    const batch = parsePendingQuestions({ questions: [SINGLE, { id: 'bad' }, MULTI] });
    expect(batch.map((question) => question.id)).toEqual(['q1', 'q2']);
    expect(batch[1]!.multiSelect).toBe(true);
    expect(batch[1]!.options.map((option) => option.label)).toEqual(['lint', 'test', 'typecheck']);
  });

  it('drops empty or malformed payloads instead of inventing a question', () => {
    expect(parsePendingQuestions({})).toEqual([]);
    expect(parsePendingQuestions({ questions: [null, 'x', { question: '   ' }] })).toEqual([]);
  });
});

describe('pendingQuestionReducer', () => {
  const base = () => createQuestionDraft(parsePendingQuestions({ questions: [SINGLE, MULTI] }));

  it('selects single options, toggles multi options and supports custom text', () => {
    let state = base();
    state = pendingQuestionReducer(state, { type: 'select', questionId: 'q1', option: '前端' });
    expect(state.answers.q1?.selected).toEqual(['前端']);
    state = pendingQuestionReducer(state, { type: 'select', questionId: 'q1', option: '后端' });
    expect(state.answers.q1?.selected).toEqual(['后端']);
    // Custom text replaces a single choice but keeps multi selections.
    state = pendingQuestionReducer(state, { type: 'custom', questionId: 'q1', text: '桌面端' });
    expect(state.answers.q1).toMatchObject({ selected: [], custom: '桌面端' });
    state = pendingQuestionReducer(state, { type: 'toggle', questionId: 'q2', option: 'lint' });
    state = pendingQuestionReducer(state, { type: 'toggle', questionId: 'q2', option: 'test' });
    state = pendingQuestionReducer(state, { type: 'toggle', questionId: 'q2', option: 'lint' });
    expect(state.answers.q2?.selected).toEqual(['test']);
    state = pendingQuestionReducer(state, { type: 'custom', questionId: 'q2', text: 'bench' });
    expect(state.answers.q2).toMatchObject({ selected: ['test'], custom: 'bench' });
  });

  it('skip clears the answer and counts as answered; unskip reverses it', () => {
    let state = base();
    expect(isQuestionAnswered(state.questions[0]!, state.answers.q1)).toBe(false);
    state = pendingQuestionReducer(state, { type: 'select', questionId: 'q1', option: '前端' });
    state = pendingQuestionReducer(state, { type: 'skip', questionId: 'q1' });
    expect(state.answers.q1).toEqual({ selected: [], custom: '', skipped: true });
    expect(isQuestionAnswered(state.questions[0]!, state.answers.q1)).toBe(true);
    state = pendingQuestionReducer(state, { type: 'unskip', questionId: 'q1' });
    expect(isQuestionAnswered(state.questions[0]!, state.answers.q1)).toBe(false);
    expect(answerText(state.questions[0]!, state.answers.q1)).toBe('已跳过');
  });

  it('walks submit → submitted, submit → failed, and cancel → cancelled with a cleared draft', () => {
    let state = base();
    state = pendingQuestionReducer(state, { type: 'select', questionId: 'q1', option: '前端' });
    state = pendingQuestionReducer(state, { type: 'toggle', questionId: 'q2', option: 'test' });
    expect(isDraftComplete(state)).toBe(true);
    state = pendingQuestionReducer(state, { type: 'submit' });
    expect(state.status).toBe('submitting');
    // Editing while submitting is refused.
    const frozen = pendingQuestionReducer(state, { type: 'select', questionId: 'q1', option: '后端' });
    expect(frozen).toBe(state);
    state = pendingQuestionReducer(state, { type: 'failed', error: '网络断了' });
    expect(state).toMatchObject({ status: 'failed', error: '网络断了' });
    state = pendingQuestionReducer(state, { type: 'submit' });
    state = pendingQuestionReducer(state, { type: 'submitted' });
    expect(state.status).toBe('submitted');
    expect(state.answers.q1?.selected).toEqual(['前端']);

    // Cancel is a draft action: a submitted card keeps its summary.
    expect(pendingQuestionReducer(state, { type: 'cancel' }).status).toBe('submitted');
    let draft = base();
    draft = pendingQuestionReducer(draft, { type: 'select', questionId: 'q1', option: '前端' });
    const cancelled = pendingQuestionReducer(draft, { type: 'cancel' });
    expect(cancelled.status).toBe('cancelled');
    expect(cancelled.answers.q1).toEqual({ selected: [], custom: '', skipped: false });
    const reopened = pendingQuestionReducer(cancelled, { type: 'reset' });
    expect(reopened).toMatchObject({ status: 'idle', error: null, activeId: 'q1' });
  });

  it('tracks the focused question and rejects incomplete drafts', () => {
    let state = base();
    state = pendingQuestionReducer(state, { type: 'focus', questionId: 'q2' });
    expect(state.activeId).toBe('q2');
    state = pendingQuestionReducer(state, { type: 'select', questionId: 'q1', option: '前端' });
    expect(isDraftComplete(state)).toBe(false);
    expect(isDraftComplete(createQuestionDraft([]))).toBe(false);
  });
});

describe('serializeAnswers', () => {
  const stateFor = (payload: Record<string, unknown>) => createQuestionDraft(parsePendingQuestions(payload));

  it('sends a bare string for a single free-text question', () => {
    let state = stateFor({ question: '叫什么？' });
    state = pendingQuestionReducer(state, { type: 'custom', questionId: 'question-1', text: '  Atlas  ' });
    expect(serializeAnswers(state)).toBe('Atlas');
  });

  it('sends a JSON array for a single multi-select question, including custom text', () => {
    let state = stateFor(MULTI);
    state = pendingQuestionReducer(state, { type: 'toggle', questionId: 'q2', option: 'lint' });
    state = pendingQuestionReducer(state, { type: 'toggle', questionId: 'q2', option: 'typecheck' });
    state = pendingQuestionReducer(state, { type: 'custom', questionId: 'q2', text: 'bench' });
    expect(JSON.parse(serializeAnswers(state))).toEqual(['lint', 'typecheck', 'bench']);
  });

  it('sends a JSON object for a batch and keeps skipped entries empty', () => {
    let state = stateFor({ questions: [SINGLE, MULTI] });
    state = pendingQuestionReducer(state, { type: 'select', questionId: 'q1', option: '后端' });
    state = pendingQuestionReducer(state, { type: 'skip', questionId: 'q2' });
    expect(JSON.parse(serializeAnswers(state))).toEqual({ q1: '后端', q2: [] });
  });

  it('serializes a skipped single question to the empty string', () => {
    let state = stateFor(SINGLE);
    state = pendingQuestionReducer(state, { type: 'skip', questionId: 'q1' });
    expect(serializeAnswers(state)).toBe('');
  });
});

describe('draft persistence and pending lookup', () => {
  it('round-trips answers, ignores corrupt data and clears on demand', () => {
    const storage = memoryStorage();
    const key = questionDraftKey('run-1', 'ev-1');
    let state = createQuestionDraft(parsePendingQuestions({ questions: [SINGLE, MULTI] }));
    state = pendingQuestionReducer(state, { type: 'custom', questionId: 'q1', text: '草稿' });
    state = pendingQuestionReducer(state, { type: 'toggle', questionId: 'q2', option: 'lint' });
    saveQuestionDraft(storage, key, state);
    const restored = loadQuestionDraft(storage, key, state.questions);
    expect(restored.answers.q1?.custom).toBe('草稿');
    expect(restored.answers.q2?.selected).toEqual(['lint']);
    expect(restored.status).toBe('idle');

    storage.setItem(key, '{not json');
    expect(loadQuestionDraft(storage, key, state.questions).answers.q1?.custom).toBe('');
    clearQuestionDraft(storage, key);
    expect(storage.getItem(key)).toBeNull();
  });

  it('finds the newest unanswered question and ignores proposals, plan review and answered ones', () => {
    const events = [
      { type: 'input.required', id: 'q-old', data: { question: '旧问题' } },
      { type: 'input.required', id: 'proposal', data: { proposal: true, question: '建议另开会话' } },
      { type: 'input.required', id: 'plan', data: { intent: 'plan-review', question: '批准计划？' } },
      { type: 'input.required', id: 'q-new', data: { question: '新问题' } },
      { type: 'message.completed', id: 'm', data: {} },
    ];
    expect(findPendingQuestionEvent(events, {})?.id).toBe('q-new');
    expect(findPendingQuestionEvent(events, { 'q-new': '答过了' })?.id).toBe('q-old');
    expect(findPendingQuestionEvent(events, { 'q-new': 'x', 'q-old': 'y' })).toBeNull();
    expect(findPendingQuestionEvent([], {})).toBeNull();
    expect(runAcceptsAnswers('waiting')).toBe(true);
    expect(runAcceptsAnswers('completed')).toBe(false);
    expect(runAcceptsAnswers(undefined)).toBe(false);
  });

  it('keeps each run+event draft separate', () => {
    expect(questionDraftKey('a', 'b')).not.toBe(questionDraftKey('a', 'c'));
  });

  it('exposes the answered summary text', () => {
    let state = createQuestionDraft(parsePendingQuestions({ questions: [MULTI] }));
    state = pendingQuestionReducer(state, { type: 'toggle', questionId: 'q2', option: 'lint' });
    state = pendingQuestionReducer(state, { type: 'custom', questionId: 'q2', text: 'bench' });
    expect(answerText(state.questions[0]!, state.answers.q2)).toBe('lint、bench');
  });
});

describe('answersFromSerialized', () => {
  it('restores a submitted summary from the three wire shapes', () => {
    const single = parsePendingQuestions({ question: '备注？' });
    expect(answersFromSerialized(single, '自定义回答')).toEqual({
      'question-1': { selected: [], custom: '自定义回答', skipped: false },
    });
    const multi = parsePendingQuestions({ id: 'q1', question: '检查？', multi_select: true, options: ['lint', 'test'] });
    expect(answersFromSerialized(multi, JSON.stringify(['lint', 'test']))).toEqual({
      q1: { selected: ['lint', 'test'], custom: '', skipped: false },
    });
    const batch = parsePendingQuestions({ questions: [SINGLE, MULTI] });
    expect(answersFromSerialized(batch, JSON.stringify({ q1: '后端', q2: ['lint'] }))).toEqual({
      q1: { selected: [], custom: '后端', skipped: false },
      q2: { selected: ['lint'], custom: '', skipped: false },
    });
    expect(answersFromSerialized(single, '')).toEqual({
      'question-1': { selected: [], custom: '', skipped: false },
    });
  });

  it('maps a legacy raw string to the first question and recognizes the skip sentinel', () => {
    const batch = parsePendingQuestions({ questions: [SINGLE, MULTI] });
    expect(answersFromSerialized(batch, 'raw text').q1).toMatchObject({ custom: 'raw text' });
    const single = parsePendingQuestions({ question: '回答？' });
    expect(answersFromSerialized(single, '已跳过')['question-1']?.skipped).toBe(true);
  });
});

describe('legacy Wave 7 draft migration', () => {
  it('translates {texts, selected}, writes the new key and removes the old one', () => {
    const storage = memoryStorage();
    const questions = parsePendingQuestions({ questions: [SINGLE, MULTI] });
    const legacy = legacyQuestionDraftKey('run-1', 'ev-1');
    const current = questionDraftKey('run-1', 'ev-1');
    storage.setItem(legacy, JSON.stringify({ texts: { q1: '旧草稿' }, selected: { q2: ['lint'] } }));

    const migrated = migrateLegacyQuestionDraft(storage, legacy, current, questions);
    expect(migrated?.answers.q1?.custom).toBe('旧草稿');
    expect(migrated?.answers.q2?.selected).toEqual(['lint']);
    expect(hasDraftAnswers(migrated!)).toBe(true);
    expect(storage.getItem(legacy)).toBeNull();
    expect(storage.getItem(current)).toContain('旧草稿');
  });

  it('clears an empty or corrupt legacy draft instead of resurrecting it', () => {
    const storage = memoryStorage();
    const questions = parsePendingQuestions({ questions: [SINGLE] });
    const legacy = legacyQuestionDraftKey('run', 'ev');
    const current = questionDraftKey('run', 'ev');
    storage.setItem(legacy, JSON.stringify({ texts: {}, selected: {} }));
    expect(migrateLegacyQuestionDraft(storage, legacy, current, questions)).toBeNull();
    expect(storage.getItem(legacy)).toBeNull();
    storage.setItem(legacy, '{broken');
    expect(migrateLegacyQuestionDraft(storage, legacy, current, questions)).toBeNull();
    expect(storage.getItem(legacy)).toBeNull();
  });

  it('uses the backend data.event_id as the answer key when present', () => {
    expect(pendingAnswerKey({ id: 'envelope-1', data: { event_id: 'input:run:call' } })).toBe('input:run:call');
    expect(pendingAnswerKey({ id: 'envelope-1', data: {} })).toBe('envelope-1');
    expect(pendingAnswerKey({ id: 'envelope-1', data: { event_id: '  ' } })).toBe('envelope-1');
  });
});

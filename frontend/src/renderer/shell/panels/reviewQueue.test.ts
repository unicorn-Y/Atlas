import { describe, expect, it } from 'vitest';
import {
  emptyReviewQueue, formatReviewPrompt, reviewComposerAvailability, reviewQueueReducer,
  type ReviewCommentDraft, type ReviewQueueState,
} from './reviewQueue';

const draft = (id: string, text: string): ReviewCommentDraft => ({
  id, path: 'src/auth.ts', line: 12, side: 'new', code: 'return token', text,
});

describe('review queue state machine', () => {
  it('walks queue → publish → error → recovery → published', () => {
    let state: ReviewQueueState = emptyReviewQueue;

    state = reviewQueueReducer(state, { type: 'add', item: draft('1', '这里要判空') });
    state = reviewQueueReducer(state, { type: 'add', item: draft('2', '补一个测试') });
    expect(state.items).toHaveLength(2);
    expect(state.phase).toBe('idle');

    state = reviewQueueReducer(state, { type: 'publish' });
    expect(state.phase).toBe('publishing');
    expect(state.items).toHaveLength(2);

    state = reviewQueueReducer(state, { type: 'failed', message: '网络断开' });
    expect(state.phase).toBe('error');
    expect(state.error).toBe('网络断开');
    // The failed batch is retained so a retry does not lose the user's words.
    expect(state.items.map((item) => item.id)).toEqual(['1', '2']);

    state = reviewQueueReducer(state, { type: 'dismissError' });
    expect(state.phase).toBe('idle');
    expect(state.error).toBeNull();
    expect(state.items).toHaveLength(2);

    state = reviewQueueReducer(state, { type: 'publish' });
    state = reviewQueueReducer(state, { type: 'published' });
    expect(state).toMatchObject({ items: [], phase: 'idle', error: null });
  });

  it('ignores mutations while publishing and empty text at any time', () => {
    const publishing: ReviewQueueState = { ...emptyReviewQueue, items: [draft('1', '已有')], phase: 'publishing' };
    expect(reviewQueueReducer(publishing, { type: 'add', item: draft('2', '新评论') })).toBe(publishing);
    expect(reviewQueueReducer(publishing, { type: 'remove', id: '1' })).toBe(publishing);
    expect(reviewQueueReducer(publishing, { type: 'clear' })).toBe(publishing);
    expect(reviewQueueReducer(publishing, { type: 'edit', id: '1', text: '改' })).toBe(publishing);

    const idle = emptyReviewQueue;
    expect(reviewQueueReducer(idle, { type: 'add', item: draft('x', '   ') })).toBe(idle);
    expect(reviewQueueReducer(idle, { type: 'publish' })).toBe(idle);
  });

  it('switches modes, edits and removes while idle, and resets the queue for a new run', () => {
    let state = reviewQueueReducer(emptyReviewQueue, { type: 'add', item: draft('1', '原文') });
    state = reviewQueueReducer(state, { type: 'edit', id: '1', text: '改后' });
    expect(state.items[0].text).toBe('改后');
    state = reviewQueueReducer(state, { type: 'setMode', mode: 'queue' });
    expect(state.mode).toBe('queue');
    state = reviewQueueReducer(state, { type: 'remove', id: '1' });
    expect(state.items).toEqual([]);

    state = reviewQueueReducer({ ...state, items: [draft('2', 'x')], error: '上次失败', phase: 'error' }, { type: 'reset' });
    expect(state).toMatchObject({ items: [], phase: 'idle', error: null, mode: 'queue' });
  });

  it('reports exactly which actions are available', () => {
    const empty = emptyReviewQueue;
    expect(reviewComposerAvailability(empty, '')).toEqual({ canSubmit: false, canPublishQueue: false });
    expect(reviewComposerAvailability(empty, '   ')).toEqual({ canSubmit: false, canPublishQueue: false });
    expect(reviewComposerAvailability(empty, '评审意见')).toEqual({ canSubmit: true, canPublishQueue: false });

    const queued: ReviewQueueState = { ...empty, mode: 'queue', items: [draft('1', 'x')] };
    expect(reviewComposerAvailability(queued, '')).toEqual({ canSubmit: false, canPublishQueue: true });

    const publishMode: ReviewQueueState = { ...empty, mode: 'publish', items: [draft('1', 'x')] };
    expect(reviewComposerAvailability(publishMode, '')).toEqual({ canSubmit: true, canPublishQueue: true });

    const busy: ReviewQueueState = { ...publishMode, phase: 'publishing' };
    expect(reviewComposerAvailability(busy, '草稿')).toEqual({
      canSubmit: false, canPublishQueue: false, reason: '正在发布评论…',
    });
    expect(reviewComposerAvailability(empty, '草稿', '当前会话不支持评注')).toEqual({
      canSubmit: false, canPublishQueue: false, reason: '当前会话不支持评注',
    });
  });

  it('formats the batch prompt with location, line side, code and text', () => {
    const prompt = formatReviewPrompt([draft('1', '这里要判空')]);
    expect(prompt).toContain('有 1 处要调整');
    expect(prompt).toContain('`src/auth.ts:12`');
    expect(prompt).toContain('代码：`return token`');
    expect(prompt).toContain('意见：这里要判空');
    const oldSide = formatReviewPrompt([{ ...draft('2', '删掉'), side: 'old', line: null }]);
    expect(oldSide).toContain('（删掉的那行）');
  });
});
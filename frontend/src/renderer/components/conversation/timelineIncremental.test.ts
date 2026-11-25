import { describe, expect, it } from 'vitest';
import type { AgentEvent } from '../../../types/runtime';
import { buildTimeline, compactRolledBackAttempts, createIncrementalTimeline, createTimelineAssembler, type TimelineItem } from '../timeline';

const ev = (sequence: number, type: AgentEvent['type'], data: Record<string, unknown> = {}, id = `e${sequence}`): AgentEvent =>
  ({ id, runId: 'r1', sequence, type, timestamp: `2026-11-24T10:00:0${sequence}Z`, data });
const delta = (sequence: number, content: string, attemptId = 'attempt-a'): AgentEvent =>
  ev(sequence, 'message.delta', { content, attempt_id: attemptId });
const replyText = (items: TimelineItem[]): string | undefined => {
  const reply = items.find((item) => item.kind === 'reply');
  return reply?.kind === 'reply' ? reply.content : undefined;
};

describe('createIncrementalTimeline', () => {
  it('matches the full buildTimeline output when events arrive one at a time', () => {
    const incremental = createIncrementalTimeline();
    const all = [
      ev(1, 'run.started', { content: '问题' }),
      delta(2, '第一'),
      delta(3, '第二'),
      ev(4, 'message.completed', { content: '第一第二' }),
    ];
    let prefix: AgentEvent[] = [];
    for (const event of all) {
      prefix = [...prefix, event];
      expect(incremental.project(prefix)).toEqual(buildTimeline(prefix));
    }
  });

  it('keeps unchanged items reference-stable while replacing a streaming reply only', () => {
    const incremental = createIncrementalTimeline();
    const first = incremental.project([ev(1, 'run.started', { content: 'q' }), delta(2, 'a')]);
    const [user, reply] = first;
    expect(reply.kind).toBe('reply');

    const second = incremental.project([ev(1, 'run.started', { content: 'q' }), delta(2, 'a'), delta(3, 'b')]);
    expect(second[0]).toBe(user);
    expect(second[1]).not.toBe(reply);
    expect(replyText(second)).toBe('ab');
  });

  it('marks the containing steps block dirty when an existing tool step mutates', () => {
    const incremental = createIncrementalTimeline();
    const started = ev(2, 'tool.started', { name: 'local_shell', tool_call_id: 'call-1', arguments: { command: 'npm test' } });
    const first = incremental.project([ev(1, 'run.started', { content: 'q' }), started]);
    const steps = first[1];
    expect(steps.kind).toBe('steps');

    const second = incremental.project([
      ev(1, 'run.started', { content: 'q' }),
      started,
      ev(3, 'tool.output', { tool_call_id: 'call-1', text: 'ok' }),
      ev(4, 'tool.completed', { tool_call_id: 'call-1', name: 'local_shell', result: { summary: 'done' } }),
    ]);
    expect(second[0]).toBe(first[0]);
    expect(second[1]).not.toBe(steps);
    const stepped = second[1];
    expect(stepped.kind).toBe('steps');
    if (stepped.kind === 'steps') {
      expect(stepped.steps[0]?.output).toContain('ok');
      expect(stepped.steps[0]?.state).toBe('done');
    }
  });

  it('refreshes a reply that an intervening tool call closed', () => {
    const incremental = createIncrementalTimeline();
    const all: AgentEvent[] = [
      ev(1, 'run.started', { content: 'q' }),
      delta(2, '思考后的句子'),
      ev(3, 'tool.started', { name: 'local_shell', tool_call_id: 'call-close' }),
    ];
    const first = incremental.project(all.slice(0, 2));
    const reply = first[1];
    expect(reply.kind === 'reply' && reply.streaming).toBe(true);
    const second = incremental.project(all);
    expect(second[1]).not.toBe(reply);
    expect(second[1].kind === 'reply' && second[1].streaming).toBe(false);
    expect(second).toEqual(buildTimeline(all));
  });

  it('keeps unrelated sibling nodes reference-stable across a tool mutation', () => {
    const incremental = createIncrementalTimeline();
    const all = [
      ev(1, 'run.started', { content: 'q' }),
      ev(2, 'run.model_switched', { from: 'a', to: 'b' }),
      ev(3, 'tool.started', { name: 'local_shell', tool_call_id: 'call-2' }),
    ];
    const first = incremental.project(all);
    const notice = first[1];
    expect(notice.kind).toBe('notice');
    const second = incremental.project([...all, ev(4, 'tool.output', { tool_call_id: 'call-2', text: 'line' })]);
    expect(second[0]).toBe(first[0]);
    expect(second[1]).toBe(notice);
    expect(second[2]).not.toBe(first[2]);
  });

  it('drops the rolled-back attempt text when a regenerate arrives', () => {
    const incremental = createIncrementalTimeline();
    incremental.project([delta(1, '旧回复', 'attempt-a')]);
    const items = incremental.project([
      delta(1, '旧回复', 'attempt-a'),
      ev(2, 'message.rollback', { attempt_id: 'attempt-a' }),
      delta(3, '新回复', 'attempt-b'),
      ev(4, 'message.completed', { content: '新回复' }),
    ]);
    expect(replyText(items)).toBe('新回复');
    const expected = createTimelineAssembler().append(compactRolledBackAttempts([
      delta(1, '旧回复', 'attempt-a'),
      ev(2, 'message.rollback', { attempt_id: 'attempt-a' }),
      delta(3, '新回复', 'attempt-b'),
      ev(4, 'message.completed', { content: '新回复' }),
    ]));
    expect(items).toEqual(expected);
  });

  it('rebuilds when the event prefix was trimmed or an earlier event was inserted', () => {
    const incremental = createIncrementalTimeline();
    const all = [ev(1, 'run.started', { content: 'q' }), delta(2, 'a'), delta(3, 'b'), delta(4, 'c')];
    incremental.project(all);
    const trimmed = all.slice(2);
    expect(incremental.project(trimmed)).toEqual(buildTimeline(trimmed));

    const incremental2 = createIncrementalTimeline();
    incremental2.project([ev(1, 'run.started', { content: 'q' }), delta(3, 'b')]);
    const inserted = [ev(1, 'run.started', { content: 'q' }), delta(2, 'a'), delta(3, 'b')];
    expect(incremental2.project(inserted)).toEqual(buildTimeline(inserted));
  });

  it('returns to an empty timeline when the run events are cleared', () => {
    const incremental = createIncrementalTimeline();
    expect(incremental.project([delta(1, 'text')])).toHaveLength(1);
    expect(incremental.project([])).toEqual([]);
    expect(incremental.project([delta(1, 'text')])).toEqual(buildTimeline([delta(1, 'text')]));
  });
});
// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { createElement } from 'react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent, AgentRunStatus } from '../../types/runtime';
import {
  ConversationProjectionStore,
  conversationProjectionStore,
  projectionEpochForRunId,
  type ProjectionGap,
} from './conversationProjection';
import { useConversationProjection } from './useConversationProjection';
import { useAtlasStore } from './useAtlasStore';

const message = (id: string, content: string, role: 'user' | 'assistant' = 'user'): ConversationMessage =>
  ({ id, conversation_id: 'conv-1', role, content, created_at: `2026-11-28T10:00:0${id.slice(-1)}Z` });

function event(sequence: number, type: AgentEvent['type'], data: Record<string, unknown> = {}, id = `e-${sequence}`): AgentEvent {
  return { id, runId: 'run-1', sequence, type, timestamp: `2026-11-28T10:00:${String(sequence).padStart(2, '0')}Z`, data };
}

const delta = (sequence: number, content: string, attemptId = 'attempt-a', id = `d-${sequence}`): AgentEvent =>
  event(sequence, 'message.delta', { content, attempt_id: attemptId }, id);

const started = (sequence = 1, content = '问题'): AgentEvent =>
  event(sequence, 'run.started', { content });

function input(options: {
  messages?: ConversationMessage[];
  status?: AgentRunStatus;
  events?: AgentEvent[];
} = {}) {
  const events = options.events ?? [];
  return {
    messages: options.messages ?? [],
    run: {
      runId: 'run-1',
      status: options.status ?? 'running',
      phase: 'execution' as const,
      startedAt: '2026-11-28T10:00:00Z',
      updatedAt: '2026-11-28T10:01:00Z',
      lastEventSequence: events.at(-1)?.sequence ?? 0,
      events,
    },
  };
}

const stamp = (seq: number, epoch = 'run:run-1') => ({ seq, epoch });

let store: ConversationProjectionStore;
let gaps: ProjectionGap[];

beforeEach(() => {
  store = new ConversationProjectionStore();
  gaps = [];
  store.onGap((gap) => gaps.push(gap));
  conversationProjectionStore.resetAll();
});

afterEach(() => {
  store.resetAll();
  conversationProjectionStore.resetAll();
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = false;
});

describe('conversation projection snapshot', () => {
  it('covers message order, run state, attempts and normalized timeline nodes', () => {
    const events = [
      started(1),
      delta(2, '你'),
      delta(3, '好'),
      event(4, 'tool.started', { tool_call_id: 'call-1', name: 'read_file', arguments: 'src/main.ts' }),
      event(5, 'approval.required', { approval_id: 'approval-1', title: '运行命令' }),
      event(6, 'hook.ran', { event: 'PreToolUse', name: 'policy', status: 'success', duration_ms: 12 }),
    ];
    const snapshot = store.applySnapshot('conv-1', input({
      messages: [message('m-1', '第一问'), message('m-2', '第一答', 'assistant'), message('m-3', '第二问')],
      status: 'waiting',
      events,
    }), stamp(6));

    expect(snapshot.hasSnapshot).toBe(true);
    expect(snapshot.stale).toBe(false);
    expect(snapshot.epoch).toBe('run:run-1');
    expect(snapshot.seq).toBe(6);
    expect(snapshot.messages.map((entry) => entry.id)).toEqual(['m-1', 'm-2', 'm-3']);
    expect(snapshot.messages.map((entry) => entry.index)).toEqual([0, 1, 2]);
    expect(snapshot.run?.status).toBe('waiting');
    expect(snapshot.run?.lastEventSequence).toBe(6);
    expect(snapshot.streamingText).toBe('你好');
    expect(snapshot.attempts).toEqual([{ attemptId: 'attempt-a', text: '你好', active: true }]);

    const kinds = snapshot.timeline.map((item) => item.kind);
    expect(kinds).toEqual(expect.arrayContaining(['user', 'reply', 'steps', 'approval', 'hooks']));
    const reply = snapshot.timeline.find((item) => item.kind === 'reply');
    expect(reply?.kind === 'reply' ? reply.content : '').toBe('你好');
  });

  it('dedupes messages by id but keeps snapshot order', () => {
    const snapshot = store.applySnapshot('conv-1', input({
      messages: [message('m-1', 'a'), message('m-2', 'b'), message('m-1', 'a again')],
    }), stamp(0));
    expect(snapshot.messages.map((entry) => entry.id)).toEqual(['m-1', 'm-2']);
  });
});

describe('conversation projection deltas', () => {
  const snapshotAt = (seq: number) => store.applySnapshot('conv-1', input({
    messages: [message('m-1', '问题')],
    events: [started(1), delta(2, '你')],
  }), stamp(seq));

  it('applies ordered deltas and keeps the timeline/attempt text in sync', () => {
    snapshotAt(2);
    const result = store.applyDelta('conv-1', delta(3, '好'), stamp(3));
    expect(result).toBe('applied');
    const snapshot = store.getSnapshot('conv-1');
    expect(snapshot.seq).toBe(3);
    expect(snapshot.stale).toBe(false);
    expect(snapshot.streamingText).toBe('你好');
    const reply = snapshot.timeline.find((item) => item.kind === 'reply');
    expect(reply?.kind === 'reply' ? reply.content : '').toBe('你好');
  });

  it('treats a merged chunk range as one contiguous delta', () => {
    snapshotAt(2);
    const merged = event(4, 'message.delta', {
      content: '好的',
      attempt_id: 'attempt-a',
      merged_sequence_range: [3, 4],
    }, 'd-merged');
    expect(store.applyDelta('conv-1', merged, stamp(4))).toBe('applied');
    const snapshot = store.getSnapshot('conv-1');
    expect(snapshot.seq).toBe(4);
    expect(snapshot.streamingText).toBe('你好的');
  });

  it('drops repeated and expired deltas without touching the projection', () => {
    snapshotAt(2);
    expect(store.applyDelta('conv-1', delta(3, '好'), stamp(3))).toBe('applied');
    const applied = store.getSnapshot('conv-1');
    const revision = applied.revision;

    expect(store.applyDelta('conv-1', delta(3, '好'), stamp(3))).toBe('duplicate');
    expect(store.applyDelta('conv-1', delta(2, '你'), stamp(2))).toBe('duplicate');
    const snapshot = store.getSnapshot('conv-1');
    expect(snapshot.revision).toBe(revision);
    expect(snapshot.streamingText).toBe('你好');
    expect(gaps).toHaveLength(0);
  });

  it('marks a forward jump stale, reports the gap and refuses further deltas', () => {
    snapshotAt(2);
    expect(store.applyDelta('conv-1', delta(5, '跳'), stamp(5))).toBe('gap');

    const stale = store.getSnapshot('conv-1');
    expect(stale.stale).toBe(true);
    expect(stale.seq).toBe(2);
    expect(stale.gap).toMatchObject({ reason: 'sequence-gap', expectedSeq: 3, receivedSeq: 5 });
    expect(stale.streamingText).toBe('你');
    expect(gaps).toEqual([expect.objectContaining({ conversationId: 'conv-1', reason: 'sequence-gap', expectedSeq: 3, receivedSeq: 5 })]);

    // While stale, deltas are refused; a snapshot resyncs the baseline.
    expect(store.applyDelta('conv-1', delta(3, '补'), stamp(3))).toBe('stale');
    store.applySnapshot('conv-1', input({ messages: [message('m-1', '问题')], events: [started(1), delta(2, '你'), delta(5, '跳')] }), stamp(5));
    const recovered = store.getSnapshot('conv-1');
    expect(recovered.stale).toBe(false);
    expect(recovered.seq).toBe(5);
    expect(recovered.streamingText).toBe('你跳');
    expect(store.applyDelta('conv-1', delta(6, '跃'), stamp(6))).toBe('applied');
  });
});

describe('epoch handling', () => {
  it('clears the old run projection when the epoch changes and recovers from a new snapshot', () => {
    store.applySnapshot('conv-1', input({
      messages: [message('m-1', '问题')],
      status: 'running',
      events: [started(1), delta(2, '旧回复')],
    }), stamp(2));
    const result = store.applyDelta('conv-1', event(3, 'message.delta', { content: '新', attempt_id: 'a' }, 'd-new'), stamp(3, 'run:run-2'));
    expect(result).toBe('epoch-change');

    const reset = store.getSnapshot('conv-1');
    expect(reset.epoch).toBe('run:run-2');
    expect(reset.stale).toBe(true);
    expect(reset.seq).toBe(0);
    expect(reset.run).toBeNull();
    expect(reset.timeline).toHaveLength(0);
    expect(reset.streamingText).toBe('');
    expect(reset.messages).toHaveLength(0);
    expect(gaps.at(-1)).toMatchObject({ reason: 'epoch-change', epoch: 'run:run-2' });

    store.applySnapshot('conv-1', input({
      messages: [message('m-2', '第二问')],
      status: 'planning',
      events: [event(1, 'run.started', { content: '第二问' })],
    }), stamp(1, 'run:run-2'));
    const recovered = store.getSnapshot('conv-1');
    expect(recovered.stale).toBe(false);
    expect(recovered.epoch).toBe('run:run-2');
    expect(recovered.messages.map((entry) => entry.id)).toEqual(['m-2']);
    expect(recovered.run?.status).toBe('planning');
  });

  it('derives epochs from run ids', () => {
    expect(projectionEpochForRunId('run-1')).toBe('run:run-1');
    expect(projectionEpochForRunId(null)).toBe('idle');
    expect(store.epochForRun('run-9')).toBe('run:run-9');
  });
});

describe('sequence-less deltas', () => {
  it('accepts sequence 0 events by id without advancing the baseline, and lets a snapshot reset it', () => {
    store.applySnapshot('conv-1', input({ messages: [message('m-1', '问题')] }), stamp(0));
    expect(store.applyDelta('conv-1', delta(0, '甲', 'attempt-a', 'zero-1'), stamp(0))).toBe('applied');
    expect(store.applyDelta('conv-1', delta(0, '乙', 'attempt-a', 'zero-2'), stamp(0))).toBe('applied');
    expect(store.applyDelta('conv-1', delta(0, '甲', 'attempt-a', 'zero-1'), stamp(0))).toBe('duplicate');

    let snapshot = store.getSnapshot('conv-1');
    expect(snapshot.seq).toBe(0);
    expect(snapshot.streamingText).toBe('甲乙');

    store.applySnapshot('conv-1', input({ messages: [message('m-1', '问题')], events: [started(1), delta(2, '重来')] }), stamp(2));
    snapshot = store.getSnapshot('conv-1');
    expect(snapshot.seq).toBe(2);
    expect(snapshot.streamingText).toBe('重来');
    expect(store.applyDelta('conv-1', delta(3, '！'), stamp(3))).toBe('applied');
    expect(store.getSnapshot('conv-1').streamingText).toBe('重来！');
  });
});

describe('React subscription', () => {
  it('re-renders useConversationProjection subscribers when a delta lands', () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    conversationProjectionStore.applySnapshot('conv-react', input({
      messages: [message('m-1', '问题')],
      events: [started(1), delta(2, '你')],
    }), stamp(2));
    const Probe = ({ conversationId }: { conversationId: string }) => {
      const snapshot = useConversationProjection(conversationId);
      return createElement('span', null, `${snapshot.streamingText}|${snapshot.seq}|${snapshot.stale}`);
    };
    let view: ReactTestRenderer | undefined;
    act(() => { view = create(createElement(Probe, { conversationId: 'conv-react' })); });
    expect(view!.root.findByType('span').children.join('')).toBe('你|2|false');

    act(() => {
      conversationProjectionStore.applyDelta('conv-react', delta(3, '好'), stamp(3));
    });
    expect(view!.root.findByType('span').children.join('')).toBe('你好|3|false');
    act(() => view!.unmount());
  });
});

describe('useAtlasStore bridge', () => {
  it('folds appended WS events as deltas and recovers a gap from the run snapshot', () => {
    useAtlasStore.setState({
      activeConversationId: 'conv-bridge', activeRunId: 'run-1', busy: true, paused: false,
      artifacts: [], pendingSteers: {}, runPrompts: {}, conversations: [], profiles: [], answers: {},
      queue: {}, queuePaused: {}, queuePauseReason: {}, queueEditLocks: {}, queueEditDrafts: {}, unread: [], subtaskUnread: {},
    });
    const bridgeRun = {
      id: 'run-1', conversationId: 'conv-bridge', title: '', status: 'running' as const, phase: 'execution' as const,
      startedAt: '', updatedAt: '', lastEventSequence: 2, events: [started(1), delta(2, '你')],
    };
    useAtlasStore.setState({ runs: [bridgeRun] });
    conversationProjectionStore.applySnapshot('conv-bridge', input({
      messages: [message('m-1', '问题')],
      events: [started(1), delta(2, '你')],
    }), stamp(2));
    const seenGaps: ProjectionGap[] = [];
    const disposeGap = conversationProjectionStore.onGap((gap) => seenGaps.push(gap));

    act(() => {
      useAtlasStore.getState().appendEvent(delta(3, '好', 'attempt-a', 'bridge-3'));
    });
    let snapshot = conversationProjectionStore.getSnapshot('conv-bridge');
    expect(snapshot.seq).toBe(3);
    expect(snapshot.streamingText).toBe('你好');

    act(() => {
      useAtlasStore.getState().appendEvent(delta(5, '跳', 'attempt-a', 'bridge-5'));
    });
    snapshot = conversationProjectionStore.getSnapshot('conv-bridge');
    // The gap was reported and immediately recovered by a snapshot of the run's event tail.
    expect(seenGaps).toEqual([expect.objectContaining({ reason: 'sequence-gap', expectedSeq: 4, receivedSeq: 5 })]);
    expect(snapshot.stale).toBe(false);
    expect(snapshot.seq).toBe(5);
    expect(snapshot.streamingText).toBe('你好跳');
    disposeGap();
    useAtlasStore.setState({ runs: [], activeRunId: null, busy: false });
  });
});
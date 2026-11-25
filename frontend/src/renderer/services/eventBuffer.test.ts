import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { BackendAdapter, type RunStartRequest } from '@atlas/backend-adapter';
import { createEventBuffer } from './eventBuffer';
import { applyRuntimeEvent } from './runtimeEvents';
import { TimelineProjection } from '../components/timelineProjection';
import type { AgentEvent, AgentRun } from '../../types/runtime';

const delta = (sequence: number, content: string, id = `e${sequence}`): AgentEvent =>
  ({ id, runId: 'r1', sequence, type: 'message.delta', timestamp: '2026-10-02T00:00:00Z', data: { content } });
const attemptDelta = (sequence: number, content: string, attemptId: string): AgentEvent =>
  ({ id: `e${sequence}`, runId: 'r1', sequence, type: 'message.delta', timestamp: '2026-10-02T00:00:00Z', data: { content, attempt_id: attemptId } });
const thinking = (sequence: number, text: string, id = `t${sequence}`, attemptId?: string): AgentEvent =>
  ({ id, runId: 'r1', sequence, type: 'run.status', timestamp: '2026-10-02T00:00:00Z', data: { status: 'reasoning', text, ...(attemptId ? { attempt_id: attemptId } : {}) } });
const event = (sequence: number, type: AgentEvent['type'], data: Record<string, unknown> = {}): AgentEvent =>
  ({ id: `e${sequence}`, runId: 'r1', sequence, type, timestamp: '2026-10-02T00:00:00Z', data });

function emptyRun(): AgentRun {
  return {
    id: 'r1', conversationId: 'c1', title: 't', status: 'running', phase: 'execution',
    startedAt: '2026-10-02T00:00:00Z', updatedAt: '2026-10-02T00:00:00Z', lastEventSequence: 0, events: [],
  };
}

describe('eventBuffer', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it('coalesces a burst of deltas into one merged event at ~12.5Hz', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    for (let sequence = 1; sequence <= 50; sequence++) buffer.push(delta(sequence, '字'));
    expect(out).toHaveLength(0);
    vi.advanceTimersByTime(81);
    expect(out).toHaveLength(1);
    expect(out[0].type).toBe('message.delta');
    // id 取第一条（时间线 reply 的稳定 key），sequence 取最后一条，内容按顺序拼接。
    expect(out[0].id).toBe('e1');
    expect(out[0].sequence).toBe(50);
    expect(out[0].data.content).toBe('字'.repeat(50));
  });

  it('passes non-delta events through immediately and flushes pending deltas first', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(delta(1, 'hello '));
    buffer.push(delta(2, 'world'));
    buffer.push(event(3, 'tool.started', { name: 'local_shell' }));
    expect(out.map((item) => item.type)).toEqual(['message.delta', 'tool.started']);
    expect(out[0].data.content).toBe('hello world');
    expect(out[0].sequence).toBe(2);
  });

  it('keeps ordering across alternating deltas and control events', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(delta(1, 'one'));
    buffer.push(event(2, 'run.started', { content: 'q' }));
    buffer.push(delta(3, 'two'));
    expect(out.map((item) => [item.type, item.data.content])).toEqual([
      ['message.delta', 'one'],
      ['run.started', 'q'],
    ]);
    vi.advanceTimersByTime(81);
    expect(out.map((item) => item.type)).toEqual(['message.delta', 'run.started', 'message.delta']);
    expect(out[2].data.content).toBe('two');
  });

  it('flushes and disposes on a terminal event, then passes later events straight through', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(delta(1, 'tail'));
    buffer.push(event(2, 'run.completed', {}));
    expect(out.map((item) => item.type)).toEqual(['message.delta', 'run.completed']);
    buffer.push(delta(3, 'late'));
    expect(out).toHaveLength(3);
    expect(out[2].data.content).toBe('late');
    vi.advanceTimersByTime(400);
    expect(out).toHaveLength(3);
  });

  it('never merges adjacent deltas from different attempts', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(attemptDelta(1, 'old attempt', 'attempt-a'));
    buffer.push(attemptDelta(2, 'regenerated', 'attempt-b'));
    vi.advanceTimersByTime(81);
    // Different attempts are different replies: concatenating them would show stale text.
    expect(out).toHaveLength(2);
    expect(out[0].data.content).toBe('old attempt');
    expect(out[1].data.content).toBe('regenerated');
  });

  it('records the merged sequence interval and drops replays inside it', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(attemptDelta(10, '字', 'attempt-a'));
    buffer.push(attemptDelta(11, '字', 'attempt-a'));
    buffer.push(attemptDelta(12, '字', 'attempt-a'));
    vi.advanceTimersByTime(81);
    expect(out).toHaveLength(1);
    const merged = out[0];
    expect(merged.sequence).toBe(12);
    expect(merged.data.merged_sequence_range).toEqual([10, 12]);

    const emptyRun: AgentRun = {
      id: 'r1', conversationId: 'c1', title: 't', status: 'running', phase: 'execution',
      startedAt: merged.timestamp, updatedAt: merged.timestamp, lastEventSequence: 0, events: [],
    };
    // A reconnecting client replays the raw chunks (10, 11, 12) that were already
    // merged; none of them may be appended a second time.
    let run = applyRuntimeEvent(emptyRun, merged);
    for (const sequence of [10, 11, 12]) {
      run = applyRuntimeEvent(run, attemptDelta(sequence, '字', 'attempt-a'));
    }
    expect(run.events).toHaveLength(1);
    expect(run.events[0].data.content).toBe('字字字');
  });

  it('drops a duplicate sequence inside the same batching window instead of appending its text twice', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    // The reconnect supervisor can deliver the same chunk twice before the flush timer fires;
    // the event ids differ (a replayed envelope may be wrapped again), only the sequence is authoritative.
    buffer.push(delta(5, 'a', 'first-5'));
    buffer.push(delta(5, 'a', 'replay-5'));
    buffer.push(delta(6, 'b'));
    vi.advanceTimersByTime(81);
    expect(out).toHaveLength(1);
    expect(out[0].data.content).toBe('ab');
    expect(out[0].sequence).toBe(6);
    expect(out[0].data.merged_sequence_range).toEqual([5, 6]);
  });

  it('keeps thinking chunks batched with a replay range and never doubles replayed thinking text', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(thinking(10, '先看'));
    buffer.push(thinking(10, '先看', 'replay-10'));
    buffer.push(thinking(11, '目录'));
    buffer.push(thinking(12, '结构'));
    vi.advanceTimersByTime(81);
    expect(out).toHaveLength(1);
    expect(out[0].type).toBe('run.status');
    expect(out[0].data.text).toBe('先看目录结构');
    expect(out[0].sequence).toBe(12);
    expect(out[0].data.merged_sequence_range).toEqual([10, 12]);

    // Even if a raw replay bypasses the buffer, the stored projection interval drops it.
    let run = applyRuntimeEvent(emptyRun(), out[0]);
    for (const replayed of [thinking(10, '先看'), thinking(11, '目录'), thinking(12, '结构')]) run = applyRuntimeEvent(run, replayed);
    expect(run.events).toHaveLength(1);
    expect(run.events[0].data.text).toBe('先看目录结构');
  });

  it('does not merge across a rollback boundary and keeps regenerated text out of the old attempt', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(attemptDelta(1, '旧的半句', 'attempt-a'));
    buffer.push(event(2, 'message.rollback', { attempt_id: 'attempt-a' }));
    buffer.push(attemptDelta(3, '新的完整回复', 'attempt-b'));
    buffer.push(event(4, 'message.completed', { content: '新的完整回复' }));
    vi.advanceTimersByTime(81);
    expect(out.map((item) => item.type)).toEqual(['message.delta', 'message.rollback', 'message.delta', 'message.completed']);
    expect(out[0].data.content).toBe('旧的半句');
    expect(out[2].data.content).toBe('新的完整回复');
    // The timeline ignores the rollback event itself; it must not see the rolled-back attempt's text.
    const items = new TimelineProjection().project(out);
    const reply = items.find((item) => item.kind === 'reply');
    expect(reply?.kind === 'reply' && reply.content).toBe('新的完整回复');
  });

  it('never merges non-increasing sequences, so an out-of-order replay cannot widen a false interval', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(delta(8, 'late'));
    buffer.push(delta(6, 'earlier'));
    vi.advanceTimersByTime(81);
    expect(out).toHaveLength(2);
    expect(out[0].data.content).toBe('late');
    expect(out[1].data.content).toBe('earlier');
    // Replayed 6/8 are already covered; an unseen 7 still gets through.
    buffer.push(delta(6, 'earlier'));
    buffer.push(delta(8, 'late'));
    buffer.push(delta(7, 'middle'));
    vi.advanceTimersByTime(81);
    expect(out).toHaveLength(3);
    expect(out[2].sequence).toBe(7);
    expect(out[2].data.content).toBe('middle');
  });

  it('flushes pending chunks in arrival order before a terminal event and drops replayed chunks after dispose', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(thinking(1, '想'));
    buffer.push(delta(2, '答'));
    buffer.push(event(3, 'run.completed', {}));
    expect(out.map((item) => item.type)).toEqual(['run.status', 'message.delta', 'run.completed']);
    expect(out[0].data.text).toBe('想');
    expect(out[1].data.content).toBe('答');
    // After dispose a repeated chunk is still deduped; genuinely new tail text passes through.
    buffer.push(delta(2, '答'));
    buffer.push(delta(4, 'tail'));
    expect(out.map((item) => item.type)).toEqual(['run.status', 'message.delta', 'run.completed', 'message.delta']);
    expect(out[3].data.content).toBe('tail');
  });

  it('flushes two different attempts as separate replies in one batch', () => {
    const out: AgentEvent[] = [];
    const buffer = createEventBuffer((events) => out.push(...events), { intervalMs: 80 });
    buffer.push(attemptDelta(1, 'A1', 'attempt-a'));
    buffer.push(attemptDelta(2, 'A2', 'attempt-a'));
    buffer.push(attemptDelta(3, 'B1', 'attempt-b'));
    buffer.push(attemptDelta(4, 'B2', 'attempt-b'));
    buffer.push(thinking(5, '思考'));
    buffer.push(thinking(6, '思考 A', 't6', 'attempt-a'));
    buffer.push(thinking(7, '思考 B', 't7', 'attempt-b'));
    vi.advanceTimersByTime(81);
    expect(out.map((item) => item.data.content ?? item.data.text)).toEqual(['A1A2', 'B1B2', '思考', '思考 A', '思考 B']);
    expect(out[0].data.merged_sequence_range).toEqual([1, 2]);
    expect(out[1].data.merged_sequence_range).toEqual([3, 4]);
    // A single chunk needs no range: its own sequence is the interval.
    expect(out[2].data.merged_sequence_range).toBeUndefined();
    expect(out[3].data.merged_sequence_range).toBeUndefined();
    expect(out[4].data.merged_sequence_range).toBeUndefined();
  });
});

describe('BackendAdapter protocol negotiation', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('does not cache a failed runtime protocol probe and recovers on retry', async () => {
    const adapter = new BackendAdapter({ baseUrl: 'http://127.0.0.1:9999' });
    let online = false;
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (!online) throw new Error('ECONNREFUSED');
      expect(String(input)).toContain('/api/runtime/protocol');
      return new Response(JSON.stringify({ version: '1.3' }), { status: 200, headers: { 'content-type': 'application/json' } });
    }));
    const supports = () => (adapter as unknown as { supportsRuntimeProtocol(): Promise<boolean> }).supportsRuntimeProtocol();
    // A transient network failure must not pin the adapter to legacy [1, 0] forever.
    await expect(supports()).resolves.toBe(false);
    online = true;
    await expect(supports()).resolves.toBe(true);
  });

  it('forwards protocol.error frames to onEvent', async () => {
    const listeners = new Map<string, Array<(event: { data?: string }) => void>>();
    class FakeWebSocket {
      static readonly OPEN = 1;
      static instances: FakeWebSocket[] = [];
      readyState = 0;
      constructor(readonly url: string) { FakeWebSocket.instances.push(this); queueMicrotask(() => { this.readyState = FakeWebSocket.OPEN; this.emit('open'); }); }
      addEventListener(type: string, listener: (event: { data?: string }) => void) { const list = listeners.get(type) ?? []; list.push(listener); listeners.set(type, list); }
      emit(type: string, event: { data?: string } = {}) { for (const listener of [...(listeners.get(type) ?? [])]) listener(event); }
      send() {
        queueMicrotask(() => {
          this.emit('message', { data: JSON.stringify({ type: 'protocol.error', error: 'bad outbound frame' }) });
          this.emit('message', { data: JSON.stringify({ type: 'agent_event', event_id: 'ev1', run_id: 'run-1', sequence: 1, timestamp: '2026-01-01T00:00:00Z', event: 'run.completed', data: {} }) });
        });
      }
      close() { this.readyState = 3; queueMicrotask(() => this.emit('close')); }
    }
    const storage = new Map<string, string>();
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => { storage.set(key, value); },
      removeItem: (key: string) => { storage.delete(key); },
    });
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/health')) return new Response(JSON.stringify({ status: 'ok' }), { status: 200 });
      if (url.endsWith('/api/runtime/protocol')) return new Response(JSON.stringify({ version: '1.3' }), { status: 200 });
      throw new Error(`unexpected fetch ${url}`);
    }));

    const adapter = new BackendAdapter({ baseUrl: 'http://127.0.0.1:9999' });
    const received: unknown[] = [];
    await adapter.startRun(
      { type: 'run.start', run_id: 'run-1', conversation_id: 'c1', content: 'hi' } as RunStartRequest,
      (frame) => received.push(frame),
    );
    expect(received.some((frame) => (frame as { type?: string }).type === 'protocol.error')).toBe(true);
    // The run-terminating frame still arrives in order after the error.
    expect(received.some((frame) => (frame as { event?: string }).event === 'run.completed')).toBe(true);
  });
});

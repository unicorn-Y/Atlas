import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { BackendAdapter, type RunStartRequest } from '@atlas/backend-adapter';
import { createEventBuffer } from './eventBuffer';
import { applyRuntimeEvent } from './runtimeEvents';
import type { AgentEvent, AgentRun } from '../../types/runtime';

const delta = (sequence: number, content: string): AgentEvent =>
  ({ id: `e${sequence}`, runId: 'r1', sequence, type: 'message.delta', timestamp: '2026-10-02T00:00:00Z', data: { content } });
const attemptDelta = (sequence: number, content: string, attemptId: string): AgentEvent =>
  ({ id: `e${sequence}`, runId: 'r1', sequence, type: 'message.delta', timestamp: '2026-10-02T00:00:00Z', data: { content, attempt_id: attemptId } });
const event = (sequence: number, type: AgentEvent['type'], data: Record<string, unknown> = {}): AgentEvent =>
  ({ id: `e${sequence}`, runId: 'r1', sequence, type, timestamp: '2026-10-02T00:00:00Z', data });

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

// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AgentEvent, AgentRun, AgentRunStatus } from '../../../types/runtime';
import { useAtlasStore } from '../../store/useAtlasStore';
import { cleanup, mount } from '../primitives/testUtils';
import { MessageStreamSlice } from './MessageStreamSlice';
import { registerConversationNode } from './nodeRegistry';

const event = (runId: string, sequence: number, type: AgentEvent['type'], data: Record<string, unknown> = {}, id = `${runId}-${sequence}`): AgentEvent =>
  ({ id, runId, sequence, type, timestamp: `2026-11-24T10:00:0${sequence}Z`, data });

function makeRun(id: string, status: AgentRunStatus, events: AgentEvent[]): AgentRun {
  return {
    id, conversationId: 'conv-1', title: id, status, phase: 'execution',
    startedAt: '2026-11-24T10:00:00Z', updatedAt: '2026-11-24T10:00:00Z',
    lastEventSequence: events[events.length - 1]?.sequence ?? 0, events,
  };
}

const disposers: Array<() => void> = [];

beforeEach(() => {
  window.localStorage.clear();
  useAtlasStore.setState({
    runs: [], activeRunId: null, activeConversationId: 'conv-1', answers: {}, profiles: [], busy: false, paused: false,
  });
});

afterEach(() => {
  cleanup();
  for (const dispose of disposers.splice(0)) dispose();
  vi.restoreAllMocks();
});

describe('MessageStreamSlice', () => {
  it('subscribes by runId: another run streaming does not re-render this slice', () => {
    let firstRenders = 0;
    let secondRenders = 0;
    const secondProps: unknown[] = [];
    disposers.push(registerConversationNode({
      kind: 'slice-first-card',
      match: (candidate) => candidate.type === 'safety.reviewed',
      renderer: ({ item }) => { firstRenders += 1; return <strong>{item.kind === 'extension' ? String(item.data.label ?? '') : ''}</strong>; },
    }));
    disposers.push(registerConversationNode({
      kind: 'slice-second-card',
      match: (candidate) => candidate.type === 'canvas.update',
      renderer: ({ item, firstInTurn, last }) => {
        secondRenders += 1;
        secondProps.push({ kind: item.kind, id: item.id, firstInTurn, last });
        return <strong>{item.kind === 'extension' ? String(item.data.label ?? '') : ''}</strong>;
      },
    }));
    useAtlasStore.setState({
      runs: [
        makeRun('run-first', 'running', [
          event('run-first', 1, 'run.started', { content: '问题一' }),
          event('run-first', 2, 'safety.reviewed', { label: '卡片一' }),
        ]),
        makeRun('run-second', 'running', [
          event('run-second', 1, 'run.started', { content: '问题二' }),
          event('run-second', 2, 'canvas.update', { label: '卡片二' }),
          event('run-second', 3, 'message.delta', { content: '初始回复', attempt_id: 'a' }),
        ]),
      ],
      busy: true,
    });
    const first = mount(<MessageStreamSlice runId="run-first" username="User" />);
    const second = mount(<MessageStreamSlice runId="run-second" username="User" />);
    expect(first.container.textContent).toContain('问题一');
    expect(first.container.textContent).toContain('卡片一');
    expect(second.container.textContent).toContain('问题二');
    expect(second.container.textContent).toContain('卡片二');
    expect(firstRenders).toBe(1);
    expect(secondRenders).toBe(1);
    const afterMount = secondRenders;
    expect(afterMount).toBe(1);

    act(() => {
      useAtlasStore.getState().appendEvent(event('run-second', 4, 'message.delta', { content: '只属于第二个运行', attempt_id: 'a' }));
    });
    // The first slice never re-rendered: its extension renderer count is unchanged.
    expect(firstRenders).toBe(1);
    // A streaming delta only re-renders the reply row; the stable card row is memo-skipped.
    expect(secondRenders).toBe(1);
    expect(secondProps.map((props) => JSON.stringify(props))).toEqual(['{"kind":"extension","id":"run-second-2","firstInTurn":true,"last":false}']);
    expect(first.container.textContent).not.toContain('只属于第二个运行');
    expect(second.container.textContent).toContain('只属于第二个运行');
  });

  it('streams incremental replies without rebuilding the whole slice', () => {
    useAtlasStore.setState({
      runs: [makeRun('run-stream', 'running', [
        event('run-stream', 1, 'run.started', { content: '流式问题' }),
        event('run-stream', 2, 'message.delta', { content: '第一句', attempt_id: 'a' }),
      ])],
      busy: true,
    });
    const { container } = mount(<MessageStreamSlice runId="run-stream" username="User" />);
    expect(container.textContent).toContain('第一句');
    act(() => {
      useAtlasStore.getState().appendEvent(event('run-stream', 3, 'message.delta', { content: '第二句', attempt_id: 'a' }));
    });
    expect(container.textContent).toContain('第一句第二句');
    act(() => {
      useAtlasStore.getState().appendEvent(event('run-stream', 4, 'message.completed', { content: '第一句第二句' }));
    });
    expect(container.textContent).toContain('第一句第二句');
  });

  it('resets the incremental projection when the subscribed runId changes', () => {
    useAtlasStore.setState({
      runs: [
        makeRun('run-a', 'completed', [event('run-a', 1, 'run.started', { content: 'A 的问题' })]),
        makeRun('run-b', 'completed', [event('run-b', 1, 'run.started', { content: 'B 的问题' })]),
      ],
    });
    const { container, root } = mount(<MessageStreamSlice runId="run-a" username="User" />);
    expect(container.textContent).toContain('A 的问题');
    act(() => root.render(<MessageStreamSlice runId="run-b" username="User" />));
    expect(container.textContent).toContain('B 的问题');
    expect(container.textContent).not.toContain('A 的问题');
  });

  it('renders the fallback when the run does not exist', () => {
    const { container } = mount(<MessageStreamSlice runId="missing" username="User" fallback={<span>没有这个运行</span>} />);
    expect(container.textContent).toContain('没有这个运行');
  });
});
// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage as ConversationMessageData } from '@atlas/backend-adapter';
import type { AgentEvent, AgentRun } from '../../types/runtime';
import { useAtlasStore } from '../store/useAtlasStore';
import { conversationProjectionStore } from '../store/conversationProjection';
import MessageThread from './MessageThread';

vi.mock('react-virtuoso', async () => {
  const { forwardRef } = await import('react');
  return {
    Virtuoso: forwardRef(({ data, itemContent }: { data: unknown[]; itemContent: (index: number, row: unknown) => unknown }, _ref) =>
      <div data-test-virtuoso>{data.map((row, index) => <section key={index}>{itemContent(index, row) as never}</section>)}</div>),
  };
});
vi.mock('./ConversationActivity', () => ({
  TimelineRow: ({ item }: { item: { kind: string; content?: string } }) =>
    <span data-timeline-kind={item.kind}>{item.kind === 'reply' || item.kind === 'user' ? item.content ?? '' : ''}</span>,
  registerConversationNode: () => () => undefined,
}));
vi.mock('./ConversationMessage', () => ({
  default: ({ id, role, content }: { id?: string; role: string; content: string }) =>
    <p data-message-id={id} data-message-role={role}>{content}</p>,
}));
vi.mock('./ComputerUseTrail', () => ({ default: () => null }));
vi.mock('./conversation-search/ConversationSearch', () => ({
  ConversationSearch: () => null, clearConversationHighlights: vi.fn(), findConversationMatches: () => [], highlightConversationRow: vi.fn(),
}));

const historyMessage: ConversationMessageData = {
  id: 'm-1', conversation_id: 'projection-thread', role: 'user', content: '历史消息', created_at: '2026-11-28T10:00:00Z',
};
const loadedHistoryMessage: ConversationMessageData = {
  id: 'm-2', conversation_id: 'projection-thread', role: 'assistant', content: '加载到的历史', created_at: '2026-11-28T10:00:01Z',
};

let seq = 0;
function event(type: AgentEvent['type'], data: Record<string, unknown> = {}): AgentEvent {
  seq += 1;
  return { id: `run-p-${seq}`, runId: 'run-p', sequence: seq, type, timestamp: `2026-11-28T10:00:0${seq}Z`, data };
}

const runStarted = event('run.started', { content: '新任务' });
const firstDelta = event('message.delta', { content: '流式一', attempt_id: 'attempt-a' });

function liveRun(events: AgentEvent[], status: AgentRun['status'] = 'running'): AgentRun {
  return {
    id: 'run-p', conversationId: 'projection-thread', title: '新任务', status, phase: 'execution',
    startedAt: '2026-11-28T10:00:00Z', updatedAt: '2026-11-28T10:00:02Z',
    lastEventSequence: events.at(-1)?.sequence ?? 0, events,
  };
}

let view: ReactTestRenderer | undefined;

const mount = async (history: ConversationMessageData[]) => {
  const node = Object.assign(new EventTarget(), { clientHeight: 600, scrollBy: vi.fn(), querySelectorAll: () => [] });
  await act(async () => {
    view = create(<MessageThread history={history} username="User" historyActions={() => null}
      emptyState={null} footerNote={null} threadRef={{ current: null }} setTab={vi.fn()} />, {
      createNodeMock: (element) => element.props['aria-label'] === '任务活动' ? node : null,
    });
  });
  return view!;
};

const text = () => view!.root.findAll((node) => node.type === 'p' || node.type === 'span')
  .map((node) => node.children.map((child) => typeof child === 'string' ? child : '').join('')).join('|');

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  seq = 0;
  conversationProjectionStore.resetAll();
  useAtlasStore.setState({
    activeConversationId: 'projection-thread', activeRunId: 'run-p', runs: [liveRun([runStarted, firstDelta])],
    busy: true, paused: false, conversationMessages: { 'projection-thread': [historyMessage] },
    apiBaseUrl: '',
    messagesHasEarlier: { 'projection-thread': false }, loadingEarlierConversationId: null,
    loadingMessagesConversationId: null, answers: {}, profiles: [],
  });
});

afterEach(() => {
  if (view) act(() => view!.unmount());
  view = undefined;
  conversationProjectionStore.resetAll();
  vi.restoreAllMocks();
});

describe('MessageThread reads the conversation projection', () => {
  it('renders the snapshot and updates from a projection delta without a store event', async () => {
    const thread = await mount([historyMessage]);
    // Snapshot folded the run events into the projection; the thread renders its timeline.
    expect(text()).toContain('历史消息');
    expect(text()).toContain('新任务');
    expect(text()).toContain('流式一');

    const next = { id: 'projection-delta', runId: 'run-p', sequence: 3, type: 'message.delta' as const,
      timestamp: '2026-11-28T10:00:03Z', data: { content: '继续', attempt_id: 'attempt-a' } };
    act(() => { conversationProjectionStore.applyDelta('projection-thread', next, { seq: 3, epoch: 'run:run-p' }); });

    // The store's run.events were not touched: only the projection delta drove this update.
    expect(useAtlasStore.getState().runs[0].events).toHaveLength(2);
    expect(text()).toContain('流式一继续');
    expect(conversationProjectionStore.getSnapshot('projection-thread').stale).toBe(false);
    expect(thread.root.findAllByProps({ 'data-timeline-kind': 'reply' }).length).toBe(1);
  });

  it('renders stored rows from projection.messages after the snapshot', async () => {
    useAtlasStore.setState({ activeRunId: null, runs: [], busy: false });
    await mount([historyMessage]);
    expect(text()).toContain('历史消息');

    const projected: ConversationMessageData = {
      id: 'm-projected', conversation_id: 'projection-thread', role: 'assistant', content: '来自投影的消息', created_at: '',
    };
    act(() => {
      conversationProjectionStore.applySnapshot('projection-thread', { messages: [projected], run: null }, { seq: 0, epoch: 'idle' });
    });
    expect(text()).toContain('来自投影的消息');
    expect(text()).not.toContain('历史消息');
    expect(conversationProjectionStore.getSnapshot('projection-thread').messages.map((entry) => entry.id)).toEqual(['m-projected']);
  });

  it('re-snapshots when the visible history grows (history load)', async () => {
    await mount([historyMessage]);
    expect(conversationProjectionStore.getSnapshot('projection-thread').messages.map((entry) => entry.id)).toEqual(['m-1']);

    await act(async () => {
      view!.update(<MessageThread history={[historyMessage, loadedHistoryMessage]} username="User" historyActions={() => null}
        emptyState={null} footerNote={null} threadRef={{ current: null }} setTab={vi.fn()} />);
    });
    expect(text()).toContain('加载到的历史');
    expect(conversationProjectionStore.getSnapshot('projection-thread').messages.map((entry) => entry.id)).toEqual(['m-1', 'm-2']);
  });
});
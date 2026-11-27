// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AgentEvent, AgentRun } from '../../types/runtime';
import { useAtlasStore } from '../store/useAtlasStore';
import MessageThread, { BoundedScrollStateCache, createScrollStateKey } from './MessageThread';

vi.mock('react-virtuoso', async () => {
  const { forwardRef } = await import('react');
  return { Virtuoso: forwardRef(({ data, itemContent }: { data: unknown[]; itemContent: (index: number, row: unknown) => unknown }, _ref) =>
    <div data-test-virtuoso>{data.map((row, index) => <section key={index}>{itemContent(index, row) as never}</section>)}</div>) };
});
vi.mock('./ConversationActivity', () => ({ TimelineRow: () => null }));
vi.mock('./ConversationMessage', () => ({ default: ({ content }: { content: string }) => <p>{content}</p> }));
vi.mock('./ComputerUseTrail', () => ({ default: () => null }));
vi.mock('./conversation-search/ConversationSearch', () => ({
  ConversationSearch: () => null, clearConversationHighlights: vi.fn(), findConversationMatches: () => [], highlightConversationRow: vi.fn(),
}));

const unreadable = (role: string, id = role) => ({ id, conversation_id: 'session-1', role, content: 'historical payload', created_at: '' });
const run = (status: AgentRun['status'], events: AgentEvent[] = []): AgentRun => ({ id: 'run-1', conversationId: 'session-1', title: 'Session',
  status, phase: 'execution', startedAt: '', updatedAt: '', lastEventSequence: events.length, events });
let view: ReactTestRenderer | undefined;

async function mount(history: ReturnType<typeof unreadable>[]) {
  const node = Object.assign(new EventTarget(), { clientHeight: 600, scrollBy: vi.fn(), querySelectorAll: () => [] });
  await act(async () => {
    view = create(<MessageThread history={history as never} username="User" historyActions={() => null}
      emptyState={null} footerNote={null} threadRef={{ current: null }} setTab={vi.fn()} />, {
      createNodeMock: (element) => element.props['aria-label'] === '任务活动' ? node : null,
    });
  });
  return view!;
}

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  useAtlasStore.setState({ activeConversationId: 'session-1', activeRunId: null, runs: [], busy: false, paused: false,
    conversationMessages: { 'session-1': [] }, messagesHasEarlier: { 'session-1': false }, loadingEarlierConversationId: null,
    loadingMessagesConversationId: null, answers: {}, profiles: [], conversations: [{ id: 'session-1', title: 'Session', workspace: 'C:/repo' } as never] });
});
afterEach(() => { if (view) act(() => view!.unmount()); view = undefined; vi.restoreAllMocks(); });

describe('MessageThread recovery states', () => {
  it('keys scroll restoration by workspace, pane, session and display view', () => {
    expect(createScrollStateKey('repo-a', 'main', 'session-1', 'chat')).not.toBe(createScrollStateKey('repo-b', 'main', 'session-1', 'chat'));
    expect(createScrollStateKey('repo-a', 'main', 'session-1', 'chat')).not.toBe(createScrollStateKey('repo-a', 'side-1', 'session-1', 'chat'));
    expect(createScrollStateKey('repo-a', 'main', 'session-1', 'chat')).not.toBe(createScrollStateKey('repo-a', 'main', 'session-2', 'chat'));
  });

  it('keeps the most recently used snapshots within the LRU bound', () => {
    const cache = new BoundedScrollStateCache<number>(2);
    cache.set('first', 1);
    cache.set('second', 2);
    expect(cache.get('first')).toBe(1);
    cache.set('third', 3);
    expect(cache.has('first')).toBe(true);
    expect(cache.has('second')).toBe(false);
    expect(cache.size).toBe(2);
  });

  it('renders an unknown historical role as a one-line unreadable row', async () => {
    const thread = await mount([unreadable('assistant_v99')]);
    const row = thread.root.findByProps({ 'aria-label': '无法读取的历史消息' });
    expect(row.props.className).toContain('truncate');
    expect(row.children.join('')).toContain('无法读取此历史消息（assistant_v99）');
  });

  it('does not show the thinking placeholder while an approval is pending', async () => {
    const event = { id: 'approval-1', runId: 'run-1', sequence: 1, timestamp: '', type: 'approval.required', data: { approval_id: 'approval-1' } } as AgentEvent;
    useAtlasStore.setState({ busy: true, activeRunId: 'run-1', runs: [run('waiting', [event])] });
    const thread = await mount([]);
    expect(thread.root.findAllByProps({ 'aria-label': 'Atlas 正在思考' })).toHaveLength(0);
  });

  it('does not show the thinking placeholder during maintenance work', async () => {
    useAtlasStore.setState({ busy: true, initBusy: true, activeRunId: 'run-1', runs: [run('running')] });
    const thread = await mount([]);
    expect(thread.root.findAllByProps({ 'aria-label': 'Atlas 正在思考' })).toHaveLength(0);
  });
});

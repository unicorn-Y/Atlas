// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage as ConversationMessageData } from '@atlas/backend-adapter';
import { useAtlasStore } from '../store/useAtlasStore';
import MessageThread from './MessageThread';
import type { SessionJournalRow } from './timeline';

vi.mock('react-virtuoso', async () => {
  const { forwardRef } = await import('react');
  return {
    Virtuoso: forwardRef(({ data, itemContent }: { data: unknown[]; itemContent: (index: number, row: unknown) => unknown }, _ref) =>
      <div data-test-virtuoso>{data.map((row, index) => <section key={index}>{itemContent(index, row) as never}</section>)}</div>),
  };
});
vi.mock('./ConversationActivity', () => ({ TimelineRow: () => null }));
vi.mock('./ConversationMessage', () => ({
  default: ({ id, role, content }: { id?: string; role: string; content: string }) =>
    <p data-message-id={id} data-message-role={role}>{content}</p>,
}));
vi.mock('./ComputerUseTrail', () => ({ default: () => null }));
vi.mock('./conversation-search/ConversationSearch', () => ({
  ConversationSearch: () => null, clearConversationHighlights: vi.fn(), findConversationMatches: () => [], highlightConversationRow: vi.fn(),
}));

const messages: ConversationMessageData[] = [
  { id: 'm-1', conversation_id: 'session-1', role: 'user', content: '跑一下检查', created_at: '2026-11-27T00:00:00.000Z' },
  { id: 'm-2', conversation_id: 'session-1', role: 'assistant', content: '好', created_at: '2026-11-27T00:00:01.000Z' },
];

let view: ReactTestRenderer | undefined;
let journal: SessionJournalRow[] = [];

const mount = async () => {
  const node = Object.assign(new EventTarget(), {
    clientHeight: 600, scrollHeight: 600, scrollTop: 0, scrollBy: vi.fn(),
    querySelectorAll: () => [], getBoundingClientRect: () => ({ top: 0, bottom: 600, height: 600 }),
  });
  await act(async () => {
    view = create(<MessageThread history={messages} username="User" historyActions={() => null}
      emptyState={null} footerNote={null} threadRef={{ current: null }} setTab={vi.fn()} />, {
      createNodeMock: (element) => element.props['aria-label'] === '任务活动' ? node : null,
    });
  });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  return view!;
};

const anchors = () => view!.root.findAll(
  (node) => Boolean(node.props && node.props['data-turn-hook-summary'] !== undefined),
);

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  journal = [];
  useAtlasStore.setState({
    apiBaseUrl: 'http://atlas.test', activeConversationId: 'session-1', activeRunId: null,
    runs: [], busy: false, paused: false,
    conversationMessages: { 'session-1': messages }, messagesHasEarlier: { 'session-1': false },
    loadingEarlierConversationId: null, loadingMessagesConversationId: null,
    answers: {}, profiles: [],
  });
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true, status: 200, json: async () => journal,
  })));
});

afterEach(() => {
  if (view) act(() => view!.unmount());
  view = undefined;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('MessageThread durable hook history', () => {
  it('renders one TurnHookSummary per journal turn beside stored messages', async () => {
    journal = [
      { seq: 1, event_type: 'turn/start', payload: { turn_id: 'run-1' } },
      {
        seq: 2, event_type: 'hook.ran',
        payload: {
          event: 'SessionStart', name: 'boot', sourceKind: 'user',
          status: 'success', duration_ms: 12, run_id: 'run-1', turn_id: 'run-1',
        },
      },
      {
        seq: 3, event_type: 'hook.ran',
        payload: {
          event: 'PreToolUse', sourceKind: 'project', status: 'failed',
          exit_code: 1, duration_ms: 1250, run_id: 'run-1', turn_id: 'run-1',
        },
      },
      { seq: 4, event_type: 'turn/start', payload: { turn_id: 'run-2' } },
      {
        seq: 5, event_type: 'hook.ran',
        payload: { event: 'Stop', sourceKind: 'plugin', status: 'blocked', run_id: 'run-2', turn_id: 'run-2' },
      },
    ];
    await mount();

    const fetchMock = globalThis.fetch as ReturnType<typeof vi.fn>;
    expect(String(fetchMock.mock.calls[0][0])).toContain(
      '/api/conversations/session-1/session-events?kind=hook.ran&limit=200',
    );
    const summary = anchors();
    expect(summary).toHaveLength(2);
    expect(String(summary[0].props['aria-label'])).toContain('本轮 2 个 Hook');
    expect(String(summary[0].props['aria-label'])).toContain('1 失败');
    expect(String(summary[1].props['aria-label'])).toContain('1 已阻止');
  });

  it('deduplicates replayed journal rows by seq instead of counting them twice', async () => {
    const row: SessionJournalRow = {
      seq: 2, event_type: 'hook.ran',
      payload: { event: 'SessionStart', sourceKind: 'user', status: 'success', run_id: 'run-1' },
    };
    journal = [{ seq: 1, event_type: 'turn/start', payload: { turn_id: 'run-1' } }, row, { ...row }];
    await mount();

    const summary = anchors();
    expect(summary).toHaveLength(1);
    expect(String(summary[0].props['aria-label'])).toContain('本轮 1 个 Hook');
  });

  it('renders no hook anchor when the journal has no executions', async () => {
    journal = [{ seq: 1, event_type: 'message/append', payload: { message_id: 'm-1' } }];
    await mount();
    expect(anchors()).toHaveLength(0);
  });

  it('never duplicates the active run hooks that are still streaming live', async () => {
    useAtlasStore.setState({ activeRunId: 'run-live' });
    journal = [
      {
        seq: 2, event_type: 'hook.ran',
        payload: { event: 'SessionStart', run_id: 'run-live', turn_id: 'run-live' },
      },
      {
        seq: 3, event_type: 'hook.ran',
        payload: { event: 'Stop', run_id: 'run-old', turn_id: 'run-old' },
      },
    ];
    await mount();

    const summary = anchors();
    expect(summary).toHaveLength(1);
    expect(String(summary[0].props['aria-label'])).toContain('本轮 1 个 Hook');
  });
});
// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage as ConversationMessageData } from '@atlas/backend-adapter';
import { useAtlasStore } from '../store/useAtlasStore';
import MessageThread from './MessageThread';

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

const messages: ConversationMessageData[] = Array.from({ length: 400 }, (_, index) => ({
  id: `m-${index}`, conversation_id: 'session-1', role: index % 2 === 0 ? 'user' : 'assistant',
  content: `第 ${index + 1} 条消息`, created_at: '',
}));

let view: ReactTestRenderer | undefined;
const mount = async () => {
  const node = Object.assign(new EventTarget(), { clientHeight: 600, scrollBy: vi.fn(), querySelectorAll: () => [] });
  await act(async () => {
    view = create(<MessageThread history={messages} username="User" historyActions={() => null}
      emptyState={null} footerNote={null} threadRef={{ current: null }} setTab={vi.fn()} />, {
      createNodeMock: (element) => element.props['aria-label'] === '任务活动' ? node : null,
    });
  });
  return view!;
};
const renderedIds = () => view!.root.findAll((node) => node.type === 'p' && Boolean(node.props['data-message-id'])).map((node) => String(node.props['data-message-id']));
const flatten = (value: unknown): string => Array.isArray(value) ? value.map(flatten).join('') : value && typeof value === 'object' && 'children' in value
  ? flatten((value as { children: unknown }).children) : String(value ?? '');
const buttonWithText = (text: string) => view!.root.findAllByType('button').find((button) => flatten(button.children).includes(text));

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  useAtlasStore.setState({
    activeConversationId: 'session-1', activeRunId: null, runs: [], busy: false, paused: false,
    conversationMessages: { 'session-1': messages }, messagesHasEarlier: { 'session-1': false },
    loadingEarlierConversationId: null, loadingMessagesConversationId: null, answers: {}, profiles: [],
  });
});

afterEach(() => { if (view) act(() => view!.unmount()); view = undefined; vi.restoreAllMocks(); });

describe('MessageThread long-conversation window', () => {
  it('mounts one 80-message chunk instead of all 400 history messages', async () => {
    await mount();
    expect(renderedIds()).toHaveLength(80);
    expect(renderedIds()).not.toContain('m-0');
    expect(renderedIds()).toContain('m-320');
    const chunk = buttonWithText('显示更早的 80 条消息')!;
    expect(chunk).toBeTruthy();
    expect(flatten(chunk!.children)).toContain('还有 320 条');
  });

  it('reveals older history one chunk per click until every message is mounted', async () => {
    await mount();
    for (const expected of [160, 240, 320, 400]) {
      const chunk = buttonWithText('显示更早的');
      expect(chunk).toBeTruthy();
      act(() => chunk!.props.onClick());
      expect(renderedIds()).toHaveLength(expected);
    }
    expect(buttonWithText('显示更早的')).toBeUndefined();
    expect(renderedIds()).toContain('m-0');
  });
});
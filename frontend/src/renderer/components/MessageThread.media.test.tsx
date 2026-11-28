// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage as ConversationMessageData } from '@atlas/backend-adapter';
import { useAtlasStore } from '../store/useAtlasStore';
import MessageThread from './MessageThread';

vi.mock('react-virtuoso', () => ({
  Virtuoso: ({ data, itemContent }: { data: unknown[]; itemContent: (index: number, row: unknown) => unknown }) =>
    <div>{data.map((row, index) => <section key={index}>{itemContent(index, row) as never}</section>)}</div>,
}));
vi.mock('./ConversationActivity', () => ({ TimelineRow: () => null }));
vi.mock('./ComputerUseTrail', () => ({ default: () => null }));
vi.mock('./conversation-search/ConversationSearch', () => ({
  ConversationSearch: () => null, clearConversationHighlights: vi.fn(),
  findConversationMatches: () => [], highlightConversationRow: vi.fn(),
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const PNG = 'data:image/png;base64,iVBORw0KGgo=';
let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  useAtlasStore.setState({
    activeConversationId: 'c1', activeRunId: null, runs: [], busy: false, paused: false,
    conversationMessages: {}, messagesHasEarlier: {}, loadingEarlierConversationId: null,
    loadingMessagesConversationId: null, answers: {}, profiles: [],
  });
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  document.body.innerHTML = '';
});

describe('MessageThread sent media history', () => {
  it('renders a multimodal user turn as its prompt plus an ordered media gallery, not an unreadable row', () => {
    const history = [{
      id: 'm-1', conversation_id: 'c1', role: 'user', created_at: '',
      content: [
        { type: 'text', text: '看这张图' },
        { type: 'image_url', image_url: { url: PNG } },
        { type: 'image_url', image_url: { url: PNG } },
      ],
    }] as unknown as ConversationMessageData[];
    act(() => root.render(<MessageThread history={history} username="User" historyActions={() => null}
      emptyState={null} footerNote={null} threadRef={{ current: null }} setTab={vi.fn()} />));
    expect(container.textContent).toContain('看这张图');
    expect(container.textContent).not.toContain('无法读取');
    expect(container.querySelectorAll('[data-sent-media-gallery] img')).toHaveLength(1);
    expect(container.querySelector('[data-sent-media-gallery]')!.getAttribute('aria-label')).toBe('已发送媒体（1）');
  });
});
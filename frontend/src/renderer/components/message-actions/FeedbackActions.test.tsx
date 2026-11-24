// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FeedbackActions } from './FeedbackActions';
import { feedbackState } from './feedbackState';
import { feedbackDialog } from './feedbackDialogStore';
import { useAtlasStore } from '../../store/useAtlasStore';
import { TooltipProvider } from '../primitives/Tooltip';
import { cleanup, mount } from '../primitives/testUtils';

const ITEM = {
  id: 'f1', conversation_id: 'conv-1', message_id: 'msg-1', rating: 'positive' as const,
  reasons: [], note: '', version: 3,
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
};

let requests: Array<{ url: string; init?: RequestInit }> = [];

beforeEach(() => {
  feedbackState.reset();
  feedbackDialog.reset();
  requests = [];
  useAtlasStore.setState({ apiBaseUrl: 'http://api', activeConversationId: 'conv-1', activeRunId: 'run-1', connected: true });
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    requests.push({ url, init });
    if (init?.method === 'DELETE') return new Response(JSON.stringify(ITEM), { status: 200 });
    if (init?.method === 'PUT') return new Response(JSON.stringify({ ...ITEM, version: 4 }), { status: 200 });
    return new Response(JSON.stringify({ items: [ITEM], count: 1 }), { status: 200 });
  }));
});

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

async function flush(): Promise<void> {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

function renderActions() {
  return mount(<TooltipProvider><FeedbackActions messageId="msg-1" conversationId="conv-1" /></TooltipProvider>);
}

function button(container: HTMLElement, label: string): HTMLButtonElement {
  return container.querySelector<HTMLButtonElement>(`[aria-label="${label}"]`)!;
}

describe('FeedbackActions', () => {
  it('seeds on first focus and echoes the stored rating as a pressed button', async () => {
    const { container } = renderActions();
    expect(requests).toHaveLength(0);
    act(() => { button(container, '点赞').focus(); });
    await flush();
    expect(requests[0]!.url).toBe('http://api/api/feedback?conversation_id=conv-1&limit=1000');
    const like = button(container, '取消点赞');
    expect(like.getAttribute('aria-pressed')).toBe('true');
    expect(button(container, '点踩').getAttribute('aria-pressed')).toBe('false');
  });

  it('clicking the recorded rating retracts it with the observed version', async () => {
    const { container } = renderActions();
    act(() => { button(container, '点赞').focus(); });
    await flush();
    act(() => { button(container, '取消点赞').click(); });
    await flush();
    const deletion = requests.find((request) => request.init?.method === 'DELETE');
    expect(deletion?.url).toBe('http://api/api/feedback?conversation_id=conv-1&message_id=msg-1&expected_version=3');
    expect(button(container, '点赞').getAttribute('aria-pressed')).toBe('false');
  });

  it('clicking the opposite rating opens the structured dialog instead of recording immediately', async () => {
    const { container } = renderActions();
    act(() => { button(container, '点赞').focus(); });
    await flush();
    act(() => { button(container, '点踩').click(); });
    await flush();
    expect(feedbackDialog.getSnapshot().target).toMatchObject({
      messageId: 'msg-1', conversationId: 'conv-1', rating: 'negative',
    });
    // No PUT happens before the dialog is submitted.
    expect(requests.some((request) => request.init?.method === 'PUT')).toBe(false);
  });

  it('disables both buttons while a retraction is in flight', async () => {
    let release: (() => void) | null = null;
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      requests.push({ url, init });
      if (init?.method === 'DELETE') await new Promise<void>((resolve) => { release = resolve; });
      if (init?.method === 'DELETE') return new Response(JSON.stringify(ITEM), { status: 200 });
      return new Response(JSON.stringify({ items: [ITEM], count: 1 }), { status: 200 });
    }));
    const { container } = renderActions();
    act(() => { button(container, '点赞').focus(); });
    await flush();
    act(() => { button(container, '取消点赞').click(); });
    await flush();
    expect(button(container, '取消点赞').disabled).toBe(true);
    expect(button(container, '点踩').disabled).toBe(true);
    await act(async () => { release?.(); await Promise.resolve(); });
    expect(button(container, '点赞').disabled).toBe(false);
  });

  it('does not jump to the dialog when the deep read fails, but reports it', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 500 })));
    const { container } = renderActions();
    act(() => { button(container, '点赞').focus(); });
    await flush();
    expect(container.querySelector('[role="status"]')?.textContent).toContain('反馈状态读取失败');
  });
});
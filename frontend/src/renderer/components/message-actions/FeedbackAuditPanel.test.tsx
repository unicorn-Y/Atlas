// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { FeedbackAuditPanel } from './FeedbackAuditPanel';
import { cleanup, mount } from '../primitives/testUtils';

const AUDIT = {
  total_events: 3,
  total_items: 2,
  positive: 1,
  negative: 1,
  by_reason: { 'task-result': 1, 'other': 0 },
  trajectory_linked: 1,
  items: [{
    id: 'a1', event: 'put', at: '2026-11-21T10:00:00Z', feedback_id: 'f1',
    conversation_id: 'c1', message_id: 'msg-abcdef', rating: 'negative',
    reasons: ['task-result'], note_present: true, note_length: 12,
    trajectory_summary_id: 'traj_0123456789abcdef', version: 1,
  }],
};

function mockAudit(status = 200, body: unknown = AUDIT) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(body), { status }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

async function flush(): Promise<void> {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

describe('FeedbackAuditPanel', () => {
  it('renders counts, reason tags and the newest mutations without note text', async () => {
    const fetchMock = mockAudit();
    const { container } = mount(<FeedbackAuditPanel apiBaseUrl="http://api" connected />);
    await flush();
    expect(fetchMock.mock.calls[0]![0]).toBe('http://api/api/feedback/audit?limit=20');
    expect(container.textContent).toContain('2 条记录');
    expect(container.textContent).toContain('点赞 1');
    expect(container.textContent).toContain('点踩 1');
    expect(container.textContent).toContain('答非所问 1');
    expect(container.textContent).toContain('有补充说明（12 字）');
    expect(container.textContent).toContain('traj_0123456789abcdef');
  });

  it('shows an empty state before any feedback exists', async () => {
    mockAudit(200, { ...AUDIT, total_items: 0, items: [] });
    const { container } = mount(<FeedbackAuditPanel apiBaseUrl="http://api" connected />);
    await flush();
    expect(container.textContent).toContain('还没有反馈记录');
  });

  it('surfaces read failures and offers a refresh', async () => {
    const fetchMock = mockAudit(500, { detail: '账本损坏' });
    const { container } = mount(<FeedbackAuditPanel apiBaseUrl="http://api" connected />);
    await flush();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('账本损坏');
    const refresh = container.querySelector<HTMLButtonElement>('[aria-label="刷新反馈审计"]')!;
    act(() => { refresh.click(); });
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('explains when the backend is not connected and does not fetch', () => {
    const fetchMock = mockAudit();
    const { container } = mount(<FeedbackAuditPanel apiBaseUrl="http://api" connected={false} />);
    expect(container.textContent).toContain('后端没有连接');
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
import { afterEach, describe, expect, it, vi } from 'vitest';
import { deleteFeedback, listFeedback, putFeedback, feedbackKey, FEEDBACK_REASONS } from './feedbackClient';

afterEach(() => { vi.restoreAllMocks(); });

const item = {
  id: 'f1', conversation_id: 'c1', message_id: 'm1', rating: 'negative' as const,
  reasons: ['task-result'], note: '', version: 2,
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
};

function mockFetch(status: number, body: unknown) {
  const fetchMock = vi.fn(async (_input: string, _init?: RequestInit) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

describe('feedback client', () => {
  it('reads one conversation list and filters malformed rows', async () => {
    const fetchMock = mockFetch(200, { items: [item, { nope: true }], count: 2 });
    const result = await listFeedback('http://127.0.0.1:8765', 'c1');
    expect(result).toEqual({ ok: true, items: [item] });
    expect(fetchMock.mock.calls[0]![0]).toBe('http://127.0.0.1:8765/api/feedback?conversation_id=c1&limit=1000');
  });

  it('PUTs structured feedback and returns the authoritative item', async () => {
    const fetchMock = mockFetch(200, item);
    const result = await putFeedback('http://x', {
      conversation_id: 'c1', message_id: 'm1', rating: 'negative', reasons: ['task-result'], note: '漏了步骤',
      expected_version: 1, trajectory_summary_id: 'traj_0123456789abcdef',
    });
    expect(result).toEqual({ ok: true, item });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('http://x/api/feedback');
    expect(init!.method).toBe('PUT');
    expect(JSON.parse(String(init!.body))).toMatchObject({
      rating: 'negative', reasons: ['task-result'], note: '漏了步骤', expected_version: 1,
      trajectory_summary_id: 'traj_0123456789abcdef',
    });
  });

  it('turns 409 into a conflict carrying the authoritative current item', async () => {
    mockFetch(409, { detail: { code: 'version-conflict', current: { ...item, version: 5 } } });
    const result = await putFeedback('http://x', { conversation_id: 'c1', message_id: 'm1', rating: 'positive' });
    expect(result.ok).toBe(false);
    if (result.ok || result.code !== 'version-conflict') throw new Error('expected a conflict');
    expect(result.code).toBe('version-conflict');
    expect(result.current?.version).toBe(5);
  });

  it('reports validation, not-found and network failures without throwing', async () => {
    mockFetch(422, { detail: '补充说明最多 2000 个字符' });
    const invalid = await putFeedback('http://x', { conversation_id: 'c1', message_id: 'm1', rating: 'negative' });
    expect(invalid).toMatchObject({ ok: false, code: 'invalid', message: '补充说明最多 2000 个字符' });

    mockFetch(404, { detail: { code: 'target-not-found' } });
    const missing = await putFeedback('http://x', { conversation_id: 'c1', message_id: 'm1', rating: 'negative' });
    expect(missing).toMatchObject({ ok: false, code: 'target-not-found' });

    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline'); }));
    const offline = await putFeedback('http://x', { conversation_id: 'c1', message_id: 'm1', rating: 'negative' });
    expect(offline).toMatchObject({ ok: false, code: 'network', message: 'offline' });
  });

  it('DELETE sends the observed version and maps a missing target to missing', async () => {
    const fetchMock = mockFetch(200, item);
    const removed = await deleteFeedback('http://x', 'c1', 'm1', 3);
    expect(removed).toEqual({ ok: true, removed: item });
    expect(fetchMock.mock.calls[0]![0]).toBe('http://x/api/feedback?conversation_id=c1&message_id=m1&expected_version=3');

    mockFetch(404, {});
    const missing = await deleteFeedback('http://x', 'c1', 'm1');
    expect(missing).toMatchObject({ ok: false, code: 'missing' });
  });

  it('exposes the shared reason taxonomy and key format', () => {
    expect(FEEDBACK_REASONS.map((reason) => reason.id)).toEqual([
      'task-result', 'instruction-following', 'product-interaction', 'service-stability',
      'resource-cost', 'security-privacy-permission', 'other',
    ]);
    expect(feedbackKey('c1', 'm1')).toBe('c1\u0000m1');
  });
});
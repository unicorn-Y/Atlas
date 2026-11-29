import { afterEach, describe, expect, it, vi } from 'vitest';
import { BackendAdapter, taskIndexRowToConversation } from '../src/client';

afterEach(() => {
  vi.unstubAllGlobals();
});

const json = (body: unknown, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
}) as Response;

/** Route health + task-index + conversations by URL and record every request. */
function stubBackend(routes: Record<string, () => Response>) {
  const calls: string[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    calls.push(url);
    if (url.endsWith('/api/health')) return json({ protocol_version: '1.3' });
    for (const [needle, handler] of Object.entries(routes)) {
      if (url.includes(needle)) return handler();
    }
    return json({}, 404);
  });
  vi.stubGlobal('fetch', fetchMock);
  return { calls };
}

const page = (items: unknown[]) => json({
  items,
  next_cursor: null,
  total: items.length,
  has_more: false,
  sort_by: 'updated',
  kind: 'all',
  workspace_key: null,
});

describe('Task index is the sidebar list source', () => {
  it('maps index rows onto conversation summaries without calling /api/conversations', async () => {
    const { calls } = stubBackend({
      '/api/task-index/tasks': () => page([
        {
          task_id: 'task-1', title: 'Release train', updated_at: '2026-03-01T00:00:00+00:00',
          created_at: '2026-01-01T00:00:00+00:00', pinned: true, archived: false, unread: true,
          workspace_identity: 'C:/work/alpha', message_count: 4, preview: 'ship it',
          task_status: 'active', provider: 'openai', mode: 'plan',
        },
        {
          task_id: 'task-2', title: 'Old plan', updated_at: '2025-12-01T00:00:00+00:00',
          task_status: 'archived',
        },
      ]),
    });
    const adapter = new BackendAdapter({ baseUrl: 'http://localhost:8765' });
    await adapter.initialize();

    const conversations = await adapter.getConversations();
    expect(conversations).toHaveLength(2);
    expect(conversations[0]).toMatchObject({
      id: 'task-1', title: 'Release train', pinned: true, unread: true,
      archived: false, workspace: 'C:/work/alpha', message_count: 4, source: 'task-index',
    });
    expect(conversations[1]).toMatchObject({ id: 'task-2', archived: true, task_status: 'archived' });
    expect(calls.some((url) => url.endsWith('/api/conversations'))).toBe(false);
    expect(calls[1]).toContain('/api/task-index/tasks?');
    expect(calls[1]).toContain('limit=200');
    expect(calls[1]).toContain('kind=all');
  });

  it('falls back to conversations when the index is empty or unwired', async () => {
    const { calls } = stubBackend({
      '/api/task-index/tasks': () => json({}, 503),
      '/api/conversations': () => json([{ id: 'conv-1', title: 'Fallback' }]),
    });
    const adapter = new BackendAdapter({ baseUrl: 'http://localhost:8765' });
    await adapter.initialize();

    await expect(adapter.getConversations()).resolves.toEqual([{ id: 'conv-1', title: 'Fallback' }]);
    expect(calls.some((url) => url.endsWith('/api/conversations'))).toBe(true);

    stubBackend({
      '/api/task-index/tasks': () => page([]),
      '/api/conversations': () => json([{ id: 'conv-2', title: 'Not backfilled yet' }]),
    });
    const second = new BackendAdapter({ baseUrl: 'http://localhost:8765' });
    await second.initialize();
    await expect(second.getConversations()).resolves.toEqual([
      { id: 'conv-2', title: 'Not backfilled yet' },
    ]);
  });

  it('exposes the sortBy/kind/snippet/cursor query surface', async () => {
    const { calls } = stubBackend({
      '/api/task-index/tasks': () => page([]),
    });
    const adapter = new BackendAdapter({ baseUrl: 'http://localhost:8765' });
    await adapter.initialize();

    await adapter.getTaskIndex({
      q: 'deploy', sortBy: 'created', kind: 'pinned', snippet: true,
      limit: 25, cursor: 'next-1', workspace: 'C:/work', archived: false, pinned: true,
    });
    const url = calls[calls.length - 1];
    expect(url).toContain('q=deploy');
    expect(url).toContain('sort_by=created');
    expect(url).toContain('kind=pinned');
    expect(url).toContain('snippet=true');
    expect(url).toContain('limit=25');
    expect(url).toContain('cursor=next-1');
    expect(url).toContain('workspace=C%3A%2Fwork');
    expect(url).toContain('archived=false');
    expect(url).toContain('pinned=true');
  });

  it('reads and writes task groups in the same index store', async () => {
    const { calls } = stubBackend({
      '/api/task-index/groups': () => json({
        items: [{ group_id: 'grp-1', name: 'Release', workspace_key: 'k', position: 0, members: ['a'], member_count: 1 }],
        workspace_key: 'k',
      }),
    });
    const adapter = new BackendAdapter({ baseUrl: 'http://localhost:8765' });
    await adapter.initialize();

    await expect(adapter.getTaskGroups('C:/work')).resolves.toEqual([
      expect.objectContaining({ group_id: 'grp-1', members: ['a'] }),
    ]);
    expect(calls[calls.length - 1]).toContain('/api/task-index/groups?workspace=C%3A%2Fwork');
  });

  it('projects a raw row without inventing fields the index does not carry', () => {
    expect(taskIndexRowToConversation({
      task_id: 't', title: 'T', archived: false, task_status: 'active',
    })).toMatchObject({
      id: 't', title: 'T', archived: false, unread: false, pinned: false,
      workspace: null, source: 'task-index',
    });
  });
});
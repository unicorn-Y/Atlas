// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import FeedbackTicketsPanel, { type FeedbackTicket } from './FeedbackTicketsPanel';

interface Call {
  url: string;
  method: string;
  body?: unknown;
}

function ticket(overrides: Partial<FeedbackTicket> = {}): FeedbackTicket {
  return {
    id: 'ft_1',
    title: '导出对话失败',
    body: '点击导出按钮没有任何反应。',
    category: 'bug',
    status: 'open',
    created_at: '2026-11-27T10:00:00+00:00',
    updated_at: '2026-11-27T10:00:00+00:00',
    attachment_paths: ['data/logs/run.log'],
    diagnostics: null,
    ...overrides,
  };
}

let store: FeedbackTicket[];
let calls: Call[];
let failNextCreate: boolean;
let comments: Record<string, Array<{ id: string; ticket_id: string; author: string; body: string; created_at: string }>>;
let events: Record<string, Array<{ id: number; ticket_id: string; kind: string; at: string; detail: string; from_status: string; to_status: string }>>;
let nextEventId: number;

function response(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as Response;
}

beforeEach(() => {
  store = [
    ticket(),
    ticket({
      id: 'ft_2',
      title: '导出很慢',
      body: '一次导出要十秒。',
      category: 'performance',
      status: 'in_progress',
    }),
    ticket({
      id: 'ft_3',
      title: '一键导出所有会话',
      body: '希望可以批量导出。',
      category: 'feature',
    }),
  ];
  calls = [];
  failNextCreate = false;
  comments = {};
  events = {
    ft_1: [{
      id: 1, ticket_id: 'ft_1', kind: 'created', at: '2026-11-27T10:00:00+00:00',
      detail: '导出对话失败', from_status: '', to_status: 'open',
    }],
  };
  nextEventId = 2;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = init?.body === undefined ? undefined : JSON.parse(String(init.body)) as Record<string, unknown>;
    calls.push({ url, method, body });

    const parsed = new URL(url, 'http://atlas.local');
    const path = parsed.pathname;

    if (path === '/api/feedback/tickets' && method === 'GET') {
      const status = parsed.searchParams.get('status');
      const items = status ? store.filter((item) => item.status === status) : store;
      return response({ items, count: items.length, limit: 100, offset: 0 });
    }
    if (path === '/api/feedback/tickets' && method === 'POST') {
      if (failNextCreate) {
        failNextCreate = false;
        return response({ detail: '数据库不可写' }, 500);
      }
      const created = ticket({
        id: `ft_new_${store.length}`,
        title: String(body?.title),
        body: String(body?.body ?? ''),
        category: body?.category as FeedbackTicket['category'],
        created_at: '2026-11-27T11:00:00+00:00',
        updated_at: '2026-11-27T11:00:00+00:00',
        attachment_paths: [],
      });
      store = [created, ...store];
      events[created.id] = [{
        id: nextEventId++, ticket_id: created.id, kind: 'created',
        at: created.created_at, detail: created.title, from_status: '', to_status: 'open',
      }];
      return response(created, 201);
    }

    const commentMatch = path.match(/^\/api\/feedback\/tickets\/([^/]+)\/comments$/);
    if (commentMatch) {
      const id = decodeURIComponent(commentMatch[1]);
      if (!store.some((item) => item.id === id)) return response({ detail: 'not found' }, 404);
      if (method === 'GET') {
        const items = comments[id] ?? [];
        return response({ items, count: items.length });
      }
      if (method === 'POST') {
        const comment = {
          id: `fc_${(comments[id]?.length ?? 0) + 1}`,
          ticket_id: id,
          author: 'user',
          body: String(body?.body),
          created_at: '2026-11-27T12:00:00+00:00',
        };
        comments[id] = [...(comments[id] ?? []), comment];
        events[id] = [...(events[id] ?? []), {
          id: nextEventId++, ticket_id: id, kind: 'comment', at: comment.created_at,
          detail: `user: ${comment.body}`, from_status: '', to_status: '',
        }];
        return response(comment, 201);
      }
    }

    const eventMatch = path.match(/^\/api\/feedback\/tickets\/([^/]+)\/events$/);
    if (eventMatch && method === 'GET') {
      const id = decodeURIComponent(eventMatch[1]);
      if (!store.some((item) => item.id === id)) return response({ detail: 'not found' }, 404);
      const items = events[id] ?? [];
      return response({ items, count: items.length });
    }

    const attachmentMatch = path.match(/^\/api\/feedback\/tickets\/([^/]+)\/attachments$/);
    if (attachmentMatch && method === 'POST') {
      const id = decodeURIComponent(attachmentMatch[1]);
      const current = store.find((item) => item.id === id);
      if (!current) return response({ detail: 'not found' }, 404);
      const updated = { ...current, attachment_paths: [...current.attachment_paths, String(body?.path)] };
      store = store.map((item) => (item.id === id ? updated : item));
      return response(updated);
    }

    const detailMatch = path.match(/^\/api\/feedback\/tickets\/([^/]+)$/);
    if (detailMatch) {
      const id = decodeURIComponent(detailMatch[1]);
      const current = store.find((item) => item.id === id);
      if (!current) return response({ detail: 'not found' }, 404);
      if (method === 'GET') return response(current);
      if (method === 'PUT') {
        const updated = { ...current, ...body } as FeedbackTicket;
        store = store.map((item) => (item.id === id ? updated : item));
        if (body?.status && body.status !== current.status) {
          events[id] = [...(events[id] ?? []), {
            id: nextEventId++, ticket_id: id, kind: 'status',
            at: '2026-11-27T12:30:00+00:00', detail: '',
            from_status: current.status, to_status: String(body.status),
          }];
        }
        return response(updated);
      }
      if (method === 'DELETE') {
        store = store.filter((item) => item.id !== id);
        return response(current);
      }
    }
    return response({ detail: `未处理的请求：${method} ${path}` }, 404);
  }));
});

afterEach(() => {
  vi.unstubAllGlobals();
});

async function flush(): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

function nodeText(node: unknown): string {
  if (node === null || node === undefined || node === false) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (typeof node === 'object' && 'children' in node) {
    return nodeText((node as { children: unknown }).children);
  }
  return '';
}

async function mountPanel(): Promise<ReactTestRenderer> {
  let view!: ReactTestRenderer;
  await act(async () => {
    view = create(<FeedbackTicketsPanel apiBaseUrl="http://atlas" />);
  });
  await flush();
  return view;
}

function buttonWithText(view: ReactTestRenderer, label: string) {
  return view.root.findAll(
    (node) => node.type === 'button' && nodeText(node.children).trim() === label,
  )[0];
}

describe('FeedbackTicketsPanel', () => {
  it('loads tickets and renders their status and category labels', async () => {
    const view = await mountPanel();
    expect(calls[0]).toMatchObject({ url: 'http://atlas/api/feedback/tickets', method: 'GET' });

    const text = nodeText(view.toJSON());
    expect(text).toContain('导出对话失败');
    expect(text).toContain('待处理');
    expect(text).toContain('缺陷');
    expect(text).toContain('处理中');
    expect(text).toContain('性能');
    expect(nodeText(view.root.findByProps({ 'data-ticket-count': true }).children)).toBe('3');
  });

  it('creates a ticket with title, body and category, then opens it', async () => {
    const view = await mountPanel();
    act(() => {
      view.root.findByProps({ 'aria-label': '工单标题' }).props.onChange({
        target: { value: '导出按钮没反应' },
      });
    });
    act(() => {
      view.root.findByProps({ 'aria-label': '工单正文' }).props.onChange({
        target: { value: '点击后没有任何响应。' },
      });
    });
    act(() => {
      view.root.findByProps({ 'aria-label': '工单分类' }).props.onChange({
        target: { value: 'feature' },
      });
    });

    const form = view.root.findByProps({ 'aria-label': '新建反馈工单' });
    await act(async () => {
      form.props.onSubmit({ preventDefault() {} });
    });
    await flush();

    const post = calls.find(
      (call) => call.method === 'POST' && call.url === 'http://atlas/api/feedback/tickets',
    );
    expect(post?.body).toEqual({
      title: '导出按钮没反应',
      body: '点击后没有任何响应。',
      category: 'feature',
    });

    const text = nodeText(view.toJSON());
    expect(text).toContain('导出按钮没反应');
    expect(text).toContain('功能建议');
    expect(text).toContain('点击后没有任何响应。');
  });

  it('filters the list by status through the /api/feedback/tickets query', async () => {
    const view = await mountPanel();
    const tab = buttonWithText(view, '处理中');
    act(() => {
      tab.props.onClick();
    });
    await flush();

    const lastList = calls.filter(
      (call) => call.method === 'GET' && call.url.includes('/api/feedback/tickets'),
    ).pop();
    expect(lastList?.url).toBe('http://atlas/api/feedback/tickets?status=in_progress');
    const text = nodeText(view.toJSON());
    expect(text).toContain('导出很慢');
    expect(text).not.toContain('一键导出所有会话');
  });

  it('does not treat tickets re-entering a filter as status notifications', async () => {
    const view = await mountPanel();
    act(() => {
      buttonWithText(view, '处理中').props.onClick();
    });
    await flush();

    act(() => {
      buttonWithText(view, '全部').props.onClick();
    });
    await flush();

    expect(view.root.findAllByProps({ 'data-feedback-notifications': true })).toHaveLength(0);
  });

  it('loads detail on selection and adds an attachment path without claiming an upload', async () => {
    const view = await mountPanel();
    await act(async () => {
      view.root.findByProps({ 'data-ticket-id': 'ft_1' }).props.onClick();
    });
    await flush();

    expect(
      calls.find((call) => call.method === 'GET' && call.url.endsWith('/api/feedback/tickets/ft_1')),
    ).toBeTruthy();
    let text = nodeText(view.toJSON());
    expect(text).toContain('点击导出按钮没有任何反应。');
    expect(text).toContain('data/logs/run.log');
    expect(text).toContain('不会上传或复制文件内容');

    act(() => {
      view.root.findByProps({ 'aria-label': '附件路径' }).props.onChange({
        target: { value: 'data/logs/second.log' },
      });
    });
    const form = view.root.findByProps({ 'aria-label': '添加附件' });
    await act(async () => {
      form.props.onSubmit({ preventDefault() {} });
    });
    await flush();

    const attach = calls.find(
      (call) => call.method === 'POST' && call.url.endsWith('/api/feedback/tickets/ft_1/attachments'),
    );
    expect(attach?.body).toEqual({ path: 'data/logs/second.log' });
    text = nodeText(view.toJSON());
    expect(text).toContain('data/logs/second.log');
    expect(text).toContain('data/logs/run.log');
  });

  it('loads the durable timeline and appends a comment', async () => {
    const view = await mountPanel();
    await act(async () => {
      view.root.findByProps({ 'data-ticket-id': 'ft_1' }).props.onClick();
    });
    await flush();

    expect(nodeText(view.toJSON())).toContain('创建了工单');
    expect(
      calls.find((call) => call.method === 'GET' && call.url.endsWith('/api/feedback/tickets/ft_1/events')),
    ).toBeTruthy();

    act(() => {
      view.root.findByProps({ 'aria-label': '评论内容' }).props.onChange({
        target: { value: '补充：只在 Windows 上复现。' },
      });
    });
    const form = view.root.findByProps({ 'aria-label': '添加评论' });
    await act(async () => {
      form.props.onSubmit({ preventDefault() {} });
    });
    await flush();

    const post = calls.find(
      (call) => call.method === 'POST' && call.url.endsWith('/api/feedback/tickets/ft_1/comments'),
    );
    expect(post?.body).toEqual({ body: '补充：只在 Windows 上复现。' });
    const text = nodeText(view.toJSON());
    expect(text).toContain('补充：只在 Windows 上复现。');
  });

  it('changes status through PUT and renders the new state', async () => {
    const view = await mountPanel();
    await act(async () => {
      view.root.findByProps({ 'data-ticket-id': 'ft_1' }).props.onClick();
    });
    await flush();

    act(() => {
      view.root.findByProps({ 'aria-label': '变更状态' }).props.onChange({
        target: { value: 'resolved' },
      });
    });
    await flush();

    const put = calls.find((call) => call.method === 'PUT');
    expect(put?.url).toBe('http://atlas/api/feedback/tickets/ft_1');
    expect(put?.body).toEqual({ status: 'resolved' });
    expect(nodeText(view.toJSON())).toContain('已解决');
  });

  it('requires a second click before deleting a ticket', async () => {
    const view = await mountPanel();
    await act(async () => {
      view.root.findByProps({ 'data-ticket-id': 'ft_1' }).props.onClick();
    });
    await flush();

    act(() => {
      view.root.findByProps({ 'data-delete-ticket': true }).props.onClick();
    });
    await flush();
    expect(calls.filter((call) => call.method === 'DELETE')).toHaveLength(0);
    expect(nodeText(view.toJSON())).toContain('确认删除');

    act(() => {
      view.root.findByProps({ 'data-delete-ticket': true }).props.onClick();
    });
    await flush();
    expect(calls.filter((call) => call.method === 'DELETE')).toHaveLength(1);
    expect(nodeText(view.toJSON())).toContain('从左侧选择一个工单查看详情。');
    expect(nodeText(view.toJSON())).not.toContain('导出对话失败');
  });

  it('surfaces a backend failure in an alert instead of pretending success', async () => {
    failNextCreate = true;
    const view = await mountPanel();
    act(() => {
      view.root.findByProps({ 'aria-label': '工单标题' }).props.onChange({
        target: { value: '会失败的工单' },
      });
    });
    const form = view.root.findByProps({ 'aria-label': '新建反馈工单' });
    await act(async () => {
      form.props.onSubmit({ preventDefault() {} });
    });
    await flush();

    const alert = view.root.findByProps({ role: 'alert' });
    expect(nodeText(alert.children)).toContain('创建工单失败');
    expect(nodeText(view.toJSON())).toContain('数据库不可写');
  });
});
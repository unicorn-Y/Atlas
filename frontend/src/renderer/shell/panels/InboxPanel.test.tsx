import { act, create, type ReactTestInstance, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import InboxPanel, { type InboxItem } from './InboxPanel';

type Call = { url: string; method: string; body: Record<string, unknown> | undefined };

const STEP_ITEMS: InboxItem[] = [
  { event_id: 'e1', lane: 'next-step', content: '先审查测试', seq: 1, started: false },
  { event_id: 'e2', lane: 'next-step', content: '再补文档', seq: 2, started: false },
  { event_id: 'e3', lane: 'next-step', content: '最后收尾', seq: 3, started: false },
];
const TURN_ITEMS: InboxItem[] = [
  { event_id: 't1', lane: 'next-turn', content: '下一轮计划', seq: 4, started: false },
];

function response(body: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => body } as Response;
}

/** In-memory inbox that mirrors the router's lane/edit/delete/reorder semantics. */
function inboxMock(step: InboxItem[], turn: InboxItem[] = []) {
  const lanes = new Map<string, InboxItem[]>([
    ['next-step', step.map((item) => ({ ...item }))],
    ['next-turn', turn.map((item) => ({ ...item }))],
  ]);
  const calls: Call[] = [];
  let fail: (call: Call) => boolean = () => false;

  const handler = (url: string, init?: RequestInit): Response => {
    const method = init?.method ?? 'GET';
    const parsed = new URL(url);
    const call: Call = { url, method, body: init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : undefined };
    calls.push(call);
    if (fail(call)) return response({ detail: 'boom' }, 500);
    if (method === 'GET') {
      const lane = parsed.searchParams.get('lane') ?? 'next-step';
      return response({ items: lanes.get(lane) ?? [] });
    }
    const segments = parsed.pathname.split('/');
    const id = decodeURIComponent(segments.at(-1) === 'reorder' ? segments.at(-2)! : segments.at(-1)!);
    const lane = method === 'DELETE' ? parsed.searchParams.get('lane') ?? 'next-step' : String(call.body?.lane ?? 'next-step');
    const list = lanes.get(lane) ?? [];
    if (method === 'PUT') {
      const index = list.findIndex((item) => item.event_id === id);
      list[index] = { ...list[index], content: String(call.body?.content ?? '') };
      return response({ item: list[index] });
    }
    if (method === 'DELETE') {
      const index = list.findIndex((item) => item.event_id === id);
      if (index >= 0) list.splice(index, 1);
      return response({ removed: true });
    }
    const from = list.findIndex((item) => item.event_id === id);
    const [moved] = list.splice(from, 1);
    const before = typeof call.body?.before === 'string' ? call.body.before : '';
    const anchor = before || String(call.body?.after ?? '');
    const anchorIndex = list.findIndex((item) => item.event_id === anchor);
    list.splice(before ? anchorIndex : anchorIndex + 1, 0, moved);
    return response({ items: list });
  };

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => handler(String(input), init));
  vi.stubGlobal('fetch', fetchMock);
  return { calls, lanes, setFail: (next: (call: Call) => boolean) => { fail = next; } };
}

async function flush(rounds = 6): Promise<void> {
  await act(async () => {
    for (let index = 0; index < rounds; index += 1) await Promise.resolve();
  });
}

function textOf(renderer: ReactTestRenderer): string {
  const flatten = (node: unknown): string => {
    if (node === null || node === undefined) return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(flatten).join('');
    if (typeof node === 'object' && 'children' in node) return flatten((node as { children: unknown }).children);
    return '';
  };
  return flatten(renderer.toJSON());
}

function rows(renderer: ReactTestRenderer): ReactTestInstance[] {
  return renderer.root.findAll((node) => node.type === 'li' && typeof node.props['data-inbox-item'] === 'string');
}

function row(renderer: ReactTestRenderer, eventId: string): ReactTestInstance {
  const match = rows(renderer).find((node) => node.props['data-inbox-item'] === eventId);
  if (!match) throw new Error(`missing inbox row ${eventId}`);
  return match;
}

function button(renderer: ReactTestRenderer, action: string, eventId?: string): ReactTestInstance {
  const scope = eventId ? row(renderer, eventId) : renderer.root;
  const match = scope.findAll((node) => node.type === 'button' && node.props['data-inbox-action'] === action)[0];
  if (!match) throw new Error(`missing button ${action}`);
  return match;
}

function laneTab(renderer: ReactTestRenderer, lane: string): ReactTestInstance {
  return renderer.root.findAll((node) => node.type === 'button' && node.props['data-inbox-lane'] === lane)[0];
}

async function click(instance: ReactTestInstance): Promise<void> {
  await act(async () => { instance.props.onClick(); });
  await flush();
}

async function renderPanel(): Promise<ReactTestRenderer> {
  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(<InboxPanel apiBaseUrl="http://backend" conversationId="c1" />);
  });
  await flush();
  return renderer;
}

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('InboxPanel', () => {
  it('shows a loading state and then the lane items in creation order', async () => {
    let resolveList!: (value: Response) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => { resolveList = resolve; })));
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<InboxPanel apiBaseUrl="http://backend" conversationId="c1" />);
    });
    expect(textOf(renderer)).toContain('正在读取队列…');

    await act(async () => { resolveList(response({ items: STEP_ITEMS })); });
    await flush();
    const text = textOf(renderer);
    expect(text).toContain('先审查测试');
    expect(text).toContain('再补文档');
    expect(text).toContain('第 1 条');
    expect(text).toContain('第 3 条');
    expect(text).toContain('创建序号 1');
    expect(text).toContain('下一步');
    expect(text).not.toContain('正在读取队列…');
    expect(rows(renderer).map((node) => node.props['data-inbox-item'])).toEqual(['e1', 'e2', 'e3']);
  });

  it('renders an empty state when the lane has no queued input', async () => {
    const mock = inboxMock([]);
    const renderer = await renderPanel();
    expect(mock.calls[0].url).toBe('http://backend/api/conversations/c1/inbox?lane=next-step');
    expect(textOf(renderer)).toContain('队列是空的');
  });

  it('switches lanes and refetches that lane', async () => {
    const mock = inboxMock(STEP_ITEMS, TURN_ITEMS);
    const renderer = await renderPanel();
    expect(textOf(renderer)).toContain('先审查测试');

    await click(laneTab(renderer, 'next-turn'));
    expect(mock.calls.at(-1)?.url).toBe('http://backend/api/conversations/c1/inbox?lane=next-turn');
    expect(laneTab(renderer, 'next-turn').props['aria-selected']).toBe(true);
    expect(laneTab(renderer, 'next-step').props['aria-selected']).toBe(false);
    const text = textOf(renderer);
    expect(text).toContain('下一轮计划');
    expect(text).not.toContain('先审查测试');
    expect(text).toContain('这些输入会在当前轮结束后按顺序交给 Atlas。');
  });

  it('edits a queued item and refetches the lane', async () => {
    const mock = inboxMock(STEP_ITEMS);
    const renderer = await renderPanel();

    await click(button(renderer, 'edit', 'e1'));
    const editor = renderer.root.findAll((node) => node.type === 'textarea')[0];
    expect(editor.props.value).toBe('先审查测试');

    await act(async () => { editor.props.onChange({ target: { value: '先审查测试（改）' } }); });
    await click(button(renderer, 'save', 'e1'));

    const put = mock.calls.find((call) => call.method === 'PUT');
    expect(put?.url).toBe('http://backend/api/conversations/c1/inbox/e1');
    expect(put?.body).toEqual({ content: '先审查测试（改）', lane: 'next-step' });
    // A successful mutation refetches the lane.
    expect(mock.calls.filter((call) => call.method === 'GET')).toHaveLength(2);
    expect(textOf(renderer)).toContain('先审查测试（改）');
    expect(renderer.root.findAll((node) => node.type === 'textarea')).toHaveLength(0);
  });

  it('deletes an item only after inline confirmation', async () => {
    const mock = inboxMock(STEP_ITEMS);
    const renderer = await renderPanel();

    await click(button(renderer, 'delete', 'e2'));
    expect(textOf(renderer)).toContain('删除这条输入？');
    expect(mock.calls.some((call) => call.method === 'DELETE')).toBe(false);

    await click(button(renderer, 'cancel-delete', 'e2'));
    expect(textOf(renderer)).not.toContain('删除这条输入？');

    await click(button(renderer, 'delete', 'e2'));
    await click(button(renderer, 'confirm-delete', 'e2'));
    const remove = mock.calls.find((call) => call.method === 'DELETE');
    expect(remove?.url).toBe('http://backend/api/conversations/c1/inbox/e2?lane=next-step');
    expect(rows(renderer).map((node) => node.props['data-inbox-item'])).toEqual(['e1', 'e3']);
    expect(textOf(renderer)).not.toContain('再补文档');
  });

  it('moves items with the neighbour as the reorder anchor', async () => {
    const mock = inboxMock(STEP_ITEMS);
    const renderer = await renderPanel();
    expect(button(renderer, 'up', 'e1').props.disabled).toBe(true);
    expect(button(renderer, 'down', 'e3').props.disabled).toBe(true);

    await click(button(renderer, 'down', 'e1'));
    const down = mock.calls.find((call) => call.method === 'POST');
    expect(down?.url).toBe('http://backend/api/conversations/c1/inbox/e1/reorder');
    expect(down?.body).toEqual({ after: 'e2', lane: 'next-step' });
    expect(rows(renderer).map((node) => node.props['data-inbox-item'])).toEqual(['e2', 'e1', 'e3']);

    await click(button(renderer, 'up', 'e1'));
    const up = mock.calls.filter((call) => call.method === 'POST').at(-1);
    expect(up?.body).toEqual({ before: 'e2', lane: 'next-step' });
    expect(rows(renderer).map((node) => node.props['data-inbox-item'])).toEqual(['e1', 'e2', 'e3']);
  });

  it('shows the load error and recovers on retry', async () => {
    const mock = inboxMock(STEP_ITEMS);
    mock.setFail(() => true);
    const renderer = await renderPanel();
    let text = textOf(renderer);
    expect(text).toContain('队列读取失败：HTTP 500：boom');
    expect(text).toContain('重试');
    expect(rows(renderer)).toHaveLength(0);

    mock.setFail(() => false);
    await click(button(renderer, 'retry'));
    text = textOf(renderer);
    expect(text).toContain('先审查测试');
    expect(text).not.toContain('队列读取失败');
  });

  it('keeps the list and the draft when a mutation fails', async () => {
    const mock = inboxMock(STEP_ITEMS);
    const renderer = await renderPanel();
    mock.setFail((call) => call.method === 'PUT');

    await click(button(renderer, 'edit', 'e1'));
    const editor = renderer.root.findAll((node) => node.type === 'textarea')[0];
    await act(async () => { editor.props.onChange({ target: { value: '保存不了的内容' } }); });
    await click(button(renderer, 'save', 'e1'));

    const text = textOf(renderer);
    expect(text).toContain('保存失败：HTTP 500：boom');
    expect(text).toContain('再补文档');
    expect(rows(renderer)).toHaveLength(3);
    // The failed save does not refetch, and the draft stays editable for retry.
    expect(mock.calls.filter((call) => call.method === 'GET')).toHaveLength(1);
    expect(renderer.root.findAll((node) => node.type === 'textarea')[0].props.value).toBe('保存不了的内容');
  });
});
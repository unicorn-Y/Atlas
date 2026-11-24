// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import FeedbackHost from './FeedbackHost';
import { feedbackState } from './feedbackState';
import { feedbackDialog } from './feedbackDialogStore';
import type { AgentEvent } from '../../../types/runtime';
import { cleanup, mount } from '../primitives/testUtils';

const EVENTS: AgentEvent[] = [
  { id: 'e1', runId: 'run-1', sequence: 1, type: 'run.started', timestamp: '2026-01-01T00:00:00Z', data: { turn: 2 } },
  { id: 'e2', runId: 'run-1', sequence: 2, type: 'message.delta', timestamp: '2026-01-01T00:00:01Z', data: { content: 'secret transcript text' } },
  { id: 'e3', runId: 'run-1', sequence: 3, type: 'tool.started', timestamp: '2026-01-01T00:00:02Z', data: { name: 'read_file', args: { path: 'D:/private/x.txt' } } },
  { id: 'e4', runId: 'run-1', sequence: 4, type: 'tool.completed', timestamp: '2026-01-01T00:00:03Z', data: { name: 'read_file', is_error: true } },
];

const ITEM = {
  id: 'f1', conversation_id: 'conv-1', message_id: 'msg-1', rating: 'negative' as const,
  reasons: [], note: '', version: 1,
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
};

let requests: Array<{ url: string; init?: RequestInit }> = [];
let putResponse: () => Response;

beforeEach(() => {
  feedbackState.reset();
  feedbackDialog.reset();
  requests = [];
  putResponse = () => new Response(JSON.stringify({ ...ITEM, version: 2, reasons: ['task-result'], note: '漏了步骤' }), { status: 200 });
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    requests.push({ url, init });
    if (init?.method === 'PUT') return putResponse();
    if (init?.method === 'DELETE') return new Response(JSON.stringify(ITEM), { status: 200 });
    return new Response(JSON.stringify({ items: [], count: 0 }), { status: 200 });
  }));
});

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

async function flush(): Promise<void> {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

function open(rating: 'positive' | 'negative') {
  feedbackDialog.open({
    apiBaseUrl: 'http://api', conversationId: 'conv-1', messageId: 'msg-1', rating, runId: 'run-1',
  });
}

function renderHost() {
  return mount(<FeedbackHost events={EVENTS} conversationId="conv-1" />);
}

function submitButton(): HTMLButtonElement {
  return [...document.body.querySelectorAll('button')]
    .find((node) => node.type === 'submit' || node.textContent === '提交反馈') as HTMLButtonElement;
}

function chip(label: string): HTMLButtonElement {
  return [...document.body.querySelectorAll<HTMLButtonElement>('[role="group"] button')]
    .find((node) => node.textContent === label)!;
}

describe('FeedbackDialog', () => {
  it('submits a negative rating with reasons and note, then clears the draft and toasts', async () => {
    renderHost();
    act(() => open('negative'));
    expect(document.body.textContent).toContain('告诉我们哪里不对');
    act(() => { chip('答非所问').click(); });
    expect(chip('答非所问').getAttribute('aria-pressed')).toBe('true');

    const note = document.body.querySelector<HTMLTextAreaElement>('textarea[aria-label="补充说明"]')!;
    const setValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;
    act(() => {
      setValue?.call(note, '漏了第 3 步');
      note.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(document.body.textContent).toContain('/2000');

    act(() => { submitButton().click(); });
    await flush();
    const put = requests.find((request) => request.init?.method === 'PUT')!;
    const body = JSON.parse(String(put.init!.body));
    expect(body).toMatchObject({
      conversation_id: 'conv-1', message_id: 'msg-1', rating: 'negative', run_id: 'run-1',
      reasons: ['task-result'], note: '漏了第 3 步', expected_version: null,
    });
    expect(body).not.toHaveProperty('trajectory_summary_id');
    expect(feedbackDialog.getSnapshot().target).toBeNull();
    expect(document.body.querySelector('[role="alert"]')?.textContent).toContain('已记录反馈');
    expect(feedbackState.item('conv-1', 'msg-1')?.version).toBe(2);
  });

  it('attaches the desensitized trajectory only when the negative draft opts in', async () => {
    renderHost();
    act(() => open('negative'));
    const optIn = document.body.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(optIn.checked).toBe(false);
    expect(document.body.querySelector('[data-trajectory-id]')?.textContent).toContain('可用摘要');

    act(() => { optIn.click(); });
    expect(document.body.textContent).toContain('traj_');
    expect(document.body.querySelector('[data-trajectory-id]')?.textContent).toContain('4 个事件');

    act(() => { submitButton().click(); });
    await flush();
    const body = JSON.parse(String(requests.find((request) => request.init?.method === 'PUT')!.init!.body));
    expect(body.trajectory_summary_id).toMatch(/^traj_[0-9a-f]{16}$/);
    expect(body.trajectory_summary).toMatchObject({ turn: 2, events: 4, tools: ['read_file'], errors: 1, duration_ms: 3000 });
    const serialized = JSON.stringify(body);
    expect(serialized).not.toContain('secret transcript text');
    expect(serialized).not.toContain('D:/private/x.txt');
  });

  it('a positive rating has no reason chips, no trajectory opt-in and sends neither', async () => {
    renderHost();
    act(() => open('positive'));
    expect(document.body.querySelector('[role="group"]')).toBeNull();
    expect(document.body.querySelector('input[type="checkbox"]')).toBeNull();
    act(() => { submitButton().click(); });
    await flush();
    const body = JSON.parse(String(requests.find((request) => request.init?.method === 'PUT')!.init!.body));
    expect(body.rating).toBe('positive');
    expect(body.reasons).toEqual([]);
    expect(body).not.toHaveProperty('trajectory_summary_id');
  });

  it('keeps the draft open on validation failure and shows the backend detail', async () => {
    putResponse = () => new Response(JSON.stringify({ detail: '补充说明最多 2000 个字符' }), { status: 422 });
    renderHost();
    act(() => open('negative'));
    act(() => { submitButton().click(); });
    await flush();
    expect(feedbackDialog.getSnapshot().target).not.toBeNull();
    expect(document.body.querySelector('[role="alert"]')?.textContent).toContain('补充说明最多 2000 个字符');
  });

  it('closes on a version conflict, syncs the authoritative item and warns', async () => {
    putResponse = () => new Response(JSON.stringify({
      detail: { code: 'version-conflict', current: { ...ITEM, version: 7, rating: 'positive', reasons: [] } },
    }), { status: 409 });
    renderHost();
    act(() => open('negative'));
    act(() => { submitButton().click(); });
    await flush();
    expect(feedbackDialog.getSnapshot().target).toBeNull();
    expect(feedbackState.item('conv-1', 'msg-1')?.version).toBe(7);
    expect(document.body.querySelector('[role="alert"]')?.textContent).toContain('已在另一个窗口更新');
  });

  it('cancel discards the draft without recording anything', async () => {
    renderHost();
    act(() => open('negative'));
    act(() => { chip('交互难用').click(); });
    const cancel = [...document.body.querySelectorAll('button')].find((node) => node.textContent === '取消')!;
    act(() => { cancel.click(); });
    await flush();
    expect(feedbackDialog.getSnapshot().target).toBeNull();
    expect(requests.some((request) => request.init?.method === 'PUT')).toBe(false);
  });

  it('a rapid double submit records exactly once', async () => {
    renderHost();
    act(() => open('negative'));
    const submit = submitButton();
    act(() => { submit.click(); submit.click(); });
    await flush();
    expect(requests.filter((request) => request.init?.method === 'PUT')).toHaveLength(1);
  });
});

describe('FeedbackHost trajectory availability', () => {
  it('reports when the rated turn has no events yet', () => {
    mount(<FeedbackHost events={[]} conversationId="conv-1" />);
    act(() => open('negative'));
    const optIn = document.body.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    // No trajectory means the opt-in is disabled and explains itself.
    expect(optIn.disabled).toBe(true);
    expect(document.body.textContent).toContain('还没有可用的轨迹摘要');
  });

  it('ignores a draft opened for another conversation', () => {
    mount(<FeedbackHost events={EVENTS} conversationId="conv-other" />);
    act(() => open('negative'));
    const optIn = document.body.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(optIn.disabled).toBe(true);
  });
});
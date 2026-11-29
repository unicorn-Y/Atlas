// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import BackgroundTasksPanel, { IdleTasksSection, type IdleTask } from './BackgroundTasksPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const TASKS: IdleTask[] = [
  {
    id: 'q1', prompt: 'queue me', workspace: '', position: 1, status: 'queued',
    run_id: '', run_now: false, resident: false, attempt_count: 0, last_error: '',
    run_started_at: '', updated_at: '', resume_pending: false,
  },
  {
    id: 'r1', prompt: 'running one', workspace: 'C:\\work', position: 2, status: 'running',
    run_id: 'run-abcdef123456', run_now: false, resident: true, attempt_count: 1, last_error: '',
    run_started_at: '2026-11-27T01:00:00+00:00', updated_at: '2026-11-27T01:00:00+00:00', resume_pending: false,
  },
  {
    id: 'p1', prompt: 'paused one', workspace: '', position: 3, status: 'paused',
    run_id: 'run-paused', run_now: false, resident: false, attempt_count: 1, last_error: '',
    run_started_at: '2026-11-27T01:00:00+00:00', updated_at: '2026-11-27T01:00:00+00:00', resume_pending: false,
  },
  {
    id: 'f1', prompt: 'failed one', workspace: '', position: 4, status: 'failed',
    run_id: 'run-failed', run_now: false, resident: false, attempt_count: 2, last_error: 'disk full',
    run_started_at: '2026-11-27T01:00:00+00:00', updated_at: '2026-11-27T01:00:00+00:00', resume_pending: false,
  },
];

type Result = { ok: boolean; status: number; body: unknown };
type FetchCall = { url: string; method: string };

function stubFetch(responder: (url: string, method: string) => Result): FetchCall[] {
  const calls: FetchCall[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    calls.push({ url, method });
    const result = responder(url, method);
    return {
      ok: result.ok,
      status: result.status,
      json: async () => result.body,
    } as Response;
  }));
  return calls;
}

const HISTORY_TASK: IdleTask = {
  id: 'h1', prompt: 'done task', workspace: '', position: 5, status: 'completed',
  run_id: 'run-completed', run_now: false, resident: false, attempt_count: 1, last_error: '',
  run_started_at: '2026-11-27T01:00:00+00:00', updated_at: '2026-11-27T02:00:00+00:00', resume_pending: false,
};

function defaultResponder(url: string, method: string): Result {
  if (url.endsWith('/api/idle-tasks') && method === 'GET') return { ok: true, status: 200, body: { tasks: TASKS } };
  if (url.endsWith('/api/idle-tasks/history') && method === 'GET') return { ok: true, status: 200, body: { tasks: [HISTORY_TASK] } };
  if (url.endsWith('/api/idle-tasks/history') && method === 'DELETE') return { ok: true, status: 200, body: { deleted: 1 } };
  if (url.includes('/api/idle-tasks/history/') && method === 'DELETE') return { ok: true, status: 200, body: { deleted: true } };
  if (url.endsWith('/api/idle-tasks/templates')) {
    return { ok: true, status: 200, body: { templates: [{ id: 'repo-cleanup', title: '仓库整理', prompt: '整理仓库' }] } };
  }
  if (url.endsWith('/api/automations/offpeak/availability')) {
    return { ok: true, status: 200, body: { take_number: true, available: true, reason: '', max_concurrent: 2, active: 0 } };
  }
  if (url.endsWith('/api/mail-trigger')) return { ok: true, status: 200, body: { enabled: false, server: '', username: '', interval_seconds: 300, rules: [] } };
  if (url.endsWith('/api/idle-tasks/order')) return { ok: true, status: 200, body: { tasks: TASKS } };
  if (/(\/pause|\/resume|\/retry)$/.test(url)) {
    const id = url.split('/api/idle-tasks/')[1].split('/')[0];
    return { ok: true, status: 200, body: { task: TASKS.find((task) => task.id === id) } };
  }
  if (url.endsWith('/run-now')) return { ok: true, status: 200, body: { queued: true } };
  return { ok: true, status: 200, body: { deleted: true } };
}

let mounted: Array<{ container: HTMLDivElement; root: Root }> = [];

async function flush(times = 6): Promise<void> {
  for (let index = 0; index < times; index += 1) await Promise.resolve();
}

async function render(node: ReactNode): Promise<HTMLDivElement> {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ container, root });
  await act(async () => {
    root.render(node);
    await flush();
  });
  return container;
}

async function click(container: HTMLDivElement, taskId: string, label: string): Promise<void> {
  const button = container.querySelector(`[data-task-id="${taskId}"] button[aria-label="${label}"]`);
  if (!button) throw new Error(`button ${label} for ${taskId} not found`);
  await act(async () => {
    (button as HTMLButtonElement).click();
    await flush();
  });
}

beforeEach(() => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
});

afterEach(() => {
  for (const { container, root } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
  vi.unstubAllGlobals();
  vi.useRealTimers();
  delete (document as unknown as { visibilityState?: string }).visibilityState;
});

describe('IdleTasksSection', () => {
  it('shows lifecycle status, queue position, resident tail and last error', async () => {
    stubFetch(defaultResponder);
    const container = await render(<IdleTasksSection apiBaseUrl="http://atlas" />);

    const text = container.textContent ?? '';
    expect(text).toContain('排队 1 · 运行 1 · 暂停 1 · 失败 1');
    expect(text).toContain('位置 #1');
    expect(text).toContain('运行中');
    expect(text).toContain('已暂停');
    expect(text).toContain('驻留收尾');
    expect(text).toContain('第 2 次尝试');
    expect(text).toContain('disk full');
    expect(container.querySelector('[data-task-id="r1"]')?.getAttribute('data-status')).toBe('running');
    expect(container.querySelector('[data-task-id="r1"]')?.getAttribute('data-resident')).toBe('true');
  });

  it('routes pause, resume, retry and run-now to the lifecycle endpoints', async () => {
    const calls = stubFetch(defaultResponder);
    const container = await render(<IdleTasksSection apiBaseUrl="http://atlas" />);

    await click(container, 'r1', '暂停任务');
    await click(container, 'p1', '继续任务');
    await click(container, 'f1', '重试任务');
    await click(container, 'q1', '立即运行');

    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/idle-tasks/r1/pause', method: 'POST' },
      { url: 'http://atlas/api/idle-tasks/p1/resume', method: 'POST' },
      { url: 'http://atlas/api/idle-tasks/f1/retry', method: 'POST' },
      { url: 'http://atlas/api/idle-tasks/q1/run-now', method: 'POST' },
    ]));
  });

  it('polls while mounted and stops after unmount', async () => {
    vi.useFakeTimers();
    const calls = stubFetch(defaultResponder);
    const container = await render(<IdleTasksSection apiBaseUrl="http://atlas" />);
    const initialGets = calls.filter((call) => call.method === 'GET' && call.url.endsWith('/api/idle-tasks')).length;
    expect(initialGets).toBe(1);

    await act(async () => {
      vi.advanceTimersByTime(5000);
      await flush();
    });
    const polledGets = calls.filter((call) => call.method === 'GET' && call.url.endsWith('/api/idle-tasks')).length;
    expect(polledGets).toBe(2);

    act(() => mounted[0].root.unmount());
    mounted = [];
    container.remove();
    await act(async () => {
      vi.advanceTimersByTime(5000);
      await flush();
    });
    const afterUnmount = calls.filter((call) => call.method === 'GET' && call.url.endsWith('/api/idle-tasks')).length;
    expect(afterUnmount).toBe(2);
  });

  it('shows off-peak ticket state and routes pause/resume to the ticket ledger', async () => {
    const calls = stubFetch((url, method) => {
      if (url.includes('/api/automations/offpeak/tickets') && method === 'GET') {
        return { ok: true, status: 200, body: { tickets: [{ id: 'tkt-1', task_id: 'r1', state: 'active', queue_position: 1, expires_in: 120, next_poll_in: 3 }] } };
      }
      if (url.includes('/api/automations/offpeak/residents') && method === 'GET') {
        return { ok: true, status: 200, body: { residents: [{ ticket_id: 'tkt-1', task_id: 'r1', state: 'resident' }] } };
      }
      return defaultResponder(url, method);
    });
    const container = await render(<IdleTasksSection apiBaseUrl="http://atlas" />);
    const text = container.textContent ?? '';
    expect(text).toContain('票据 执行中');
    expect(text).toContain('驻留：resident');
    expect(container.querySelector('[data-task-id="r1"]')?.getAttribute('data-ticket-state')).toBe('active');
    expect(container.querySelector('button[aria-label="用户接管"]')).not.toBeNull();

    await click(container, 'r1', '暂停任务');
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/idle-tasks/r1/pause', method: 'POST' },
      { url: 'http://atlas/api/automations/offpeak/tickets/tkt-1/pause', method: 'POST' },
    ]));
  });

  it('offers per-task title/model/effort/permission and conversation binding', async () => {
    stubFetch(defaultResponder);
    const container = await render(<IdleTasksSection apiBaseUrl="http://atlas" />);
    expect(container.querySelector('input[aria-label="任务标题"]')).not.toBeNull();
    expect(container.querySelector('select[aria-label="执行模型"]')).not.toBeNull();
    expect(container.querySelector('select[aria-label="推理强度"]')).not.toBeNull();
    expect(container.querySelector('select[aria-label="权限预设"]')).not.toBeNull();
    expect(container.querySelector('input[aria-label="绑定会话"]')).not.toBeNull();
  });

  it('shows the History tab and deletes a completed task', async () => {
    const calls = stubFetch(defaultResponder);
    const container = await render(<IdleTasksSection apiBaseUrl="http://atlas" />);
    expect(container.textContent).toContain('历史 1');
    await act(async () => {
      (container.querySelector('button[aria-label="历史"]') as HTMLButtonElement).click();
      await flush();
    });
    expect(container.textContent).toContain('done task');
    expect(container.textContent).toContain('已完成 1');
    await click(container, 'h1', '删除历史');
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/idle-tasks/history/h1', method: 'DELETE' },
    ]));
    await act(async () => {
      (container.querySelector('button[aria-label="清除历史"]') as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/idle-tasks/history', method: 'DELETE' },
    ]));
  });

  it('gates task creation on ticket availability and fills from templates', async () => {
    stubFetch((url, method) => {
      if (url.endsWith('/api/automations/offpeak/availability')) {
        return { ok: true, status: 200, body: { take_number: false, available: false, reason: 'queue-full' } };
      }
      return defaultResponder(url, method);
    });
    const container = await render(<IdleTasksSection apiBaseUrl="http://atlas" />);
    expect(container.textContent).toContain('票据不可用（queue-full）');
    const submit = container.querySelector('form button.primary') as HTMLButtonElement;
    expect(submit?.disabled).toBe(true);
    expect(container.querySelector('select[aria-label="任务模板"]')).not.toBeNull();
  });

  it('keeps IMAP trigger settings separate from the idle queue', async () => {
    stubFetch(defaultResponder);
    const container = await render(<BackgroundTasksPanel apiBaseUrl="http://atlas" />);
    const text = container.textContent ?? '';
    expect(text).toContain('闲时任务队列');
    expect(text).toContain('IMAP 邮件触发');
  });
});
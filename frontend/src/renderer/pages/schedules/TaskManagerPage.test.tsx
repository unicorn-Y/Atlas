// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import type { AtlasScheduleRecord } from './task-record.ts';
import TaskManagerPage from './TaskManagerPage.tsx';
import { ScheduleTurnCard } from './ScheduleTurnCard.tsx';

vi.mock('../../ui/Dialog', () => ({
  Dialog: ({ children, open }: { children?: ReactNode; open?: boolean }) => open === false ? null : <div role="dialog">{children}</div>,
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const noop = (): void => undefined;
const FIXED_NOW = Date.UTC(2026, 0, 1, 0, 0, 0);

const task: AtlasScheduleRecord = {
  id: 'daily-news',
  name: '每日早报',
  enabled: true,
  trigger: { kind: 'cron', cron_expr: '0 9 * * *', tz: 'Asia/Shanghai' },
  payload: { kind: 'agent_turn', message: '总结今天的新闻' },
  next_run_at: new Date(FIXED_NOW + 3_600_000).toISOString(),
  last_status: 'ok',
};

const secondTask: AtlasScheduleRecord = {
  id: 'weekly-report',
  name: '每周周报',
  enabled: true,
  trigger: { kind: 'cron', cron_expr: '0 18 * * 5', tz: 'Asia/Shanghai' },
  payload: { kind: 'agent_turn', message: '汇总本周工作' },
  next_run_at: new Date(FIXED_NOW + 7_200_000).toISOString(),
  last_status: 'ok',
};

describe('TaskManagerPage', () => {
  it('renders the page shell and the disconnected state without fetching', () => {
    const html = renderToStaticMarkup(
      <TaskManagerPage apiBaseUrl="http://127.0.0.1:8765" connected={false} onToast={noop} />,
    );
    expect(html).toContain('计划任务');
    expect(html).toContain('后端未连接');
    expect(html).toContain('新建任务');
    expect(html).toContain('还没有计划任务');
  });
});

describe('ScheduleTurnCard', () => {
  it('renders a read-only projection of a scheduled turn', () => {
    const html = renderToStaticMarkup(<ScheduleTurnCard record={task} now={FIXED_NOW} hostZone="UTC" />);
    expect(html).toContain('计划任务卡片：每日早报');
    expect(html).toContain('每天 09:00');
    expect(html).toContain('只读投影');
    expect(html).toContain('尚未运行');
  });
});

type FetchResult = { ok: boolean; status: number; body: unknown };
type FetchCall = { url: string; method: string; body: string };

function stubFetch(responder: (url: string, method: string) => FetchResult): FetchCall[] {
  const calls: FetchCall[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    calls.push({ url, method, body: typeof init?.body === 'string' ? init.body : '' });
    const result = responder(url, method);
    return { ok: result.ok, status: result.status, json: async () => result.body } as Response;
  }));
  return calls;
}

function defaultResponder(url: string, method: string): FetchResult {
  if (url.endsWith('/api/automations') && method === 'GET') {
    return { ok: true, status: 200, body: { automations: [task, secondTask], engine_started: true, max_automations: 50 } };
  }
  if (url.endsWith('/api/automations') && method === 'POST') {
    return { ok: true, status: 200, body: { automation: { ...task, id: 'created-task', name: '新任务' } } };
  }
  if (/\/api\/automations\/[^/]+$/.test(url) && method === 'PATCH') {
    return { ok: true, status: 200, body: { automation: { ...task, name: '改过的名称' } } };
  }
  if (url.endsWith('/run-now')) return { ok: true, status: 200, body: { queued: true } };
  return { ok: true, status: 200, body: {} };
}

let container: HTMLDivElement;
let root: Root;
let toasts: string[];

beforeEach(() => {
  localStorage.clear();
  toasts = [];
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

async function flush(times = 8): Promise<void> {
  for (let index = 0; index < times; index += 1) await Promise.resolve();
}

async function renderPage(): Promise<void> {
  await act(async () => {
    root.render(<TaskManagerPage apiBaseUrl="http://test.local" connected onToast={(text) => { toasts.push(text); }} />);
    await flush();
  });
}

function buttonByText(scope: ParentNode, text: string): HTMLButtonElement {
  const match = Array.from(scope.querySelectorAll('button')).find((button) => button.textContent?.includes(text));
  if (!match) throw new Error(`button not found: ${text}`);
  return match as HTMLButtonElement;
}

async function click(button: HTMLButtonElement): Promise<void> {
  await act(async () => { button.click(); await flush(); });
}

async function setValue(element: HTMLInputElement | HTMLTextAreaElement, value: string): Promise<void> {
  const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(prototype, 'value')!.set!.call(element, value);
  await act(async () => {
    element.dispatchEvent(new Event('input', { bubbles: true }));
    await flush(2);
  });
}

async function openEdit(name = '每日早报'): Promise<HTMLElement> {
  await click(container.querySelector(`button[aria-label="${name}"]`) as HTMLButtonElement);
  await click(buttonByText(container, '编辑'));
  const dialog = container.querySelector('[role="dialog"]') as HTMLElement;
  expect(dialog).toBeTruthy();
  return dialog;
}

describe('TaskManagerPage unsaved changes', () => {
  it('closes a clean editor without prompting', async () => {
    stubFetch(defaultResponder);
    await renderPage();
    const dialog = await openEdit();
    await click(buttonByText(dialog, '取消'));
    expect(container.textContent).not.toContain('未保存的改动');
    expect(container.querySelector('input[placeholder="例如：每日早报"]')).toBeNull();
  });

  it('prompts only after a real edit, keeps the draft on cancel, and discards on request', async () => {
    const calls = stubFetch(defaultResponder);
    await renderPage();
    const dialog = await openEdit();
    const nameInput = dialog.querySelector('input[placeholder="例如：每日早报"]') as HTMLInputElement;
    await setValue(nameInput, '改过的名称');

    await click(buttonByText(dialog, '取消'));
    expect(container.textContent).toContain('未保存的改动');
    const confirm = container.querySelector('[aria-label="未保存的改动"]') as HTMLElement;
    await click(buttonByText(confirm, '取消'));
    expect(container.textContent).not.toContain('当前编辑内容有未保存的改动');
    expect((dialog.querySelector('input[placeholder="例如：每日早报"]') as HTMLInputElement).value).toBe('改过的名称');

    await click(buttonByText(dialog, '取消'));
    const confirmAgain = container.querySelector('[aria-label="未保存的改动"]') as HTMLElement;
    await click(buttonByText(confirmAgain, '放弃修改'));
    expect(container.querySelector('input[placeholder="例如：每日早报"]')).toBeNull();
    expect(calls.some((call) => call.method === 'PATCH')).toBe(false);
  });

  it('asks before switching tasks and cancel keeps editing the original task', async () => {
    const calls = stubFetch(defaultResponder);
    await renderPage();
    const dialog = await openEdit('每日早报');
    const promptInput = dialog.querySelector('textarea[placeholder="到点后要 Agent 做的事"]') as HTMLTextAreaElement;
    await setValue(promptInput, '改过的指令');

    await click(container.querySelector('button[aria-label="每周周报"]') as HTMLButtonElement);
    expect(container.textContent).toContain('保存后再切换到「每周周报」');
    const confirm = container.querySelector('[aria-label="未保存的改动"]') as HTMLElement;
    await click(buttonByText(confirm, '取消'));
    expect((dialog.querySelector('textarea[placeholder="到点后要 Agent 做的事"]') as HTMLTextAreaElement).value).toBe('改过的指令');
    expect(container.querySelector('aside[aria-label="计划任务详情或编辑器"] h2')?.textContent).toBe('每日早报');

    await click(container.querySelector('button[aria-label="每周周报"]') as HTMLButtonElement);
    await click(buttonByText(container.querySelector('[aria-label="未保存的改动"]') as HTMLElement, '放弃修改'));
    expect(container.querySelector('textarea[placeholder="到点后要 Agent 做的事"]')).toBeNull();
    expect(container.querySelector('aside[aria-label="计划任务详情或编辑器"] h2')?.textContent).toBe('每周周报');
    expect(calls.some((call) => call.method === 'PATCH')).toBe(false);
  });
});

describe('TaskManagerPage save and run', () => {
  it('saves first and only then triggers a run', async () => {
    const calls = stubFetch(defaultResponder);
    await renderPage();
    const dialog = await openEdit();
    await setValue(dialog.querySelector('input[placeholder="例如：每日早报"]') as HTMLInputElement, '改过的名称');

    await click(buttonByText(dialog, '保存并运行'));

    const patchIndex = calls.findIndex((call) => call.method === 'PATCH' && call.url.endsWith('/api/automations/daily-news'));
    const runIndex = calls.findIndex((call) => call.method === 'POST' && call.url.endsWith('/api/automations/daily-news/run-now'));
    expect(patchIndex).toBeGreaterThanOrEqual(0);
    expect(runIndex).toBeGreaterThan(patchIndex);
    expect(container.querySelector('input[placeholder="例如：每日早报"]')).toBeNull();
    expect(toasts).toContain('已保存并触发一次运行');
  });

  it('does not run and keeps the editor open when the save fails', async () => {
    const calls = stubFetch((url, method) => {
      if (/\/api\/automations\/[^/]+$/.test(url) && method === 'PATCH') {
        return { ok: false, status: 500, body: { detail: '保存炸了' } };
      }
      return defaultResponder(url, method);
    });
    await renderPage();
    const dialog = await openEdit();
    await setValue(dialog.querySelector('input[placeholder="例如：每日早报"]') as HTMLInputElement, '改过的名称');

    await click(buttonByText(dialog, '保存并运行'));

    expect(calls.some((call) => call.url.endsWith('/run-now'))).toBe(false);
    expect(container.querySelector('input[placeholder="例如：每日早报"]')).toBeTruthy();
    const error = container.querySelector('[role="alert"]');
    expect(error?.textContent).toContain('保存炸了');
    expect((container.querySelector('input[placeholder="例如：每日早报"]') as HTMLInputElement).value).toBe('改过的名称');
  });

  it('keeps the editor open when creating a new task fails', async () => {
    const calls = stubFetch((url, method) => {
      if (url.endsWith('/api/automations') && method === 'POST') {
        return { ok: false, status: 500, body: { detail: '创建炸了' } };
      }
      return defaultResponder(url, method);
    });
    await renderPage();
    await click(buttonByText(container, '新建任务'));
    const dialog = container.querySelector('[role="dialog"]') as HTMLElement;
    await setValue(dialog.querySelector('input[placeholder="例如：每日早报"]') as HTMLInputElement, '新任务');
    await setValue(dialog.querySelector('textarea[placeholder="到点后要 Agent 做的事"]') as HTMLTextAreaElement, '做事');

    await click(buttonByText(dialog, '保存并运行'));

    expect(calls.some((call) => call.url.endsWith('/run-now'))).toBe(false);
    expect(container.querySelector('input[placeholder="例如：每日早报"]')).toBeTruthy();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('创建炸了');
  });
});

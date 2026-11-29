// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AutomationRun } from '../../services/persistentApi';
import { paginateRuns, RunHistoryList, RUN_HISTORY_PAGE_SIZE } from './RunHistoryList';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

function makeRun(index: number, patch: Partial<AutomationRun> = {}): AutomationRun {
  return {
    workflow_run_id: `run-${index}`,
    status: index % 3 === 0 ? 'failed' : 'ok',
    started_at: new Date(Date.UTC(2026, 0, 1, 0, index)).toISOString(),
    result: { text: `detail-${index}` },
    ...patch,
  };
}

describe('paginateRuns', () => {
  it('pages the full history instead of truncating to the newest eight', () => {
    const runs = Array.from({ length: 20 }, (_, index) => makeRun(index));
    const first = paginateRuns(runs, 0);
    expect(RUN_HISTORY_PAGE_SIZE).toBe(10);
    expect(first).toMatchObject({ page: 0, pageCount: 2, total: 20, start: 0, end: 10 });
    expect(first.items).toHaveLength(10);
    const last = paginateRuns(runs, 1);
    expect(last).toMatchObject({ page: 1, pageCount: 2, total: 20, start: 10, end: 20 });
    expect(last.items).toHaveLength(10);
  });

  it('clamps out-of-range pages and handles an empty history', () => {
    const runs = Array.from({ length: 17 }, (_, index) => makeRun(index));
    expect(paginateRuns(runs, 99)).toMatchObject({ page: 1, start: 10, end: 17 });
    expect(paginateRuns(runs, -3)).toMatchObject({ page: 0, start: 0, end: 10 });
    expect(paginateRuns([], 4)).toMatchObject({ page: 0, pageCount: 1, total: 0, start: 0, end: 0, items: [] });
  });
});

describe('RunHistoryList', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  it('shows every run across pages and opens a run on demand', async () => {
    const runs = Array.from({ length: 17 }, (_, index) => makeRun(index));
    await act(async () => root.render(<RunHistoryList runs={runs} engineStarted onOpenConversation={() => undefined} />));

    expect(container.querySelectorAll('[aria-label="运行历史"] li')).toHaveLength(10);
    expect(container.textContent).toContain('1–10 / 17 条');
    expect(container.textContent).toContain('第 1 / 2 页');
    const prev = container.querySelector('[aria-label="上一页运行记录"]') as HTMLButtonElement;
    const next = container.querySelector('[aria-label="下一页运行记录"]') as HTMLButtonElement;
    expect(prev.disabled).toBe(true);

    const firstToggle = container.querySelector('[aria-label="运行历史"] li button') as HTMLButtonElement;
    await act(async () => { firstToggle.click(); });
    expect(firstToggle.getAttribute('aria-expanded')).toBe('true');
    expect(container.textContent).toContain('detail-0');

    await act(async () => { next.click(); });
    expect(container.textContent).toContain('11–17 / 17 条');
    expect(container.textContent).toContain('第 2 / 2 页');
    await act(async () => { (container.querySelector('[aria-label="运行历史"] li button') as HTMLButtonElement).click(); });
    expect(container.textContent).toContain('detail-10');
    expect((container.querySelector('[aria-label="下一页运行记录"]') as HTMLButtonElement).disabled).toBe(true);

    await act(async () => { (container.querySelector('[aria-label="上一页运行记录"]') as HTMLButtonElement).click(); });
    expect(container.textContent).toContain('1–10 / 17 条');
  });

  it('jumps to the associated conversation from a run row', async () => {
    const onOpenConversation = vi.fn();
    const runs = [makeRun(0, { result: { text: 'done', conversation_id: 'conv-42' } })];
    await act(async () => root.render(<RunHistoryList runs={runs} engineStarted onOpenConversation={onOpenConversation} />));
    const jump = Array.from(container.querySelectorAll('button')).find((button) => button.textContent?.includes('打开关联会话')) as HTMLButtonElement;
    expect(jump).toBeTruthy();
    await act(async () => { jump.click(); });
    expect(onOpenConversation).toHaveBeenCalledWith('conv-42');
  });

  it('reclaims an out-of-range page when the history shrinks', async () => {
    const runs = Array.from({ length: 17 }, (_, index) => makeRun(index));
    await act(async () => root.render(<RunHistoryList runs={runs} engineStarted onOpenConversation={() => undefined} />));
    await act(async () => { (container.querySelector('[aria-label="下一页运行记录"]') as HTMLButtonElement).click(); });
    expect(container.textContent).toContain('11–17 / 17 条');

    await act(async () => root.render(<RunHistoryList runs={runs.slice(0, 5)} engineStarted onOpenConversation={() => undefined} />));
    expect(container.textContent).toContain('1–5 / 5 条');
    expect(container.textContent).not.toContain('第 2 / 2 页');
  });
});

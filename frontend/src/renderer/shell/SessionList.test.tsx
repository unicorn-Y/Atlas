// @vitest-environment happy-dom
import { act } from 'react';
import type { ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ConversationSummary } from '@atlas/backend-adapter';
import {
  ActiveTasksBar, SESSION_SEARCH_DEBOUNCE_MS, SessionList, normalizeSessionQuery, primarySessionBadge,
  routeAtlasNavigate, searchSessions, sessionBadges, sessionMatches, sessionSearchUrls, summarizeActiveTasks,
  switchableWorkspaceOptions, workspaceFilterOptions,
} from './SessionList';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
function mount(element: ReactNode) {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ container, root });
  act(() => root.render(element));
  return { container, root };
}
afterEach(() => {
  for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); }
  vi.unstubAllGlobals();
});

const conversation = (patch: Partial<ConversationSummary>): ConversationSummary => ({ id: 'c1', title: '新对话', ...patch });

describe('session search debounce and filters', () => {
  it('waits at least 250ms before querying the FTS endpoint', () => {
    expect(SESSION_SEARCH_DEBOUNCE_MS).toBeGreaterThanOrEqual(250);
    expect(normalizeSessionQuery('  ATLAS  ')).toBe('atlas');
  });

  it('matches Chinese titles and English fields case-insensitively', () => {
    const chinese = conversation({ title: '修复登录 Bug', workspace: 'D:/work/atlas' });
    expect(sessionMatches(chinese, { query: '登录' })).toBe(true);
    expect(sessionMatches(chinese, { query: '修复登录' })).toBe(true);
    expect(sessionMatches(chinese, { query: '不存在的词' })).toBe(false);
    const english = conversation({ id: 'c2', title: 'Fix Login Flow', worktree_branch: 'feature/AUTH' });
    expect(sessionMatches(english, { query: 'login' })).toBe(true);
    expect(sessionMatches(english, { query: 'auth' })).toBe(true);
    expect(sessionMatches(english, { query: 'workspace-file-name', extraText: ['Workspace-File-Name'] })).toBe(true);
  });

  it('falls back to transcript hits from /api/search', () => {
    const item = conversation({ title: '无关标题' });
    expect(sessionMatches(item, { query: '日志中的深层内容', contentMatches: ['c1'] })).toBe(true);
    expect(sessionMatches(item, { query: '日志中的深层内容', contentMatches: [] })).toBe(false);
  });

  it('applies status filters and keeps archived rows out of the default list', () => {
    const running = conversation({ id: 'r1' });
    expect(sessionMatches(running, { status: 'running' }, { running: true })).toBe(true);
    expect(sessionMatches(running, { status: 'running' }, { running: false })).toBe(false);
    expect(sessionMatches(running, { status: 'unread' }, { unread: true })).toBe(true);
    expect(sessionMatches(running, { status: 'waiting' }, { waiting: true })).toBe(true);
    expect(sessionMatches(running, { status: 'completed' }, { completed: true })).toBe(true);
    expect(sessionMatches(running, { status: 'failed' }, { failed: true })).toBe(true);
    const archived = conversation({ id: 'a1', archived: true });
    expect(sessionMatches(archived, { status: 'all' }, { archived: true })).toBe(false);
    expect(sessionMatches(archived, { status: 'archived' }, { archived: true })).toBe(true);
    const worktree = conversation({ id: 'w1', worktree_branch: 'feat/x' });
    expect(sessionMatches(worktree, { status: 'worktree' })).toBe(true);
    expect(sessionMatches(conversation({ id: 'plain' }), { status: 'worktree' })).toBe(false);
  });

  it('filters by workspace and exposes distinct workspace options', () => {
    const a = conversation({ id: '1', workspace: 'D:/Atlas' });
    const b = conversation({ id: '2', workspace: 'D:/Atlas' });
    const c = conversation({ id: '3', workspace: 'D:/Other' });
    expect(sessionMatches(a, { workspace: 'D:/Atlas' })).toBe(true);
    expect(sessionMatches(c, { workspace: 'D:/Atlas' })).toBe(false);
    expect(workspaceFilterOptions([a, b, c])).toEqual([
      { path: 'D:/Atlas', count: 2 },
      { path: 'D:/Other', count: 1 },
    ]);
    const worktree = conversation({ id: 'wt', workspace: 'D:/Atlas', worktree_path: 'D:/Atlas/.worktrees/wt' });
    expect(switchableWorkspaceOptions([worktree])).toEqual([{ path: 'D:/Atlas', count: 1 }]);
    expect(workspaceFilterOptions([worktree])).toEqual([{ path: 'D:/Atlas/.worktrees/wt', count: 1 }]);
  });

  it('derives the primary badge priority and the unread companion', () => {
    expect(primarySessionBadge({ waiting: true, running: true })?.kind).toBe('waiting');
    expect(primarySessionBadge({ running: true, unread: true })?.kind).toBe('running');
    expect(primarySessionBadge({ unread: true })?.kind).toBe('unread');
    const badges = sessionBadges({ running: true, unread: true });
    expect(badges.map((badge) => badge.kind)).toEqual(['running', 'unread']);
  });

  it('builds both search URLs with the real query parameters', () => {
    const urls = sessionSearchUrls('http://127.0.0.1:8765', ' 登录 Login ', { workspace: 'D:/Atlas', status: 'archived', limit: 50 });
    expect(urls.content).toBe('http://127.0.0.1:8765/api/search?limit=50&q=%E7%99%BB%E5%BD%95%20login');
    const page = new URL(urls.page);
    expect(page.pathname).toBe('/api/conversations');
    expect(page.searchParams.get('q')).toBe('登录 login');
    expect(page.searchParams.get('workspace')).toBe('D:/Atlas');
    expect(page.searchParams.get('limit')).toBe('50');
    expect(page.searchParams.get('archived')).toBe('true');
  });

  it('degrades to the surviving endpoint when one search source fails', async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/search')) return Promise.reject(new Error('fts down'));
      return Promise.resolve({
        ok: true, status: 200,
        json: async () => [{ id: 'c1', title: '标题命中' }],
      } as Response);
    });
    vi.stubGlobal('fetch', fetchMock);
    const result = await searchSessions('http://127.0.0.1:8765', '标题');
    expect(result.errors).toEqual(['search']);
    expect(result.matchedIds).toEqual(['c1']);
    expect(result.pageIds).toEqual(['c1']);
  });
});

describe('active task aggregation', () => {
  it('counts running subagents, background jobs, approvals and schedules', () => {
    const summary = summarizeActiveTasks({
      tasks: [
        { kind: '子 agent', status: 'running' },
        { kind: '子 agent', status: 'waiting' },
        { kind: '子 agent', status: 'completed' },
        { kind: '后台进程', status: 'running' },
        { kind: '后台进程', status: 'failed' },
        { kind: '定时任务', status: 'active' },
      ],
      approvals: { count: 2, pending: [{}, {}] },
      schedules: { active_count: 3, tasks: [{ status: 'active' }, { status: 'active', runs: [{ status: 'failed' }] }] },
    });
    expect(summary).toMatchObject({
      runningSubagents: 2, backgroundJobs: 1, pendingApprovals: 2, activeSchedules: 3, failedSchedules: 1, total: 8,
    });
  });

  it('keeps other counts when one source is empty and clamps approvals to the payload', () => {
    const summary = summarizeActiveTasks({ tasks: [{ kind: '子 agent', status: 'running' }], approvals: { pending: [{}] }, schedules: null });
    expect(summary.runningSubagents).toBe(1);
    expect(summary.pendingApprovals).toBe(1);
    expect(summary.activeSchedules).toBe(0);
  });

  it('prefers the JobEngine ledger over diagnostic process fallback', () => {
    const summary = summarizeActiveTasks({
      tasks: [{ kind: '后台进程', status: 'running' }, { kind: '后台进程', status: 'running' }, { kind: '后台进程', status: 'running' }],
      jobs: { available: true, jobs: [{ state: 'running' }, { state: 'queued' }, { state: 'succeeded' }] },
    });
    expect(summary.backgroundJobs).toBe(2);
    expect(summarizeActiveTasks({ jobs: { available: false, jobs: [] } }).backgroundJobs).toBe(0);
  });

  it('routes badge clicks to the matching panel', async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      const body = url.includes('/api/diagnostics/tasks')
        ? { tasks: [{ kind: '子 agent', status: 'running' }, { kind: '子 agent', status: 'running' }, { kind: '后台进程', status: 'running' }] }
        : url.includes('/api/approvals') ? { count: 1, pending: [{}] }
          : { active_count: 2, tasks: [{ status: 'active' }] };
      return Promise.resolve({ ok: true, status: 200, json: async () => body } as Response);
    });
    vi.stubGlobal('fetch', fetchMock);
    const onNavigate = vi.fn();
    const { container } = mount(<ActiveTasksBar apiBaseUrl="http://127.0.0.1:8765" connected onNavigate={onNavigate} pollMs={60_000} />);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    const subagents = container.querySelector<HTMLButtonElement>('button[aria-label^="子代理 2"]');
    expect(subagents).toBeTruthy();
    act(() => subagents!.click());
    expect(onNavigate).toHaveBeenCalledWith('subagents');
    const approvals = container.querySelector<HTMLButtonElement>('button[aria-label^="待审批 1"]');
    act(() => approvals!.click());
    expect(onNavigate).toHaveBeenCalledWith('approvals');
    const schedules = container.querySelector<HTMLButtonElement>('button[aria-label^="计划任务 2"]');
    act(() => schedules!.click());
    expect(onNavigate).toHaveBeenCalledWith('schedules');
  });

  it('shows a degraded affordance instead of crashing when every source fails', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('offline'))));
    const { container } = mount(<ActiveTasksBar apiBaseUrl="http://127.0.0.1:8765" connected={false} pollMs={60_000} />);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(container.querySelector('[aria-label^="部分任务状态不可用"]')?.textContent).toContain('降级');
  });
});

describe('atlas:navigate contract', () => {
  it('routes chat-turn and file details', () => {
    const openTurn = vi.fn();
    const openFile = vi.fn();
    expect(routeAtlasNavigate({ target: 'chat-turn', conversationId: 'c9', turnNumber: 3 }, { openTurn, openFile })).toBe(true);
    expect(openTurn).toHaveBeenCalledWith('c9', 3);
    expect(routeAtlasNavigate({ target: 'file', path: 'src/app.ts', line: 42, column: 7 }, { openTurn, openFile })).toBe(true);
    expect(openFile).toHaveBeenCalledWith('src/app.ts', 42, 7);
    expect(routeAtlasNavigate({ target: 'chat-turn' }, { openTurn, openFile })).toBe(true);
    expect(openTurn).toHaveBeenLastCalledWith(undefined, undefined);
    expect(routeAtlasNavigate({ target: 'file' }, { openTurn, openFile })).toBe(false);
    expect(routeAtlasNavigate(null, { openTurn, openFile })).toBe(false);
  });
});

describe('SessionList', () => {
  it('renders rows with status badges and reports the selection', () => {
    const rows = [conversation({ id: 'c1', title: '登录排查' }), conversation({ id: 'c2', title: '构建修复' })];
    const onOpen = vi.fn();
    const { container } = mount(<SessionList conversations={rows} activeId="c1" running={['c1']} unread={['c2']} onOpen={onOpen} />);
    expect(container.textContent).toContain('登录排查');
    expect(container.textContent).toContain('运行中');
    expect(container.textContent).toContain('未读');
    const second = Array.from(container.querySelectorAll('button')).find((button) => button.textContent?.includes('构建修复'));
    act(() => second!.click());
    expect(onOpen).toHaveBeenCalledWith(rows[1]);
  });
});
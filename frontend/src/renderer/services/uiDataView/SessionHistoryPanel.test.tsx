// @vitest-environment happy-dom
import { act, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage } from '@atlas/backend-adapter';
import SessionHistoryPanel from './SessionHistoryPanel';
import type { SnapshotSource } from './sessionView';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

function makeSource(initial: readonly ConversationMessage[]) {
  let value = initial;
  const listeners = new Set<() => void>();
  const source: SnapshotSource<readonly ConversationMessage[]> = {
    getSnapshot: () => value,
    subscribe: listener => { listeners.add(listener); return () => listeners.delete(listener); },
  };
  return { source, listeners, update(next: readonly ConversationMessage[]) { value = next; for (const listener of [...listeners]) listener(); } };
}

function message(id: string, role: string, content: string, type?: string, parent_id?: string): ConversationMessage {
  return { id, conversation_id: 'session-1', role, content, ...(type ? { type } : {}), ...(parent_id ? { parent_id } : {}) };
}

describe('SessionHistoryPanel', () => {
  let root: Root | undefined;
  let container: HTMLDivElement | undefined;
  afterEach(() => {
    if (root) act(() => root?.unmount());
    root = undefined;
    container?.remove();
    container = undefined;
    localStorage.clear();
  });

  it('filters by role and type while retaining hierarchy context', async () => {
    const store = makeSource([message('root', 'assistant', 'parent note'), message('child', 'assistant', 'tool detail', 'ToolCall', 'root'), message('user', 'user', 'question')]);
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    await act(async () => { root?.render(<SessionHistoryPanel source={store.source} pager={{ hasMore: false, loadingOlder: false }} loadOlder={async () => {}} username="Ada" />); });
    const type = container.querySelector('[aria-label="按类型筛选"]') as HTMLInputElement;
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(type, 'tool'); type.dispatchEvent(new Event('input', { bubbles: true })); });
    expect(container.querySelectorAll('[data-history-role]')).toHaveLength(2);
    expect(container.querySelector('[data-history-role="assistant"][data-filter-match="context"]')).not.toBeNull();
    const role = container.querySelector('[aria-label="按角色筛选"]') as HTMLSelectElement;
    await act(async () => { role.value = 'user'; role.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(container.querySelectorAll('[data-history-role]')).toHaveLength(0);
  });

  it('uses the host pager and releases subscriptions across StrictMode replay and unmount', async () => {
    const store = makeSource([message('old', 'user', 'earlier')]);
    const loadOlder = vi.fn(async () => { store.update([message('older', 'user', 'older'), message('old', 'user', 'earlier')]); });
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    const target = container;
    await act(async () => { root?.render(<StrictMode><SessionHistoryPanel source={store.source} pager={{ hasMore: true, loadingOlder: false }} loadOlder={loadOlder} username="Ada" /></StrictMode>); });
    expect(target.querySelector('[aria-label="查看更早"]')).not.toBeNull();
    await act(async () => { (target.querySelector('button') as HTMLButtonElement).click(); });
    expect(loadOlder).toHaveBeenCalledTimes(1);
    expect(target.textContent).toContain('older');
    await act(async () => { root?.unmount(); });
    root = undefined;
    expect(store.listeners.size).toBe(0);
  });

  it('renders a bounded window and reveals the rest on demand', async () => {
    const messages = Array.from({ length: 120 }, (_, index) => message(`m-${index}`, index % 2 === 0 ? 'user' : 'assistant', `message ${index}`));
    const store = makeSource(messages);
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    const target = container;
    await act(async () => { root?.render(<SessionHistoryPanel source={store.source} pager={{ hasMore: false, loadingOlder: false }} loadOlder={async () => {}} username="Ada" pageSize={20} />); });
    expect(target.querySelectorAll('[data-history-role]')).toHaveLength(20);
    expect(target.querySelector('[data-history-total]')?.getAttribute('data-history-total')).toBe('120');
    const more = [...target.querySelectorAll('button')].find((node) => node.getAttribute('aria-label')?.startsWith('显示更多历史消息'))!;
    await act(async () => { more.click(); });
    expect(target.querySelectorAll('[data-history-role]')).toHaveLength(40);
  });

  it('honors controlled type and role filters', async () => {
    const store = makeSource([message('root', 'assistant', 'parent note'), message('child', 'assistant', 'tool detail', 'ToolCall', 'root'), message('user', 'user', 'question')]);
    const onTypeFilterChange = vi.fn();
    const onRoleFilterChange = vi.fn();
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    const target = container;
    await act(async () => { root?.render(<SessionHistoryPanel source={store.source} pager={{ hasMore: false, loadingOlder: false }} loadOlder={async () => {}}
      username="Ada" typeFilter="tool" onTypeFilterChange={onTypeFilterChange} roleFilter="all" onRoleFilterChange={onRoleFilterChange} />); });
    expect((target.querySelector('[aria-label="按类型筛选"]') as HTMLInputElement).value).toBe('tool');
    expect(target.querySelectorAll('[data-history-role]')).toHaveLength(2);
    const role = target.querySelector('[aria-label="按角色筛选"]') as HTMLSelectElement;
    await act(async () => { role.value = 'user'; role.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(onRoleFilterChange).toHaveBeenCalledWith('user');
    const type = target.querySelector('[aria-label="按类型筛选"]') as HTMLInputElement;
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(type, 'run'); type.dispatchEvent(new Event('input', { bubbles: true })); });
    expect(onTypeFilterChange).toHaveBeenCalledWith('run');
  });

  it('surfaces a failed older-page request with a retry affordance', async () => {
    const store = makeSource([message('old', 'user', 'earlier')]);
    const loadOlder = vi.fn(async () => { throw new Error('offline'); });
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    const target = container;
    await act(async () => { root?.render(<SessionHistoryPanel source={store.source} pager={{ hasMore: true, loadingOlder: false }} loadOlder={loadOlder} username="Ada" />); });
    const older = target.querySelector('[aria-label="查看更早"]') as HTMLButtonElement;
    await act(async () => { older.click(); });
    const alert = target.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain('offline');
    expect([...target.querySelectorAll('button')].some((node) => node.textContent === '重试')).toBe(true);
    await act(async () => { root?.unmount(); });
    root = undefined;
    expect(store.listeners.size).toBe(0);
  });

  it('shows the loading state while an empty window is fetching older history', async () => {
    const store = makeSource([]);
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    const target = container;
    await act(async () => { root?.render(<SessionHistoryPanel source={store.source} pager={{ hasMore: true, loadingOlder: true }} loadOlder={async () => {}} username="Ada" />); });
    expect(target.textContent).toContain('正在加载历史消息…');
    expect(target.querySelector('ol[aria-busy="true"]')).not.toBeNull();
    expect(target.querySelector('[aria-label="查看更早"]')).not.toBeNull();
  });

  it('offers an explicit first-page load when nothing is loaded and more history exists', async () => {
    const store = makeSource([]);
    const loadOlder = vi.fn(async () => { store.update([message('older', 'user', 'older')]); });
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    const target = container;
    await act(async () => { root?.render(<SessionHistoryPanel source={store.source} pager={{ hasMore: true, loadingOlder: false }} loadOlder={loadOlder} username="Ada" />); });
    expect(target.textContent).toContain('还没有加载到历史消息');
    const first = [...target.querySelectorAll('button')].find((node) => node.textContent === '加载更早的消息') as HTMLButtonElement;
    expect(first).not.toBeNull();
    await act(async () => { first.click(); });
    expect(loadOlder).toHaveBeenCalledTimes(1);
    expect(target.textContent).toContain('older');
  });
});

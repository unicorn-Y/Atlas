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
});

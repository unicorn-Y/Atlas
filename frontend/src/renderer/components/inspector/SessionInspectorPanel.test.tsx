// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent } from '../../../types/runtime';
import { projectStats } from '../stats';
import SessionInspectorPanel from './SessionInspectorPanel';
import type { SnapshotSource } from '../../services/uiDataView';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

function message(id: string, role: string, content: string, createdAt: string): ConversationMessage {
  return { id, conversation_id: 'c1', role, content, created_at: createdAt };
}

function event(index: number): AgentEvent {
  return {
    id: `e-${index}`, runId: 'r1', sequence: index, type: 'tool.started',
    timestamp: new Date(Date.UTC(2026, 10, 24, 10, 0, index)).toISOString(),
    data: { name: `shell-${index}`, status: 'running' },
  };
}

function makeSource(initial: readonly ConversationMessage[]) {
  let value = initial;
  const listeners = new Set<() => void>();
  const source: SnapshotSource<readonly ConversationMessage[]> = {
    getSnapshot: () => value,
    subscribe: (listener) => { listeners.add(listener); return () => listeners.delete(listener); },
  };
  return { source, listeners };
}

const messages: readonly ConversationMessage[] = [
  message('u1', 'user', '检查构建', '2026-11-24T09:59:00.000Z'),
  message('a1', 'assistant', '构建完成', '2026-11-24T10:59:00.000Z'),
];
const events: readonly AgentEvent[] = Array.from({ length: 30 }, (_, index) => event(index));
const stats = projectStats({ messages, steps: [], events });

describe('SessionInspectorPanel', () => {
  let root: Root | undefined;
  let container: HTMLDivElement | undefined;
  afterEach(() => {
    if (root) act(() => root?.unmount());
    root = undefined;
    container?.remove();
    container = undefined;
  });

  it('renders a bounded timeline, filters by event type, and shows the selected payload', async () => {
    const store = makeSource(messages);
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    const target = container;
    await act(async () => {
      root?.render(<SessionInspectorPanel conversationId="c1" source={store.source} pager={{ hasMore: false, loadingOlder: false }}
        loadOlder={async () => {}} events={events} stats={stats} username="Ada" pageSize={20} />);
    });
    expect(target.querySelector('[data-session-timeline]')).not.toBeNull();
    expect(target.querySelectorAll('[data-session-row]')).toHaveLength(20);
    expect(target.textContent).toContain('消息 / 事件');
    expect(target.textContent).toContain('2 / 30');

    const more = [...target.querySelectorAll('button')].find((node) => node.getAttribute('aria-label')?.startsWith('显示更多轨迹'))!;
    await act(async () => { more.click(); });
    expect(target.querySelectorAll('[data-session-row]')).toHaveLength(32);

    const filter = target.querySelector('[aria-label="按事件类型筛选"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(filter, 'tool.started');
      filter.dispatchEvent(new Event('input', { bubbles: true }));
    });
    const rows = [...target.querySelectorAll('[data-session-row]')];
    expect(rows.length).toBeGreaterThan(0);
    expect(rows.some((row) => row.getAttribute('data-row-match') === 'context')).toBe(true);
    expect(rows.filter((row) => row.getAttribute('data-session-row') === 'tool.started').length).toBeGreaterThan(0);

    const toolRow = target.querySelector('[data-session-row="tool.started"] button') as HTMLButtonElement;
    await act(async () => { toolRow.click(); });
    const detail = target.querySelector('[data-session-detail]');
    expect(detail).not.toBeNull();
    expect(detail?.textContent).toContain('tool.started');
    expect(detail?.textContent).toContain('shell-');
  });

  it('switches to the bounded history view and releases both subscriptions on unmount', async () => {
    const store = makeSource(messages);
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    const target = container;
    await act(async () => {
      root?.render(<SessionInspectorPanel conversationId="c1" source={store.source} pager={{ hasMore: false, loadingOlder: false }}
        loadOlder={async () => {}} events={events} stats={stats} username="Ada" />);
    });
    expect(store.listeners.size).toBeGreaterThan(0);
    const historyTab = [...target.querySelectorAll('[role="tab"]')].find((node) => node.textContent?.includes('历史消息')) as HTMLButtonElement;
    await act(async () => { historyTab.click(); });
    expect(target.querySelector('[aria-label="会话历史"]')).not.toBeNull();
    await act(async () => { root?.unmount(); });
    root = undefined;
    expect(store.listeners.size).toBe(0);
  });

  it('keeps the empty state when there is nothing to inspect', async () => {
    const store = makeSource([]);
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    const target = container;
    const emptyStats = projectStats({ messages: [], steps: [] });
    await act(async () => {
      root?.render(<SessionInspectorPanel conversationId="c1" source={store.source} pager={{ hasMore: false, loadingOlder: false }}
        loadOlder={async () => {}} events={[]} stats={emptyStats} />);
    });
    expect(target.textContent).toContain('还没有可检查的会话数据');
    expect(target.textContent).toContain('—');
  });

  it('does not call the host selector after unmount', async () => {
    const store = makeSource(messages);
    const onSelect = vi.fn();
    container = document.createElement('div'); document.body.append(container); root = createRoot(container);
    await act(async () => {
      root?.render(<SessionInspectorPanel conversationId="c1" source={store.source} pager={{ hasMore: false, loadingOlder: false }}
        loadOlder={async () => {}} events={events} stats={stats} onSelect={onSelect} />);
    });
    await act(async () => { root?.unmount(); });
    root = undefined;
    expect(onSelect).not.toHaveBeenCalled();
  });
});
// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { RecommendationList } from './RecommendationList.js';
import { RecommendationPreferencesStore, validateRecommendations, type Recommendation } from './model.js';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const items: Recommendation[] = [
  { id: 'daily-review', capabilityId: 'command:review', title: '每日回顾', description: '查看近期进展', prompt: '总结最近的工作', context: { intent: 'review' } },
  { id: 'workspace-audit', capabilityId: 'skill:audit', title: '工作区检查', description: '检查当前工作区', prompt: '检查工作区状态' },
];
function memoryStorage() {
  const values = new Map<string, string>();
  return { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value) };
}
const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
function mount(element: React.ReactNode) {
  const container = document.createElement('div'); document.body.append(container);
  const root = createRoot(container); mounted.push({ container, root }); act(() => root.render(element)); return container;
}
function unmountLast(): void {
  const entry = mounted.pop();
  if (!entry) return;
  act(() => entry.root.unmount());
  entry.container.remove();
}
function button(container: HTMLElement, label: string): HTMLButtonElement {
  const found = Array.from(container.querySelectorAll('button')).find(item => item.textContent === label);
  if (!found) throw new Error(`button not found: ${label}`);
  return found;
}
function row(container: HTMLElement, id: string): HTMLElement {
  const found = container.querySelector<HTMLElement>(`[data-recommendation-id="${id}"]`);
  if (!found) throw new Error(`row not found: ${id}`);
  return found;
}
afterEach(() => { for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); } });

describe('RecommendationList', () => {
  it('returns selected recommendation with explicit new-session workspace context', () => {
    const onChoose = vi.fn();
    const container = mount(<RecommendationList items={items} preferences={new RecommendationPreferencesStore(memoryStorage())} workspacePath="C:/project" onChoose={onChoose} />);
    act(() => { button(row(container, 'daily-review'), '用于新会话').click(); });
    expect(onChoose).toHaveBeenCalledWith({ recommendationId: 'daily-review', capabilityId: 'command:review', prompt: '总结最近的工作', context: { intent: 'review' }, workspacePath: 'C:/project' });
  });

  it('persists pin and hide preferences, sorts pinned items first, and lets users reveal hidden items', () => {
    const storage = memoryStorage();
    const preferences = new RecommendationPreferencesStore(storage);
    const container = mount(<RecommendationList items={items} preferences={preferences} onChoose={vi.fn()} />);
    const rows = () => Array.from(container.querySelectorAll('[data-recommendation-id]'));
    expect(rows().map(item => item.getAttribute('data-recommendation-id')).sort()).toEqual(['daily-review', 'workspace-audit']);
    act(() => { button(row(container, 'workspace-audit'), '固定').click(); });
    expect(rows()[0].getAttribute('data-recommendation-id')).toBe('workspace-audit');
    act(() => { button(row(container, 'workspace-audit'), '隐藏').click(); });
    expect(rows().map(item => item.getAttribute('data-recommendation-id'))).toEqual(['daily-review']);
    act(() => { button(container, '查看已隐藏').click(); });
    expect(container.textContent).toContain('恢复显示');
    expect(new RecommendationPreferencesStore(storage).getSnapshot()).toEqual({ pinned: ['workspace-audit'], hidden: ['workspace-audit'] });
  });

  it('observes external preference changes and releases the subscription on unmount', () => {
    const preferences = new RecommendationPreferencesStore(memoryStorage());
    const original = preferences.subscribe.bind(preferences);
    const disposed = vi.fn();
    vi.spyOn(preferences, 'subscribe').mockImplementation(listener => {
      const unsubscribe = original(listener);
      return () => { disposed(); unsubscribe(); };
    });
    const container = mount(<RecommendationList items={items} preferences={preferences} onChoose={vi.fn()} />);
    act(() => { preferences.togglePinned('workspace-audit'); });
    expect(row(container, 'workspace-audit').textContent).toContain('已固定');
    expect(Array.from(container.querySelectorAll('[data-recommendation-id]'))[0].getAttribute('data-recommendation-id')).toBe('workspace-audit');
    unmountLast();
    expect(disposed).toHaveBeenCalledTimes(1);
    act(() => { preferences.togglePinned('daily-review'); });
    expect(disposed).toHaveBeenCalledTimes(1);
  });

  it('renders selection as controlled state and never mutates it on click', () => {
    const onChoose = vi.fn();
    const container = mount(<RecommendationList items={items} preferences={new RecommendationPreferencesStore(memoryStorage())}
      selectedId="daily-review" onChoose={onChoose} />);
    expect(row(container, 'daily-review').getAttribute('data-selected')).toBe('true');
    expect(row(container, 'daily-review').getAttribute('aria-current')).toBe('true');
    act(() => { button(row(container, 'workspace-audit'), '用于新会话').click(); });
    expect(onChoose).toHaveBeenCalledTimes(1);
    expect(row(container, 'daily-review').getAttribute('data-selected')).toBe('true');
    expect(row(container, 'workspace-audit').getAttribute('data-selected')).toBeNull();
  });

  it('shows explicit loading and empty states', () => {
    const loading = mount(<RecommendationList items={[]} loading preferences={new RecommendationPreferencesStore(memoryStorage())} onChoose={vi.fn()} />);
    expect(loading.textContent).toContain('正在加载推荐…');
    unmountLast();
    const empty = mount(<RecommendationList items={[]} emptyMessage="还没有个性化推荐" preferences={new RecommendationPreferencesStore(memoryStorage())} onChoose={vi.fn()} />);
    expect(empty.textContent).toContain('还没有个性化推荐');
    unmountLast();
    const malformed = mount(<RecommendationList items={[{ ...items[0], id: '../unsafe' }]} preferences={new RecommendationPreferencesStore(memoryStorage())} onChoose={vi.fn()} />);
    expect(malformed.textContent).toContain('暂无可用推荐');
  });

  it('shows pending and error states for an async host callback, and releases on unmount', async () => {
    let release!: () => void;
    const onChoose = vi.fn(() => new Promise<void>(resolve => { release = resolve; }));
    const container = mount(<RecommendationList items={items} preferences={new RecommendationPreferencesStore(memoryStorage())} onChoose={onChoose} />);
    await act(async () => {
      const first = button(row(container, 'daily-review'), '用于新会话');
      first.click();
      first.click();
      await Promise.resolve();
    });
    expect(onChoose).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain('正在打开…');
    expect(button(row(container, 'workspace-audit'), '用于新会话').hasAttribute('disabled')).toBe(true);
    unmountLast();
    await act(async () => { release(); await Promise.resolve(); });
    expect(onChoose).toHaveBeenCalledTimes(1);
  });

  it('surfaces an async host rejection without changing the recommendation list', async () => {
    const onChoose = vi.fn(async () => { throw new Error('工作区不可用'); });
    const container = mount(<RecommendationList items={items} preferences={new RecommendationPreferencesStore(memoryStorage())} onChoose={onChoose} />);
    await act(async () => {
      button(row(container, 'daily-review'), '用于新会话').click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(container.textContent).toContain('工作区不可用');
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('工作区不可用');
    expect(container.querySelectorAll('[data-recommendation-id]')).toHaveLength(2);
  });

  it('drops malformed entries and bounds display text without executing capability IDs', () => {
    expect(validateRecommendations([{ ...items[0], id: '../unsafe' }, { ...items[1], title: ' x '.repeat(200) }])).toHaveLength(1);
    expect(validateRecommendations([{ ...items[1], title: 'x'.repeat(200) }])[0].title).toHaveLength(160);
  });
});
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
afterEach(() => { for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); } });

describe('RecommendationList', () => {
  it('returns selected recommendation with explicit new-session workspace context', () => {
    const onChoose = vi.fn();
    const container = mount(<RecommendationList items={items} preferences={new RecommendationPreferencesStore(memoryStorage())} workspacePath="C:/project" onChoose={onChoose} />);
    act(() => { Array.from(container.querySelector('[data-recommendation-id="daily-review"]')!.querySelectorAll('button')).find(button => button.textContent === '用于新会话')!.click(); });
    expect(onChoose).toHaveBeenCalledWith({ recommendationId: 'daily-review', capabilityId: 'command:review', prompt: '总结最近的工作', context: { intent: 'review' }, workspacePath: 'C:/project' });
  });

  it('persists pin and hide preferences, sorts pinned items first, and lets users reveal hidden items', () => {
    const storage = memoryStorage();
    const preferences = new RecommendationPreferencesStore(storage);
    const container = mount(<RecommendationList items={items} preferences={preferences} onChoose={vi.fn()} />);
    const rows = () => Array.from(container.querySelectorAll('[data-recommendation-id]'));
    expect(rows().map(row => row.getAttribute('data-recommendation-id')).sort()).toEqual(['daily-review', 'workspace-audit']);
    const workspaceRow = () => container.querySelector('[data-recommendation-id="workspace-audit"]')!;
    act(() => { Array.from(workspaceRow().querySelectorAll('button')).find(button => button.textContent === '固定')!.click(); });
    expect(rows()[0].getAttribute('data-recommendation-id')).toBe('workspace-audit');
    act(() => { Array.from(workspaceRow().querySelectorAll('button')).find(button => button.textContent === '隐藏')!.click(); });
    expect(rows().map(row => row.getAttribute('data-recommendation-id'))).toEqual(['daily-review']);
    act(() => { Array.from(container.querySelectorAll('button')).find(button => button.textContent === '查看已隐藏')!.click(); });
    expect(container.textContent).toContain('恢复显示');
    expect(new RecommendationPreferencesStore(storage).getSnapshot()).toEqual({ pinned: ['workspace-audit'], hidden: ['workspace-audit'] });
  });

  it('drops malformed entries and bounds display text without executing capability IDs', () => {
    expect(validateRecommendations([{ ...items[0], id: '../unsafe' }, { ...items[1], title: ' x '.repeat(200) }])).toHaveLength(1);
    expect(validateRecommendations([{ ...items[1], title: 'x'.repeat(200) }])[0].title).toHaveLength(160);
  });
});

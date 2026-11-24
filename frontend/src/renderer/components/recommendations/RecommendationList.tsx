import { useState } from 'react';
import { RecommendationPreferencesStore, validateRecommendations, type Recommendation, type RecommendationChoice } from './model.js';

/** Lightweight recommender surface. Choosing only returns intent/context to the host; it never dispatches a capability. */
export function RecommendationList({ items, preferences, workspacePath, onChoose }: {
  items: readonly Recommendation[];
  preferences: RecommendationPreferencesStore;
  workspacePath?: string;
  onChoose: (choice: RecommendationChoice) => void;
}) {
  const [snapshot, setSnapshot] = useState(() => preferences.getSnapshot());
  const [showHidden, setShowHidden] = useState(false);
  const records = validateRecommendations(items).filter(item => showHidden || !snapshot.hidden.includes(item.id));
  records.sort((left, right) => {
    const leftPin = snapshot.pinned.indexOf(left.id);
    const rightPin = snapshot.pinned.indexOf(right.id);
    if (leftPin >= 0 || rightPin >= 0) {
      if (leftPin < 0) return 1;
      if (rightPin < 0) return -1;
      if (leftPin !== rightPin) return leftPin - rightPin;
    }
    return left.title.localeCompare(right.title);
  });
  const refresh = () => setSnapshot(preferences.getSnapshot());
  return <section aria-label="推荐" className="grid gap-2">
    <header className="flex items-center justify-between">
      <h2 className="m-0 text-[13px] font-semibold text-fg">推荐</h2>
      <button type="button" aria-pressed={showHidden} onClick={() => setShowHidden(value => !value)}
        className="rounded-md px-2 py-1 text-[11px] text-fg-3 hover:bg-hover">{showHidden ? '隐藏已收起' : '查看已隐藏'}</button>
    </header>
    {records.length === 0 && <p className="m-0 rounded-lg border border-dashed border-line p-3 text-[12px] text-fg-3">{showHidden ? '暂无推荐' : '没有可显示的推荐'}</p>}
    <ul className="m-0 grid list-none gap-2 p-0">
      {records.map(item => {
        const pinned = snapshot.pinned.includes(item.id);
        const hidden = snapshot.hidden.includes(item.id);
        return <li key={item.id} className="rounded-xl border border-line bg-panel p-3" data-recommendation-id={item.id}>
          <div className="flex items-start gap-2">
            <div className="min-w-0 flex-1">
              <h3 className="m-0 text-[12.5px] font-medium text-fg">{item.title}{pinned && <span className="ml-1 text-[10px] text-brand">已固定</span>}</h3>
              {item.description && <p className="mb-0 mt-1 text-[11.5px] text-fg-2">{item.description}</p>}
            </div>
            <span className="text-[10px] text-fg-3">{item.capabilityId}</span>
          </div>
          {!hidden && <button type="button" className="mt-2 rounded-lg bg-brand-soft px-2.5 py-1.5 text-[11.5px] text-brand hover:opacity-80"
            onClick={() => onChoose({ recommendationId: item.id, capabilityId: item.capabilityId, prompt: item.prompt,
              context: item.context ?? {}, ...(workspacePath ? { workspacePath } : {}) })}>用于新会话</button>}
          <div className="mt-2 flex gap-3">
            <button type="button" aria-pressed={pinned} onClick={() => { preferences.togglePinned(item.id); refresh(); }}
              className="text-[10.5px] text-fg-3 hover:text-fg">{pinned ? '取消固定' : '固定'}</button>
            <button type="button" onClick={() => { preferences.setHidden(item.id, !hidden); refresh(); }}
              className="text-[10.5px] text-fg-3 hover:text-fg">{hidden ? '恢复显示' : '隐藏'}</button>
          </div>
        </li>;
      })}
    </ul>
  </section>;
}

import { t } from '../../services/i18n';
import { useEffect, useRef, useState } from 'react';
import {
  RecommendationPreferencesStore,
  validateRecommendations,
  type Recommendation,
  type RecommendationChoice,
} from './model.js';

/**
 * Lightweight recommender surface.
 *
 * Choosing only returns intent/context to the host; it never dispatches a
 * capability or edits the composer itself. Selection is controlled by
 * `selectedId`, preferences are observed through the store subscription, and the
 * subscription plus any in-flight host promise are released on unmount.
 */
export function RecommendationList({ items, preferences, workspacePath, onChoose, selectedId, loading = false, disabled = false, emptyMessage }: {
  items: readonly Recommendation[];
  preferences: RecommendationPreferencesStore;
  workspacePath?: string;
  onChoose: (choice: RecommendationChoice) => void | Promise<void>;
  /** Controlled selection highlight; the component never changes it itself. */
  selectedId?: string | null;
  loading?: boolean;
  disabled?: boolean;
  emptyMessage?: string;
}) {
  const [snapshot, setSnapshot] = useState(() => preferences.getSnapshot());
  const [showHidden, setShowHidden] = useState(false);
  const [busyId, setBusyId] = useState<string>();
  const [error, setError] = useState('');
  const pending = useRef<string | null>(null);
  const generation = useRef(0);

  useEffect(() => {
    setSnapshot(preferences.getSnapshot());
    return preferences.subscribe(() => { setSnapshot(preferences.getSnapshot()); });
  }, [preferences]);

  useEffect(() => () => { generation.current += 1; }, []);

  const valid = validateRecommendations(items);
  const records = valid.filter(item => showHidden || !snapshot.hidden.includes(item.id));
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
  const validCount = valid.length;

  const choose = (item: Recommendation): void => {
    if (disabled || busyId !== undefined || pending.current !== null) return;
    setError('');
    const choice: RecommendationChoice = {
      recommendationId: item.id,
      capabilityId: item.capabilityId,
      prompt: item.prompt,
      context: item.context ?? {},
      ...(workspacePath ? { workspacePath } : {}),
    };
    let result: void | Promise<void>;
    try {
      result = onChoose(choice);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t("推荐操作未能提交。"));
      return;
    }
    if (result === undefined) return;
    const run = generation.current;
    pending.current = item.id;
    setBusyId(item.id);
    void Promise.resolve(result).catch((cause: unknown) => {
      if (run !== generation.current) return;
      setError(cause instanceof Error ? cause.message : t("推荐操作未能提交。"));
    }).finally(() => {
      if (pending.current !== item.id) return;
      pending.current = null;
      if (run === generation.current) setBusyId(undefined);
    });
  };

  return <section aria-label={t("推荐")} className="grid gap-2">
    <header className="flex items-center justify-between">
      <h2 className="m-0 text-[13px] font-semibold text-fg">{t(`推荐`)}</h2>
      <button type="button" aria-pressed={showHidden} onClick={() => setShowHidden(value => !value)}
        className="rounded-md px-2 py-1 text-[11px] text-fg-3 hover:bg-hover">{showHidden ? t("隐藏已收起") : t("查看已隐藏")}</button>
    </header>
    {error && <p role="alert" className="m-0 rounded-lg border border-danger-soft bg-danger-soft p-2 text-[12px] text-danger">{error}</p>}
    {records.length === 0 && <p role="status" className="m-0 rounded-lg border border-dashed border-line p-3 text-[12px] text-fg-3">
      {loading ? t("正在加载推荐…") : validCount === 0 ? (emptyMessage ?? t("暂无可用推荐")) : t("没有可显示的推荐")}
    </p>}
    <ul className="m-0 grid list-none gap-2 p-0">
      {records.map(item => {
        const pinned = snapshot.pinned.includes(item.id);
        const hidden = snapshot.hidden.includes(item.id);
        const selected = selectedId === item.id;
        const busy = busyId === item.id;
        return <li key={item.id} className={`rounded-xl border bg-panel p-3 ${selected ? 'border-brand' : 'border-line'}`}
          data-recommendation-id={item.id} data-selected={selected ? 'true' : undefined} aria-current={selected ? 'true' : undefined}>
          <div className="flex items-start gap-2">
            <div className="min-w-0 flex-1">
              <h3 className="m-0 text-[12.5px] font-medium text-fg">{item.title}{pinned && <span className="ml-1 text-[10px] text-brand">{t(`已固定`)}</span>}</h3>
              {item.description && <p className="mb-0 mt-1 text-[11.5px] text-fg-2">{item.description}</p>}
            </div>
            <span className="text-[10px] text-fg-3">{item.capabilityId}</span>
          </div>
          {!hidden && <button type="button" disabled={disabled || busyId !== undefined} aria-busy={busy || undefined}
            className="mt-2 rounded-lg bg-brand-soft px-2.5 py-1.5 text-[11.5px] text-brand hover:opacity-80 disabled:cursor-not-allowed disabled:opacity-50"
            onClick={() => choose(item)}>{busy ? t("正在打开…") : t("用于新会话")}</button>}
          <div className="mt-2 flex gap-3">
            <button type="button" aria-pressed={pinned} onClick={() => { preferences.togglePinned(item.id); }}
              className="text-[10.5px] text-fg-3 hover:text-fg">{pinned ? t("取消固定") : t("固定")}</button>
            <button type="button" onClick={() => { preferences.setHidden(item.id, !hidden); }}
              className="text-[10.5px] text-fg-3 hover:text-fg">{hidden ? t("恢复显示") : t("隐藏")}</button>
          </div>
        </li>;
      })}
    </ul>
  </section>;
}
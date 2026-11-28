import { t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { ArrowUpCircle, LoaderCircle, RefreshCw, Sparkles } from 'lucide-react';
import { fetchUpdates, updateAllSkills, updateSkill, type SkillUpdate } from '../../services/skillsMarketApi';
import { Button } from '../../ui/Button';

/** 更新列表是纯展示，方便测试与复用；数据获取放在默认导出的 UpdatesTab 里。 */
export function UpdatesList({ updates, busyName, updatingAll, onUpdate, onUpdateAll, onRefresh, loading, error }: {
  updates: SkillUpdate[];
  busyName: string;
  updatingAll: boolean;
  onUpdate: (name: string) => void;
  onUpdateAll: () => void;
  onRefresh: () => void;
  loading: boolean;
  error: string;
}) {
  return <section aria-label={t("技能更新")}>
    <div className="mb-3 flex flex-wrap items-center gap-2">
      <span className="min-w-0 flex-1 text-[13px] tabular-nums text-fg-2">
        {loading ? t("正在检查更新…") : updates.length ? t(`有 ${updates.length} 个技能可以更新。`) : t("所有技能都是最新的，暂时没有要更新的。")}
      </span>
      {updates.length > 1 && <Button variant="primary" disabled={updatingAll || loading} onClick={onUpdateAll}>
        {updatingAll ? <LoaderCircle className="animate-spin" /> : <ArrowUpCircle />}{updatingAll ? t("正在全部更新…") : t("全部更新")}
      </Button>}
      <Button variant="ghost" disabled={loading} onClick={onRefresh}><RefreshCw />{t("重新检查")}</Button>
    </div>
    {error && <div role="alert" className="error-note"><span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{error}</span><Button variant="ghost" size="sm" onClick={onRefresh}>{t(`重试`)}</Button></div>}
    {loading && <div role="status" className="rounded-xl bg-sunken p-4 text-[12.5px] text-fg-3">{t(`正在向技能市场询问每个技能的最新版本…`)}</div>}
    {!loading && !updates.length && !error && <div className="rounded-xl bg-sunken p-4 text-[12.5px] leading-relaxed text-fg-3" role="status">
      {t("一切正常。等你安装的技能发布了新版本，这里会列出来，你可以逐个更新，也可以一键全部更新。")}
    </div>}
    {!loading && !!updates.length && <div className="overflow-hidden rounded-2xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]">
      {updates.map((item) => <article key={`${item.source}:${item.name}`} className="px-4 py-3 transition-[background-color] duration-150 ease-[var(--ease-out)] hover:bg-hover [&+&]:shadow-[inset_0_1px_0_var(--line)]">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="min-w-0 flex-1 truncate text-[13.5px] font-medium text-fg" title={item.name}>{item.name}</span>
          <span className="text-[12px] tabular-nums text-fg-3">{item.current_version} → <b className="font-medium text-fg">{item.latest_version}</b></span>
          <Button variant="secondary" size="sm" disabled={Boolean(busyName) || updatingAll} onClick={() => onUpdate(item.name)}>
            {busyName === item.name ? <LoaderCircle size={13} className="animate-spin" /> : <ArrowUpCircle size={13} />}{busyName === item.name ? t("更新中…") : t("更新")}
          </Button>
        </div>
        <p className="m-0 mt-1 min-w-0 truncate text-[12px] text-fg-3" title={item.source}>{t(`来源 ${item.source}`)}</p>
        {item.changes && <p className="m-0 mt-1.5 line-clamp-3 text-[12.5px] leading-relaxed text-fg-2"><Sparkles size={12} className="mr-1 inline text-brand" />{item.changes}</p>}
      </article>)}
    </div>}
  </section>;
}

/** 「更新」标签页：自查 GET /api/skills/updates，逐个或一键更新，失败给中文提示并可重试。 */
export default function UpdatesTab({ apiBaseUrl, onDone }: {
  apiBaseUrl: string;
  onDone?: (message: string) => void;
}) {
  const [updates, setUpdates] = useState<SkillUpdate[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [busyName, setBusyName] = useState('');
  const [updatingAll, setUpdatingAll] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      setUpdates(await fetchUpdates(apiBaseUrl));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t("暂时查不到更新，请稍后重试。"));
      setUpdates([]);
    } finally { setLoading(false); }
  }, [apiBaseUrl]);

  useEffect(() => { void load(); }, [load]);

  const updateOne = async (name: string) => {
    setBusyName(name);
    setError('');
    try {
      await updateSkill(apiBaseUrl, name);
      onDone?.(`${name} 已更新到最新版本`);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t(`${name} 更新失败，请稍后再试。`));
    } finally { setBusyName(''); }
  };

  const updateEverything = async () => {
    setUpdatingAll(true);
    setError('');
    try {
      await updateAllSkills(apiBaseUrl);
      onDone?.('全部更新完成');
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t("全部更新没有完成，请稍后再试。"));
    } finally { setUpdatingAll(false); }
  };

  return <UpdatesList updates={updates} busyName={busyName} updatingAll={updatingAll}
    onUpdate={(name) => void updateOne(name)} onUpdateAll={() => void updateEverything()}
    onRefresh={() => void load()} loading={loading} error={error} />;
}
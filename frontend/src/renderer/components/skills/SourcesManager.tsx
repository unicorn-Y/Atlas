import { t } from '../../services/i18n';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ChevronRight, Globe, LoaderCircle, Plus, RefreshCw, Trash2, X } from 'lucide-react';
import { addMarketSource, listMarketSources, removeMarketSource, SOURCE_KIND_LABEL, type MarketSourceKind, type MarketTap } from '../../services/skillsMarketApi';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';

const KIND_OPTIONS: Array<{ id: MarketSourceKind; needsUrl: boolean }> = [
  { id: 'official', needsUrl: false },
  { id: 'skillssh', needsUrl: false },
  { id: 'clawhub', needsUrl: false },
  { id: 'github', needsUrl: true },
  { id: 'custom', needsUrl: true },
];

/** 技能来源（taps）管理：折叠面板，列出/添加/删除来源，出错不阻塞其他标签页。 */
export default function SourcesManager({ apiBaseUrl, onTapsChange }: {
  apiBaseUrl: string;
  onTapsChange?: (taps: MarketTap[]) => void;
}) {
  const [taps, setTaps] = useState<MarketTap[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [open, setOpen] = useState(false);
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState(false);
  const [armed, setArmed] = useState('');
  const [form, setForm] = useState<{ kind: MarketSourceKind; url: string; proxy: string }>({ kind: 'skillssh', url: '', proxy: '' });

  // onTapsChange 只用来回传最新列表，不作为重新加载的依据。
  const tapsRef = useRef(onTapsChange);
  tapsRef.current = onTapsChange;
  const load = async () => {
    setLoading(true);
    setError('');
    try {
      const next = await listMarketSources(apiBaseUrl);
      setTaps(next);
      tapsRef.current?.(next);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t("技能来源暂时读不到，添加技能不受影响。"));
    } finally { setLoading(false); }
  };

  useEffect(() => { void load(); }, [apiBaseUrl]);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const needsUrl = KIND_OPTIONS.find((item) => item.id === form.kind)?.needsUrl;
    if (needsUrl && !form.url.trim()) { setError(t("这类来源需要填写地址，例如 GitHub 仓库或索引 URL。")); return; }
    setBusy(true);
    setError('');
    try {
      const next = await addMarketSource(apiBaseUrl, {
        kind: form.kind,
        ...(form.url.trim() ? { url: form.url.trim() } : {}),
        ...(form.proxy.trim() ? { proxy: form.proxy.trim() } : {}),
      });
      setTaps(next);
      tapsRef.current?.(next);
      setForm({ kind: 'skillssh', url: '', proxy: '' });
      setAdding(false);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t("来源没有添加成功，请检查地址后重试。"));
    } finally { setBusy(false); }
  };

  const remove = async (id: string) => {
    setBusy(true);
    setError('');
    try {
      const next = await removeMarketSource(apiBaseUrl, id);
      setTaps(next);
      tapsRef.current?.(next);
      setArmed('');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t("来源没有删除成功，请稍后再试。"));
    } finally { setBusy(false); }
  };

  return <section aria-label={t("技能来源管理")} className="min-w-0 rounded-2xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]">
    <button type="button" aria-expanded={open} onClick={() => setOpen((value) => !value)}
      className="flex w-full items-center gap-1.5 rounded-2xl px-4 py-3 text-left text-[13px] text-fg-2 transition-[background-color,color] duration-150 ease-[var(--ease-out)] hover:bg-hover hover:text-fg">
      <ChevronRight size={14} className={cn('shrink-0 transition-transform duration-150 ease-[var(--ease-out)]', open && 'rotate-90')} />
      <Globe size={14} className="shrink-0" />{t("技能来源（")}<span className="tabular-nums">{taps.length}</span>）
      <span className="ml-auto hidden text-[11.5px] text-fg-3 sm:inline">{t(`市场从这些来源搜索技能`)}</span>
    </button>
    {open && <div className="border-t border-line p-3.5 pt-3">
      {loading && <p role="status" className="m-0 flex items-center gap-2 text-[12.5px] text-fg-3"><LoaderCircle size={14} className="animate-spin" />{t("正在读取来源…")}</p>}
      {error && <div role="alert" className="error-note"><span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{error}</span><Button variant="ghost" size="sm" onClick={() => void load()} disabled={loading}>{t(`重试`)}</Button><Button variant="ghost" size="icon" aria-label={t("关闭错误提示")} onClick={() => setError('')}><X size={15} /></Button></div>}
      <ul className="m-0 list-none rounded-xl bg-sunken p-1">
        {taps.map((tap) => <li key={tap.id} className="flex items-center gap-2 rounded-lg px-2 py-1.5 transition-[background-color] duration-150 ease-[var(--ease-out)] hover:bg-hover">
          <span className="shrink-0 rounded-md bg-card px-1.5 py-0.5 text-[11.5px] text-fg-2">{SOURCE_KIND_LABEL[tap.kind]}</span>
          <span className="min-w-0 flex-1 truncate text-[12.5px] text-fg-2" title={`${tap.id}${tap.url ? ` · ${tap.url}` : ''}${tap.proxy ? ` · 代理 ${tap.proxy}` : ''}`}>{tap.id}{tap.url ? ` · ${tap.url}` : ''}{tap.proxy ? t(` · 代理 ${tap.proxy}`) : ''}</span>
          <Button variant="ghost" size="sm" className={cn('px-2', armed === tap.id ? 'text-danger' : 'opacity-60 hover:opacity-100')}
            disabled={busy} onClick={() => { if (armed === tap.id) void remove(tap.id); else setArmed(tap.id); }}>
            <Trash2 size={13} />{armed === tap.id ? t("再点一次删除") : t("删除")}
          </Button>
        </li>)}
        {!loading && !taps.length && <li className="px-2 py-1.5 text-[12.5px] text-fg-3">{t(`还没有配置来源，默认只有官方市场。`)}</li>}
      </ul>
      {adding ? <form className="form mt-3" onSubmit={(event) => void submit(event)}>
        <div className="two">
          <label>{t("类型")}<select aria-label={t("来源类型")} value={form.kind} onChange={(event) => setForm({ ...form, kind: event.target.value as MarketSourceKind })}>
            {KIND_OPTIONS.map((item) => <option key={item.id} value={item.id}>{SOURCE_KIND_LABEL[item.id]}</option>)}
          </select></label>
          <label>{t("地址（可选，GitHub/自定义需要）")}<input aria-label={t("来源地址")} value={form.url} onChange={(event) => setForm({ ...form, url: event.target.value })} placeholder="https://…" /></label>
        </div>
        <label>{t("代理（可选）")}<input aria-label={t("代理地址")} value={form.proxy} onChange={(event) => setForm({ ...form, proxy: event.target.value })} placeholder="http://127.0.0.1:7890" /></label>
        <div className="foot">
          <Button variant="ghost" disabled={busy} onClick={() => setAdding(false)}>{t(`取消`)}</Button>
          <Button type="submit" variant="primary" disabled={busy}>{busy ? <LoaderCircle className="animate-spin" /> : <Plus />}{busy ? t("正在添加…") : t("添加来源")}</Button>
        </div>
      </form> : <div className="mt-3 flex flex-wrap gap-2">
        <Button variant="secondary" disabled={busy} onClick={() => setAdding(true)}><Plus />{t("添加来源")}</Button>
        <Button variant="ghost" disabled={loading} onClick={() => void load()}><RefreshCw />{t("刷新")}</Button>
      </div>}
    </div>}
  </section>;
}
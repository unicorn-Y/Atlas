import { t } from '../../services/i18n';
import { useState, type FormEvent } from 'react';
import { LoaderCircle, Plus, RadioTower, Trash2 } from 'lucide-react';
import { EVOLUTION_KIND_LABEL, type EvolutionSource, type EvolutionSourceKind } from '../../services/evolutionApi';
import { Button } from '../../ui/Button';

const KIND_OPTIONS: EvolutionSourceKind[] = ['commit', 'tag', 'release'];

/** 上游监视来源：owner/name 仓库清单，可添加（commit/tag/release）与两段式删除。 */
export default function SourceList({ sources, busy, onAdd, onRemove }: {
  sources: EvolutionSource[];
  busy: boolean;
  onAdd: (source: { repo: string; kind: EvolutionSourceKind }) => void;
  onRemove: (id: string) => void;
}) {
  const [adding, setAdding] = useState(false);
  const [repo, setRepo] = useState('');
  const [kind, setKind] = useState<EvolutionSourceKind>('commit');
  const [armed, setArmed] = useState('');
  const [formError, setFormError] = useState('');

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const trimmed = repo.trim();
    if (!/^[\w.-]+\/[\w.-]+$/.test(trimmed)) {
      setFormError('仓库格式应为 owner/name，例如 openai/codex');
      return;
    }
    setFormError('');
    onAdd({ repo: trimmed, kind });
    setRepo('');
    setAdding(false);
  };

  return <div>
    <ul className="m-0 list-none rounded-xl p-0">
      {sources.map((source) => <li key={source.id} className="flex min-w-0 items-center gap-2 rounded-lg px-2 py-2 transition-[background-color] duration-150 ease-[var(--ease-out)] hover:bg-hover [&+&]:shadow-[inset_0_1px_0_var(--line)]">
        <span className="shrink-0 rounded-md bg-sunken px-1.5 py-0.5 text-[11.5px] text-fg-2">
          {EVOLUTION_KIND_LABEL[source.kind as EvolutionSourceKind] ?? source.kind}
        </span>
        <span className="min-w-0 flex-1 truncate text-[12.5px] text-fg-2" title={t(`${source.repo}${source.ref && source.ref !== 'main' ? ` · ${source.ref}` : ''}${source.last_checked ? ` · 上次检查 ${source.last_checked.replace('T', ' ')}` : ' · 还没检查过'} · 缓存 ${source.cached_entries} 条`)}>
          <span className="text-fg">{source.repo}</span>
          {source.ref && source.ref !== 'main' ? ` · ${source.ref}` : ''}
          {source.last_checked ? t(` · 上次检查 ${source.last_checked.replace('T', ' ')}`) : t(" · 还没检查过")}
          {t(` · 缓存 ${source.cached_entries} 条`)}
        </span>
        <Button variant="ghost" size="sm" className={`shrink-0 px-2 ${armed === source.id ? 'text-danger' : 'opacity-60 hover:opacity-100'}`}
          aria-label={t(`删除来源 ${source.repo}`)} disabled={busy}
          onClick={() => { if (armed === source.id) { onRemove(source.id); setArmed(''); } else setArmed(source.id); }}>
          <Trash2 size={13} />{armed === source.id ? t("再点一次删除") : t("删除")}
        </Button>
      </li>)}
      {!sources.length && <li className="px-2 py-2 text-[12.5px] leading-relaxed text-fg-3">
        {t("还没有监视来源。添加上游仓库（owner/name）后，点「立即检查」拉取它的新动态。")}
      </li>}
    </ul>
    {formError && <div role="alert" className="error-note"><span className="min-w-0 flex-1">{formError}</span></div>}
    {adding ? <form className="form mt-3 max-w-[560px]" onSubmit={submit}>
      <div className="two">
        <label>{t("仓库（owner/name）")}<input aria-label={t("上游仓库")} value={repo} onChange={(event) => setRepo(event.target.value)}
          placeholder={t("例如 anthropics/claude-code")} /></label>
        <label>{t("关注方式")}<select aria-label={t("关注方式")} value={kind} onChange={(event) => setKind(event.target.value as EvolutionSourceKind)}>
          {KIND_OPTIONS.map((item) => <option key={item} value={item}>{EVOLUTION_KIND_LABEL[item]}</option>)}
        </select></label>
      </div>
      <div className="foot">
        <Button variant="ghost" disabled={busy} onClick={() => setAdding(false)}>{t(`取消`)}</Button>
        <Button type="submit" variant="secondary" disabled={busy}>
          {busy ? <LoaderCircle className="animate-spin" /> : <Plus />}{busy ? t("正在添加…") : t("添加来源")}
        </Button>
      </div>
    </form> : <div className="mt-3">
      <Button variant="secondary" disabled={busy} onClick={() => setAdding(true)}>
        <RadioTower />{t("添加上游来源")}
      </Button>
    </div>}
  </div>;
}
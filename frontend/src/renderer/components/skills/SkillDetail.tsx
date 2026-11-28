import { localizeTable, t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { BookOpen, FileText, LoaderCircle, RefreshCw, User, X } from 'lucide-react';
import { getMarketSkill, type MarketSearchHit, type MarketSkillDetail } from '../../services/skillsMarketApi';
import { Button } from '../../ui/Button';
import InstallButton from './InstallButton';

const KINDS = localizeTable([
  { id: 'user' as const, label: t("用户目录"), hint: t("所有项目都能用") },
  { id: 'project' as const, label: t("当前项目"), hint: t("只在这个项目里生效") },
]);

/** 市场技能详情：元信息 + SKILL.md 预览 + 文件清单（放不下的收进 <details>）+ 安装。 */
export default function SkillDetail({ apiBaseUrl, hit, onClose, onInstalled }: {
  apiBaseUrl: string;
  hit: MarketSearchHit;
  onClose: () => void;
  onInstalled?: () => void;
}) {
  const [detail, setDetail] = useState<MarketSkillDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [scope, setScope] = useState<'user' | 'project'>('user');

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      setDetail(await getMarketSkill(apiBaseUrl, hit.source, hit.id));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t("技能详情读取失败，请稍后重试。"));
      setDetail(null);
    } finally { setLoading(false); }
  }, [apiBaseUrl, hit.source, hit.id]);

  useEffect(() => { setDetail(null); void load(); }, [load]);

  return <aside aria-label={t("技能详情")} className="flex min-h-0 min-w-0 flex-col gap-3 rounded-2xl bg-card p-4 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)] lg:sticky lg:top-0">
    <div className="flex items-start gap-2">
      <div className="min-w-0 flex-1">
        <h2 className="m-0 truncate text-[16px] font-semibold text-heading" title={hit.name}>{hit.name}</h2>
        <p className="m-0 mt-0.5 truncate text-[12px] text-fg-3" title={`${hit.source} · ${hit.id}`}>{t(`来源 ${hit.source} · ${hit.id}`)}</p>
      </div>
      <Button variant="ghost" size="icon" aria-label={t("关闭详情")} onClick={onClose}><X size={15} /></Button>
    </div>

    {loading && <p role="status" className="m-0 flex items-center gap-2 text-[12.5px] text-fg-3"><LoaderCircle size={14} className="animate-spin" />{t("正在读取技能详情…")}</p>}
    {error && <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger">
      <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{error}</span>
      <Button variant="ghost" size="sm" onClick={() => void load()}><RefreshCw size={14} />{t("重试")}</Button>
    </div>}

    {detail && <>
      <p className="m-0 text-[13px] leading-relaxed text-fg-2">{detail.description || t("作者没有写介绍。")}</p>
      <dl className="m-0 grid grid-cols-2 gap-2 rounded-xl bg-sunken p-3 text-[12.5px]">
        <div className="min-w-0"><dt className="text-fg-3">{t(`版本`)}</dt><dd className="m-0 truncate text-fg" title={detail.version}>{detail.version}</dd></div>
        <div className="min-w-0"><dt className="text-fg-3">{t(`作者`)}</dt><dd className="m-0 flex items-center gap-1 truncate text-fg" title={detail.author ?? '未知'}>{detail.author ? <><User size={12} className="shrink-0" />{detail.author}</> : t("未知")}</dd></div>
        <div className="min-w-0"><dt className="text-fg-3">{t(`文件数`)}</dt><dd className="m-0 tabular-nums text-fg">{detail.files.length}</dd></div>
        <div className="min-w-0"><dt className="text-fg-3">SKILL.md</dt><dd className="m-0 text-fg">{detail.skill_md ? t("有说明文档") : t("没有")}</dd></div>
      </dl>

      <fieldset className="m-0 border-0 p-0" aria-label={t("安装位置")}>
        <legend className="mb-1 p-0 text-[12px] text-fg-3">{t(`装到哪里`)}</legend>
        <div className="seg">
          {KINDS.map((item) => <button key={item.id} type="button" aria-pressed={scope === item.id}
            title={item.hint} onClick={() => setScope(item.id)}>{item.label}</button>)}
        </div>
      </fieldset>

      <div className="flex items-center gap-2">
        <InstallButton apiBaseUrl={apiBaseUrl} source={hit.source} id={hit.id} scope={scope} onInstalled={() => onInstalled?.()} />
      </div>

      {detail.skill_md && <details open className="min-h-0">
        <summary className="flex cursor-pointer select-none items-center gap-1.5 text-[12.5px] text-fg-2 transition-[color] duration-150 ease-[var(--ease-out)] hover:text-fg"><BookOpen size={14} />{t("SKILL.md 预览")}</summary>
        <pre className="mt-2 max-h-[280px] overflow-auto scroll-contain whitespace-pre-wrap break-words rounded-lg bg-code p-3 font-mono text-[11.5px] leading-[1.6] text-fg-2">{detail.skill_md}</pre>
      </details>}
      {detail.files.length > 0 && <details>
        <summary className="flex cursor-pointer select-none items-center gap-1.5 text-[12.5px] text-fg-2 transition-[color] duration-150 ease-[var(--ease-out)] hover:text-fg"><FileText size={14} />{t("文件清单（")}{detail.files.length}）</summary>
        <ul className="m-0 mt-2 max-h-[180px] list-none overflow-auto scroll-contain p-0">
          {detail.files.map((file) => <li key={file.path} className="truncate rounded-md px-2 py-1 font-mono text-[11.5px] text-fg-3 transition-[background-color,color] duration-150 ease-[var(--ease-out)] hover:bg-hover hover:text-fg-2" title={file.path}>{file.path}</li>)}
        </ul>
      </details>}
    </>}
  </aside>;
}
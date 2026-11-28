import { localizeTable, t } from '../../services/i18n';
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { Download, FileCode2, LoaderCircle, Package, RefreshCw, Search, X } from 'lucide-react';
import { Button } from '../../ui/Button';
import { Dialog } from '../../ui/Dialog';
import { cn } from '../../ui/cn';
import { field } from '../agents/shared';
import type { RegistryAgent, WorkbenchAgent, WorkbenchApi } from '../../services/workbenchApi';
import { ManifestForm, draftOf, manifestOf, type ManifestDraft } from './AgentSettings';

type Tab = 'registry' | 'custom' | 'template';
const INSTALL_LABEL = localizeTable({ npx: 'npm 包', uvx: 'Python 包', binary: '下载程序' } as const);

/** 添加挂件：从 ACP 注册表挑、填自定义命令、或从模板写自己的 agent。 */
export default function AddAgentDialog({ api, open, onOpenChange, onAdded, onToast }: {
  api: WorkbenchApi; open: boolean; onOpenChange: (open: boolean) => void;
  onAdded: (agent: WorkbenchAgent) => void; onToast: (text: string) => void;
}) {
  const [tab, setTab] = useState<Tab>('registry');
  const [registry, setRegistry] = useState<RegistryAgent[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [actionError, setActionError] = useState('');
  const [query, setQuery] = useState('');
  const [installing, setInstalling] = useState('');
  const [draft, setDraft] = useState<ManifestDraft>(draftOf());
  const [templateName, setTemplateName] = useState('');
  const [busy, setBusy] = useState(false);

  const load = (refresh = false) => {
    setLoading(true); setError('');
    api.registry(refresh).then((data) => setRegistry(data.agents)).catch((cause: Error) => setError(cause.message)).finally(() => setLoading(false));
  };
  useEffect(() => { if (open && tab === 'registry' && !registry.length) load(); }, [open, tab]);
  useEffect(() => {
    if (!open) return;
    setTab('registry');
    setDraft(draftOf());
    setTemplateName('');
    setQuery('');
    setActionError('');
  }, [open]);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return registry.filter((item) => !q || `${item.name} ${item.id} ${item.description}`.toLowerCase().includes(q))
      .sort((a, b) => Number(!a.install) - Number(!b.install));
  }, [registry, query]);

  const install = async (item: RegistryAgent) => {
    if (installing || busy) return;
    setActionError('');
    setInstalling(item.id);
    try { const agent = await api.install(item.id); onAdded(agent); onToast(t(`已装上「${agent.name}」`)); onOpenChange(false); }
    catch (cause) { setActionError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setInstalling(''); }
  };
  const canSubmit = tab === 'template' ? Boolean(templateName.trim()) : Boolean(draft.name.trim() && draft.command.trim());
  const saving = busy || Boolean(installing);
  const create = async (event: FormEvent) => {
    event.preventDefault();
    if (saving || tab === 'registry' || !canSubmit) return;
    setActionError('');
    setBusy(true);
    try {
      const agent = tab === 'template' ? await api.createTemplate(templateName.trim()) : await api.create(manifestOf(draft));
      onAdded(agent); onToast(t(`已添加「${agent.name}」`)); onOpenChange(false);
    } catch (cause) { setActionError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setBusy(false); }
  };

  return <Dialog open={open} onOpenChange={(value) => { if (!saving) onOpenChange(value); }} label={t("添加挂件")} className="w-[min(720px,94vw)]">
    <form className="flex max-h-[min(680px,calc(100dvh-32px))] flex-col bg-overlay" onSubmit={(event) => void create(event)}>
      <header className="flex items-start gap-2 px-5 py-4">
        <div className="min-w-0 flex-1"><h2 className="m-0 text-[19px] font-semibold text-heading">{t(`添加挂件`)}</h2>
          <p className="mb-0 mt-1 text-[12.5px] text-fg-2">{t(`选择如何接入一个独立运行的 Agent。`)}</p>
        </div>
        <Button size="icon-sm" variant="ghost" aria-label={t("关闭")} disabled={saving} onClick={() => onOpenChange(false)}><X /></Button>
      </header>
      <div className="flex items-center gap-1 overflow-x-auto scroll-contain px-5 pb-3 shadow-[inset_0_-1px_0_var(--line)]">
        <div className="seg" role="group" aria-label={t("添加方式")}>
          {([['registry', '从 ACP 注册表', Package], ['custom', '自定义命令', FileCode2], ['template', '自己写一个', FileCode2]] as const).map(([value, label, Icon]) =>
            <button key={value} type="button" aria-pressed={tab === value} disabled={saving} onClick={() => { setTab(value); setActionError(''); }} className="whitespace-nowrap"><Icon size={14} />{label}</button>)}
        </div>
      </div>
      <div className="min-h-0 flex-1 overflow-auto scroll-contain px-5 py-4">
        {tab === 'registry' && <>
          <div className="mb-3 flex items-center gap-2">
            <div className={cn(field, 'flex flex-1 items-center gap-2 focus-within:shadow-[inset_0_0_0_1px_var(--brand)]')}>
              <Search size={14} className="shrink-0 text-fg-3" />
              <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("搜索 agent")} aria-label={t("搜索注册表 agent")}
                className="h-full min-w-0 flex-1 bg-transparent px-0 text-[13px] text-fg outline-none placeholder:text-fg-2" />
            </div>
            <Button size="sm" variant="ghost" onClick={() => load(true)} disabled={loading}><RefreshCw className={loading ? 'animate-spin' : undefined} />{t("刷新")}</Button>
          </div>
          {error && <p role="alert" className="m-0 mb-3 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger [overflow-wrap:anywhere]">{error}</p>}
          {loading && !registry.length && <p className="m-0 flex items-center gap-2 text-[13px] text-fg-3"><LoaderCircle size={14} className="animate-spin" />{t("正在读注册表…")}</p>}
          {!loading && !error && !shown.length && <p role="status" className="m-0 rounded-xl bg-sunken p-4 text-[12.5px] text-fg-2">
            {query ? t("没有匹配的挂件。可清空搜索或换个关键词。") : t("注册表没有返回挂件。可以刷新或使用自定义命令。")}
          </p>}
          <div className="grid gap-2 sm:grid-cols-2">{shown.map((item) =>
            <div key={item.id} className={cn('flex gap-3 rounded-xl bg-sunken p-3 shadow-[inset_0_0_0_1px_var(--line)]', !item.install && 'opacity-50')}>
              {item.icon ? <img src={item.icon} alt="" className="size-8 shrink-0 rounded-lg bg-raised p-1 ring-1 ring-line" /> : <Package size={28} className="shrink-0 text-fg-3" />}
              <div className="min-w-0 flex-1">
                <p className="m-0 truncate text-[13.5px] font-semibold text-fg" title={`${item.name} ${item.version}`}>{item.name} <span className="font-normal text-fg-3">{item.version}</span></p>
                <p className="m-0 line-clamp-2 text-[12px] leading-[1.55] text-fg-2 [overflow-wrap:anywhere]" title={item.description}>{item.description}</p>
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  {item.install
                    ? <Button size="sm" variant="secondary" disabled={!!installing} onClick={() => void install(item)}>
                        {installing === item.id ? <LoaderCircle className="animate-spin" /> : <Download />}{t("装上")}</Button>
                    : <span className="text-[11.5px] text-fg-3">{t(`这台电脑上没有可用的安装包`)}</span>}
                  {item.install && <span className="text-[11.5px] text-fg-3">{INSTALL_LABEL[item.install]}</span>}
                </div>
              </div>
            </div>)}</div>
          <p className="m-0 mt-4 text-[11.5px] leading-[1.6] text-fg-3">{t(`来自 agentclientprotocol.com 官方注册表。装上时版本就钉死了，之后只有你在挂件设置里点「升级」才会换。同一个 agent 可以装多份，各干各的。`)}</p>
        </>}
        {tab === 'custom' && <ManifestForm draft={draft} onChange={setDraft} disabled={saving} />}
        {tab === 'template' && <div className="grid gap-3 text-[13px] text-fg-2">
          <p className="m-0 leading-[1.6] [overflow-wrap:anywhere]">{t("生成一个最小的 Python ACP agent（几十行），放在它自己的文件夹里。改里面的")} <code className="rounded bg-sunken px-1 py-0.5 font-mono text-[12px] text-fg">handle()</code> {t("就是改它的本事；模型地址和密钥填在它自己的环境变量里，和 Atlas 主体的模型配置互不相干。")}</p>
          <label className="grid gap-1 text-[12.5px]">{t("名字")}<input disabled={saving} value={templateName} onChange={(event) => setTemplateName(event.target.value)} placeholder={t("例如 周报助手")}
            className={cn(field, 'text-[13px]')} /></label>
        </div>}
      </div>
      {(tab !== 'registry' || actionError) && <footer className="grid shrink-0 gap-2 border-t border-line px-5 py-3">
        {actionError && <p role="alert" className="m-0 max-h-20 overflow-auto rounded-lg bg-danger-soft p-2.5 text-[12.5px] text-danger [overflow-wrap:anywhere]">{actionError}</p>}
        {tab !== 'registry' && <div className="flex justify-end gap-2">
          <Button variant="ghost" disabled={saving} onClick={() => onOpenChange(false)}>{t(`取消`)}</Button>
          <Button type="submit" variant="primary" disabled={saving || !canSubmit}>{busy ? t("正在添加…") : t("添加挂件")}</Button>
        </div>}
      </footer>}
    </form>
  </Dialog>;
}
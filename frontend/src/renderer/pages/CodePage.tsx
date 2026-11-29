import { localizeTable, t } from '../services/i18n';
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { ChevronRight, CircleAlert, FolderGit2, LoaderCircle, Plus, RefreshCw, Search, X } from 'lucide-react';
import { api, relativeTime } from '../services/api';
import ProjectSourcesPanel from './ProjectSourcesPanel';
import ProjectModelSettings from './ProjectModelSettings';
import ProjectManagementPanel from '../components/settings/ProjectManagementPanel';
import { ProjectIcon, PROJECT_ICON_OPTIONS } from './ProjectIcon';
import { Button } from '../ui/Button';
import { PageState } from '../ui/PageState';
import { cn } from '../ui/cn';

interface Project { project_id: string; name: string; workspace_path: string; workspace_paths: string[]; repo_url: string; status: string; current_goal: string; current_state: string; color: string; icon: string; updated_at?: string }
interface RecallHit { conversation_title: string; snippet: string; created_at: string }
const STATUS: Record<string, string> = localizeTable({ active: '进行中', paused: '已暂停', archived: '已归档', done: '已完成', completed: '已完成' });
const statusName = (value: string) => STATUS[value] ?? value;
const panel = 'rounded-2xl bg-card p-4 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]';
/** 颜色选择器的默认值取自主题品牌色，避免在代码里写死色值。 */
const themeBrand = () => typeof document === 'undefined' ? '' : getComputedStyle(document.documentElement).getPropertyValue('--brand').trim();
const isPickerColor = (value: string) => /^#[0-9a-f]{6}$/i.test(value);
const pickerColor = (value: string) => {
  const brand = themeBrand();
  return isPickerColor(value) ? value : isPickerColor(brand) ? brand : '#9c6a26';
};
const friendlyError = (text: string) => /failed to fetch/i.test(text)
  ? '后端暂时没有回应，确认 Atlas 后端已启动后再试一次。'
  : text;

export default function CodePage({ apiBaseUrl, connected, onToast }: { apiBaseUrl: string; connected: boolean; onToast: (text: string) => void }) {
  const [projects, setProjects] = useState<Project[]>([]);
  const [selected, setSelected] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [creating, setCreating] = useState(false);
  const [importing, setImporting] = useState(false);
  const [importPath, setImportPath] = useState('');
  const [editingName, setEditingName] = useState(false);
  const [name, setName] = useState('');
  const [color, setColor] = useState('');
  const [icon, setIcon] = useState('folder');
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [form, setForm] = useState({ name: '', workspace_path: '', workspace_paths: [] as string[], current_goal: '' });
  const [rootDraft, setRootDraft] = useState('');
  const [query, setQuery] = useState('');
  const [hits, setHits] = useState<RecallHit[] | null>(null);

  const refresh = useCallback(async () => {
    if (!connected) return;
    setBusy(true);
    try {
      const body = await api<{ projects: Project[] }>(apiBaseUrl, '/api/projects');
      setProjects(body.projects);
      window.dispatchEvent(new Event('atlas:projects-updated'));
      setSelected((current) => current && body.projects.some((item) => item.project_id === current) ? current : body.projects[0]?.project_id ?? '');
      setError('');
    } catch (exc) { setError(t(`读取项目失败：${exc instanceof Error ? exc.message : String(exc)}`)); }
    finally { setBusy(false); }
  }, [apiBaseUrl, connected]);
  useEffect(() => { void refresh(); }, [refresh]);
  useEffect(() => { setConfirmDelete(false); setHits(null); setQuery(''); }, [selected]);
  useEffect(() => {
    const current = projects.find((item) => item.project_id === selected);
    setName(current?.name ?? '');
    setColor(current?.color ?? '');
    setIcon(current?.icon ?? 'folder');
    setRootDraft((current?.workspace_paths ?? []).join('\n'));
    setEditingName(false);
  }, [projects, selected]);

  const create = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    try {
      const created = await api<Partial<Project>>(apiBaseUrl, '/api/projects', { method: 'POST', json: { name: form.name.trim(), workspace_path: form.workspace_path.trim(), workspace_paths: form.workspace_paths, current_goal: form.current_goal.trim() } });
      setForm({ name: '', workspace_path: '', workspace_paths: [], current_goal: '' });
      setCreating(false);
      if (created.project_id) setSelected(created.project_id);
      onToast(t("已创建项目"));
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
    await refresh();
  };
  const remove = async (id: string, memoryAction: 'delete' | 'global' | 'archive') => {
    setBusy(true);
    try { await api(apiBaseUrl, `/api/projects/${encodeURIComponent(id)}?memory_action=${memoryAction}`, { method: 'DELETE' }); onToast(t("已删除项目")); }
    catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
    await refresh();
  };
  const update = async (id: string, values: Record<string, string>, message: string) => {
    setBusy(true);
    try {
      await api(apiBaseUrl, `/api/projects/${encodeURIComponent(id)}`, { method: 'PUT', json: values });
      onToast(message);
      await refresh();
      return true;
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); return false; }
    finally { setBusy(false); }
  };
  const changeStatus = async (id: string, action: 'close' | 'reopen') => {
    setBusy(true);
    try {
      await api(apiBaseUrl, `/api/projects/${encodeURIComponent(id)}/${action}`, { method: 'POST' });
      onToast(action === 'close' ? t("已关闭项目，可从最近关闭重新打开") : t("已重新打开项目"));
      await refresh();
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
  };
  const importLocal = async (event: FormEvent) => {
    event.preventDefault();
    if (!importPath.trim()) return;
    setBusy(true);
    try {
      const imported = await api<Project>(apiBaseUrl, '/api/projects/import', { method: 'POST', json: { workspace_path: importPath.trim() } });
      setImporting(false);
      setImportPath('');
      setSelected(imported.project_id);
      onToast(t("已导入本地项目"));
      await refresh();
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
  };
  const pickImportPath = async () => {
    const picked = await window.atlasDesktop?.selectDirectory?.(importPath || undefined);
    if (picked) setImportPath(picked);
  };
  const pickProjectRoot = async (isNew: boolean) => {
    const picked = await window.atlasDesktop?.selectDirectory?.();
    if (!picked) return;
    if (isNew) setForm((current) => ({ ...current, workspace_paths: [...new Set([...current.workspace_paths, picked])] }));
    else setRootDraft((current) => [...new Set([...current.split(/\r?\n/).map((item) => item.trim()).filter(Boolean), picked])].join('\n'));
  };
  const recall = async (event: FormEvent) => {
    event.preventDefault();
    if (!query.trim() || !selected) return;
    try {
      const body = await api<{ results: RecallHit[] }>(apiBaseUrl, `/api/projects/${encodeURIComponent(selected)}/recall?query=${encodeURIComponent(query.trim())}`);
      setHits(body.results);
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
  };

  const current = projects.find((item) => item.project_id === selected);
  const openProjects = projects.filter((item) => item.status !== 'archived');
  const closedProjects = projects.filter((item) => item.status === 'archived');

  return <div className="screen page"><div className="page-inner">
    <header className="page-head">
      <div><h1>{t(`项目与代码`)}</h1><p>{t(`给 Atlas 一个项目：它会记住目标、进度和相关对话，下次接着做。`)}</p></div>
      <div className="btns">
        <Button variant="ghost" size="icon" aria-label={t("刷新项目")} onClick={() => void refresh()} disabled={busy || !connected}>{busy ? <LoaderCircle className="animate-spin" /> : <RefreshCw />}</Button>
        <Button variant="secondary" disabled={!connected} onClick={() => { setImporting(true); setCreating(false); }}>{t(`导入本地目录`)}</Button>
        {!creating && !importing && <Button variant="primary" disabled={!connected} onClick={() => { setCreating(true); setImporting(false); }}><Plus />{t("新建项目")}</Button>}
      </div>
    </header>
    {!connected && <PageState icon={FolderGit2} title={t("项目服务尚未连接")}>{t(`连接后可以浏览已有项目、导入工作目录或新建项目。`)}</PageState>}
    {error && <div className="error-note" role="alert"><CircleAlert size={16} className="shrink-0" /><span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{friendlyError(error)}</span><Button variant="ghost" size="sm" onClick={() => void refresh()} disabled={busy || !connected}>{t(`重试`)}</Button><Button variant="ghost" size="icon" aria-label={t("关闭错误提示")} onClick={() => setError('')}><X /></Button></div>}

    <ProjectManagementPanel apiBaseUrl={apiBaseUrl} connected={connected} onToast={(message) => onToast(message)} />

    {creating && <form className={cn(panel, 'form mb-3')} onSubmit={(event) => void create(event)}>
      <h2 className="m-0 text-[15px] font-semibold text-heading">{t(`新建项目`)}</h2>
      <div className="two">
        <label>{t("项目名称")}<input required autoFocus value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} placeholder={t("例如：Atlas 桌面端")} /></label>
        <label>{t("工作区路径")}<input value={form.workspace_path} onChange={(event) => setForm({ ...form, workspace_path: event.target.value })} placeholder={t("D:\\code\\my-app（可选）")} /></label>
      </div>
      <label>{t("附加工作目录（每行一个；会继承到项目会话）")}<textarea rows={3} value={form.workspace_paths.join('\n')} onChange={(event) => setForm({ ...form, workspace_paths: event.target.value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean) })} placeholder={t("可添加多个仓库目录")} /><small>{t(`本机项目可挂载多个本机目录；SSH 项目可挂载同一主机的多个 SSH 目录。SSH 会话使用单一远端主机，不能同时访问本机目录或另一台主机。`)}</small></label>
      {window.atlasDesktop?.selectDirectory && <div><Button variant="ghost" size="sm" onClick={() => void pickProjectRoot(true)}>{t(`选择附加目录`)}</Button></div>}
      <label>{t("当前目标")}<input value={form.current_goal} onChange={(event) => setForm({ ...form, current_goal: event.target.value })} placeholder={t("这一阶段要完成什么（可选）")} /></label>
      <div className="foot"><Button variant="ghost" onClick={() => setCreating(false)}>{t(`取消`)}</Button><Button type="submit" variant="primary" disabled={busy || !form.name.trim()}>{t(`创建项目`)}</Button></div>
    </form>}

    {importing && <form className={cn(panel, 'form mb-3')} onSubmit={(event) => void importLocal(event)}>
      <h2 className="m-0 text-[15px] font-semibold text-heading">{t(`导入本地项目`)}</h2>
      <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{t(`选择已存在的本地目录，Atlas 会登记此目录，并读取 Git origin 地址；不会改动目录文件。`)}</p>
      <label>{t("目录路径")}<input required value={importPath} onChange={(event) => setImportPath(event.target.value)} placeholder="D:\code\my-app" /></label>
      <div className="foot">
        {window.atlasDesktop?.selectDirectory && <Button variant="ghost" onClick={() => void pickImportPath()}>{t(`选择目录`)}</Button>}
        <Button variant="ghost" onClick={() => setImporting(false)}>{t(`取消`)}</Button>
        <Button type="submit" variant="primary" disabled={busy || !importPath.trim()}>{t(`导入`)}</Button>
      </div>
    </form>}

    {connected && !projects.length && !busy && !error && !creating && !importing && <PageState icon={FolderGit2} title={t("还没有项目")}>{t(`点击「导入本地目录」关联现有仓库，或新建项目来保存目标和相关对话。`)}</PageState>}
    <div className="page-split items-start [--page-rail:296px]">
      {projects.length > 0 && <div className="list" role={openProjects.length + closedProjects.length ? 'listbox' : undefined} aria-label={openProjects.length + closedProjects.length ? '项目' : undefined}>
        {openProjects.map((project) => <button className="row" role="option" key={project.project_id} aria-selected={project.project_id === selected} onClick={() => setSelected(project.project_id)}>
          <span className="ico brass"><ProjectIcon icon={project.icon} color={project.color} /></span>
          <span className="min-w-0"><p title={project.name}>{project.name}</p><small title={project.current_goal || project.workspace_path || '还没有设定目标'}>{project.current_goal || project.workspace_path || t("还没有设定目标")}</small></span>
          <span className="when"><b>{statusName(project.status)}</b>{relativeTime(project.updated_at)}</span>
        </button>)}
        {closedProjects.length > 0 && <details className="group border-t border-line" open={closedProjects.some((item) => item.project_id === selected)}>
          <summary className="flex cursor-pointer select-none items-center gap-1.5 px-4 py-2.5 text-[12.5px] text-fg-3 transition-[color] duration-150 ease-[var(--ease-out)] hover:text-fg">
            <ChevronRight size={13} className="shrink-0 transition-transform duration-150 ease-[var(--ease-out)] group-open:rotate-90" />{t("最近关闭（")}<span className="tabular-nums">{closedProjects.length}</span>）
          </summary>
          {closedProjects.map((project) => <button className="row" role="option" key={project.project_id} aria-selected={project.project_id === selected} onClick={() => setSelected(project.project_id)}>
            <span className="ico brass"><ProjectIcon icon={project.icon} color={project.color} /></span>
            <span className="min-w-0"><p title={project.name}>{project.name}</p><small title={project.workspace_path || '无工作区'}>{project.workspace_path || t("无工作区")}</small></span>
            <span className="when tabular-nums">{relativeTime(project.updated_at)}</span>
          </button>)}
        </details>}
      </div>}
      {current ? <aside className="detail" aria-label={t("项目详情")}>
        <h2 className="flex min-w-0 items-center gap-2"><ProjectIcon icon={current.icon} color={current.color} size={19} /><span className="min-w-0 truncate" title={current.name}>{current.name}</span></h2>
        <div className="sub">{statusName(current.status)}</div>
        {editingName ? <form className="form mt-3" onSubmit={(event) => { event.preventDefault(); if (name.trim()) void update(current.project_id, { name: name.trim() }, '已重命名项目').then((saved) => { if (saved) setEditingName(false); }); }}>
          <label>{t("项目名称")}<input autoFocus required value={name} onChange={(event) => setName(event.target.value)} /></label>
          <div className="btns"><Button variant="ghost" size="sm" onClick={() => setEditingName(false)}>{t(`取消`)}</Button><Button type="submit" variant="secondary" size="sm" disabled={busy || !name.trim()}>{t(`保存名称`)}</Button></div>
        </form> : <div className="mt-2"><Button variant="ghost" size="sm" disabled={busy} onClick={() => setEditingName(true)}>{t(`重命名`)}</Button></div>}
        <dl>
          <div><dt>{t(`目标`)}</dt><dd>{current.current_goal || t("未设定")}</dd></div>
          <div><dt>{t(`进度`)}</dt><dd>{current.current_state || t("还没有记录")}</dd></div>
          {current.workspace_path && <div><dt>{t(`工作区`)}</dt><dd className="break-words font-mono text-[12.5px] [overflow-wrap:anywhere]" title={current.workspace_path}>{current.workspace_path}</dd></div>}
          {!!current.workspace_paths?.length && <div><dt>{t(`附加工作目录`)}</dt><dd className="whitespace-pre-wrap break-words font-mono text-[12.5px] [overflow-wrap:anywhere]" title={current.workspace_paths.join('\n')}>{current.workspace_paths.join('\n')}</dd></div>}
          {current.repo_url && <div><dt>{t(`仓库 origin`)}</dt><dd className="break-words font-mono text-[12.5px] [overflow-wrap:anywhere]" title={current.repo_url}>{current.repo_url}</dd></div>}
        </dl>
        <form className="form mt-4" onSubmit={(event) => { event.preventDefault(); void update(current.project_id, { color, icon }, '已保存项目外观'); }}>
          <h3 className="m-0 text-[13.5px] font-semibold text-heading">{t(`项目外观`)}</h3>
          <div className="two">
            <label>{t("颜色")}<input type="color" value={pickerColor(color)} onChange={(event) => setColor(event.target.value)} /></label>
            <label>{t("图标")}<select value={icon} onChange={(event) => setIcon(event.target.value)}>{PROJECT_ICON_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}</select></label>
          </div>
          <div className="btns">
            <Button variant="ghost" size="sm" disabled={busy || !current.color} onClick={() => void update(current.project_id, { color: '', icon }, '已恢复默认项目颜色')}>{t(`默认颜色`)}</Button>
            <Button type="submit" variant="ghost" size="sm" disabled={busy || (color === current.color && icon === current.icon)}>{t(`保存外观`)}</Button>
          </div>
        </form>
        <ProjectModelSettings projectId={current.project_id} apiBaseUrl={apiBaseUrl} onToast={onToast} />
        <form className="form mt-4" onSubmit={(event) => { event.preventDefault(); void update(current.project_id, { workspace_paths: rootDraft.split(/\r?\n/).map((item) => item.trim()).filter(Boolean) } as unknown as Record<string, string>, '已保存项目工作目录'); }}>
          <h3 className="m-0 text-[13.5px] font-semibold text-heading">{t(`项目工作目录`)}</h3>
          <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{t(`主工作区和附加目录会提供给该项目下的新会话，路径超出这些根目录将被拒绝。`)}</p>
          <textarea rows={3} aria-label={t("项目附加工作目录")} value={rootDraft} onChange={(event) => setRootDraft(event.target.value)} placeholder={t("每行一个本机绝对路径或 ssh:// 地址")} />
          <small className="text-[11.5px] leading-[1.5] text-fg-3">{t(`本机项目可挂载多个本机目录；SSH 项目可挂载同一主机的多个 SSH 目录。SSH 会话使用单一远端主机，不能同时访问本机目录或另一台主机。`)}</small>
          <div className="btns">{window.atlasDesktop?.selectDirectory && <Button variant="ghost" size="sm" onClick={() => void pickProjectRoot(false)}>{t(`选择目录`)}</Button>}<Button type="submit" variant="secondary" size="sm" disabled={busy || rootDraft === (current.workspace_paths ?? []).join('\n')}>{t(`保存工作目录`)}</Button></div>
        </form>
        <ProjectSourcesPanel projectId={current.project_id} workspacePath={current.workspace_path} apiBaseUrl={apiBaseUrl} onToast={onToast} />
        <form className="mt-4" onSubmit={(event) => void recall(event)}>
          <label className="field"><Search size={16} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("在这个项目的历史对话里找…")} aria-label={t("项目历史搜索")} /></label>
        </form>
        {hits && <div className="mt-3 grid gap-2">
          {hits.map((hit, index) => <div key={index} className="rounded-lg bg-sunken px-3 py-2 text-[12.5px]">
            <b className="font-medium text-fg" title={hit.conversation_title}>{hit.conversation_title}</b>
            <div className="mt-0.5 leading-[1.6] text-fg-2 [overflow-wrap:anywhere]">{hit.snippet.slice(0, 160)}</div>
          </div>)}
          {!hits.length && <div className="empty-note">{t(`没有找到相关的历史对话。`)}</div>}
        </div>}
        <div className="btns">
          <Button variant="ghost" size="sm" disabled={busy} onClick={() => void changeStatus(current.project_id, current.status === 'archived' ? 'reopen' : 'close')}>{current.status === 'archived' ? t("重新打开项目") : t("关闭项目")}</Button>
          <Button variant={confirmDelete ? 'danger' : 'ghost'} size="sm" disabled={busy} onClick={() => { if (!confirmDelete) { setConfirmDelete(true); return; } const choice=window.prompt('项目记忆如何处理？输入 delete 删除、global 并入全局、archive 保留归档。', 'archive'); if (choice==='delete'||choice==='global'||choice==='archive') void remove(current.project_id,choice); }}>{confirmDelete ? t("确认删除项目…") : t("删除项目")}</Button>
        </div>
      </aside> : <div />}
    </div>
  </div></div>;
}
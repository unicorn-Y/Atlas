import { t } from '../../services/i18n';
import { useEffect, useState, type FormEvent } from 'react';
import { LoaderCircle, Upload } from 'lucide-react';
import { api } from '../../services/api';

type Project = { project_id: string; name: string; workspace_path?: string };
type ImportLimits = { maxUploadBytes: number; maxSessions: number };
type ImportResult = {
  workspace: string | null;
  sessionIds: string[];
  sessions?: Array<{ id: string; title: string | null; workspace: string | null }>;
  conversationCount: number;
  omittedByLimit: number;
  skipped: Array<{ conversationId: string; title?: string | null; reason: string }>;
};

type Props = {
  apiBaseUrl: string;
  currentProjectId?: string;
  currentWorkspace?: string;
  onImported?: () => void | Promise<void>;
  onOpenConversation?: (id: string) => void;
};

const defaultTarget = (currentProjectId?: string, currentWorkspace?: string) =>
  currentProjectId ? `project:${currentProjectId}` : currentWorkspace ? 'workspace' : '';

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** Import a local DeepSeek ZIP into SessionDB and refresh the caller's history list. */
export default function DeepSeekImportPanel({ apiBaseUrl, currentProjectId, currentWorkspace, onImported, onOpenConversation }: Props) {
  const [projects, setProjects] = useState<Project[]>([]);
  const [limits, setLimits] = useState<ImportLimits | null>(null);
  const [projectError, setProjectError] = useState('');
  const [target, setTarget] = useState(() => defaultTarget(currentProjectId, currentWorkspace));
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [summary, setSummary] = useState<ImportResult | null>(null);
  const [refreshError, setRefreshError] = useState('');

  useEffect(() => {
    let active = true;
    void Promise.all([
      api<{ projects: Project[] }>(apiBaseUrl, '/api/projects'),
      api<ImportLimits>(apiBaseUrl, '/api/import/deepseek/limits'),
    ]).then(([projectData, importLimits]) => {
      if (!active) return;
      setProjects(projectData.projects ?? []);
      setLimits(importLimits);
      setProjectError('');
    }).catch((cause: unknown) => {
      if (active) setProjectError(`无法读取项目或导入限制：${errorMessage(cause)}`);
    });
    return () => { active = false; };
  }, [apiBaseUrl]);

  const importArchive = async (event: FormEvent) => {
    event.preventDefault();
    if (!file) { setError(t("请选择 DeepSeek 导出的 ZIP 文件。")); return; }
    if (limits && file.size > limits.maxUploadBytes) {
      setError(t(`文件超过上传上限（${Math.ceil(limits.maxUploadBytes / 1024 / 1024)} MB）。`));
      return;
    }

    setBusy(true);
    setError('');
    setRefreshError('');
    setSummary(null);
    try {
      const form = new FormData();
      form.append('file', file, file.name);
      if (target.startsWith('project:')) form.append('project_id', target.slice('project:'.length));
      else if (target === 'workspace' && currentWorkspace) form.append('workspace', currentWorkspace);
      const result = await api<ImportResult>(apiBaseUrl, '/api/import/deepseek', { method: 'POST', body: form });
      setSummary(result);
      setFile(null);
      const input = document.getElementById('deepseek-import-file') as HTMLInputElement | null;
      if (input) input.value = '';
      if (onImported) {
        try { await onImported(); }
        catch (cause) { setRefreshError(`导入已完成，但会话列表刷新失败：${errorMessage(cause)}`); }
      }
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  };

  const importedCount = summary?.sessionIds?.length ?? 0;
  const skipped = summary?.skipped ?? [];

  return <section className="grid gap-3 rounded-xl border border-line p-3" aria-label={t("导入 DeepSeek 聊天记录")}>
    <div>
      <h3 className="m-0 text-[13px] font-semibold text-fg">{t(`导入 DeepSeek 聊天记录`)}</h3>
      <p className="mb-0 mt-1 text-[11.5px] text-fg-3">{t(`选择 DeepSeek 导出的 ZIP。成功导入的会话会加入历史；单条会话失败会列出原因，其余会继续导入。`)}</p>
    </div>

    <form className="grid gap-3" onSubmit={(event) => void importArchive(event)}>
      <label className="grid gap-1 text-[11.5px] text-fg-2">
        {t("ZIP 文件")}
        <input id="deepseek-import-file" type="file" accept=".zip,application/zip" disabled={busy}
          onChange={(event) => { setFile(event.target.files?.[0] ?? null); setError(''); setSummary(null); }} />
      </label>
      {file && <p className="m-0 break-all text-[11px] text-fg-3">{file.name} · {(file.size / 1024 / 1024).toFixed(2)} MB
        {limits && t(` · 上限 ${(limits.maxUploadBytes / 1024 / 1024).toFixed(0)} MB`)}</p>}

      <label className="grid max-w-xl gap-1 text-[11.5px] text-fg-2">
        {t("导入归属")}
        <select aria-label={t("导入归属")} value={target} disabled={busy} onChange={(event) => setTarget(event.target.value)}
          className="h-8 rounded-lg bg-surface px-2 text-fg">
          <option value="">{t(`不关联项目或工作区`)}</option>
          {currentProjectId && <option value={`project:${currentProjectId}`}>{t(`沿用当前项目${projects.find((item) => item.project_id === currentProjectId)?.name ? `：${projects.find((item) => item.project_id === currentProjectId)?.name}` : ''}`)}</option>}
          {currentWorkspace && <option value="workspace">{t(`沿用当前工作区：${currentWorkspace}`)}</option>}
          {projects.filter((item) => item.project_id !== currentProjectId).map((project) => (
            <option key={project.project_id} value={`project:${project.project_id}`}>{project.name || project.project_id}</option>
          ))}
        </select>
      </label>
      {projectError && <p className="m-0 text-[11px] text-fg-3" role="status">{projectError}</p>}
      {limits && <p className="m-0 text-[11px] text-fg-3">{t(`最多导入 ${limits.maxSessions} 段会话。`)}</p>}

      <button type="submit" disabled={busy || !file} className="inline-flex w-fit items-center gap-2 rounded-lg bg-brand px-3 py-2 text-[12px] font-medium text-white disabled:opacity-50">
        {busy ? <LoaderCircle size={14} className="animate-spin" /> : <Upload size={14} />}
        {busy ? t("正在导入…") : t("导入 ZIP")}
      </button>
    </form>

    {error && <p role="alert" className="m-0 text-[12px] text-danger">{error}</p>}
    {summary && <div role="status" aria-label={t("导入结果")} className="grid gap-2 rounded-lg bg-sunken p-3 text-[12px] text-fg-2">
      <p className="m-0 font-medium">{t(`导入完成：成功 ${importedCount} 段，跳过 ${skipped.length} 段，共发现 ${summary.conversationCount} 段。`)}</p>
      {onOpenConversation && Boolean(summary.sessions?.length) && <ul className="m-0 grid max-h-48 gap-1 overflow-auto p-0">
        {summary.sessions?.map((session) => <li key={session.id} className="list-none">
          <button type="button" onClick={() => onOpenConversation(session.id)}
            className="block max-w-full truncate rounded-md px-2 py-1 text-left text-brand hover:bg-hover">{t(`
 打开 ${session.title || t("DeepSeek 导入会话")}
 `)}</button>
        </li>)}
      </ul>}
      {summary.omittedByLimit > 0 && <p className="m-0">{t(`受会话数量上限影响，尚未处理 ${summary.omittedByLimit} 段。`)}</p>}
      {skipped.length > 0 && <ul className="m-0 grid gap-1 pl-5">
        {skipped.map((item, index) => <li key={`${item.conversationId}-${index}`}>
          {item.title || item.conversationId}：{item.reason}
        </li>)}
      </ul>}
    </div>}
    {refreshError && <p role="alert" className="m-0 text-[12px] text-danger">{refreshError}</p>}
  </section>;
}

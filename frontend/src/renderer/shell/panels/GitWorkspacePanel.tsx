import { localizeTable, t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useState, type FormEvent } from 'react';
import { GitBranch, GitCommitHorizontal, GitPullRequest, LoaderCircle, RefreshCw, Sparkles, Upload } from 'lucide-react';
import { useAtlasStore } from '../../store/useAtlasStore';
import { api } from '../../services/api';

interface GitStatusEntry { path: string; code: string }
interface GitStatusRow { path: string; code: string; status: string; orig_path?: string }
interface GitStatusSnapshot {
  root?: string; current?: string | null;
  staged: GitStatusRow[]; unstaged: GitStatusRow[]; untracked?: GitStatusRow[];
  clean?: boolean; counts?: { staged: number; unstaged: number; untracked: number };
}
interface GitWorkspace { current: string | null; branches: string[]; status: GitStatusEntry[] }
interface GitCommit { hash: string; parents: string[]; subject: string; author: string; date: string }
interface GitGraphNode extends GitCommit { row: number; column: number; topology: string }
interface GitHistory { graph: string[]; commits: GitCommit[]; nodes: GitGraphNode[]; has_more?: boolean }
interface GitCommitDetail extends GitCommit {
  author_email: string; committer: string; committer_email: string; author_date: string;
  commit_date: string; decorations: string; body: string; changes: string; changes_truncated: boolean;
}

const GIT_STATUS_LABEL: Record<string, string> = localizeTable({
  added: '新增', modified: '修改', deleted: '删除', renamed: '重命名',
  untracked: '未跟踪', conflicted: '冲突',
});

/** Branch controls, selected-path commit/push actions, and the repository's real commit graph. */
export default function GitWorkspacePanel({ root, conversationId, refreshKey, onChanged, onToast }: { root: string; conversationId?: string; refreshKey?: string; onChanged?: () => void; onToast?: (text: string) => void }) {
  const apiBaseUrl = useAtlasStore((state) => state.apiBaseUrl);
  const [workspace, setWorkspace] = useState<GitWorkspace | null>(null);
  const [gitStatus, setGitStatus] = useState<GitStatusSnapshot | null>(null);
  const [statusError, setStatusError] = useState('');
  const [history, setHistory] = useState<GitHistory | null>(null);
  const [selectedCommit, setSelectedCommit] = useState<GitCommitDetail | null>(null);
  const [commitLoading, setCommitLoading] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [branchName, setBranchName] = useState('');
  const [message, setMessage] = useState('');
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [syncConflicts, setSyncConflicts] = useState<string[]>([]);
  const [prWizard, setPrWizard] = useState(false);
  const [prDraft, setPrDraft] = useState({ message: '', title: '', body: '', branch: '' });
  const [historySource, setHistorySource] = useState<'all' | 'current'>(() => {
    try { return localStorage.getItem(`atlas.git.source:${root}`) === 'current' ? 'current' : 'all'; } catch { return 'all'; }
  });
  const [pendingBranch, setPendingBranch] = useState('');

  const load = useCallback(async () => {
    if (!root || !apiBaseUrl) return;
    setLoading(true);
    setError('');
    setStatusError('');
    try {
      const params = new URLSearchParams({ root });
      const [nextWorkspace, nextHistory] = await Promise.all([
        api<GitWorkspace>(apiBaseUrl, `/api/git/workspace?${params}`),
        api<GitHistory>(apiBaseUrl, `/api/git/history?${new URLSearchParams({ root, limit: '200', source: historySource })}`),
      ]);
      setWorkspace(nextWorkspace);
      setHistory(nextHistory);
      setSelectedCommit(null);
      setSelected((current) => current.filter((path) => nextWorkspace.status.some((item) => item.path === path)));
      try {
        setGitStatus(await api<GitStatusSnapshot>(apiBaseUrl, `/api/git/status?${params}`));
      } catch (statusExc) {
        setGitStatus(null);
        setStatusError(statusExc instanceof Error ? statusExc.message : String(statusExc));
      }
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setLoading(false);
    }
  }, [apiBaseUrl, root, historySource]);

  useEffect(() => {
    try { setHistorySource(localStorage.getItem(`atlas.git.source:${root}`) === 'current' ? 'current' : 'all'); } catch { setHistorySource('all'); }
    setHistory(null);
  }, [root]);

  useEffect(() => {
    setWorkspace(null);
    setHistory(null);
    setGitStatus(null);
    setStatusError('');
    setSelected([]);
    setNotice('');
    void load();
  }, [load, refreshKey]);

  const generatePrDraft = async () => {
    if (!selected.length) { setError(t("先勾选要提交的改动文件。")); return; }
    setBusy('draft'); setError('');
    try {
      const draft = await api<typeof prDraft>(apiBaseUrl, '/api/git/pr/draft', { method: 'POST', json: { root, paths: selected } });
      setPrDraft((old) => ({ ...old, ...draft }));
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(''); }
  };

  const submitPrWizard = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || !selected.length) return;
    setBusy('pr-wizard'); setError(''); setNotice('');
    try {
      const result = await api<{ commit: string; branch: string; pr: { number: number; url: string } }>(apiBaseUrl, '/api/git/pr/wizard', {
        method: 'POST', json: { root, paths: selected, ...prDraft },
      });
      if (conversationId) await api(apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/pr`, { method: 'POST', json: { pr: result.pr.url } });
      setNotice(t(`已提交并创建 PR #${result.pr.number}（${result.branch}）`));
      onToast?.(`PR #${result.pr.number} 已关联当前会话`); setPrWizard(false); setPrDraft({ message: '', title: '', body: '', branch: '' });
      await load(); onChanged?.();
    } catch (exc) { setError(t(`${exc instanceof Error ? exc.message : String(exc)}。修正后可重试；已完成的 Git 步骤会保留。`)); }
    finally { setBusy(''); }
  };

  const paths = useMemo(() => workspace?.status.map((item) => item.path) ?? [], [workspace]);
  useEffect(() => {
    const open = () => { setPrWizard(true); setSelected((old) => old.length ? old : paths); };
    window.addEventListener('atlas:open-pr-wizard', open);
    return () => window.removeEventListener('atlas:open-pr-wizard', open);
  }, [paths]);
  const allSelected = paths.length > 0 && paths.every((path) => selected.includes(path));
  const selectedLabel = `${selected.length} 个文件`;
  const openCommit = async (hash: string) => {
    setCommitLoading(true);
    setError('');
    try {
      const detail = await api<GitCommitDetail>(apiBaseUrl,
        `/api/git/commit/${encodeURIComponent(hash)}?${new URLSearchParams({ root })}`);
      setSelectedCommit(detail);
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setCommitLoading(false);
    }
  };
  const graphNodes = history?.nodes ?? [];
  const children = selectedCommit
    ? graphNodes.filter((node) => node.parents.includes(selectedCommit.hash))
    : [];
  const graphWidth = Math.max(300, ...graphNodes.map((node) => 28 + node.column * 22));
  const graphHeight = graphNodes.length * 34 + 18;

  const runBranch = async (name: string, create: boolean) => {
    const value = name.trim();
    if (!value || busy) return;
    if (!create && workspace?.status.length && !pendingBranch) { setPendingBranch(value); return; }
    setBusy(create ? 'create-branch' : 'switch-branch');
    setError(''); setNotice('');
    try {
      const next = await api<GitWorkspace>(apiBaseUrl, '/api/git/branch', { method: 'POST', json: { root, name: value, create, stage_changes: pendingBranch === value, ...(conversationId ? { conversation_id: conversationId } : {}) } });
      setWorkspace(next);
      setSelected((current) => current.filter((path) => next.status.some((item) => item.path === path)));
      setNotice(create ? t(`已新建并切换到 ${next.current ?? value}`) : t(`已切换到 ${next.current ?? value}`));
      onToast?.(create ? `已切换到新分支 ${next.current ?? value}` : `已切换到分支 ${next.current ?? value}`);
      onChanged?.();
      setBranchName('');
      setPendingBranch('');
      await load();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBusy('');
    }
  };

  const generateCommitMessage = async () => {
    if (!selected.length || busy) { setError(t("先勾选要提交的改动文件。")); return; }
    setBusy('commit-message'); setError('');
    try {
      const result = await api<{ message: string }>(apiBaseUrl, '/api/git/commit-message', { method: 'POST', json: { root, paths: selected } });
      setMessage(result.message);
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(''); }
  };

  const loadMoreHistory = async () => {
    if (!history?.has_more || loading) return;
    setLoading(true);
    try {
      const next = await api<GitHistory>(apiBaseUrl, `/api/git/history?${new URLSearchParams({ root, limit: '200', skip: String(history.commits.length), source: historySource })}`);
      const offset = history.nodes.length;
      setHistory((current) => current ? { ...next, graph: [...current.graph, ...next.graph], commits: [...current.commits, ...next.commits], nodes: [...current.nodes, ...next.nodes.map((node) => ({ ...node, row: node.row + offset }))] } : next);
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setLoading(false); }
  };

  const commit = async (event?: FormEvent, pushAfter = false) => {
    event?.preventDefault();
    if (!message.trim() || !selected.length || busy) return;
    setBusy('commit'); setError(''); setNotice('');
    try {
      const result = await api<{ commit: string }>(apiBaseUrl, '/api/git/commit', { method: 'POST', json: { root, message: message.trim(), paths: selected } });
      setMessage('');
      if (pushAfter) {
        setBusy('push');
        try {
          const pushed = await api<{ pushed: string | number | boolean }>(apiBaseUrl, '/api/git/push', { method: 'POST', json: { root } });
          setNotice(t(`已提交 ${result.commit} 并推送${typeof pushed.pushed === 'string' ? `：${pushed.pushed}` : ''}`));
          onToast?.('提交并推送完成');
        } catch (exc) {
          await load();
          setError(t(`提交 ${result.commit} 已成功，但推送失败：${exc instanceof Error ? exc.message : String(exc)}`));
          return;
        }
      } else {
        setNotice(t(`已提交 ${result.commit}`));
        onToast?.(`已提交 ${result.commit}`);
      }
      await load();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBusy('');
    }
  };

  const push = async () => {
    if (busy) return;
    setBusy('push'); setError(''); setNotice('');
    try {
      const result = await api<{ pushed: string | number | boolean }>(apiBaseUrl, '/api/git/push', { method: 'POST', json: { root } });
      setNotice(typeof result.pushed === 'string' ? t(`已推送：${result.pushed}`) : t("推送完成"));
      onToast?.('推送完成');
      await load();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBusy('');
    }
  };

  const stageSelection = async (action: 'stage' | 'unstage', pathsToStage: string[]) => {
    if (busy || !pathsToStage.length) return;
    setBusy(`stage-${action}`); setError(''); setNotice('');
    try {
      const result = await api<GitStatusSnapshot>(apiBaseUrl, `/api/git/${action}`, {
        method: 'POST', json: { root, paths: pathsToStage },
      });
      setGitStatus(result);
      setNotice(t(`${action === 'stage' ? '已暂存' : '已取消暂存'} ${pathsToStage.length} 个文件`));
      onToast?.(action === 'stage' ? `已暂存 ${pathsToStage.length} 个文件` : `已取消暂存 ${pathsToStage.length} 个文件`);
      onChanged?.();
      await load();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setBusy('');
    }
  };

  const syncBase = async (strategy: 'merge' | 'rebase') => {
    if (!conversationId || busy) return;
    setBusy('sync'); setError(''); setNotice(''); setSyncConflicts([]);
    try {
      const result = await api<{ base: string; commit: string }>(apiBaseUrl,
        `/api/conversations/${encodeURIComponent(conversationId)}/worktree/sync`,
        { method: 'POST', json: { strategy } });
      setNotice(t(`已同步 ${result.base}（${result.commit}）`)); await load(); onChanged?.();
    } catch (exc) {
      const detail = exc instanceof Error ? exc.message : String(exc);
      try {
        const payload = JSON.parse(detail.slice(detail.indexOf('：') + 1)) as { conflicts?: unknown };
        if (Array.isArray(payload.conflicts)) setSyncConflicts(payload.conflicts.filter((item): item is string => typeof item === 'string'));
      } catch { /* plain Git error */ }
      setError(t(`${detail}。若发生冲突，请在工作区解决冲突后继续，或中止同步。`));
    } finally { setBusy(''); }
  };
  const resolveSync = async (actionName: 'continue' | 'abort') => {
    if (!conversationId || busy) return;
    setBusy(actionName); setError(''); setNotice('');
    try {
      await api(apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/worktree/sync/${actionName}`, { method: 'POST' });
      setNotice(actionName === 'continue' ? t("同步已继续完成") : t("同步已中止")); setSyncConflicts([]); await load(); onChanged?.();
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(''); }
  };

  const field = 'h-8 min-w-0 rounded-[9px] bg-sunken px-2.5 text-[12px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]';
  const action = 'inline-flex h-7 items-center justify-center gap-1 rounded-lg bg-hover px-2.5 text-[11.5px] font-medium text-fg-2 hover:text-fg disabled:cursor-not-allowed disabled:opacity-45';

  return <section className="grid gap-3">
    <div className="flex items-center justify-between gap-2">
      <h3 className="m-0 flex items-center gap-1.5 text-[12.5px] font-semibold text-fg-2"><GitBranch size={13} />{t("Git 工作区")}</h3>
      {!root.startsWith('ssh://') && <button type="button" onClick={() => { setPrWizard(true); setSelected((old) => old.length ? old : paths); }} className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] text-brand hover:bg-hover"><GitPullRequest size={12} />{t("提交并开 PR")}</button>}
      <button type="button" aria-label={t("刷新 Git 工作区和历史")} onClick={() => void load()} disabled={loading || Boolean(busy)} className="rounded-md p-1 text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-50">
        {loading ? <LoaderCircle size={13} className="spin" /> : <RefreshCw size={12} />}
      </button>
    </div>

    {error && <div role="alert" className="rounded-lg bg-danger-soft px-2.5 py-2 text-[11.5px] text-danger"><strong className="block font-semibold">{t(`Git 操作失败`)}</strong><span className="block break-words">{error}</span></div>}
    {!!syncConflicts.length && <div role="status" className="rounded-lg border border-danger/25 bg-danger-soft px-2.5 py-2 text-[11px] text-danger"><strong>{t(`冲突文件 · ${syncConflicts.length}`)}</strong><ul className="mb-0 mt-1 grid gap-0.5 pl-4">{syncConflicts.map((path) => <li key={path} className="break-all">{path}</li>)}</ul></div>}
    {notice && <p role="status" className="m-0 rounded-lg bg-sunken px-2.5 py-1.5 text-[11.5px] text-fg-2">{notice}</p>}
    {!workspace && loading && <p className="m-0 text-[11.5px] text-fg-3">{t(`正在读取工作区…`)}</p>}
    {!workspace && !loading && !error && <p className="m-0 text-[11.5px] text-fg-3">{t(`没有可用的 Git 工作区。`)}</p>}

    {workspace && <>
      <div className="rounded-xl bg-sunken p-2.5">
        <div className="flex items-center gap-1.5 text-[11.5px] text-fg-3"><GitBranch size={12} />{t("当前分支")} <strong className="min-w-0 truncate font-medium text-fg">{workspace.current || t("未知")}</strong></div>
        <div className="mt-2 grid gap-1.5">
          <div className="flex gap-1.5">
            <select aria-label={t("选择要切换的分支")} value="" onChange={(event) => { if (event.target.value) void runBranch(event.target.value, false); }} disabled={Boolean(busy) || Boolean(pendingBranch) || !workspace.branches.length} className={`${field} flex-1`}>
              <option value="">{t(`切换到已有分支…`)}</option>
              {workspace.branches.filter((branch) => branch !== workspace.current).map((branch) => <option key={branch} value={branch}>{branch}</option>)}
            </select>
            <span className="sr-only">{t(`分支切换会更新这个工作区的当前分支。`)}</span>
          </div>
          <form onSubmit={(event) => { event.preventDefault(); void runBranch(branchName, true); }} className="flex gap-1.5">
            <input aria-label={t("新分支名称")} value={branchName} onChange={(event) => setBranchName(event.target.value)} placeholder={t("新分支名称")} className={`${field} flex-1`} />
            <button className={action} disabled={!branchName.trim() || Boolean(busy)}><GitBranch size={12} />{t("新建并切换")}</button>
          </form>
        </div>
      </div>

      {pendingBranch && <div role="alert" className="grid gap-1.5 rounded-xl border border-danger/30 bg-danger-soft p-2.5 text-[11px] text-danger">
        <strong>{t(`切换到 ${pendingBranch} 前有 ${workspace.status.length} 个未提交改动`)}</strong>
        <span>{t(`可暂存当前所有改动后切换，或留在当前分支处理。`)}</span>
        <div className="flex gap-1.5"><button type="button" className={action} disabled={Boolean(busy)} onClick={() => void runBranch(pendingBranch, false)}>{t(`暂存全部并切换`)}</button>
          <button type="button" className={action} onClick={() => setPendingBranch('')}>{t(`留在当前分支`)}</button></div>
      </div>}

      {conversationId && !root.startsWith('ssh://') && <div className="grid gap-1.5 rounded-xl bg-sunken p-2.5">
        <strong className="text-[11.5px] text-fg-2">{t(`同步基线分支`)}</strong>
        <p className="m-0 text-[10.5px] text-fg-3">{t(`先 fetch 远端，再把会话的 base 分支合入当前 worktree。同步前检查未提交改动；有冲突时解决文件后继续，或中止。`)}</p>
        {workspace.status.length > 0 && <p role="status" className="m-0 text-[10.5px] text-danger">{t(`当前有 ${workspace.status.length} 个未提交改动，同步前请提交或 stash。`)}</p>}
        <div className="flex gap-1.5">
          <button type="button" className={`${action} flex-1`} disabled={Boolean(busy) || workspace.status.length > 0} onClick={() => void syncBase('merge')}>Fetch + Merge</button>
          <button type="button" className={`${action} flex-1`} disabled={Boolean(busy) || workspace.status.length > 0} onClick={() => void syncBase('rebase')}>Fetch + Rebase</button>
        </div>
        <div className="flex gap-1.5"><button type="button" className={`${action} flex-1`} disabled={Boolean(busy)} onClick={() => void resolveSync('continue')}>{t(`解决后继续`)}</button>
          <button type="button" className={`${action} flex-1`} disabled={Boolean(busy)} onClick={() => void resolveSync('abort')}>{t(`中止同步`)}</button></div>
      </div>}

      <div className="grid gap-2 rounded-xl bg-sunken p-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11.5px] font-medium text-fg-2">{t("工作区改动")} <span className="font-normal text-fg-3">{t(`已暂存 ${gitStatus?.staged.length ?? 0} · 未暂存 ${gitStatus?.unstaged.length ?? workspace.status.length}`)}</span></span>
          <div className="flex items-center gap-1.5">
            <button type="button" aria-label={t("暂存全部改动")} disabled={Boolean(busy) || !gitStatus?.unstaged.length}
              onClick={() => void stageSelection('stage', gitStatus?.unstaged.map((row) => row.path) ?? [])}
              className={`${action} !h-6`}>{t("全部暂存")}</button>
            <button type="button" aria-label={t("取消暂存全部改动")} disabled={Boolean(busy) || !gitStatus?.staged.length}
              onClick={() => void stageSelection('unstage', gitStatus?.staged.map((row) => row.path) ?? [])}
              className={`${action} !h-6`}>{t("全部取消暂存")}</button>
            <label className="flex shrink-0 items-center gap-1.5 text-[10.5px] text-fg-3"><input type="checkbox" checked={allSelected} disabled={!paths.length || Boolean(busy)} onChange={(event) => setSelected(event.target.checked ? paths : [])} />{t("全选")}</label>
          </div>
        </div>
        {statusError && <p role="alert" className="m-0 rounded-md bg-danger-soft px-2 py-1 text-[10.5px] text-danger">{t(`读取暂存分区失败：${statusError}；下方清单来自工作区状态。`)}</p>}
        {!workspace.status.length
          ? <p className="m-0 text-[11px] text-fg-3">{t(`工作区干净，没有待提交的文件。`)}</p>
          : <>
            {!!gitStatus?.staged.length && <div>
              <p className="m-0 mb-1 text-[10.5px] font-medium text-fg-3">{t(`已暂存（将进入下次提交）`)}</p>
              <ul className="m-0 grid max-h-32 list-none gap-0.5 overflow-auto p-0">
                {gitStatus.staged.map(({ path, code, status }) => <li key={`staged:${path}`} data-staged-file={path} className="flex min-w-0 items-center gap-1.5 rounded-md px-1 py-0.5 hover:bg-hover">
                  <input type="checkbox" aria-label={t(`选择 ${path}`)} checked={selected.includes(path)} disabled={Boolean(busy)} onChange={(event) => setSelected((current) => event.target.checked ? [...current, path] : current.filter((item) => item !== path))} />
                  <code className="w-7 shrink-0 text-center font-mono text-[10px] text-ok">{code.trim() || 'M'}</code>
                  <span className="shrink-0 text-[10px] text-fg-3">{GIT_STATUS_LABEL[status] ?? status}</span>
                  <span className="min-w-0 flex-1 truncate text-[11px] text-fg-2" title={path}>{path}</span>
                  <button type="button" aria-label={t(`取消暂存 ${path}`)} disabled={Boolean(busy)} onClick={() => void stageSelection('unstage', [path])}
                    className="shrink-0 rounded px-1 py-0.5 text-[10px] text-fg-2 hover:bg-hover disabled:opacity-40">{t("取消暂存")}</button>
                </li>)}
              </ul>
            </div>}
            <div>
              <p className="m-0 mb-1 text-[10.5px] font-medium text-fg-3">{t(`未暂存（工作区改动与未跟踪文件）`)}</p>
              {gitStatus
                ? gitStatus.unstaged.length
                  ? <ul className="m-0 grid max-h-36 list-none gap-0.5 overflow-auto p-0">
                    {gitStatus.unstaged.map(({ path, code, status }) => <li key={`unstaged:${path}`} data-unstaged-file={path} className="flex min-w-0 items-center gap-1.5 rounded-md px-1 py-0.5 hover:bg-hover">
                      <input type="checkbox" aria-label={t(`选择 ${path}`)} checked={selected.includes(path)} disabled={Boolean(busy)} onChange={(event) => setSelected((current) => event.target.checked ? [...current, path] : current.filter((item) => item !== path))} />
                      <code className="w-7 shrink-0 text-center font-mono text-[10px] text-fg-3">{code.trim() || 'M'}</code>
                      <span className="shrink-0 text-[10px] text-fg-3">{GIT_STATUS_LABEL[status] ?? status}</span>
                      <span className="min-w-0 flex-1 truncate text-[11px] text-fg-2" title={path}>{path}</span>
                      <button type="button" aria-label={t(`暂存 ${path}`)} disabled={Boolean(busy)} onClick={() => void stageSelection('stage', [path])}
                        className="shrink-0 rounded px-1 py-0.5 text-[10px] text-brand hover:bg-hover disabled:opacity-40">{t("暂存")}</button>
                    </li>)}
                  </ul>
                  : <p className="m-0 text-[11px] text-fg-3">{t(`没有未暂存的改动。`)}</p>
                : <ul className="m-0 grid max-h-36 list-none gap-0.5 overflow-auto p-0">
                  {workspace.status.map(({ path, code }) => <li key={path} className="flex min-w-0 items-center gap-1.5 rounded-md px-1 py-0.5 hover:bg-hover">
                    <input type="checkbox" aria-label={t(`选择 ${path}`)} checked={selected.includes(path)} disabled={Boolean(busy)} onChange={(event) => setSelected((current) => event.target.checked ? [...current, path] : current.filter((item) => item !== path))} />
                    <code className="w-7 shrink-0 text-center font-mono text-[10px] text-fg-3">{code}</code>
                    <span className="min-w-0 truncate text-[11px] text-fg-2" title={path}>{path}</span>
                  </li>)}
                </ul>}
            </div>
          </>}
        <p className="m-0 text-[10.5px] text-fg-3">{t(`文件选择用于提交；逐文件或全部暂存/取消暂存会立即更新暂存区。推送会发布当前分支上已有的本地提交。`)}</p>
        <form onSubmit={(event) => void commit(event)} className="grid gap-1.5">
          <input aria-label={t("提交说明")} value={message} onChange={(event) => setMessage(event.target.value)} placeholder={t("提交说明")} className={field} />
          <button type="button" onClick={() => void generateCommitMessage()} className={action} disabled={!selected.length || Boolean(busy)}><Sparkles size={12} />{busy === 'commit-message' ? t("生成中…") : t("AI 生成提交说明")}</button>
          <div className="flex gap-1.5">
            <button className={`${action} flex-1`} disabled={!message.trim() || !selected.length || Boolean(busy)}><GitCommitHorizontal size={12} />{busy === 'commit' ? t("提交中…") : t(`提交 ${selectedLabel}`)}</button>
            <button type="button" onClick={() => void commit(undefined, true)} className={`${action} flex-1`} disabled={!message.trim() || !selected.length || Boolean(busy)}><GitPullRequest size={12} />{t("提交并推送")}</button>
            <button type="button" onClick={() => void push()} className={`${action} flex-1`} disabled={Boolean(busy)}><Upload size={12} />{busy === 'push' ? t("推送中…") : t("仅推送")}</button>
          </div>
        </form>
      </div>

      {prWizard && <form onSubmit={(event) => void submitPrWizard(event)} className="grid gap-2 rounded-xl border border-brand/30 bg-sunken p-3">
        <div className="flex items-center justify-between"><strong className="text-[12px] text-fg">{t(`提交并开 PR`)}</strong><button type="button" onClick={() => setPrWizard(false)} className="text-[11px] text-fg-3">{t(`关闭`)}</button></div>
        <p className="m-0 text-[10.5px] text-fg-3">{t(`已勾选 ${selected.length} 个文件；默认分支会自动新建 atlas 分支。模型生成后可编辑所有文本。`)}</p>
        <button type="button" disabled={Boolean(busy) || !selected.length} onClick={() => void generatePrDraft()} className={action}><Sparkles size={12} />{busy === 'draft' ? t("生成中…") : t("模型生成提交说明、标题和描述")}</button>
        <input aria-label={t("提交说明")} required value={prDraft.message} onChange={(e) => setPrDraft({ ...prDraft, message: e.target.value })} placeholder={t("提交说明")} className={field} />
        <input aria-label={t("PR 标题")} required value={prDraft.title} onChange={(e) => setPrDraft({ ...prDraft, title: e.target.value })} placeholder={t("PR 标题")} className={field} />
        <textarea aria-label={t("PR 描述")} required rows={3} value={prDraft.body} onChange={(e) => setPrDraft({ ...prDraft, body: e.target.value })} placeholder={t("PR 描述")} className={`${field} py-2`} />
        <select aria-label={t("选择已有分支")} value="" onChange={(event) => { if (event.target.value) setPrDraft({ ...prDraft, branch: event.target.value }); }} className={field}><option value="">{t(`从已有分支选择…`)}</option>{workspace.branches.map((branch) => <option key={branch} value={branch}>{branch}</option>)}</select>
        <input aria-label={t("目标分支（输入新分支名或修改选择）")} value={prDraft.branch} onChange={(e) => setPrDraft({ ...prDraft, branch: e.target.value })} placeholder={t("新分支名（留空自动创建/沿用）")} className={field} />
        <button disabled={Boolean(busy) || !selected.length} className="primary-fill h-8 rounded-lg text-[12px] text-white disabled:opacity-50">{busy === 'pr-wizard' ? t("提交、推送并创建 PR…") : t("提交 → 推送 → 创建并关联 PR")}</button>
      </form>}
    </>}

    <div>
      <div className="mb-1.5 flex items-center justify-between gap-2"><h4 className="m-0 flex items-center gap-1.5 text-[11.5px] font-semibold text-fg-2"><GitCommitHorizontal size={12} />{t("提交历史")}</h4>
        <select aria-label={t("Git 历史来源")} value={historySource} onChange={(event) => { const next = event.target.value === 'current' ? 'current' : 'all'; setHistorySource(next); try { localStorage.setItem(`atlas.git.source:${root}`, next); } catch { /* storage may be unavailable */ } }} className={field}><option value="all">{t(`所有引用`)}</option><option value="current">{t(`当前分支`)}</option></select></div>
      {history?.commits.length
        ? <>
          <div aria-label={t("可交互提交图谱")} className="max-h-64 overflow-auto rounded-lg bg-sunken p-2" role="tree">
            <div className="relative min-w-full" style={{ width: graphWidth, height: graphHeight }}>
              <svg aria-hidden="true" className="absolute inset-0" width={graphWidth} height={graphHeight}>
                {graphNodes.flatMap((node) => node.parents.flatMap((parentHash) => {
                  const parent = graphNodes.find((candidate) => candidate.hash === parentHash);
                  if (!parent) return [];
                  const startX = 12 + node.column * 22;
                  const startY = 17 + node.row * 34;
                  const endX = 12 + parent.column * 22;
                  const endY = 17 + parent.row * 34;
                  const bendY = Math.min(endY, startY + 14);
                  return [<path key={`${node.hash}-${parentHash}`} d={`M ${startX} ${startY} L ${startX} ${bendY} L ${endX} ${endY}`} fill="none" stroke="var(--brand)" strokeOpacity=".48" strokeWidth="2" />];
                }))}
              </svg>
              <ol className="relative m-0 grid list-none gap-0 p-0">
                {graphNodes.map((node) => <li key={node.hash} role="treeitem" aria-selected={selectedCommit?.hash === node.hash} className="flex h-[34px] min-w-0 items-center" style={{ paddingLeft: node.column * 22 }}>
                  <button type="button" onClick={() => void openCommit(node.hash)} aria-label={t(`查看提交 ${node.subject}`)} aria-pressed={selectedCommit?.hash === node.hash} title={node.topology} className={`relative z-10 inline-flex min-w-0 items-center gap-2 rounded-md px-1.5 py-1 text-left text-[10.5px] hover:bg-hover ${selectedCommit?.hash === node.hash ? 'bg-brand-soft text-brand' : 'text-fg-2'}`}>
                    <span aria-hidden="true" className="size-2.5 shrink-0 rounded-full border-2 border-brand bg-sunken" />
                    <code className="shrink-0 font-mono text-[9.5px]">{node.hash.slice(0, 8)}</code>
                    <span className="max-w-[260px] truncate">{node.subject}</span>
                  </button>
                </li>)}
              </ol>
            </div>
          </div>
          {commitLoading && <p role="status" className="m-0 text-[10.5px] text-fg-3">{t(`正在读取提交详情…`)}</p>}
          {history.has_more && <button type="button" onClick={() => void loadMoreHistory()} disabled={loading} className={`${action} mt-1`}>{loading ? t("正在加载…") : t("加载更多历史")}</button>}
          {selectedCommit && <section aria-label={t("提交详情")} className="grid gap-2 rounded-xl border border-line bg-sunken p-2.5">
            <div className="flex min-w-0 items-start justify-between gap-2"><div className="min-w-0"><h5 className="m-0 break-words text-[11.5px] font-semibold text-fg">{selectedCommit.subject}</h5><code className="mt-1 block break-all text-[9.5px] text-fg-3">{selectedCommit.hash}</code></div><button type="button" onClick={() => setSelectedCommit(null)} aria-label={t("关闭提交详情")} className="shrink-0 rounded-md px-2 py-1 text-[10px] text-fg-3 hover:bg-hover">{t(`关闭`)}</button></div>
            <dl className="m-0 grid grid-cols-[auto_minmax(0,1fr)] gap-x-2 gap-y-1 text-[10px]">
              <dt className="text-fg-3">{t(`作者`)}</dt><dd className="m-0 break-words text-fg-2">{selectedCommit.author} &lt;{selectedCommit.author_email}&gt;</dd>
              <dt className="text-fg-3">{t(`提交者`)}</dt><dd className="m-0 break-words text-fg-2">{selectedCommit.committer} &lt;{selectedCommit.committer_email}&gt;</dd>
              <dt className="text-fg-3">{t(`作者时间`)}</dt><dd className="m-0 break-words text-fg-2">{selectedCommit.author_date}</dd>
              <dt className="text-fg-3">{t(`提交时间`)}</dt><dd className="m-0 break-words text-fg-2">{selectedCommit.commit_date}</dd>
              <dt className="text-fg-3">{t(`引用`)}</dt><dd className="m-0 break-words text-fg-2">{selectedCommit.decorations || '无'}</dd>
              <dt className="text-fg-3">{t(`父提交`)}</dt><dd className="m-0 flex flex-wrap gap-1">{selectedCommit.parents.length ? selectedCommit.parents.map((hash) => <button type="button" key={hash} onClick={() => void openCommit(hash)} className="font-mono text-brand hover:underline">{hash.slice(0, 10)}</button>) : t("根提交")}</dd>
              <dt className="text-fg-3">{t(`子提交`)}</dt><dd className="m-0 flex flex-wrap gap-1">{children.length ? children.map((node) => <button type="button" key={node.hash} onClick={() => void openCommit(node.hash)} className="font-mono text-brand hover:underline">{node.hash.slice(0, 10)}</button>) : t("当前图谱中没有子提交")}</dd>
              <dt className="text-fg-3">{t(`说明`)}</dt><dd className="m-0 whitespace-pre-wrap break-words text-fg-2">{selectedCommit.body || '无'}</dd>
            </dl>
            <pre aria-label={t("提交改动")} className="m-0 max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-canvas p-2 font-mono text-[9.5px] leading-relaxed text-fg-2">{selectedCommit.changes || t("此提交没有文件改动。")}</pre>
            {selectedCommit.changes_truncated && <p role="status" className="m-0 text-[10px] text-fg-3">{t(`改动过大，详情截断于 200,000 个字符。`)}</p>}
          </section>}
        </>
        : <p className="m-0 text-[11px] text-fg-3">{history ? t("还没有提交历史。") : loading ? t("正在读取提交历史…") : t("提交历史暂不可用。")}</p>}
    </div>
  </section>;
}

import { localizeTable, t } from '../../services/i18n';
import { isImeComposing, isSubmitEnter } from '../../ui/inputModality';
import { useEffect, useId, useMemo, useReducer, useRef, useState, type ReactNode } from 'react';
import { Check, ChevronDown, ChevronRight, ChevronUp, ExternalLink, FileDiff, History, LoaderCircle, MessageSquarePlus, Pencil, RotateCcw, Search, ThumbsDown, ThumbsUp, X } from 'lucide-react';
import type { RunChangeFile, RunDiagnosticsFile } from '@atlas/backend-adapter';
import { backend, useAtlasStore } from '../../store/useAtlasStore';
import { api, relativeTime } from '../../services/api';
import { DiagnosticsList, SeverityDots } from '../../components/diagnostics';
import type { LspDiagnosticItem } from '../../components/timeline';
import { shortPath } from '../../components/timeline';
import { cn } from '../../ui/cn';
import { Tip } from '../../ui/Tooltip';
import { Empty } from './Empty';
import { DiffFilePreview, isBinaryDiff, SideBySideDiff } from './diffReview';
import ReviewComposer from './ReviewComposer';
import { createReviewComment, emptyReviewQueue, formatReviewPrompt, reviewQueueReducer, type ReviewCommentDraft } from './reviewQueue';

/** A note on one line of the diff, sent to Atlas together with the others. */
type LineComment = ReviewCommentDraft;

interface Checkpoint { id: string; workspace: string; created_at: string; run_id?: string | null; files: Array<{ path: string; directory?: boolean }> }
interface GitStageRow { path: string; code: string; status: string; orig_path?: string }
interface GitStageStatus {
  root?: string; current?: string | null;
  staged: GitStageRow[]; unstaged: GitStageRow[]; untracked: GitStageRow[];
  clean?: boolean; counts?: { staged: number; unstaged: number; untracked: number };
}
const GIT_STAGE_LABEL: Record<string, string> = localizeTable({
  added: '新增', modified: '修改', deleted: '删除', renamed: '重命名',
  untracked: '未跟踪', conflicted: '冲突',
});
interface RunChangeHunk {
  id: string; old_start: number; old_count: number; new_start: number; new_count: number;
  status: 'pending' | 'accepted' | 'rejected'; reviewable: boolean;
}
type RunChange = RunChangeFile & { root?: string; relative_path?: string; diff_hash?: string; hunks?: RunChangeHunk[] };
interface FileRestoreTarget { id: string; workspace: string; path: string }

const STATUS: Record<RunChangeFile['status'], { label: string; tone: string }> = localizeTable({
  added: { label: t("新增"), tone: 'text-ok' },
  modified: { label: t("修改"), tone: 'text-brand' },
  deleted: { label: t("删除"), tone: 'text-danger' },
});

const normalizePath = (path: string) => path.replace(/\\/g, '/').replace(/\/$/, '');
const changeRoot = (file: RunChange) => file.root ?? file.workspace;
const changeKey = (file: RunChange) => `${changeRoot(file)}\0${normalizePath(file.path)}`;
const workspaceName = (workspace: string) => workspace.replace(/[\\/]+$/, '').split(/[\\/]/).filter(Boolean).pop() ?? '';
function samePath(left: string, right: string): boolean {
  const a = normalizePath(left);
  const b = normalizePath(right);
  return /^[A-Za-z]:\//.test(a) || /^[A-Za-z]:\//.test(b) ? a.toLowerCase() === b.toLowerCase() : a === b;
}

/** What this run changed on disk, and the snapshots that can put it back. */
export default function ChangesPanel({ runId, runStatus, apiBaseUrl, connected, onToast, onAsk, workspace, fullscreen = false, onOpenFullscreen }: {
  runId?: string; runStatus?: string; apiBaseUrl: string; connected: boolean; onToast: (text: string) => void; onAsk?: (text: string) => void | Promise<void>; workspace?: string | null;
  fullscreen?: boolean; onOpenFullscreen?: () => void;
}) {
  const [diffScope, setDiffScope] = useState<'run' | 'workspace'>('run');
  const [gitDiff, setGitDiff] = useState<{ tracked_diff: string; untracked: Array<{ path: string; status: string; diff: string; binary?: boolean; error?: string }>; tracked_truncated?: boolean } | null>(null);
  const [gitDiffError, setGitDiffError] = useState('');
  const [gitDiffReload, setGitDiffReload] = useState(0);
  const [gitStage, setGitStage] = useState<GitStageStatus | null>(null);
  const [gitStageError, setGitStageError] = useState('');
  const [gitStageBusy, setGitStageBusy] = useState('');
  const [gitStageNotice, setGitStageNotice] = useState('');
  useEffect(() => {
    if (diffScope !== 'workspace' || !workspace || !connected) return;
    let stale = false;
    setGitDiff(null); setGitDiffError('');
    const query = new URLSearchParams({ workspace });
    api<typeof gitDiff>(apiBaseUrl, `/api/workspace/git-diff?${query}`).then((result) => { if (!stale) setGitDiff(result); })
      .catch((exc) => { if (!stale) setGitDiffError(exc instanceof Error ? exc.message : String(exc)); });
    return () => { stale = true; };
  }, [diffScope, workspace, connected, apiBaseUrl, gitDiffReload]);
  useEffect(() => {
    if (diffScope !== 'workspace' || !workspace || !connected) {
      setGitStage(null); setGitStageError('');
      return;
    }
    let stale = false;
    setGitStageError('');
    api<GitStageStatus>(apiBaseUrl, `/api/git/status?${new URLSearchParams({ root: workspace })}`)
      .then((result) => { if (!stale) setGitStage(result); })
      .catch((exc) => { if (!stale) setGitStageError(exc instanceof Error ? exc.message : String(exc)); });
    return () => { stale = true; };
  }, [diffScope, workspace, connected, apiBaseUrl, gitDiffReload]);
  const stagePaths = async (action: 'stage' | 'unstage', paths: string[]) => {
    if (!workspace || !paths.length || gitStageBusy) return;
    setGitStageBusy(`${action}:${paths.join('|')}`);
    setGitStageError(''); setGitStageNotice('');
    try {
      const result = await api<GitStageStatus>(apiBaseUrl, `/api/git/${action}`, {
        method: 'POST', json: { root: workspace, paths },
      });
      setGitStage(result);
      setGitStageNotice(`${action === 'stage' ? '已暂存' : '已取消暂存'} ${paths.length} 个文件`);
      setGitDiffReload((value) => value + 1);
    } catch (exc) {
      setGitStageError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setGitStageBusy('');
    }
  };
  const [files, setFiles] = useState<RunChange[] | null>(null);
  const [open, setOpen] = useState<string[]>([]);
  const [selectedFile, setSelectedFile] = useState('');
  const [review, dispatchReview] = useReducer(reviewQueueReducer, emptyReviewQueue);
  const comments = review.items;
  useEffect(() => { dispatchReview({ type: 'reset' }); }, [runId]);
  const publishComments = async (items: LineComment[]) => {
    if (!onAsk || !items.length) return;
    try {
      await onAsk(formatReviewPrompt(items));
      dispatchReview({ type: 'published' });
      onToast(t("所有评注已提交到对话"));
    } catch (error) { dispatchReview({ type: 'failed', message: error instanceof Error ? error.message : String(error) }); }
  };
  const publishQueue = () => {
    if (!onAsk || !review.items.length || review.phase === 'publishing') return;
    dispatchReview({ type: 'publish' });
    void publishComments(review.items);
  };
  const publishNow = (draftText: string) => {
    if (!onAsk) return;
    const extra = draftText.trim()
      ? createReviewComment({ path: selectedFile || '（整体改动）', line: null, side: 'new', code: '', text: draftText.trim() })
      : null;
    const items = extra ? [...review.items, extra] : review.items;
    if (!items.length || review.phase === 'publishing') return;
    if (extra) dispatchReview({ type: 'add', item: extra });
    dispatchReview({ type: 'publish' });
    void publishComments(items);
  };
  const editComment = (id: string, text: string) => dispatchReview({ type: 'edit', id, text });
  const fileRefs = useRef<Record<string, HTMLDivElement | null>>({});
  const [error, setError] = useState('');
  const [changesReload, setChangesReload] = useState(0);
  const [restoreTargets, setRestoreTargets] = useState<Record<string, FileRestoreTarget>>({});
  const [restoreNotice, setRestoreNotice] = useState('');
  const [restoreConfirm, setRestoreConfirm] = useState('');
  const [restoringFile, setRestoringFile] = useState('');
  const [restoreError, setRestoreError] = useState('');
  const [hunkBusyId, setHunkBusyId] = useState('');
  const [hunkError, setHunkError] = useState('');
  useEffect(() => {
    if (!runId || !connected) { setFiles([]); setError(''); setSelectedFile(''); return; }
    let stale = false;
    setFiles(null);
    setError('');
    backend.getRunChanges(runId)
      .then((result) => { if (!stale) { setFiles(result as RunChange[]); setOpen(result.length === 1 ? [result[0].path] : []); setSelectedFile((current) => result.some((file) => file.path === current) ? current : result[0]?.path ?? ''); } })
      .catch((exc) => { if (!stale) { setFiles([]); setError(exc instanceof Error ? exc.message : String(exc)); } });
    return () => { stale = true; };
  }, [runId, runStatus, connected, changesReload]);
  useEffect(() => {
    if (fullscreen && selectedFile) setOpen([selectedFile]);
  }, [fullscreen, selectedFile]);

  // A run's earliest checkpoint containing a changed path is the version from before
  // that file was first edited. Only files with that concrete snapshot get a restore action.
  useEffect(() => {
    if (!runId || !connected || !files?.length) {
      setRestoreTargets({});
      setRestoreNotice('');
      return;
    }
    let stale = false;
    setRestoreTargets({});
    setRestoreNotice('');
    setRestoreConfirm('');
    setRestoreError('');
    const roots = [...new Set(files.map((file) => changeRoot(file)).filter(Boolean))];
    void Promise.all(roots.map(async (workspace) => {
      const params = new URLSearchParams({ workspace, run_id: runId });
      try {
        return { workspace, items: await api<Checkpoint[]>(apiBaseUrl, `/api/checkpoints?${params}`) };
      } catch {
        return { workspace, items: null };
      }
    })).then((groups) => {
      if (stale) return;
      const targets: Record<string, FileRestoreTarget> = {};
      const failedRoot = groups.some((group) => group.items === null);
      for (const file of files) {
        const workspace = changeRoot(file);
        const group = groups.find((item) => samePath(item.workspace, workspace));
        if (!group?.items) continue;
        const rootName = workspaceName(workspace);
        const candidates = new Set<string>();
        for (const checkpoint of group.items) {
          if (checkpoint.run_id && checkpoint.run_id !== runId) continue;
          for (const saved of checkpoint.files) {
            if (saved.directory) continue;
            if (samePath(saved.path, file.path) || (rootName && samePath(file.path, `${rootName}/${saved.path}`))) {
              candidates.add(normalizePath(saved.path));
            }
          }
        }
        // Multi-root run-change rows include the root's basename in their display path.
        // If both that path and its stripped form exist, don't guess which file to mutate.
        if (candidates.size !== 1) continue;
        const path = [...candidates][0];
        const checkpoint = group.items
          .filter((item) => (!item.run_id || item.run_id === runId)
            && item.files.some((saved) => !saved.directory && samePath(saved.path, path)))
          .sort((a, b) => a.created_at.localeCompare(b.created_at))[0];
        if (checkpoint) targets[changeKey(file)] = { id: checkpoint.id, workspace, path };
      }
      setRestoreTargets(targets);
      if (failedRoot) setRestoreNotice('部分工作目录的任务前快照无法读取；没有安全快照的文件不会提供恢复操作。');
      else if (Object.keys(targets).length < files.length) setRestoreNotice('没有找到部分文件的任务前快照；这些文件不会提供逐文件恢复操作。');
    });
    return () => { stale = true; };
  }, [apiBaseUrl, connected, files, runId]);
  // 这次运行改过的文件当前的 LSP 诊断。路径统一成正斜杠再对上；拉不到就不显示徽标。
  const [diagnostics, setDiagnostics] = useState<Record<string, RunDiagnosticsFile>>({});
  useEffect(() => {
    if (!runId || !connected) { setDiagnostics({}); return; }
    let stale = false;
    backend.getRunDiagnostics(runId)
      .then((result) => { if (!stale) setDiagnostics(Object.fromEntries(result.files.map((file) => [normalizePath(file.path), file]))); })
      .catch(() => { if (!stale) setDiagnostics({}); });
    return () => { stale = true; };
  }, [runId, runStatus, connected]);

  const toggle = (path: string) => setOpen((current) => current.includes(path) ? current.filter((item) => item !== path) : [...current, path]);
  const additions = files?.reduce((sum, file) => sum + file.additions, 0) ?? 0;
  const deletions = files?.reduce((sum, file) => sum + file.deletions, 0) ?? 0;
  const selectedIndex = files?.findIndex((file) => file.path === selectedFile) ?? -1;
  const pendingHunks = files?.reduce((sum, file) => sum + (file.hunks?.filter((hunk) => hunk.status === 'pending').length ?? 0), 0) ?? 0;
  const navigateFile = (index: number) => {
    if (!files?.length) return;
    const bounded = Math.max(0, Math.min(index, files.length - 1));
    const file = files[bounded];
    setSelectedFile(file.path);
    setOpen((current) => current.includes(file.path) ? current : [...current, file.path]);
    requestAnimationFrame(() => fileRefs.current[file.path]?.scrollIntoView({ block: 'nearest', behavior: 'smooth' }));
  };
  const restoreFile = async (file: RunChange) => {
    const key = changeKey(file);
    const target = restoreTargets[key];
    if (!target || !runId || restoringFile) return;
    if (restoreConfirm !== key) { setRestoreConfirm(key); return; }
    setRestoreConfirm('');
    setRestoringFile(key);
    setRestoreError('');
    try {
      await backend.restoreVersion(target.workspace, target.path, `checkpoint:${target.id}`);
      onToast(t(`已恢复 ${file.path} 到本次任务前的版本`));
      setChangesReload((value) => value + 1);
    } catch (exc) {
      setRestoreError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setRestoringFile('');
    }
  };
  const reviewHunk = async (file: RunChange, hunk: RunChangeHunk, action: 'accept' | 'reject') => {
    if (!runId || !file.diff_hash || !hunk.reviewable || hunkBusyId) return;
    setHunkBusyId(hunk.id);
    setHunkError('');
    try {
      await api(apiBaseUrl, `/api/runs/${encodeURIComponent(runId)}/changes/hunks/review`, {
        method: 'POST',
        json: { workspace: changeRoot(file), path: file.relative_path ?? file.path,
          hunk_id: hunk.id, action, expected_diff_hash: file.diff_hash },
      });
      setChangesReload((value) => value + 1);
      if (onAsk) {
        const decision = action === 'accept' ? '接受' : '拒绝并还原';
        try {
          await onAsk(`我已${decision}文件「${file.path}」中的差异块（旧行 ${hunk.old_start}，新行 ${hunk.new_start}）。请基于当前工作区状态继续后续工作，并不要重新应用这块决定。`);
        } catch (feedbackError) {
          onToast(t(`差异块已${decision}，但未能把结果发送给 agent：${feedbackError instanceof Error ? feedbackError.message : String(feedbackError)}`));
        }
      }
    } catch (exc) {
      setHunkError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setHunkBusyId('');
    }
  };

  const diffAction = (action: 'previous' | 'next' | 'collapse' | 'expand') => {
    window.dispatchEvent(new CustomEvent('atlas:diff-action', { detail: { action, path: selectedFile } }));
  };
  return <div className={cn('grid gap-6', fullscreen && 'min-h-full content-start')}>
    <div className="flex flex-wrap items-center gap-2" role="tablist" aria-label={t("改动来源")}>
      <button role="tab" aria-selected={diffScope === 'run'} onClick={() => setDiffScope('run')} className={cn('rounded-lg px-3 py-1.5 text-[12px]', diffScope === 'run' ? 'bg-selected text-fg' : 'text-fg-3 hover:bg-hover')}>{t(`Atlas 本次改动`)}</button>
      <button role="tab" aria-selected={diffScope === 'workspace'} onClick={() => setDiffScope('workspace')} className={cn('rounded-lg px-3 py-1.5 text-[12px]', diffScope === 'workspace' ? 'bg-selected text-fg' : 'text-fg-3 hover:bg-hover')}>{t(`工作区 Git diff（含未跟踪）`)}</button>
      {!fullscreen && <button type="button" onClick={onOpenFullscreen} className="ml-auto inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-[12px] text-fg-2 hover:bg-hover"><ExternalLink size={13} />{t("全屏 diff.open")}</button>}
      {fullscreen && diffScope === 'run' && <div className="ml-auto flex flex-wrap items-center gap-1.5">
        <button type="button" title="Ctrl+Alt+[" onClick={() => diffAction('collapse')} className="rounded-lg px-2.5 py-1.5 text-[11.5px] text-fg-2 hover:bg-hover">{t(`折叠差异块`)}</button>
        <button type="button" title="Ctrl+Alt+]" onClick={() => diffAction('expand')} className="rounded-lg px-2.5 py-1.5 text-[11.5px] text-fg-2 hover:bg-hover">{t(`展开差异块`)}</button>
        <span className="hidden text-[11px] text-fg-3 md:inline">{t(`Ctrl+Alt+↑/↓ 切换差异块`)}</span>
      </div>}
    </div>
    {diffScope === 'workspace' ? <section aria-label={t("当前工作区 Git diff")} className="grid gap-3">
      {!workspace ? <Empty title={t("没有本地工作区")} body={t("当前工作区 diff 仅支持本机 Git 仓库。")} />
        : !connected ? <Empty title={t("后端未连接")} body={t("连接 Atlas 后端后可读取工作区 Git 状态。")} />
          : gitDiffError ? <div role="alert" className="rounded-xl bg-danger-soft p-3 text-[12.5px] text-danger">{t("读取 Git diff 失败：")}{gitDiffError}<button type="button" onClick={() => setGitDiffReload((value) => value + 1)} className="ml-2 underline">{t(`重试`)}</button></div>
            : !gitDiff ? <p className="py-6 text-center text-[13px] text-fg-3">{t(`正在读取 Git 工作区状态…`)}</p>
              : <>
                <section aria-label={t("Git 暂存区")} className="grid gap-2 rounded-xl card-surface p-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <strong className="text-[12.5px] text-fg">{t(`Git 暂存区`)}</strong>
                    <span className="text-[11px] tabular-nums text-fg-3">{t(`已暂存 ${gitStage?.staged.length ?? 0} · 未暂存 ${gitStage?.unstaged.length ?? 0}`)}</span>
                    <button type="button" aria-label={t("暂存全部改动")} disabled={Boolean(gitStageBusy) || !gitStage?.unstaged.length}
                      onClick={() => void stagePaths('stage', gitStage?.unstaged.map((row) => row.path) ?? [])}
                      className="ml-auto rounded-md border border-line px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover disabled:opacity-40">{t("全部暂存")}</button>
                    <button type="button" aria-label={t("取消暂存全部改动")} disabled={Boolean(gitStageBusy) || !gitStage?.staged.length}
                      onClick={() => void stagePaths('unstage', gitStage?.staged.map((row) => row.path) ?? [])}
                      className="rounded-md border border-line px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover disabled:opacity-40">{t("全部取消暂存")}</button>
                  </div>
                  {gitStageError && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-1.5 text-[12px] text-danger">{t(`暂存操作失败：${gitStageError}`)}</p>}
                  {gitStageNotice && <p role="status" className="m-0 text-[11.5px] text-fg-3">{gitStageNotice}</p>}
                  {!gitStage ? <p role="status" className="m-0 text-[12px] text-fg-3">{t(`正在读取 Git 暂存状态…`)}</p>
                    : !gitStage.staged.length && !gitStage.unstaged.length
                      ? <p className="m-0 text-[12px] text-fg-3">{t(`暂存区和工作区都是干净的。`)}</p>
                      : <>
                        <div className="grid gap-1">
                          <span className="text-[11px] font-medium text-fg-3">{t(`已暂存（将进入下次提交）`)}</span>
                          {gitStage.staged.map((row) => <div key={`staged:${row.path}`} data-staged-file={row.path} className="flex min-w-0 items-center gap-2 rounded-md bg-sunken px-2 py-1">
                            <code className="w-6 shrink-0 text-center font-mono text-[10px] text-ok">{row.code.trim() || 'M'}</code>
                            <span className="shrink-0 text-[10.5px] text-fg-3">{GIT_STAGE_LABEL[row.status] ?? row.status}</span>
                            <code className="min-w-0 flex-1 truncate font-mono text-[11.5px] text-fg" title={row.path}>{row.path}</code>
                            <button type="button" aria-label={t(`取消暂存 ${row.path}`)} disabled={Boolean(gitStageBusy)}
                              onClick={() => void stagePaths('unstage', [row.path])}
                              className="shrink-0 rounded px-1.5 py-0.5 text-[11px] text-fg-2 hover:bg-hover disabled:opacity-40">{t("取消暂存")}</button>
                          </div>)}
                        </div>
                        <div className="grid gap-1">
                          <span className="text-[11px] font-medium text-fg-3">{t(`未暂存（工作区改动与未跟踪文件）`)}</span>
                          {gitStage.unstaged.map((row) => <div key={`unstaged:${row.path}`} data-unstaged-file={row.path} className="flex min-w-0 items-center gap-2 rounded-md px-2 py-1 hover:bg-hover">
                            <code className="w-6 shrink-0 text-center font-mono text-[10px] text-fg-3">{row.code.trim() || 'M'}</code>
                            <span className="shrink-0 text-[10.5px] text-fg-3">{GIT_STAGE_LABEL[row.status] ?? row.status}</span>
                            <code className="min-w-0 flex-1 truncate font-mono text-[11.5px] text-fg-2" title={row.path}>{row.path}</code>
                            <button type="button" aria-label={t(`暂存 ${row.path}`)} disabled={Boolean(gitStageBusy)}
                              onClick={() => void stagePaths('stage', [row.path])}
                              className="shrink-0 rounded px-1.5 py-0.5 text-[11px] text-brand hover:bg-hover disabled:opacity-40">{t("暂存")}</button>
                          </div>)}
                        </div>
                      </>}
                </section>
                <p className="m-0 text-[12px] text-fg-3">{t(`来源：当前 Git 工作树（HEAD、暂存区和未跟踪文件），与上方 Atlas 运行快照改动分开展示。`)}</p>
                {gitDiff.tracked_diff && <details open className="overflow-hidden rounded-xl card-surface"><summary className="cursor-pointer px-3 py-2 text-[12.5px] text-fg-2">{t(`已跟踪文件 diff`)}</summary><pre className="m-0 max-h-[65vh] overflow-auto border-t border-line p-3 font-mono text-[11px] leading-[1.55] text-fg-2">{gitDiff.tracked_diff}</pre></details>}
                {gitDiff.tracked_truncated && <p role="status" className="m-0 text-[12px] text-fg-3">{t(`已跟踪 diff 超过 1 MB，当前内容已截断。`)}</p>}
                {gitDiff.untracked.map((file) => <details key={file.path} open className="overflow-hidden rounded-xl card-surface"><summary className="cursor-pointer px-3 py-2 text-[12.5px] text-fg-2">{t("未跟踪 ·")} <code>{file.path}</code></summary>{file.error ? <p role="alert" className="m-0 border-t border-line p-3 text-[12px] text-danger">{t(`无法读取文件：${file.error}`)}</p> : <pre className="m-0 max-h-[55vh] overflow-auto border-t border-line p-3 font-mono text-[11px] leading-[1.55] text-fg-2">{file.diff || (file.binary ? t("二进制未跟踪文件；不展示原始内容。") : t("空文件"))}</pre>}</details>)}
                {!gitDiff.tracked_diff && !gitDiff.untracked.length && <Empty title={t("工作区干净")} body={t("Git 没有发现已跟踪改动或未跟踪文件。")} />}
              </>}
    </section> : <>
    <section onKeyDown={(event) => {
      if (!event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.nativeEvent.isComposing || (event.nativeEvent as KeyboardEvent).keyCode === 229) return;
      const target = event.target;
      if (target instanceof HTMLElement && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))) return;
      if (event.key === 'ArrowUp' && selectedIndex > 0) { event.preventDefault(); navigateFile(selectedIndex - 1); }
      else if (event.key === 'ArrowDown' && files && selectedIndex < files.length - 1) { event.preventDefault(); navigateFile(selectedIndex + 1); }
    }}>
      <h3 className="m-0 mb-2 flex items-center gap-2 text-[12.5px] font-semibold text-fg-2">
        {t("这次的改动")}{files && files.length > 0 && <span className="font-normal tabular-nums text-fg-3">{files.length} {t("个文件")} <span className="text-ok">+{additions}</span> <span className="text-danger">−{deletions}</span></span>}
      </h3>
      {!!files?.length && <div className="mb-2 flex flex-wrap items-center gap-2 rounded-lg bg-sunken px-2.5 py-2 text-[12px]">
        <span className="min-w-0 flex-1 truncate text-fg-2" title={selectedFile}>{selectedIndex + 1}/{files.length} · {selectedFile || t("选择一个文件查看")}</span>
        <span className="shrink-0 text-fg-3">{t(`${pendingHunks} 个待审核差异块`)}</span>
        <button type="button" aria-label={t("上一个改动文件")} title={t("上一个文件（Alt+↑）")} disabled={selectedIndex <= 0}
          onClick={() => navigateFile(selectedIndex - 1)} className="grid size-7 shrink-0 place-items-center rounded-md text-fg-2 hover:bg-hover disabled:opacity-40"><ChevronUp size={14} /></button>
        <button type="button" aria-label={t("下一个改动文件")} title={t("下一个文件（Alt+↓）")} disabled={selectedIndex < 0 || selectedIndex >= files.length - 1}
          onClick={() => navigateFile(selectedIndex + 1)} className="grid size-7 shrink-0 place-items-center rounded-md text-fg-2 hover:bg-hover disabled:opacity-40"><ChevronDown size={14} /></button>
      </div>}
      {error && <p role="alert" className="m-0 mb-2 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger">{error}</p>}
      {hunkError && <div role="alert" className="mb-2 flex items-center gap-2 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger"><span className="min-w-0 flex-1">{t(`Diff 审核未完成：${hunkError}`)}</span><button type="button" onClick={() => setChangesReload((value) => value + 1)} className="shrink-0 underline underline-offset-2">{t(`重新载入`)}</button></div>}
      {restoreError && <p role="alert" className="m-0 mb-2 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger">{t(`逐文件恢复失败：${restoreError}`)}</p>}
      {restoreNotice && <p role="status" className="m-0 mb-2 rounded-lg bg-sunken px-3 py-2 text-[12px] text-fg-3">{restoreNotice}</p>}
      {files === null ? <p className="py-6 text-center text-[13px] text-fg-3">{t(`正在读取改动…`)}</p>
        : files.length ? <div className="grid gap-1.5">{files.map((file) => {
          const expanded = open.includes(file.path);
          const fileDiagnostics = diagnostics[normalizePath(file.path)];
          const fileKey = changeKey(file);
          const restoreTarget = restoreTargets[fileKey];
          const active = useAtlasStore.getState();
          const activeConversation = active.conversations.find((item) => item.id === active.activeConversationId);
          const activeWorkspace = activeConversation?.worktree_path ?? activeConversation?.workspace ?? '';
          const relativePath = file.relative_path ?? file.path;
          const openPath = samePath(changeRoot(file), activeWorkspace) && file.status !== 'deleted'
            ? `${activeWorkspace.replace(/[\\/]+$/, '')}${activeWorkspace.includes('\\') ? '\\' : '/'}${relativePath.replace(/[\\/]/g, activeWorkspace.includes('\\') ? '\\' : '/')}`
            : undefined;
          return <div key={`${file.workspace}:${file.path}`} ref={(node) => { fileRefs.current[file.path] = node; }} className={cn('overflow-hidden rounded-xl card-surface', selectedFile === file.path && 'ring-1 ring-brand/50')}>
            <Tip side="left" label={<DiffFilePreview path={file.path} diff={file.diff} />}><button onClick={() => { setSelectedFile(file.path); toggle(file.path); }} aria-expanded={expanded} aria-current={selectedFile === file.path ? 'true' : undefined} className="flex w-full items-center gap-2 px-3 py-2 text-left text-[13px] hover:bg-hover">
              <ChevronRight size={13} className={cn('shrink-0 text-fg-3 transition-transform', expanded && 'rotate-90')} />
              <span aria-label={t(`文件状态：${STATUS[file.status]?.label ?? file.status}`)} className={cn('shrink-0 rounded-full bg-sunken px-2 py-0.5 text-[11px]', STATUS[file.status]?.tone)}>{STATUS[file.status]?.label ?? file.status}</span>
              <code className="min-w-0 flex-1 truncate font-mono text-[12px] text-fg" title={file.path}>{shortPath(file.path)}</code>
              {fileDiagnostics && fileDiagnostics.count > 0 && <span title={t("LSP 诊断")} className="inline-flex shrink-0 items-center gap-1.5 rounded-full bg-sunken px-2 py-0.5 text-[11px] tabular-nums text-fg-2">
                <SeverityDots diagnostics={fileDiagnostics.diagnostics as LspDiagnosticItem[]} />{fileDiagnostics.count} {t("个问题")}
              </span>}
              <span className="shrink-0 text-[11.5px] tabular-nums"><span className="text-ok">+{file.additions}</span> <span className="text-danger">−{file.deletions}</span></span>
            </button></Tip>
            {expanded && <>
              {openPath && window.atlasDesktop?.openFileInEditor && <div className="flex justify-end border-t border-line px-3 py-1.5">
                <button type="button" onClick={() => window.dispatchEvent(new CustomEvent('atlas:add-context-file', { detail: { path: relativePath } }))}
                  className="mr-2 rounded px-2 py-1 text-[11px] text-fg-2 hover:bg-hover">{t("加入消息上下文")}</button>
                <select aria-label={t(`在 IDE 中打开 ${relativePath}`)} defaultValue="" onChange={(event) => {
                  const editor = event.target.value as 'vscode' | 'cursor' | 'zed' | 'idea' | 'pycharm';
                  event.currentTarget.value = '';
                  if (!editor) return;
                  void window.atlasDesktop!.openFileInEditor!(editor, activeWorkspace, openPath).catch((error) => onToast(error instanceof Error ? error.message : String(error)));
                }} className="max-w-28 rounded border border-line bg-sunken px-1.5 py-1 text-[10.5px] text-fg-2">
                  <option value="">{t(`IDE 打开…`)}</option><option value="vscode">VS Code</option><option value="cursor">Cursor</option><option value="zed">Zed</option><option value="idea">IntelliJ IDEA</option><option value="pycharm">PyCharm</option>
                </select>
              </div>}
              <DiffView diff={file.diff} truncated={file.truncated} path={file.path} openPath={openPath} hunks={file.hunks} navigationEnabled={fullscreen && selectedFile === file.path}
                busyHunkId={hunkBusyId} onReviewHunk={(hunk, action) => void reviewHunk(file, hunk, action)} comments={onAsk ? comments.filter((comment) => comment.path === file.path) : undefined}
                onAdd={(comment) => dispatchReview({ type: 'add', item: createReviewComment(comment) })} onEdit={editComment}
                onRemove={(id) => dispatchReview({ type: 'remove', id })} />
              {restoreTarget && <div className="flex items-center gap-2 border-t border-line px-3 py-2">
                <button type="button" disabled={Boolean(restoringFile)} onClick={() => void restoreFile(file)}
                  className={cn('inline-flex h-7 items-center gap-1.5 rounded-lg px-2.5 text-[12px] disabled:opacity-50', restoreConfirm === fileKey ? 'bg-danger-soft text-danger' : 'text-fg-2 hover:bg-hover hover:text-fg')}>
                  {restoringFile === fileKey ? <LoaderCircle size={12} className="spin" /> : <RotateCcw size={12} />}
                  {restoringFile === fileKey ? t("正在恢复…") : restoreConfirm === fileKey ? t("确认恢复此文件") : t("恢复此文件到任务前")}
                </button>
                {restoreConfirm === fileKey && <span role="status" className="text-[11.5px] text-fg-3">{t(`只还原这个文件，会先保存当前版本供文件历史恢复。`)}</span>}
              </div>}
              {fileDiagnostics && fileDiagnostics.diagnostics.length > 0 && <div className="border-t border-line px-3 py-2">
                <p className="m-0 mb-1.5 text-[11.5px] text-fg-3">{t(`LSP 诊断（当前共 ${fileDiagnostics.count} 个）`)}</p>
                <DiagnosticsList diagnostics={fileDiagnostics.diagnostics as LspDiagnosticItem[]} />
                {fileDiagnostics.count > fileDiagnostics.diagnostics.length && <p className="m-0 mt-1 text-[11.5px] text-fg-3">{t(`仅显示前 20 条`)}</p>}
              </div>}
            </>}
          </div>;
        })}</div>
        : <Empty title={runId ? '这次没有改文件' : '还没有开始'} body={runId ? 'Atlas 这次只读了东西、运行了命令，或者直接回答了。' : '发出一个任务后，改过的文件会列在这里。'} />}
      </section>
    <ReviewComposer state={review} disabledReason={!connected ? '后端未连接，评注暂时不能发布。' : !onAsk ? '当前会话不支持把评注发送给 Atlas。' : undefined}
      onAdd={(text) => dispatchReview({ type: 'add', item: createReviewComment({ path: selectedFile || '（整体改动）', line: null, side: 'new', code: '', text }) })}
      onRemove={(id) => dispatchReview({ type: 'remove', id })}
      onClear={() => dispatchReview({ type: 'clear' })}
      onModeChange={(mode) => dispatchReview({ type: 'setMode', mode })}
      onPublishQueue={publishQueue}
      onPublishNow={publishNow}
      onDismissError={() => dispatchReview({ type: 'dismissError' })} />
    <Checkpoints apiBaseUrl={apiBaseUrl} connected={connected} onToast={onToast} runId={runId} workspace={workspace} refreshKey={`${runId}:${runStatus}`} />
    </>}
  </div>;
}

type DiffLine = { text: string; kind: 'add' | 'del' | 'ctx' | 'hunk'; oldNo: number | null; newNo: number | null; hunkIndex: number };
interface DiffSearchHit { lineIndex: number; start: number; end: number }

/** 诊断表和改动清单都按正斜杠对齐路径，避免 \ 与 / 混写对不上。 */
/** Unified diff lines with their old/new line numbers, read from the @@ hunk headers. */
function numberLines(diff: string): DiffLine[] {
  let oldNo = 0, newNo = 0;
  let hunkIndex = -1;
  const raw = diff.replace(/\n$/, '').split('\n');
  let skippedHeaders = 0;
  return raw.filter((line) => {
    if (skippedHeaders < 2 && (line.startsWith('--- ') || line.startsWith('+++ '))) { skippedHeaders += 1; return false; }
    return true;
  }).map((text) => {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(text);
    if (hunk) { oldNo = Number(hunk[1]); newNo = Number(hunk[2]); hunkIndex += 1; return { text, kind: 'hunk', oldNo: null, newNo: null, hunkIndex }; }
    // "\ No newline at end of file" describes the line above; it is not a line of the file.
    if (text.startsWith('\\')) return { text, kind: 'hunk', oldNo: null, newNo: null, hunkIndex };
    if (text.startsWith('+')) return { text, kind: 'add', oldNo: null, newNo: newNo++, hunkIndex };
    if (text.startsWith('-')) return { text, kind: 'del', oldNo: oldNo++, newNo: null, hunkIndex };
    return { text, kind: 'ctx', oldNo: oldNo++, newNo: newNo++, hunkIndex };
  });
}

/** 统一 diff 渲染（含行号）；InitDialog 复用它来预览 AGENTS.md 的提案差异。 */
export function DiffView({ diff, truncated, path, openPath, hunks, busyHunkId, onReviewHunk, comments, onAdd, onEdit, onRemove, navigationEnabled = false, defaultLayout = 'unified' }: {
  diff: string; truncated?: boolean; path: string; openPath?: string; hunks?: RunChangeHunk[]; busyHunkId?: string;
  navigationEnabled?: boolean;
  defaultLayout?: 'unified' | 'split';
  onReviewHunk?: (hunk: RunChangeHunk, action: 'accept' | 'reject') => void; comments?: LineComment[];
  onAdd: (comment: Omit<LineComment, 'id'>) => void; onEdit: (id: string, text: string) => void; onRemove: (id: string) => void;
}) {
  const lines = useMemo(() => numberLines(diff), [diff]);
  const [layout, setLayout] = useState(defaultLayout);
  const [wrap, setWrap] = useState(false);
  const [draft, setDraft] = useState<{ index: number; text: string } | null>(null);
  const [editing, setEditing] = useState<{ id: string; text: string } | null>(null);
  const [externalError, setExternalError] = useState('');
  const [searchText, setSearchText] = useState('');
  const [activeSearchHit, setActiveSearchHit] = useState(0);
  const searchInputId = useId();
  const searchHitRefs = useRef<Array<HTMLElement | null>>([]);
  const hunkRefs = useRef<Array<HTMLDivElement | null>>([]);
  const [activeHunk, setActiveHunk] = useState(0);
  const [collapsedHunks, setCollapsedHunks] = useState<Set<number>>(() => new Set());
  const hunkLineIndexes = useMemo(() => lines.flatMap((line, index) => line.kind === 'hunk' && line.text.startsWith('@@') ? [index] : []), [lines]);
  const commentButtonRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const commentable = Boolean(comments);
  const searchHits = useMemo<DiffSearchHit[]>(() => {
    if (!searchText) return [];
    const escaped = searchText.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const matcher = new RegExp(escaped, 'giu');
    const hits: DiffSearchHit[] = [];
    lines.forEach((line, lineIndex) => {
      if (line.kind === 'hunk') return;
      const content = line.text.slice(1);
      for (const match of content.matchAll(matcher)) {
        if (match.index !== undefined) hits.push({ lineIndex, start: match.index, end: match.index + match[0].length });
      }
    });
    return hits;
  }, [lines, searchText]);
  const searchHitsByLine = useMemo(() => {
    const grouped = new Map<number, number[]>();
    searchHits.forEach((hit, hitIndex) => {
      const indexes = grouped.get(hit.lineIndex) ?? [];
      indexes.push(hitIndex);
      grouped.set(hit.lineIndex, indexes);
    });
    return grouped;
  }, [searchHits]);
  const moveSearchHit = (direction: -1 | 1) => {
    if (!searchHits.length) return;
    setActiveSearchHit((current) => (current + direction + searchHits.length) % searchHits.length);
  };
  const moveHunk = (direction: -1 | 1) => {
    if (!hunkLineIndexes.length) return;
    setActiveHunk((current) => {
      const next = (current + direction + hunkLineIndexes.length) % hunkLineIndexes.length;
      requestAnimationFrame(() => hunkRefs.current[next]?.scrollIntoView({ block: 'start', behavior: 'smooth' }));
      return next;
    });
  };
  useEffect(() => {
    if (!navigationEnabled) return;
    const onDiffAction = (event: Event) => {
      const detail = (event as CustomEvent<{ action?: string; path?: string }>).detail;
      if (detail?.path && detail.path !== path) return;
      if (detail.action === 'previous') moveHunk(-1);
      else if (detail.action === 'next') moveHunk(1);
      else if (detail.action === 'collapse') setCollapsedHunks(new Set(hunkLineIndexes.map((_, index) => index)));
      else if (detail.action === 'expand') setCollapsedHunks(new Set());
    };
    window.addEventListener('atlas:diff-action', onDiffAction);
    return () => window.removeEventListener('atlas:diff-action', onDiffAction);
  }, [navigationEnabled, path, hunkLineIndexes]);
  useEffect(() => {
    if (searchText && searchHits.length) searchHitRefs.current[activeSearchHit]?.scrollIntoView({ block: 'center', inline: 'nearest' });
  }, [activeSearchHit, searchHits.length, searchText]);
  useEffect(() => {
    setActiveSearchHit((current) => searchHits.length ? Math.min(current, searchHits.length - 1) : 0);
  }, [searchHits.length]);
  const save = () => {
    if (!draft?.text.trim()) { setDraft(null); return; }
    const index = draft.index;
    const line = lines[index];
    onAdd({ path, line: line.newNo ?? line.oldNo, side: line.kind === 'del' ? 'old' : 'new', code: line.text.slice(1), text: draft.text.trim() });
    setDraft(null);
    requestAnimationFrame(() => commentButtonRefs.current[index]?.focus());
  };
  return <div className="max-h-96 overflow-auto bg-code py-2 font-mono text-[11.5px] leading-[1.6] shadow-[inset_0_1px_0_var(--line)]">
    <div role="group" aria-label={t("差异阅读设置")} className="mb-2 flex items-center gap-1 px-3 font-sans text-fg-2">
      <button type="button" aria-pressed={layout === 'unified'} onClick={() => setLayout('unified')} className="rounded-md px-2 py-1 hover:bg-hover">{t(`统一`)}</button>
      <button type="button" aria-pressed={layout === 'split'} onClick={() => setLayout('split')} className="rounded-md px-2 py-1 hover:bg-hover">{t(`并排`)}</button>
      <button type="button" aria-pressed={wrap} onClick={() => setWrap((value) => !value)} className="ml-auto rounded-md px-2 py-1 hover:bg-hover">{t(`自动换行`)}</button>
    </div>
    {openPath && window.atlasDesktop?.openPath && <div className="mb-1 flex justify-end px-3 font-sans">
      <button type="button" onClick={() => { setExternalError(''); void window.atlasDesktop!.openPath(openPath).then((result) => { if (result !== 'opened' && result !== 'revealed') setExternalError(`无法打开文件：${result}`); }).catch((error) => setExternalError(error instanceof Error ? error.message : String(error))); }}
        className="inline-flex min-h-7 items-center gap-1.5 rounded-md px-2 text-[11.5px] text-fg-2 hover:bg-hover hover:text-fg"><ExternalLink size={12} />{t("用默认编辑器打开")}</button>
    </div>}
    {externalError && <p role="alert" className="mx-3 my-1 rounded-md bg-danger-soft px-2 py-1 font-sans text-[11.5px] text-danger">{externalError}</p>}
    {isBinaryDiff(diff) && layout === 'unified' && <p role="status" className="m-0 px-3 py-2 font-sans text-fg-3">{t(`二进制文件 · 无文本差异预览`)}</p>}
    {layout === 'split' && <SideBySideDiff diff={diff} path={path} wrap={wrap} />}
    {layout === 'split' && commentable && <p className="mx-3 mb-0 font-sans text-fg-3">{t(`切换统一视图可添加行评论和审核差异块。`)}</p>}
    <div hidden={layout !== 'unified'}>
    <div role="search" aria-label={t("在当前文件改动中搜索")} className="mb-1 flex flex-wrap items-center gap-1.5 px-3 font-sans">
      <label htmlFor={searchInputId} className="sr-only">{t(`搜索当前文件改动`)}</label>
      <div className="flex h-7 min-w-32 flex-1 items-center gap-1.5 rounded-md bg-sunken px-2 shadow-[inset_0_0_0_1px_var(--line)] focus-within:shadow-[inset_0_0_0_1px_var(--brand)]">
        <Search size={12} aria-hidden="true" className="shrink-0 text-fg-3" />
        <input id={searchInputId} type="search" value={searchText} autoComplete="off" spellCheck={false}
          onChange={(event) => { setSearchText(event.target.value); setActiveSearchHit(0); }}
          onKeyDown={(event) => {
            // Navigation is scoped to this input; comment fields keep their own Ctrl/Meta+Enter and Escape behavior.
            if (isSubmitEnter(event)) { event.preventDefault(); moveSearchHit(event.shiftKey ? -1 : 1); }
            else if (!event.defaultPrevented && !isImeComposing(event) && event.key === 'Escape' && searchText) { event.preventDefault(); setSearchText(''); setActiveSearchHit(0); }
          }}
          placeholder={t("搜索 diff 文本")}
          className="min-w-0 flex-1 bg-transparent text-[11.5px] text-fg outline-none placeholder:text-fg-3" />
        {searchText && <button type="button" aria-label={t("清空 diff 搜索")} onClick={() => { setSearchText(''); setActiveSearchHit(0); }}
          className="grid h-5 w-5 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={11} /></button>}
      </div>
      <span role="status" aria-live="polite" aria-atomic="true" className="min-w-20 text-right text-[11px] tabular-nums text-fg-3">
        {searchText ? searchHits.length ? t(`${activeSearchHit + 1} / ${searchHits.length} 项`) : t("0 / 0 · 无结果") : t("输入文本搜索")}
      </span>
      <button type="button" aria-label={t("上一个 diff 搜索命中")} title={t("上一个命中（Shift+Enter）")} disabled={!searchHits.length}
        onClick={() => moveSearchHit(-1)} className="grid h-7 w-7 place-items-center rounded-md text-fg-2 hover:bg-hover disabled:cursor-not-allowed disabled:opacity-40"><ChevronUp size={14} /></button>
      <button type="button" aria-label={t("下一个 diff 搜索命中")} title={t("下一个命中（Enter）")} disabled={!searchHits.length}
        onClick={() => moveSearchHit(1)} className="grid h-7 w-7 place-items-center rounded-md text-fg-2 hover:bg-hover disabled:cursor-not-allowed disabled:opacity-40"><ChevronDown size={14} /></button>
      {hunkLineIndexes.length > 1 && <>
        <span className="ml-1 text-[10.5px] text-fg-3">{t(`差异块 ${Math.min(activeHunk + 1, hunkLineIndexes.length)}/${hunkLineIndexes.length}`)}</span>
        <button type="button" aria-label={t("上一个差异块")} title={t("上一个差异块")} onClick={() => moveHunk(-1)} className="grid h-7 w-7 place-items-center rounded-md text-fg-2 hover:bg-hover"><ChevronUp size={14} /></button>
        <button type="button" aria-label={t("下一个差异块")} title={t("下一个差异块")} onClick={() => moveHunk(1)} className="grid h-7 w-7 place-items-center rounded-md text-fg-2 hover:bg-hover"><ChevronDown size={14} /></button>
      </>}
    </div>
    {lines.map((line, index) => {
      if (line.hunkIndex >= 0 && collapsedHunks.has(line.hunkIndex) && !(line.kind === 'hunk' && line.text.startsWith('@@'))) return null;
      const number = line.newNo ?? line.oldNo;
      const notes = comments?.filter((comment) => comment.line === number && comment.side === (line.kind === 'del' ? 'old' : 'new') && line.kind !== 'hunk') ?? [];
      const lineHitIndexes = searchHitsByLine.get(index) ?? [];
      const lineContent = line.kind === 'hunk' ? line.text : line.text.slice(1);
      const highlighted: ReactNode[] = [];
      let cursor = 0;
      for (const hitIndex of lineHitIndexes) {
        const hit = searchHits[hitIndex];
        if (hit.start > cursor) highlighted.push(lineContent.slice(cursor, hit.start));
        highlighted.push(<mark key={`search-${hitIndex}`} ref={(node) => { searchHitRefs.current[hitIndex] = node; }}
          aria-current={activeSearchHit === hitIndex ? 'true' : undefined}
          className={cn('rounded-sm', activeSearchHit === hitIndex ? 'bg-warn-soft text-fg ring-1 ring-warn' : 'bg-brand-soft text-inherit')}>
          {lineContent.slice(hit.start, hit.end)}
        </mark>);
        cursor = hit.end;
      }
      if (lineHitIndexes.length) highlighted.push(lineContent.slice(cursor));
      return <div key={index} ref={line.kind === 'hunk' && line.text.startsWith('@@') ? (node) => { hunkRefs.current[line.hunkIndex] = node; } : undefined}>
        <div className={cn('group flex', line.kind === 'add' ? 'bg-ok-soft text-fg' : line.kind === 'del' ? 'bg-danger-soft text-fg' : line.kind === 'hunk' ? 'text-fg-3' : 'text-fg-2')}>
          <span className="w-9 shrink-0 pr-1.5 text-right text-fg-3 select-none tabular-nums">{line.kind === 'hunk' ? '' : number}</span>
          {commentable && line.kind !== 'hunk'
            ? <button ref={(node) => { commentButtonRefs.current[index] = node; }} aria-label={t(`评论第 ${number} 行`)} onClick={() => setDraft({ index, text: '' })}
              className="grid w-4 shrink-0 place-items-center text-brand opacity-0 group-hover:opacity-100 focus:opacity-100"><MessageSquarePlus size={11} /></button>
            : <span className="w-4 shrink-0" />}
          <span title={line.kind === 'hunk' ? undefined : lineContent} className={cn('min-w-0 flex-1 pr-3', wrap ? 'whitespace-pre-wrap break-all' : 'whitespace-pre')}>{line.kind === 'hunk' ? line.text || ' ' : <>{line.text.slice(0, 1)}{lineHitIndexes.length ? highlighted : line.text.slice(1) || ' '}</>}</span>
          {line.kind === 'hunk' && line.text.startsWith('@@') && <button type="button" aria-expanded={!collapsedHunks.has(line.hunkIndex)} aria-label={t(`${collapsedHunks.has(line.hunkIndex) ? '展开' : '折叠'}差异块 ${line.hunkIndex + 1}`)}
            onClick={() => setCollapsedHunks((current) => { const next = new Set(current); if (next.has(line.hunkIndex)) next.delete(line.hunkIndex); else next.add(line.hunkIndex); return next; })}
            className="mr-2 shrink-0 rounded px-1.5 py-0.5 font-sans text-[10.5px] text-fg-3 hover:bg-hover">{collapsedHunks.has(line.hunkIndex) ? t("展开") : t("折叠")}</button>}
        </div>
        {line.kind === 'hunk' && line.text.startsWith('@@') && (() => {
          const hunk = hunks?.[line.hunkIndex];
          if (!hunk) return null;
          return <div className="flex items-center gap-2 border-y border-line/60 bg-sunken/50 px-3 py-1 font-sans text-[11.5px]" aria-label={t(`差异块 ${line.hunkIndex + 1} 审核`)}>
            <span className="min-w-0 flex-1 text-fg-3">{t(`差异块 ${line.hunkIndex + 1} · ${hunk.status === 'accepted' ? '已接受' : hunk.status === 'rejected' ? '已拒绝' : '待审核'}`)}</span>
            {hunk.status === 'pending' && <>
              <button type="button" aria-label={t(`接受差异块 ${line.hunkIndex + 1}`)} disabled={!hunk.reviewable || busyHunkId === hunk.id}
                onClick={() => onReviewHunk?.(hunk, 'accept')} className="inline-flex min-h-7 items-center gap-1 rounded-md px-2 text-ok hover:bg-ok-soft disabled:cursor-not-allowed disabled:opacity-45">
                {busyHunkId === hunk.id ? <LoaderCircle size={12} className="spin" /> : <ThumbsUp size={12} />}{t("接受")}
              </button>
              <button type="button" aria-label={t(`拒绝差异块 ${line.hunkIndex + 1}`)} disabled={!hunk.reviewable || busyHunkId === hunk.id}
                onClick={() => onReviewHunk?.(hunk, 'reject')} className="inline-flex min-h-7 items-center gap-1 rounded-md px-2 text-danger hover:bg-danger-soft disabled:cursor-not-allowed disabled:opacity-45">
                <ThumbsDown size={12} />{t("拒绝")}
              </button>
            </>}
            {hunk.status === 'accepted' && <Check size={13} aria-hidden="true" className="text-ok" />}
            {!hunk.reviewable && hunk.status === 'pending' && <span className="text-fg-3">{t(`此差异块不可安全审核`)}</span>}
          </div>;
        })()}
        {notes.map((note) => <div key={note.id} className="mx-3 my-1 flex items-start gap-2 rounded-lg bg-overlay px-2.5 py-1.5 font-sans text-[12px] text-fg shadow-[inset_0_0_0_1px_var(--line)]">
          {editing?.id === note.id
            ? <div className="min-w-0 flex-1">
              <textarea autoFocus value={editing.text} onChange={(event) => setEditing({ id: note.id, text: event.target.value })} rows={2} aria-label={t("编辑行评论")}
                className="w-full resize-y rounded-md bg-sunken px-2 py-1.5 text-[12px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--brand)]" />
              <div className="mt-1 flex justify-end gap-2 text-[11.5px]"><button onClick={() => setEditing(null)} className="text-fg-3 hover:text-fg">{t(`取消`)}</button>
                <button disabled={!editing.text.trim()} onClick={() => { onEdit(note.id, editing.text.trim()); setEditing(null); }} className="text-brand disabled:opacity-50">{t(`保存`)}</button></div>
            </div>
            : <span className="min-w-0 flex-1 whitespace-pre-wrap">{note.text}</span>}
          {editing?.id !== note.id && <button aria-label={t("编辑这条评论")} onClick={() => setEditing({ id: note.id, text: note.text })} className="shrink-0 text-fg-3 hover:text-fg"><Pencil size={12} /></button>}
          <button aria-label={t("删除这条评论")} onClick={() => onRemove(note.id)} className="shrink-0 text-fg-3 hover:text-fg"><X size={12} /></button>
        </div>)}
        {draft?.index === index && <div className="mx-3 my-1 grid gap-1.5 font-sans">
          <textarea autoFocus value={draft.text} onChange={(event) => setDraft({ index, text: event.target.value })} rows={2} placeholder={t("这一行要怎么改？")} aria-label={t("评论内容")}
              onKeyDown={(event) => { if (event.defaultPrevented || isImeComposing(event)) return; if (isSubmitEnter(event) && (event.ctrlKey || event.metaKey)) { event.preventDefault(); save(); } if (event.key === 'Escape') { event.preventDefault(); setDraft(null); } }}
            className="rounded-lg bg-overlay px-2.5 py-1.5 text-[12.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--brand)]" />
          <div className="flex justify-end gap-2 text-[12px]">
            <button onClick={() => setDraft(null)} className="text-fg-3 hover:text-fg">{t(`取消`)}</button>
            <button onClick={save} disabled={!draft.text.trim()} className="primary-fill h-6 rounded-md px-2 disabled:opacity-50">{t(`添加评论`)}</button>
          </div>
        </div>}
      </div>;
    })}
    </div>
    {truncated && <div className="px-3 pt-1 text-fg-3">{t(`改动太大，只显示了前一部分。`)}</div>}
  </div>;
}

/** Shadow snapshots Atlas takes before changing files; restoring one puts those files back. */
function Checkpoints({ apiBaseUrl, connected, onToast, runId, workspace, refreshKey }: { apiBaseUrl: string; connected: boolean; onToast: (text: string) => void; runId?: string; workspace?: string | null; refreshKey: string }) {
  const [items, setItems] = useState<Checkpoint[] | null>(null);
  const [confirm, setConfirm] = useState('');
  const [restoring, setRestoring] = useState('');
  const [error, setError] = useState('');
  const invoke = <T,>(name: string, inputs: Record<string, unknown> = {}) =>
    api<{ result: T }>(apiBaseUrl, `/api/agent/capabilities/${name}/invoke`, { method: 'POST', json: inputs }).then((body) => body.result);
  useEffect(() => {
    if (!connected) return;
    let stale = false;
    api<Checkpoint[]>(apiBaseUrl, `/api/checkpoints${workspace ? `?workspace=${encodeURIComponent(workspace)}` : ''}`)
      .then((result) => {
        if (stale) return;
        // This run's snapshots first, then the newest of the rest.
        const sorted = [...result].sort((a, b) => Number(b.run_id === runId) - Number(a.run_id === runId) || b.created_at.localeCompare(a.created_at));
        setItems(sorted);
        setError('');
      })
      .catch((exc) => { if (!stale) { setItems([]); setError(exc instanceof Error ? exc.message : String(exc)); } });
    return () => { stale = true; };
  }, [apiBaseUrl, connected, refreshKey, runId, workspace]);

  const restore = async (checkpoint: Checkpoint) => {
    if (confirm !== checkpoint.id) { setConfirm(checkpoint.id); return; }
    setConfirm('');
    setRestoring(checkpoint.id);
    try {
      const result = await invoke<{ restored?: unknown[] }>('workspace.checkpoint.restore', { checkpoint_id: checkpoint.id });
      onToast(t(`已恢复 ${Array.isArray(result.restored) ? result.restored.length : fileCount(checkpoint)} 个文件`));
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setRestoring(''); }
  };

  return <section>
    <h3 className="m-0 mb-1 text-[12.5px] font-semibold text-fg-2">{t(`快照恢复`)}</h3>
    <p className="m-0 mb-2 text-[12px] leading-[1.6] text-fg-3">{t(`Atlas 改文件前会先存一份快照。恢复只还原文件，不会撤销命令、网络请求或数据库改动。`)}</p>
    {!connected ? <Empty title={t("后端没有连接")} body={t("连上 Atlas 后端后才能查看快照。")} />
      : items === null ? <p className="py-6 text-center text-[13px] text-fg-3">{t(`正在读取快照…`)}</p>
      : <div className="grid gap-2">
        {error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger">{error}</p>}
        {items.slice(0, 30).map((checkpoint) => <div key={checkpoint.id} className="card-surface flex items-center gap-3 rounded-xl p-3">
          <History size={16} className="shrink-0 text-fg-3" />
          <span className="min-w-0 flex-1">
            <b className="block truncate text-[13px] font-medium text-fg" title={checkpoint.workspace}>{checkpoint.workspace.split(/[\\/]/).filter(Boolean).pop() ?? checkpoint.workspace}</b>
            <small className="block truncate text-[12px] text-fg-3" title={checkpoint.files.map((file) => file.path).join('\n')}>
              {runId && checkpoint.run_id === runId && <span className="text-brand">{t(`这次任务 · `)}</span>}{relativeTime(checkpoint.created_at)}，{checkpoint.files.map((file) => file.path.split(/[\\/]/).pop()).slice(0, 3).join('、')}{fileCount(checkpoint) > 3 ? t(` 等 ${fileCount(checkpoint)} 个`) : ''}
            </small>
          </span>
          <button onClick={() => void restore(checkpoint)} disabled={Boolean(restoring)}
            className={cn('inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-[12.5px] disabled:opacity-50', confirm === checkpoint.id ? 'bg-danger-soft text-danger' : 'text-fg-2 hover:bg-hover hover:text-fg')}>
            {restoring === checkpoint.id ? <LoaderCircle size={13} className="spin" /> : <RotateCcw size={13} />}{confirm === checkpoint.id ? t("确认恢复") : t("恢复")}
          </button>
        </div>)}
        {!items.length && !error && <Empty title={t("还没有快照")} body={t("Atlas 修改文件时会自动留一份，出了问题可以在这里退回去。")} icon={<FileDiff size={20} />} />}
      </div>}
  </section>;
}

const fileCount = (checkpoint: Checkpoint) => checkpoint.files.filter((file) => !file.directory).length;

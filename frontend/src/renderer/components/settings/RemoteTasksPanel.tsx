import { t } from '../../services/i18n';
import { useEffect, useMemo, useState } from 'react';
import { api } from '../../services/api';
import DateTimePicker from '../DateTimePicker';
import { usePanelAlive } from './panelLifecycle';

type Environment = { alias: string; hostname?: string; user?: string; workspace: string; tags: string[]; setup_command: string; github_repository: string; web_setup_url: string };
type Attempt = { id: string; status: string; started_at: string; finished_at: string; exit_code: number | null; log: string; diff: string };
type RemoteTask = { id: string; environment: string; workspace: string; command: string; status: string; scheduled_at: string; next_run_at: string; interval_seconds: number; attempts: Attempt[] };
const field = 'min-w-0 rounded-lg border border-line bg-sunken px-3 py-2 text-[12px] text-fg';

export default function RemoteTasksPanel({ apiBaseUrl, onToast }: { apiBaseUrl: string; onToast: (text: string) => void }) {
  const alive = usePanelAlive();
  const [hosts, setHosts] = useState<Environment[]>([]);
  const [tasks, setTasks] = useState<RemoteTask[]>([]);
  const [snapshots, setSnapshots] = useState<Array<{ id: string; environment: string; conversation_id: string; created_at: string; message_count: number; diff_bytes: number; permissions: string }>>([]);
  const [selected, setSelected] = useState('');
  const [filter, setFilter] = useState('');
  const [draft, setDraft] = useState<Environment>({ alias: '', workspace: '', tags: [], setup_command: '', github_repository: '', web_setup_url: '' });
  const [command, setCommand] = useState('');
  const [schedule, setSchedule] = useState('');
  const [interval, setInterval] = useState('');
  const [conversation, setConversation] = useState('');
  const [snapshotId, setSnapshotId] = useState('');
  const [localWorkspace, setLocalWorkspace] = useState('');
  const [busy, setBusy] = useState(false);
  const [opened, setOpened] = useState<Record<string, string>>({});
  const refresh = async () => {
    const [envResult, taskResult, snapshotResult] = await Promise.all([
      api<{ environments: Environment[] }>(apiBaseUrl, `/api/remote-tasks/environments?q=${encodeURIComponent(filter)}`),
      api<{ tasks: RemoteTask[] }>(apiBaseUrl, `/api/remote-tasks?environment=${encodeURIComponent(selected)}`),
      api<{ snapshots: typeof snapshots }>(apiBaseUrl, '/api/remote-tasks/snapshots'),
    ]);
    if (!alive.current) return;
    setHosts(envResult.environments); setTasks(taskResult.tasks); setSnapshots(snapshotResult.snapshots);
    if (!selected && envResult.environments[0]) setSelected(envResult.environments[0].alias);
  };
  useEffect(() => { void refresh().catch((error) => { if (alive.current) onToast(error instanceof Error ? error.message : String(error)); }); }, [alive, apiBaseUrl, filter, selected]);
  useEffect(() => { const timer = window.setInterval(() => { void api<{ tasks: RemoteTask[] }>(apiBaseUrl, `/api/remote-tasks?environment=${encodeURIComponent(selected)}`).then((result) => { if (alive.current) setTasks(result.tasks); }).catch(() => undefined); }, 3000); return () => window.clearInterval(timer); }, [alive, apiBaseUrl, selected]);
  const activeEnv = useMemo(() => hosts.find((item) => item.alias === selected), [hosts, selected]);
  const saveEnv = async () => {
    setBusy(true);
    try { await api(apiBaseUrl, '/api/remote-tasks/environments', { method: 'PUT', json: { ...draft, tags: draft.tags } }); await refresh(); onToast(t("远端环境已保存在本机")); }
    catch (error) { onToast(error instanceof Error ? error.message : String(error)); } finally { setBusy(false); }
  };
  const selectEnv = (alias: string) => { setSelected(alias); const item = hosts.find((host) => host.alias === alias); if (item) setDraft({ ...item, tags: [...item.tags] }); };
  const testEnv = async () => { if (!selected) return; setBusy(true); try { const result = await api<{ ok: boolean; detail: string; os?: string }>(apiBaseUrl, `/api/remote-tasks/environments/${encodeURIComponent(selected)}/test`, { method: 'POST' }); onToast(result.ok ? t(`SSH 已连接：${result.os} · ${result.detail}`) : t(`SSH 连接失败：${result.detail}`)); } catch (error) { onToast(error instanceof Error ? error.message : String(error)); } finally { setBusy(false); } };
  const submitTask = async (override?: string) => {
    const text = override ?? command; if (!selected || !text.trim()) return;
    setBusy(true);
    try { await api(apiBaseUrl, '/api/remote-tasks', { method: 'POST', json: { environment: selected, command: text, scheduled_at: schedule ? new Date(schedule).toISOString() : '', interval_seconds: Number(interval) || 0, session_snapshot_id: snapshotId } }); setCommand(''); await refresh(); onToast(schedule ? t("远端定时任务已排程") : t("已提交远端任务")); }
    catch (error) { onToast(error instanceof Error ? error.message : String(error)); } finally { setBusy(false); }
  };
  const snapshot = async () => {
    try { const result = await api<{ snapshot: { id: string; message_count: number } }>(apiBaseUrl, '/api/remote-tasks/snapshots', { method: 'POST', json: { environment: selected, conversation_id: conversation } }); await refresh(); onToast(t(`本机会话快照已保存（${result.snapshot.message_count} 条消息）`)); }
    catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
  };
  const act = async (taskId: string, action: 'cancel' | 'retry') => { try { await api(apiBaseUrl, `/api/remote-tasks/${taskId}/${action}`, { method: 'POST' }); await refresh(); } catch (error) { onToast(error instanceof Error ? error.message : String(error)); } };
  const apply = async (taskId: string, attemptId: string) => { try { await api(apiBaseUrl, `/api/remote-tasks/${taskId}/attempts/${attemptId}/apply`, { method: 'POST', json: { workspace: localWorkspace } }); onToast(t("Git 补丁已应用到本机工作区")); } catch (error) { onToast(error instanceof Error ? error.message : String(error)); } };
  const label = (status: string) => ({ queued: '排队中', running: '运行中', scheduled: '已排程', completed: '已完成', failed: '失败', cancelled: '已取消' }[status] ?? status);
  return <section className="grid gap-4 rounded-xl border border-line p-4" aria-label={t("自托管远端任务")}>
    <header><h3 className="m-0 text-[14px] font-semibold text-heading">{t(`自托管远端任务（SSH / ZeroTier）`)}</h3><p className="mb-0 mt-1 text-[11.5px] leading-relaxed text-fg-3">{t(`Atlas 云端执行服务当前不可用。任务由本机 Atlas 通过 SSH 派发到你的机器；SSH 密钥、端口和主机验证沿用本机 ~/.ssh/config，不会上传或复制到 Atlas。`)}</p></header>
    <div className="grid gap-2 rounded-lg bg-sunken p-3">
      <div className="flex flex-wrap gap-2"><input aria-label={t("筛选远端环境")} value={filter} onChange={(event) => setFilter(event.target.value)} placeholder={t("按主机、用户、标签、工作区筛选环境")} className={`${field} flex-1`} /><select aria-label={t("执行环境")} value={selected} onChange={(event) => selectEnv(event.target.value)} className={field}><option value="">{t(`选择 SSH Host`)}</option>{hosts.map((host) => <option key={host.alias} value={host.alias}>{host.alias} · {host.hostname}</option>)}</select><button type="button" disabled={!selected || busy} onClick={() => void testEnv()} className="rounded-lg border border-line px-3 text-[12px] hover:bg-hover">{t(`测试 SSH`)}</button></div>
      <div className="grid gap-2 sm:grid-cols-2"><label className="grid gap-1 text-[11px] text-fg-3">{t("工作区（SSH URI）")}<input value={draft.workspace} onChange={(event) => setDraft({ ...draft, alias: selected, workspace: event.target.value })} placeholder={t("ssh://alias/home/user/project 或 ssh://alias/D:/project")} className={field} /></label><label className="grid gap-1 text-[11px] text-fg-3">{t("环境标签（逗号分隔）")}<input value={draft.tags.join(', ')} onChange={(event) => setDraft({ ...draft, alias: selected, tags: event.target.value.split(',').map((tag) => tag.trim()).filter(Boolean) })} placeholder="linux, gpu, node20" className={field} /></label><label className="grid gap-1 text-[11px] text-fg-3">{t("初始化命令（可留空）")}<input value={draft.setup_command} onChange={(event) => setDraft({ ...draft, alias: selected, setup_command: event.target.value })} placeholder={t("例如：uv sync")} className={field} /></label><label className="grid gap-1 text-[11px] text-fg-3">{t("GitHub Web Setup：仓库")}<input value={draft.github_repository} onChange={(event) => setDraft({ ...draft, alias: selected, github_repository: event.target.value })} placeholder={t("owner/repo 或仓库 URL")} className={field} /></label><label className="grid gap-1 text-[11px] text-fg-3 sm:col-span-2">{t("Web Setup 页面 URL")}<input value={draft.web_setup_url} onChange={(event) => setDraft({ ...draft, alias: selected, web_setup_url: event.target.value })} placeholder={t("https://…（保存在本机环境配置）")} className={field} /></label></div>
      <div className="flex flex-wrap gap-2"><button type="button" disabled={!selected || !draft.workspace.trim() || busy} onClick={() => void saveEnv()} className="rounded-lg bg-brand px-3 py-2 text-[12px] font-medium text-white disabled:opacity-50">{t(`保存环境`)}</button><button type="button" disabled={!activeEnv?.setup_command || busy} onClick={() => void submitTask(activeEnv?.setup_command)} className="rounded-lg border border-line px-3 py-2 text-[12px] hover:bg-hover disabled:opacity-50">{t(`运行初始化命令`)}</button>{activeEnv?.github_repository && <a className="rounded-lg border border-line px-3 py-2 text-[12px] text-fg-2" href={`https://github.com/${activeEnv.github_repository.replace(/^https?:\/\/github\.com\//, '').replace(/\.git$/, '')}`} target="_blank" rel="noreferrer">{t(`打开 GitHub 仓库`)}</a>}{activeEnv?.web_setup_url && <a className="rounded-lg border border-line px-3 py-2 text-[12px] text-fg-2" href={activeEnv.web_setup_url} target="_blank" rel="noreferrer">{t(`打开 Web Setup`)}</a>}</div>
    </div>
    <div className="grid gap-2 rounded-lg border border-line p-3"><h4 className="m-0 text-[12px] font-medium text-heading">{t(`提交任务与计划运行`)}</h4><textarea value={command} onChange={(event) => setCommand(event.target.value)} rows={3} placeholder={t("远端 shell 命令，例如：git status --short && pytest -q")} className={field} /><div className="grid gap-2 sm:grid-cols-3"><label className="grid gap-1 text-[11px] text-fg-3">{t("附加会话快照")}<select value={snapshotId} onChange={(event) => setSnapshotId(event.target.value)} className={field}><option value="">{t(`不附加`)}</option>{snapshots.filter((item) => item.environment === selected).map((item) => <option key={item.id} value={item.id}>{t(`${item.created_at} · ${item.message_count} 条历史`)}</option>)}</select></label><DateTimePicker label={t("运行时间")} value={schedule} onChange={setSchedule} /><label className="grid gap-1 text-[11px] text-fg-3">{t("重复间隔（秒；需同时设置运行时间）")}<input type="number" min="0" value={interval} onChange={(event) => setInterval(event.target.value)} placeholder={t("0 = 单次")} className={field} /></label><div className="flex items-end"><button type="button" disabled={!selected || !command.trim() || busy} onClick={() => void submitTask()} className="w-full rounded-lg bg-brand px-3 py-2 text-[12px] font-medium text-white disabled:opacity-50">{schedule ? t("保存计划任务") : t("立即运行")}</button></div></div></div>
    <div className="grid gap-2 rounded-lg border border-line p-3"><h4 className="m-0 text-[12px] font-medium text-heading">{t(`会话迁移快照`)}</h4><p className="m-0 text-[11px] text-fg-3">{t(`保存最近 80 条 user/assistant 历史、工作区 URI、Git status 与相对 HEAD 的补丁到本机 Atlas 数据目录，之后可将快照关联到任务。不会复制 SSH 私钥或 Atlas 凭据；任务在所选 SSH 用户权限下运行。`)}</p><div className="flex gap-2"><input value={conversation} onChange={(event) => setConversation(event.target.value)} placeholder={t("会话 ID（留空保存工作区快照）")} className={`${field} flex-1`} /><button type="button" disabled={!selected} onClick={() => void snapshot()} className="rounded-lg border border-line px-3 text-[12px]">{t(`保存快照`)}</button></div>{snapshots.slice(0, 4).map((item) => <div key={item.id} className="text-[10px] text-fg-3">{t(`${item.environment} · ${item.created_at} · ${item.message_count} 条历史 · 工作区 diff ${item.diff_bytes} 字节 · ${item.permissions}`)}</div>)}</div>
    <div className="grid gap-2"><div className="flex flex-wrap items-center gap-2"><h4 className="m-0 flex-1 text-[12px] font-medium text-heading">{t(`任务与 attempt 日志 / diff`)}</h4><input aria-label={t("本机补丁应用目录")} value={localWorkspace} onChange={(event) => setLocalWorkspace(event.target.value)} placeholder={t("本机 Git 仓库绝对路径，用于应用 diff")} className={`${field} flex-1`} /></div>{tasks.map((task) => <article key={task.id} className="grid gap-2 rounded-lg border border-line p-3"><div className="flex flex-wrap items-center gap-2 text-[11px]"><b className="text-heading">{task.environment}</b><span>{label(task.status)}</span><span className="min-w-0 flex-1 truncate text-fg-3">{task.command}</span>{['queued', 'running', 'scheduled'].includes(task.status) ? <button type="button" onClick={() => void act(task.id, 'cancel')} className="rounded border border-line px-2 py-1">{t(`取消`)}</button> : <button type="button" onClick={() => void act(task.id, 'retry')} className="rounded border border-line px-2 py-1">{t(`再运行一次`)}</button>}</div>{task.next_run_at && <div className="text-[10px] text-fg-3">{t(`下次运行：${task.next_run_at} ${task.interval_seconds ? `· 每 ${task.interval_seconds} 秒重复` : ''}`)}</div>}{task.attempts.map((attempt, index) => { const key = `${task.id}:${attempt.id}`; const show = opened[key] === 'open'; return <div key={attempt.id} className="grid gap-1 rounded bg-sunken p-2"><button type="button" onClick={() => setOpened({ ...opened, [key]: show ? '' : 'open' })} className="flex text-left text-[10px] text-fg-2">Attempt {task.attempts.length - index} · {label(attempt.status)} · exit {attempt.exit_code ?? '…'} <span className="ml-auto">{show ? t("收起") : t("查看日志与 diff")}</span></button>{show && <><pre className="max-h-44 overflow-auto whitespace-pre-wrap text-[10px] text-fg-2">{attempt.log || t("暂无日志")}</pre><pre className="max-h-64 overflow-auto whitespace-pre text-[10px] text-fg-2">{attempt.diff || t("此 attempt 没有检测到 Git diff")}</pre>{attempt.diff && <button type="button" disabled={!localWorkspace.trim()} onClick={() => void apply(task.id, attempt.id)} className="justify-self-start rounded-lg bg-brand px-3 py-1.5 text-[11px] text-white disabled:opacity-50">{t(`审查后应用到本机工作区`)}</button>}</>}</div>; })}</article>)}{!tasks.length && <p className="m-0 text-[11px] text-fg-3">{t(`当前筛选条件下没有远端任务。`)}</p>}</div>
    <p className="m-0 text-[10px] leading-relaxed text-fg-3">{t(`凭据与权限边界：本机 SSH config/agent 负责 HostName、Port、User、IdentityFile 和 known_hosts；Atlas 本地数据只保存环境标签与路径、任务日志、补丁和会话快照。远端命令以所选 SSH 用户权限执行，Atlas 不另加审批限制。计划任务需要本机 Atlas 后端保持运行；关机时不会在云端继续运行。`)}</p>
  </section>;
}

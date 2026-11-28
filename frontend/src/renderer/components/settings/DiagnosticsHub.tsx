import { t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { api } from '../../services/api';
import { cn } from '../../ui/cn';
import styles from '../../App.module.css';
import LocalMaintenancePanel from './LocalMaintenancePanel';
import CapabilityPanel from './CapabilityPanel';
import RunReplayPanel from './RunReplayPanel';
import ToolTracePanel from './ToolTracePanel';
import ModelRoutesPanel from './ModelRoutesPanel';
import PlanSimulatePanel from './PlanSimulatePanel';
import { usePanelAlive } from './panelLifecycle';

type SourceRow = { key: string; value: unknown; sources: Array<{ source: string; value: unknown; active: boolean }> };
type AlertRow = { id: string; category: string; title: string; detail: string; target: string; read: boolean; created_at: string };
type TaskRow = { id: string; kind: string; name: string; status: string; stoppable?: boolean; cpu_percent?: number | null; memory_bytes?: number | null; model?: string; duration_ms?: number; input_tokens?: number; output_tokens?: number; cached_tokens?: number; recent_tools?: Array<{ name: string; duration_ms: number; running?: boolean }> };
type ModelTrace = { request_id: string; run_id: string; model: string; provider: string; endpoint: string; started_at: string; status: string; duration_ms: number | null; total_duration_ms?: number | null; ttft_ms: number | null; retry_count: number; error_category?: string | null; error_detail?: string | null; request_params?: Record<string, unknown> };
type StorageCategory = { id: string; label: string; bytes: number; file_count: number; clearable: boolean };

export default function DiagnosticsHub({ apiBaseUrl, workspacePath = '' }: { apiBaseUrl: string; workspacePath?: string }) {
  const alive = usePanelAlive();
  const [tab, setTab] = useState<'sources' | 'alerts' | 'debug' | 'tasks' | 'maintenance' | 'capabilities' | 'replay' | 'tools' | 'routes' | 'simulate' | 'model-traces'>('sources');
  const [sources, setSources] = useState<SourceRow[]>([]);
  const [alerts, setAlerts] = useState<AlertRow[]>([]);
  const [tasks, setTasks] = useState<TaskRow[]>([]);
  const [unread, setUnread] = useState(0);
  const [queueLength, setQueueLength] = useState(0);
  const [error, setError] = useState('');
  const [sourceQuery, setSourceQuery] = useState('');
  const [loading, setLoading] = useState(true);
  const [updateChannel, setUpdateChannel] = useState<'release' | 'source'>(() => localStorage.getItem('atlas.preference.update-channel') === 'source' ? 'source' : 'release');
  const [releaseSource, setReleaseSource] = useState(() => localStorage.getItem('atlas.preference.release-source') ?? '');
  const [releaseStatus, setReleaseStatus] = useState('');
  const [modelTraces, setModelTraces] = useState<ModelTrace[]>([]);
  const [modelTraceQuery, setModelTraceQuery] = useState('');
  const [storageCategories, setStorageCategories] = useState<StorageCategory[]>([]);
  const [storageMessage, setStorageMessage] = useState('');
  const refresh = useCallback(async () => {
    try {
      const [sourceData, alertData, taskData] = await Promise.all([
        api<{ sources: SourceRow[] }>(apiBaseUrl, `/api/diagnostics/config-sources${workspacePath ? `?root=${encodeURIComponent(workspacePath)}` : ''}`),
        api<{ alerts: AlertRow[]; unread: number }>(apiBaseUrl, '/api/diagnostics/alerts'),
        api<{ tasks: TaskRow[]; event_queue_length: number }>(apiBaseUrl, '/api/diagnostics/tasks'),
      ]);
      if (!alive.current) return;
      setSources(sourceData.sources); setAlerts(alertData.alerts); setUnread(alertData.unread); setTasks(taskData.tasks); setQueueLength(taskData.event_queue_length); setError('');
    } catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setLoading(false); }
  }, [alive, apiBaseUrl, workspacePath]);
  const refreshModelTraces = useCallback(async (query = modelTraceQuery) => {
    const result = await api<{ traces: ModelTrace[] }>(apiBaseUrl, `/api/diagnostics/model-traces?q=${encodeURIComponent(query)}`);
    if (alive.current) setModelTraces(result.traces);
  }, [alive, apiBaseUrl, modelTraceQuery]);
  const refreshStorage = useCallback(async () => {
    const result = await api<{ categories: StorageCategory[] }>(apiBaseUrl, '/api/maintenance/storage');
    if (alive.current) setStorageCategories(result.categories);
  }, [alive, apiBaseUrl]);
  useEffect(() => { void refresh(); const timer = window.setInterval(() => { if (tab === 'debug' || tab === 'tasks') void refresh(); }, 1500); return () => window.clearInterval(timer); }, [refresh, tab]);
  useEffect(() => { const select = (event: Event) => { const next = (event as CustomEvent<string>).detail; if (next === 'sources' || next === 'alerts' || next === 'debug' || next === 'tasks' || next === 'maintenance' || next === 'capabilities' || next === 'replay' || next === 'tools' || next === 'routes' || next === 'simulate' || next === 'model-traces') setTab(next); }; window.addEventListener('atlas:diagnostics-tab', select); return () => window.removeEventListener('atlas:diagnostics-tab', select); }, []);
  useEffect(() => { if (tab === 'model-traces') void refreshModelTraces().catch((exc) => setError(exc instanceof Error ? exc.message : String(exc))); if (tab === 'maintenance') void refreshStorage().catch((exc) => setError(exc instanceof Error ? exc.message : String(exc))); }, [tab, refreshModelTraces, refreshStorage]);
  const markRead = async (id: string) => { await api(apiBaseUrl, `/api/diagnostics/alerts/${encodeURIComponent(id)}/read`, { method: 'POST' }); await refresh(); };
  const stop = async (id: string) => { await api(apiBaseUrl, `/api/diagnostics/tasks/${encodeURIComponent(id)}/stop`, { method: 'POST' }); await refresh(); };
  const tabs = [['sources', '配置来源树'], ['alerts', `告警中心${unread ? ` (${unread})` : ''}`], ['capabilities', '能力体检'], ['tools', '工具调用追踪'], ['model-traces', '模型请求轨迹'], ['routes', '模型路由'], ['simulate', '发送前预演'], ['replay', '运行回放'], ['debug', '实时调试'], ['tasks', '任务管理器'], ['maintenance', '日志与存储维护']] as const;
  const shownSources = sources.filter(row => row.key.toLowerCase().includes(sourceQuery.trim().toLowerCase()));
  return <section className={styles.settingsCard} aria-label={t("状态与诊断中心")}>
    <h2>{t(`状态与诊断中心`)}</h2>
    <nav aria-label={t("诊断工具")} className="mb-3 flex flex-wrap gap-0.5 rounded-lg bg-sunken p-[3px] shadow-[inset_0_0_0_1px_var(--line)]">
      {tabs.map(([id, label]) => <button key={id} type="button" onClick={() => { setTab(id); void refresh(); }}
        aria-current={tab === id}
        className={cn('pressable inline-flex h-8 items-center rounded-md px-2.5 text-[12px]', tab === id ? 'bg-raised text-fg shadow-sm' : 'text-fg-3 hover:text-fg')}>{label}</button>)}
    </nav>
    {error && <p role="alert" className="m-0 text-danger [overflow-wrap:anywhere]">{t(`读取诊断数据失败：${error}`)}</p>}
    {tab === 'capabilities' && <CapabilityPanel apiBaseUrl={apiBaseUrl}/>}
    {tab === 'tools' && <ToolTracePanel apiBaseUrl={apiBaseUrl}/>}
    {tab === 'routes' && <ModelRoutesPanel apiBaseUrl={apiBaseUrl}/>}
    {tab === 'simulate' && <PlanSimulatePanel apiBaseUrl={apiBaseUrl}/>}
    {tab === 'replay' && <RunReplayPanel apiBaseUrl={apiBaseUrl}/>}
    {tab === 'model-traces' && <section className="grid gap-2 rounded-xl border border-line p-3" aria-label={t("模型请求轨迹")}>
      <p className="m-0 text-[11px] text-fg-3">{t(`本地查看请求摘要、首字延迟和重试次数。提示词与密钥不会写入诊断轨迹或随请求上传。`)}</p>
      <form className="flex gap-2" onSubmit={(event) => { event.preventDefault(); void refreshModelTraces(modelTraceQuery).catch((exc) => setError(String(exc))); }}><input aria-label={t("筛选模型请求轨迹")} value={modelTraceQuery} onChange={(event) => setModelTraceQuery(event.target.value)} placeholder={t("模型、供应商、状态或错误")} className="min-w-0 flex-1 rounded border border-line bg-surface px-2 py-1 text-[11px]"/><button className="rounded border border-line px-2 py-1 text-[11px]" type="submit">{t(`筛选`)}</button></form>
      <ul className="m-0 grid max-h-80 gap-1 overflow-auto p-0">{modelTraces.map((trace) => <li key={trace.request_id} className="list-none rounded bg-sunken p-2 text-[10.5px]"><b>{trace.model}</b> · {trace.provider} · {trace.status}<div>{t(`${trace.ttft_ms == null ? 'TTFT 未记录' : `TTFT ${trace.ttft_ms} ms`} · 总耗时 ${trace.total_duration_ms ?? trace.duration_ms ?? '运行中'} ms · 重试 ${trace.retry_count}`)}</div><div className="break-all text-fg-3">{trace.started_at} · run {trace.run_id} · request {trace.request_id}</div>{trace.error_category && <div className="break-all text-danger">{trace.error_category}: {trace.error_detail}</div>}</li>)}</ul>
      {!modelTraces.length && <p className="m-0 text-[11px] text-fg-3">{t(`没有匹配的模型请求记录。`)}</p>}
    </section>}
    {tab === 'sources' && <>
      <p className="mt-0 mb-2 text-[11.5px] text-fg-3">{t(`展示本机配置文件中的值及覆盖顺序。敏感值已隐藏；项目 .atlas/ 和命令行覆盖会在工作区/启动参数来源中标注。`)}</p>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <input type="search" aria-label={t("搜索配置项")} value={sourceQuery} onChange={(event) => setSourceQuery(event.target.value)}
          className="w-full max-w-sm" placeholder={t("按配置项名称搜索")} />
        <span role="status" className="text-[12px] tabular-nums text-fg-2">{loading ? t("正在读取配置…") : t(`${shownSources.length} 项配置`)}</span>
      </div>
      <div className="set-list max-h-80 scroll-contain overflow-auto" aria-label={t("配置来源")}>
        {shownSources.map((row) => <div key={row.key} className="set-row items-start">
          <div className="grid min-w-0 gap-1 text-[11.5px]">
            <code className="font-mono font-medium text-fg [overflow-wrap:anywhere]">{row.key}</code>
            <div className="text-fg-2 [overflow-wrap:anywhere]">{t(`生效值：${String(row.value)}`)}</div>
            {row.sources.map((source) => <div key={source.source} className={cn('min-w-0 [overflow-wrap:anywhere]', source.active ? 'text-brand' : 'text-fg-3')}>
              <span aria-hidden>{source.active ? '✓' : '↳'}</span> <code className="font-mono">{source.source}</code>：{String(source.value)}{!source.active && t("（被覆盖）")}
            </div>)}
          </div>
        </div>)}
      </div>
      {!loading && !error && !shownSources.length && <p className="mt-2 mb-0 text-[12px] text-fg-2">{sourceQuery.trim() ? t("没有匹配的配置项。") : t("还没有配置来源。")}</p>}
    </>}
    {tab === 'alerts' && <>
      <p className="mt-0 mb-2 text-[11.5px] tabular-nums text-fg-3">{t(`未读 ${unread} 条 · 本机保留最近 500 条告警。`)}</p>
      <div className="set-list max-h-80 scroll-contain overflow-auto" aria-label={t("告警列表")}>
        {alerts.map((alert) => <div key={alert.id} className="set-row items-start">
          <div className="grid min-w-0 gap-1 text-[12px]">
            <div className="flex min-w-0 items-center justify-between gap-2"><strong className="min-w-0 truncate text-fg">{alert.title}</strong><time className="shrink-0 text-[10px] tabular-nums text-fg-3">{new Date(alert.created_at).toLocaleString()}</time></div>
            <p className="m-0 whitespace-pre-wrap text-[11.5px] text-fg-2 [overflow-wrap:anywhere]">{alert.detail}</p>
            <div className="flex flex-wrap gap-2">
              <button type="button" onClick={() => void markRead(alert.id)} disabled={alert.read} className="pressable h-8 rounded-lg px-2 text-[11px] text-brand hover:bg-hover disabled:opacity-45">{alert.read ? t("已读") : t("标记已读")}</button>
              <button type="button" onClick={() => window.dispatchEvent(new CustomEvent('atlas:open-diagnostics-settings'))} className="pressable h-8 rounded-lg px-2 text-[11px] text-fg-3 hover:bg-hover hover:text-fg">{t(`跳到诊断设置`)}</button>
            </div>
          </div>
          <span className={cn('shrink-0 text-[11px]', alert.read ? 'text-fg-3' : 'text-warn')}>{alert.read ? t("已读") : t("未读")}</span>
        </div>)}
      </div>
      {!alerts.length && <p className="mt-2 mb-0 text-[12px] text-fg-3">{t(`暂无历史告警。`)}</p>}
    </>}
    {tab === 'debug' && <div className="scroll-contain max-h-80 overflow-auto rounded-xl bg-sunken p-3 font-mono text-[11.5px] tabular-nums text-fg-2" role="log">
      <div>{t(`运行阶段：${tasks.some((task) => task.status === 'running') ? '正在执行工具/模型任务' : '空闲'}`)}</div>
      <div>{t(`后台活动：${tasks.length}`)}</div>
      <div>{t(`事件队列长度：${queueLength}`)}</div>
      {tasks.filter((task) => task.model).map((task) => <div key={task.id} className="[overflow-wrap:anywhere]">{t(`最近模型请求：${task.model} · 耗时 ${task.duration_ms ?? '未知'} ms · input ${task.input_tokens ?? '未知'} / output ${task.output_tokens ?? '未知'} token · 缓存命中 ${task.cached_tokens ?? '未知'}`)}</div>)}
      {tasks.flatMap((task) => task.recent_tools ?? []).slice(-8).map((tool, index) => <div key={`${tool.name}:${index}`} className="[overflow-wrap:anywhere]">{t(`工具调用：${tool.name} · ${tool.duration_ms} ms${tool.running ? ' · 运行中' : ''}`)}</div>)}
      <ul className="m-0 mt-1 grid gap-0.5 pl-4 text-fg-3">{tasks.map((task) => <li key={task.id} className="[overflow-wrap:anywhere]">{task.kind} · {task.status} · {task.name}</li>)}</ul>
    </div>}
    {tab === 'tasks' && <>
      <p className="mt-0 mb-2 text-[11.5px] tabular-nums text-fg-3">{t(`活动任务 ${tasks.length} · CPU/内存未暴露时显示“未知”。`)}</p>
      <div className="set-list" aria-label={t("后台任务列表")}>
        {tasks.map((task) => <div key={`${task.kind}:${task.id}`} className="set-row">
          <div className="grid min-w-0 gap-0.5 text-[12px]">
            <span className="min-w-0 truncate"><strong className="text-fg">{task.kind}</strong> · <span className="text-fg-2">{task.name}</span></span>
            <small className="tabular-nums">{t(`${task.status} · CPU ${task.cpu_percent ?? '未知'} · 内存 ${task.memory_bytes == null ? '未知' : `${Math.round(task.memory_bytes / 1048576)} MB`}`)}</small>
          </div>
          {task.stoppable ? <button type="button" onClick={() => void stop(task.id)} className="pressable h-8 rounded-lg bg-danger-soft px-2.5 text-[12px] text-danger">{t(`结束`)}</button> : null}
        </div>)}
      </div>
      {!tasks.length && <p className="mt-2 mb-0 text-[12px] text-fg-3">{t(`当前没有后台活动。`)}</p>}
    </>}
    {tab === 'maintenance' && <>
      <section className="grid gap-2 rounded-xl border border-line p-3" aria-label={t("分类存储占用与安全清理")}><h3 className="m-0 text-[13px] font-medium">{t(`分类存储占用`)}</h3><p className="m-0 text-[11px] text-fg-3">{t(`会话日志与媒体产物只统计；清理按钮仅适用于可再生缓存和临时文件。数据库、配置和凭据始终保留。`)}</p>
        {storageCategories.map((category) => <div key={category.id} className="flex items-center gap-2 text-[11px]"><span className="min-w-0 flex-1">{t(`${category.label} · ${category.file_count} 个文件 · ${(category.bytes / 1048576).toFixed(1)} MB`)}</span>{category.clearable && <button type="button" className="rounded border border-line px-2 py-1" onClick={() => { if (!window.confirm(t(`清理${category.label}？此操作不可撤销。`))) return; void api<{ released_bytes: number }>(apiBaseUrl, '/api/maintenance/storage/clear', { method: 'POST', json: { category: category.id, confirm: true } }).then((result) => { setStorageMessage(`清理完成，释放 ${(result.released_bytes / 1048576).toFixed(1)} MB。`); return refreshStorage(); }).catch((exc) => setError(exc instanceof Error ? exc.message : String(exc))); }}>{t(`清理`)}</button>}</div>)}
        <button type="button" className="justify-self-start rounded border border-line px-2 py-1 text-[11px]" onClick={() => void refreshStorage()}>{t(`重新扫描`)}</button>{storageMessage && <p role="status" className="m-0 text-[11px] text-brand">{storageMessage}</p>}
      </section>
      <LocalMaintenancePanel apiBaseUrl={apiBaseUrl} />
    </>}
    <div className="mt-4 grid gap-2" aria-label={t("更新通道设置")}>
      <span className="text-[12px] font-medium text-fg-2">{t(`更新与版本生命周期`)}</span>
      <div className="set-list">
        <div className="set-row">
          <div className="min-w-0"><label htmlFor="update-channel" className="text-fg">{t(`更新通道`)}</label><small>{t(`发布版使用 GitHub Releases；源码供开发调试`)}</small></div>
          <span className="w-[180px] min-w-0"><select id="update-channel" value={updateChannel} onChange={(event) => { const channel = event.target.value as 'release' | 'source'; setUpdateChannel(channel); localStorage.setItem('atlas.preference.update-channel', channel); window.dispatchEvent(new Event('atlas:update-settings-changed')); }} className="h-9 w-full rounded-lg border border-line bg-[var(--sunken)] px-2 text-[12px] text-fg outline-none focus:border-brand"><option value="release">{t(`发布版`)}</option><option value="source">{t(`源码（开发者）`)}</option></select></span>
        </div>
        {updateChannel === 'release' && <>
          <div className="set-row settings-adaptive-row items-start">
            <div className="min-w-0"><label htmlFor="release-source" className="text-fg">{t(`最新版本 API 地址`)}</label><small className="[overflow-wrap:anywhere]">{t(`此工作副本没有配置 GitHub origin remote 或 release 仓库元数据。填入 Atlas 仓库 Releases API 地址后，桌面端会自动检查更新。`)}</small></div>
            <span className="w-[260px] min-w-0"><input id="release-source" aria-label={t("发布源地址")} value={releaseSource} onChange={(event) => setReleaseSource(event.target.value)} onBlur={() => { localStorage.setItem('atlas.preference.release-source', releaseSource.trim()); window.dispatchEvent(new Event('atlas:update-settings-changed')); }} placeholder="https://api.github.com/repos/<owner>/<repo>/releases/latest" className="h-9 w-full rounded-lg border border-line bg-sunken px-2 text-[11.5px] text-fg placeholder:text-fg-3 outline-none focus:border-brand" /></span>
          </div>
          <div className="set-row">
            <div className="min-w-0"><div className="text-fg">{t(`立即检查发布版更新`)}</div><small>{t(`只读请求 GitHub Releases API`)}</small></div>
            <button type="button" onClick={() => { localStorage.setItem('atlas.preference.release-source', releaseSource.trim()); void window.atlasDesktop?.checkReleaseUpdate?.(releaseSource.trim()).then((status) => setReleaseStatus(status.error ?? (status.available ? `发现版本 ${status.latest}` : `当前版本 ${status.current}，没有新版本`))).catch((exc) => setReleaseStatus(String(exc))); }} className="pressable h-8 rounded-lg bg-sunken px-2.5 text-[11px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)] hover:bg-hover hover:text-fg">{t(`立即检查发布版更新`)}</button>
          </div>
        </>}
      </div>
      {releaseStatus && <p role="status" className="m-0 text-[11px] text-fg-3 [overflow-wrap:anywhere]">{releaseStatus}</p>}
    </div>
  </section>;
}

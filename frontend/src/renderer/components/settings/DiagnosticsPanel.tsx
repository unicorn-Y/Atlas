import { t } from '../../services/i18n';
import { useEffect, useState } from 'react';
import { api } from '../../services/api';
import styles from '../../App.module.css';
import { cn } from '../../ui/cn';
import DiagnosticsHub from './DiagnosticsHub';
import ModelTrajectoryPanel from '../diagnostics/ModelTrajectoryPanel';
import { usePanelAlive } from './panelLifecycle';

type DiagnosticCheck = {
  id: string;
  label: string;
  status: 'ok' | 'warning' | 'error' | 'unknown' | string;
  detail: string;
};

type DiagnosticReport = {
  schema_version: number;
  generated_at: string;
  summary: { status: string; check_count: number; warning_count: number; error_count: number };
  checks: DiagnosticCheck[];
  privacy: {
    local_only: boolean;
    network_requests: number;
    uploaded: boolean;
    secrets_included: boolean;
    paths_included: boolean;
  };
};

type DiagnosticPreferences = { channel: 'off' | 'github' | 'custom'; custom_url: string; diagnostic_fields: string[]; local_export_enabled: boolean; network_upload_enabled: false };

/** One renderer/desktop boot failure recorded by `/api/diagnostics/startup-failures`. */
type StartupFailure = {
  id: string;
  code: string;
  message: string;
  path: string;
  hint: string;
  occurred_at: string;
  source: string;
};

async function saveReport(report: DiagnosticReport, fields: string[], apiBaseUrl: string): Promise<string | null> {
  const diagnostics: Record<string, unknown> = {};
  if (fields.includes('summary')) diagnostics.summary = report.summary;
  if (fields.includes('checks')) diagnostics.checks = report.checks;
  if (fields.includes('app_info')) diagnostics.app_info = { platform: window.atlasDesktop?.platform ?? navigator.platform, locale: navigator.language };
  if (fields.includes('model_traces')) diagnostics.model_traces = (await api<{ traces: unknown[] }>(apiBaseUrl, '/api/diagnostics/model-traces')).traces;
  if (fields.includes('storage')) diagnostics.storage = (await api<{ categories: unknown[] }>(apiBaseUrl, '/api/maintenance/storage')).categories;
  const bundle = {
    schema_version: 1,
    kind: 'atlas-local-bug-bundle',
    created_at: new Date().toISOString(),
    app: { platform: window.atlasDesktop?.platform ?? navigator.platform, locale: navigator.language },
    diagnostics,
    privacy: '本地生成；不含模型凭据、配置内容或本机路径；由用户选择是否分享。',
  };
  const payload = `${JSON.stringify(bundle, null, 2)}\n`;
  const name = `atlas-bug-bundle-${new Date().toISOString().slice(0, 10)}.json`;
  const save = window.atlasDesktop?.saveBugBundle;
  if (save) return save(payload, name);
  const blob = new Blob([payload], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a'); anchor.href = url; anchor.download = name; anchor.click(); URL.revokeObjectURL(url);
  return 'browser-download';
}

function checkTone(status: string): { dot: string; text: string; label: string } {
  if (status === 'ok') return { dot: 'bg-ok', text: 'text-ok', label: t("正常") };
  if (status === 'warning') return { dot: 'bg-warn', text: 'text-warn', label: t("提示") };
  if (status === 'error') return { dot: 'bg-danger', text: 'text-danger', label: t("错误") };
  return { dot: 'bg-fg-3', text: 'text-fg-3', label: t("未知") };
}

// Behavior reference: Claude Code's /doctor and /status diagnostics are local,
// user-inspectable status surfaces: https://code.claude.com/docs/en/commands
export default function DiagnosticsPanel({ apiBaseUrl, workspacePath = '' }: { apiBaseUrl: string; workspacePath?: string }) {
  const alive = usePanelAlive();
  const [report, setReport] = useState<DiagnosticReport | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [modelProbe, setModelProbe] = useState<{ ok: boolean; message: string } | null>(null);
  const [probingModel, setProbingModel] = useState(false);
  const [openingDashboard, setOpeningDashboard] = useState(false);
  const [safeMode, setSafeMode] = useState(false);
  const [rememberSafeMode, setRememberSafeMode] = useState(false);
  const [restartingSafeMode, setRestartingSafeMode] = useState(false);
  const [traceActive, setTraceActive] = useState(false);
  const [nativeAction, setNativeAction] = useState('');
  const [preferences, setPreferences] = useState<DiagnosticPreferences>({ channel: 'off', custom_url: '', diagnostic_fields: ['summary', 'checks'], local_export_enabled: true, network_upload_enabled: false });
  const [preferenceMessage, setPreferenceMessage] = useState('');
  const [bundleBusy, setBundleBusy] = useState(false);
  const [bundlePath, setBundlePath] = useState('');
  const [bundleId, setBundleId] = useState('');
  const [startupFailures, setStartupFailures] = useState<StartupFailure[]>([]);

  useEffect(() => {
    void api<DiagnosticPreferences>(apiBaseUrl, '/api/feedback/diagnostics-preferences').then((value) => {
      if (alive.current) setPreferences(value);
    }).catch(() => undefined);
  }, [alive, apiBaseUrl]);

  useEffect(() => {
    void api<{ failures: StartupFailure[] }>(apiBaseUrl, '/api/diagnostics/startup-failures?limit=5')
      .then((value) => { if (alive.current) setStartupFailures(value.failures ?? []); })
      .catch(() => undefined);
  }, [alive, apiBaseUrl]);

  const savePreferences = async (next: DiagnosticPreferences) => {
    setPreferences(next);
    try {
      const saved = await api<DiagnosticPreferences>(apiBaseUrl, '/api/feedback/diagnostics-preferences', { method: 'PUT', json: next });
      if (alive.current) { setPreferences(saved); setPreferenceMessage(t('偏好已保存在本机；Atlas 不会自动上传诊断数据。')); }
    } catch (reason) { if (alive.current) setError(reason instanceof Error ? reason.message : String(reason)); }
  };

  const createBundle = async () => {
    setBundleBusy(true);
    setError(null);
    try {
      const result = await api<{ path: string; bytes: number; logs: string[]; diagnostics_id?: string }>(apiBaseUrl, '/api/diagnostics/bundle', { method: 'POST' });
      if (!alive.current) return;
      setBundlePath(result.path);
      setBundleId(result.diagnostics_id ?? '');
      setMessage(t(`含日志诊断包已生成：${result.path}（${result.logs.length} 个日志文件）`));
    } catch (reason) {
      if (alive.current) setError(t(`生成诊断包失败：${reason instanceof Error ? reason.message : String(reason)}`));
    } finally {
      if (alive.current) setBundleBusy(false);
    }
  };

  useEffect(() => {
    void Promise.all([window.atlasDesktop?.getSafeMode?.(), window.atlasDesktop?.getSafeModePreference?.()])
      .then(([active, preferred]) => {
        if (!alive.current) return;
        setSafeMode(active === true); setRememberSafeMode(preferred === true);
      }).catch(() => undefined);
  }, [alive]);

  const setRemember = async (enabled: boolean) => {
    setRememberSafeMode(enabled);
    try { await window.atlasDesktop?.setSafeModePreference?.(enabled); }
    catch (reason) { if (alive.current) { setRememberSafeMode(!enabled); setError(reason instanceof Error ? reason.message : String(reason)); } }
  };
  const restart = async (safe: boolean) => {
    setRestartingSafeMode(true); setError(null);
    try {
      await window.atlasDesktop?.restartBackend?.(safe);
      if (!alive.current) return;
      setSafeMode(safe); setRememberSafeMode(safe); setMessage(safe ? t("正在以安全模式重启后端…") : t("正在正常重启后端…"));
    }
    catch (reason) { if (alive.current) setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { if (alive.current) setRestartingSafeMode(false); }
  };

  const refresh = async () => {
    setLoading(true);
    setError(null);
    setMessage(null);
    try {
      const next = await api<DiagnosticReport>(apiBaseUrl, '/api/diagnostics');
      if (!alive.current) return;
      setReport(next);
    } catch (reason) {
      if (!alive.current) return;
      setError(reason instanceof Error ? reason.message : String(reason));
      setReport(null);
    } finally {
      if (alive.current) setLoading(false);
    }
  };

  useEffect(() => { void refresh(); }, [alive, apiBaseUrl]);

  const copyReport = async () => {
    if (!report) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(report, null, 2));
      setMessage(t("诊断报告已复制。"));
    } catch {
      setMessage(t("无法访问剪贴板；可以选中下方报告文本并手动复制。"));
    }
  };
  const copyDiagnostics = async () => {
    // One compact payload a user can paste into a report: report summary,
    // bundle/startup diagnostic ids and platform facts. No paths or secrets.
    const payload = {
      diagnostics_id: bundleId || null,
      startup_failure_id: startupFailures[0]?.id ?? null,
      generated_at: report?.generated_at ?? null,
      status: report?.summary ?? null,
      platform: window.atlasDesktop?.platform ?? navigator.platform,
      locale: navigator.language,
      checks: report?.checks?.map((check) => ({ id: check.id, status: check.status, detail: check.detail })) ?? [],
      startup_failures: startupFailures.map((failure) => ({
        id: failure.id, code: failure.code, occurred_at: failure.occurred_at,
      })),
    };
    try {
      await navigator.clipboard.writeText(JSON.stringify(payload, null, 2));
      setMessage(t("诊断信息（含诊断 ID）已复制。"));
    } catch {
      setMessage(t("无法访问剪贴板；请使用下方诊断报告文本框手动复制。"));
    }
  };

  const probeModel = async () => {
    setProbingModel(true); setModelProbe(null);
    try { setModelProbe(await api(apiBaseUrl, '/api/settings/test-connection', { method: 'POST', json: {} })); }
    catch (reason) { setModelProbe({ ok: false, message: reason instanceof Error ? reason.message : String(reason) }); }
    finally { setProbingModel(false); }
  };
  const openDashboard = async () => {
    setOpeningDashboard(true);
    setError(null);
    try {
      const access = await api<{ url: string }>(apiBaseUrl, '/api/dashboard/access', { method: 'POST', json: {} });
      const opened = await window.atlasDesktop?.openExternal?.(access.url);
      if (!opened) throw new Error(t("系统浏览器未能打开本地控制台网址。"));
      setMessage(t("已在系统浏览器打开本地控制台。"));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally { setOpeningDashboard(false); }
  };
  const captureHeap = async () => {
    setError(null); setNativeAction('heap');
    try { const saved = await window.atlasDesktop?.captureHeapSnapshot?.(); setMessage(saved ? t(`Heap Snapshot 已保存：${saved}`) : t("已取消导出。")); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setNativeAction(''); }
  };
  const toggleTrace = async () => {
    setError(null); setNativeAction('trace');
    try {
      if (!traceActive) { await window.atlasDesktop?.startPerformanceTrace?.(); setTraceActive(true); setMessage(t("性能追踪已开始；复现问题后停止并导出。")); }
      else { const saved = await window.atlasDesktop?.stopPerformanceTrace?.(); setTraceActive(false); setMessage(saved ? t(`性能追踪已保存：${saved}`) : t("性能追踪已停止，未保存文件。")); }
    } catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setNativeAction(''); }
  };
  const advice = (check: DiagnosticCheck) => {
    if (check.status === 'ok') return '';
    if (check.id === 'backend') return t("建议重启 Atlas 后端并查看启动日志。");
    if (check.id.startsWith('component:')) return t("可在设置中重试对应组件；MCP 项请检查服务器配置和启动日志。");
    if (check.id.includes('config') || check.id === 'user_settings') return t("先备份本机配置，再使用设置面板修复格式或恢复有效配置。");
    if (check.id === 'model_config') return t("检查设置中的模型和凭据，然后运行模型连通性测试。");
    if (check.id === 'python_dependencies') return t("在 Atlas 的 Python 环境中重新安装项目依赖。");
    if (check.id === 'disk_space') return t("清理数据盘空间后重新启动 Atlas。");
    if (check.id === 'network_proxy') return t("如果当前网络需要代理，请设置 HTTP(S)_PROXY 后重试。");
    return check.detail;
  };

  return <div className={styles.settingsPage}>
    <section className={styles.settingsCard} aria-label={t("诊断报告")}>
    <div className={styles.settingsCardHeading}>
      <h2>{t(`诊断报告`)}</h2>
      <div className="flex flex-wrap gap-2">
        <button className={styles.settingsActionSecondary} type="button" disabled={openingDashboard} onClick={() => void openDashboard()}>
          {openingDashboard ? t("正在打开…") : t("打开本地控制台")}
        </button>
        <button className={styles.settingsActionSecondary} type="button" disabled={loading} onClick={() => void refresh()}>
          {loading ? t("检查中…") : t("刷新检查")}
        </button>
      </div>
    </div>
    <p>{t(`诊断报告只读取本机后端状态和配置文件格式，不上传报告。密钥、令牌、配置内容和本机路径不会写入报告。单独点击模型连通性测试时，会向当前模型发送一条短测试请求。`)}</p>
    <div className="set-list my-3" aria-label={t("安全模式控制")}>
      <div className="set-row">
        <div className="min-w-0">
          <div className="text-fg">{t(`后端当前${safeMode ? '以安全模式运行' : '以正常模式运行'}`)}</div>
          <small>{safeMode ? t("安全模式会跳过 MCP、市场技能、插件和扩展的自动启动。") : t("正常模式会加载全部已启用的组件。")}</small>
        </div>
        <button className={styles.settingsActionSecondary} type="button" disabled={restartingSafeMode} onClick={() => void restart(!safeMode)}>
          {restartingSafeMode ? t("正在重启…") : safeMode ? t("正常重启") : t("以安全模式重启")}
        </button>
      </div>
      <div className="set-row">
        <div className="min-w-0"><div className="text-fg">{t(`下次仍以安全模式启动`)}</div><small>{t(`重启后保留这个选择`)}</small></div>
        <button type="button" role="switch" aria-checked={rememberSafeMode} aria-label={t("下次仍以安全模式启动")} className="switch" onClick={() => void setRemember(!rememberSafeMode)} />
      </div>
    </div>
    {error && <p className={styles.settingsError} role="alert">{error}</p>}
    {message && <p role="status" className="text-[12.5px] text-fg-2 [overflow-wrap:anywhere]">{message}</p>}
    {report && <div aria-live="polite">
      <p className={report.summary.status === 'ok' ? styles.settingsSuccess : styles.settingsStatus} role="status">
        {t("检查于")} {new Date(report.generated_at).toLocaleString()} · <span className="tabular-nums">{t(`${report.summary.check_count} 项，${report.summary.warning_count} 个提示，${report.summary.error_count} 个错误`)}</span>
      </p>
      <div className="set-list my-3">
        {report.checks.map((check) => {
          const tone = checkTone(check.status);
          return <div key={check.id} className="set-row items-start">
            <div className="grid min-w-0 gap-1">
              <div className="flex flex-wrap items-center gap-2">
                <i className={cn('size-1.5 shrink-0 rounded-full', tone.dot)} aria-hidden />
                <strong className="text-[13px] font-medium text-fg">{check.label}</strong>
                <code className="rounded-md bg-code px-1.5 py-0.5 font-mono text-[10.5px] text-fg-3 [overflow-wrap:anywhere]">{check.id}</code>
              </div>
              <small className="[overflow-wrap:anywhere]">{check.detail}</small>
              {advice(check) && <small className="text-fg-3 [overflow-wrap:anywhere]">{t(`建议：${advice(check)}`)}</small>}
            </div>
            <span className={cn('shrink-0 text-[11.5px]', tone.text)}>{tone.label}</span>
          </div>;
        })}
      </div>
      <div className="my-3 flex flex-wrap gap-2">
        <button className={styles.settingsActionSecondary} type="button" disabled={probingModel} onClick={() => void probeModel()}>{probingModel ? t("测试模型连接中…") : t("测试模型连通性")}</button>
        <button className={styles.settingsActionSecondary} type="button" onClick={() => void copyReport()}>{t(`复制 JSON`)}</button>
        <button className={styles.settingsActionSecondary} type="button" onClick={() => void copyDiagnostics()}>{t(`复制诊断 ID 与摘要`)}</button>
        <button className={styles.settingsActionSecondary} type="button" disabled={!preferences.local_export_enabled} onClick={() => void saveReport(report, preferences.diagnostic_fields, apiBaseUrl).then((path) => setMessage(path ? (path === 'browser-download' ? t("脱敏缺陷包已生成；请在浏览器下载列表中选择保存或分享。") : t(`脱敏缺陷包已保存在本机：${path}`)) : t("已取消保存。"))).catch((reason) => setError(reason instanceof Error ? reason.message : String(reason)))}>{t(`导出脱敏 Bug Bundle`)}</button>
        <button className={styles.settingsActionSecondary} type="button" disabled={!preferences.local_export_enabled || bundleBusy} onClick={() => void createBundle()}>{bundleBusy ? t("正在生成诊断包…") : t("生成含日志诊断包")}</button>
        <button className={styles.settingsActionSecondary} type="button" disabled={nativeAction !== ''} onClick={() => void captureHeap()}>{nativeAction === 'heap' ? t("正在采集…") : t("导出 Heap Snapshot")}</button>
        <button className={styles.settingsActionSecondary} type="button" disabled={nativeAction !== ''} onClick={() => void toggleTrace()}>{nativeAction === 'trace' ? t("正在处理…") : traceActive ? t("停止并导出性能追踪") : t("开始性能追踪")}</button>
      </div>
      {bundlePath && <p role="status" className={cn(styles.settingsSuccess, '[overflow-wrap:anywhere]')}>
        {t(`诊断包（含脱敏日志与设备快照）保存在本机：${bundlePath}`)}
        {bundleId ? <> · <span data-diagnostics-id className="tabular-nums">{t(`诊断 ID：${bundleId}`)}</span></> : null}
        {window.atlasDesktop?.openPath ? <button type="button" className="ml-2 underline decoration-line-strong underline-offset-2" onClick={() => void window.atlasDesktop?.openPath?.(bundlePath)}>{t("打开所在位置")}</button> : null}
      </p>}
      {startupFailures.length > 0 && <div role="status" data-startup-failures className="rounded-lg bg-sunken px-3 py-2 text-[11.5px] text-fg-2">
        <p className="m-0 font-medium text-fg">{t(`最近一次启动失败：${startupFailures[0].code}`)}</p>
        <p className="m-0 mt-0.5 break-all tabular-nums text-fg-3">{t(`诊断 ID：${startupFailures[0].id}`)} · {new Date(startupFailures[0].occurred_at).toLocaleString()}</p>
        {startupFailures[0].message ? <p className="m-0 mt-1 break-words text-[11px] text-fg-3">{startupFailures[0].message}</p> : null}
      </div>}
      {modelProbe && <p role={modelProbe.ok ? 'status' : 'alert'} className={cn(modelProbe.ok ? styles.settingsSuccess : styles.settingsError, '[overflow-wrap:anywhere]')}>{modelProbe.ok ? t("模型连通性通过。") : t(`模型连通性失败：${modelProbe.message}`)}</p>}
      <label>{t("可复制的诊断报告")}
        <textarea readOnly rows={10} aria-label={t("可复制的诊断报告 JSON")} value={JSON.stringify(report, null, 2)} onFocus={(event) => event.currentTarget.select()} />
      </label>
    </div>}
    <section className="mt-4 grid gap-2 rounded-xl border border-line p-3" aria-label={t("反馈与诊断导出偏好")}>
      <h3 className="m-0 text-[13px] font-medium">{t(`反馈与诊断导出偏好`)}</h3>
      <p className="m-0 text-[11px] text-fg-3">{t(`这里只保存反馈渠道和本地导出字段偏好，不会自动提交工单或上传诊断信息。`)}</p>
      <label className="grid max-w-sm gap-1 text-[11px]">{t("反馈渠道")}<select aria-label={t("反馈渠道")} value={preferences.channel} onChange={(event) => void savePreferences({ ...preferences, channel: event.target.value as DiagnosticPreferences['channel'] })} className="rounded border border-line bg-surface px-2 py-1"><option value="off">{t(`关闭`)}</option><option value="github">{t(`GitHub（手动打开）`)}</option><option value="custom">{t(`自定义 HTTPS 链接`)}</option></select></label>
      {preferences.channel === 'custom' && <label className="grid max-w-lg gap-1 text-[11px]">{t("自定义反馈链接")}<input aria-label={t("自定义反馈链接")} value={preferences.custom_url} onChange={(event) => setPreferences({ ...preferences, custom_url: event.target.value })} onBlur={() => void savePreferences(preferences)} placeholder="https://example.com/feedback" className="rounded border border-line bg-surface px-2 py-1" /></label>}
      <fieldset className="flex flex-wrap gap-x-3 gap-y-1 border-0 p-0 text-[11px]"><legend className="mb-1">{t(`Bug Bundle 包含字段`)}</legend>{[['summary', '诊断摘要'], ['checks', '检查项'], ['model_traces', '模型请求轨迹'], ['storage', '存储分类'], ['app_info', '应用平台信息']].map(([field, label]) => <label key={field} className="flex items-center gap-1"><input type="checkbox" checked={preferences.diagnostic_fields.includes(field)} onChange={(event) => { const fields = event.target.checked ? [...preferences.diagnostic_fields, field] : preferences.diagnostic_fields.filter((item) => item !== field); void savePreferences({ ...preferences, diagnostic_fields: fields }); }}/>{label}</label>)}</fieldset>
      <label className="flex items-center gap-2 text-[11px]"><input type="checkbox" checked={preferences.local_export_enabled} onChange={(event) => void savePreferences({ ...preferences, local_export_enabled: event.target.checked })}/>{t("允许手动导出本地诊断包")}</label>
      {preferenceMessage && <p role="status" className="m-0 text-[11px] text-fg-3">{preferenceMessage}</p>}
    </section>
  </section>
    <ModelTrajectoryPanel apiBaseUrl={apiBaseUrl} />
    <DiagnosticsHub apiBaseUrl={apiBaseUrl} workspacePath={workspacePath} />
  </div>;
}

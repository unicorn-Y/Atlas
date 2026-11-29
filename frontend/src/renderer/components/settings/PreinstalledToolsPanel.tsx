import { t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { api } from '../../services/api';
import styles from '../../App.module.css';
import { usePanelAlive } from './panelLifecycle';

export interface PreinstalledOperation {
  operation_id: string;
  tool: string;
  action: 'install' | 'remove';
  state: 'queued' | 'running' | 'succeeded' | 'failed';
  phase: string;
  message: string;
  downloaded_bytes: number;
  total_bytes: number | null;
  percent: number | null;
  started_at: string;
  updated_at: string;
  finished_at: string | null;
  error: string | null;
}

export interface PreinstalledTool {
  name: string;
  display_name: string;
  description: string;
  target_version: string;
  installed_version: string | null;
  status: 'installed' | 'not-installed' | 'installing' | 'removing' | 'unsupported' | 'corrupt';
  upgrade_available: boolean;
  supported: boolean;
  disk_bytes: number;
  path_entries: string[];
  executable: string | null;
  error: string | null;
  operation?: PreinstalledOperation | null;
}

export interface PreinstalledSnapshot {
  root: string;
  generated_at: string;
  auto_install_enabled: boolean;
  tools: PreinstalledTool[];
  operations: PreinstalledOperation[];
  total_bytes: number;
  agent_path?: { entries: string[]; path: string };
}

export interface PreinstalledVerifyResult {
  name: string;
  ok: boolean;
  status: string;
  installed_version: string | null;
  files_checked: number;
  missing_files: string[];
  size_mismatches: string[];
  executable_ok: boolean;
  detection: { ok: boolean; returncode: number | null; output: string } | null;
  error: string | null;
}

const formatBytes = (bytes: number): string => {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${Math.round(bytes)} B`;
};

const STATUS_LABEL: Record<PreinstalledTool['status'], string> = {
  installed: '已安装',
  'not-installed': '未安装',
  installing: '安装中',
  removing: '删除中',
  unsupported: '当前平台不支持',
  corrupt: '安装损坏',
};

const isActive = (operation: PreinstalledOperation | null | undefined): boolean =>
  operation?.state === 'queued' || operation?.state === 'running';

export default function PreinstalledToolsPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const alive = usePanelAlive();
  const [snapshot, setSnapshot] = useState<PreinstalledSnapshot | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState('');

  const refresh = useCallback(async () => {
    try {
      const next = await api<PreinstalledSnapshot>(apiBaseUrl, '/api/tools/preinstalled');
      if (alive.current) {
        setSnapshot(next);
        setError('');
      }
    } catch (cause) {
      if (alive.current) setError(cause instanceof Error ? cause.message : String(cause));
    }
  }, [alive, apiBaseUrl]);

  useEffect(() => { void refresh(); }, [refresh]);

  useEffect(() => {
    if (!snapshot?.operations.some((operation) => isActive(operation))) return;
    const timer = window.setTimeout(() => void refresh(), 900);
    return () => window.clearTimeout(timer);
  }, [snapshot, refresh]);

  const operationFor = (tool: PreinstalledTool): PreinstalledOperation | null =>
    snapshot?.operations.find((operation) => operation.tool === tool.name && isActive(operation))
    ?? tool.operation ?? null;

  const runAction = async (tool: PreinstalledTool, action: 'install' | 'remove') => {
    if (action === 'remove' && !window.confirm(t(`删除 ${tool.display_name} 及其全部版本？`))) return;
    setBusy(`${tool.name}:${action}`);
    setError('');
    setNotice('');
    try {
      await api(apiBaseUrl, `/api/tools/preinstalled/${encodeURIComponent(tool.name)}/${action}`, {
        method: 'POST', json: {},
      });
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy('');
    }
  };

  const verifyTool = async (tool: PreinstalledTool) => {
    setBusy(`${tool.name}:verify`);
    setError('');
    setNotice('');
    try {
      const result = await api<PreinstalledVerifyResult>(
        apiBaseUrl,
        `/api/tools/preinstalled/${encodeURIComponent(tool.name)}/verify`,
        { method: 'POST', json: { run_detection: true } },
      );
      setNotice(result.ok
        ? t(`${tool.display_name} 校验通过（${result.files_checked} 个文件）。`)
        : t(`${tool.display_name} 校验失败：${result.error ?? '文件缺失或无法运行'}`));
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy('');
    }
  };

  const toggleAutoInstall = async (enabled: boolean) => {
    setBusy('auto');
    setError('');
    try {
      await api(apiBaseUrl, '/api/tools/preinstalled/settings', {
        method: 'PUT', json: { auto_install: enabled },
      });
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy('');
    }
  };

  return <section className={styles.settingsCard} aria-label={t("预装工具")}>
    <div className={styles.settingsCardHeading}>
      <h2>{t(`预装工具`)}</h2>
      <button className={styles.settingsActionSecondary} type="button" onClick={() => void refresh()} disabled={Boolean(busy)}>
        {t(`刷新`)}
      </button>
    </div>
    <p>{t(`Atlas 可以把 Python、qpdf、Pandoc、Poppler 和 LibreOffice 下载到本机数据目录，校验后把它们的可执行目录注入 Agent 的 PATH。下载和删除不会阻塞当前页面。`)}</p>
    {snapshot && <p>{t(`占用 ${formatBytes(snapshot.total_bytes)}；管理目录：${snapshot.root}`)}</p>}
    <label className="flex items-center gap-2 text-[12.5px]">
      <input
        type="checkbox"
        aria-label={t("自动预装缺失工具")}
        checked={Boolean(snapshot?.auto_install_enabled)}
        disabled={!snapshot || busy === 'auto'}
        onChange={(event) => void toggleAutoInstall(event.target.checked)}
      />
      {t(`自动预装缺失工具`)}
    </label>
    {error && <p className={styles.settingsError} role="alert">{error}</p>}
    {notice && <p className={styles.settingsSuccess} role="status">{notice}</p>}
    {!snapshot && !error && <p>{t(`正在读取预装工具状态…`)}</p>}
    {snapshot && (snapshot.tools.length === 0
      ? <p>{t(`当前平台没有可用的预装工具目录。`)}</p>
      : <ul>
        {snapshot.tools.map((tool) => {
          const operation = operationFor(tool);
          const active = isActive(operation);
          const progressValue = operation?.percent ?? (operation?.total_bytes
            ? Math.round(operation.downloaded_bytes / operation.total_bytes * 100) : undefined);
          const actionLabel = tool.status === 'installed' && tool.upgrade_available
            ? t(`升级到 ${tool.target_version}`)
            : tool.status === 'installed' ? t(`重新安装`) : t(`安装`);
          const installDisabled = !tool.supported || active || Boolean(busy);
          return <li key={tool.name} data-tool={tool.name} className="grid gap-2">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <strong>{tool.display_name}</strong>
                  <span className="text-[11.5px] text-fg-3">{STATUS_LABEL[tool.status] ?? tool.status}</span>
                </div>
                <p className="m-0 mt-1 text-[12px] text-fg-3">{tool.description}</p>
                <p className="m-0 mt-1 text-[11.5px] text-fg-3">
                  {t(`版本 ${tool.installed_version ?? '—'} / 可用 ${tool.target_version} · 磁盘 ${formatBytes(tool.disk_bytes)}`)}
                </p>
                {tool.error && <p className="m-0 mt-1 text-[11.5px] text-danger">{tool.error}</p>}
                {operation && <div className="mt-2 grid gap-1">
                  <progress max={100} value={progressValue ?? 0} className="h-1.5 w-full" />
                  <span className="text-[11px] text-fg-3" role="status">
                    {operation.message || operation.phase}
                    {operation.total_bytes
                      ? ` · ${formatBytes(operation.downloaded_bytes)} / ${formatBytes(operation.total_bytes)}`
                      : ''}
                    {operation.error ? ` · ${operation.error}` : ''}
                  </span>
                </div>}
              </div>
              <div className="flex flex-wrap justify-end gap-1.5">
                {tool.supported && <button
                  type="button"
                  className={styles.settingsAction}
                  aria-label={`${actionLabel} ${tool.display_name}`}
                  disabled={installDisabled}
                  onClick={() => void runAction(tool, 'install')}
                >{actionLabel}</button>}
                <button
                  type="button"
                  className={styles.settingsActionSecondary}
                  aria-label={`${t("校验")} ${tool.display_name}`}
                  disabled={!tool.supported || tool.status === 'not-installed' || active || Boolean(busy)}
                  onClick={() => void verifyTool(tool)}
                >{busy === `${tool.name}:verify` ? t(`校验中…`) : t(`校验`)}</button>
                <button
                  type="button"
                  className={styles.settingsActionSecondary}
                  aria-label={`${t("删除")} ${tool.display_name}`}
                  disabled={!tool.supported || (tool.status === 'not-installed' && !tool.installed_version) || active || Boolean(busy)}
                  onClick={() => void runAction(tool, 'remove')}
                >{t(`删除`)}</button>
              </div>
            </div>
          </li>;
        })}
      </ul>)}
  </section>;
}

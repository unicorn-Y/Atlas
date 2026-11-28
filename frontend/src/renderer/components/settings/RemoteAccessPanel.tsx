import { localizeTable, t } from '../../services/i18n';
import { useEffect, useState } from 'react';
import QRCode from 'qrcode';
import { api } from '../../services/api';
import { usePanelAlive } from './panelLifecycle';

type Grant = { session_id: string; url: string; expires_at: number; host: string };
type Status = { active_sessions: number; latest_expiry: number | null; host: string };
type Device = { device_id: string; display_name: string; online?: boolean; trusted?: boolean; last_seen?: number; os?: string; kind?: string; freshness?: 'fresh' | 'stale' | 'offline' | 'never_seen'; heartbeat_age_seconds?: number | null };
const SYNC_CATEGORIES = localizeTable([
  ['credential_summaries', '凭据摘要'], ['model_endpoints', '模型端点'], ['skills', '技能'],
  ['plugins', '插件'], ['custom_commands', '自定义命令'], ['preferences', '偏好设置'],
] as const);
type SyncCategory = typeof SYNC_CATEGORIES[number][0];

export default function RemoteAccessPanel({ apiBaseUrl, onToast }: { apiBaseUrl: string; onToast: (text: string) => void }) {
  const alive = usePanelAlive();
  const [status, setStatus] = useState<Status | null>(null);
  const [grant, setGrant] = useState<Grant | null>(null);
  const [qr, setQr] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [host, setHost] = useState('');
  const [devices, setDevices] = useState<Device[]>([]);
  const [selfDeviceId, setSelfDeviceId] = useState('self');
  const [syncCategories, setSyncCategories] = useState<SyncCategory[]>(SYNC_CATEGORIES.map(([id]) => id));
  const [syncChanges, setSyncChanges] = useState<Record<string, Array<{ id: string; status: string }>> | null>(null);
  const [selectedSyncItems, setSelectedSyncItems] = useState<string[]>([]);
  const [syncTarget, setSyncTarget] = useState('');
  const [pendingSync, setPendingSync] = useState<{ transferId: string; bytes: Uint8Array; filename: string } | null>(null);
  const [syncError, setSyncError] = useState('');
  const load = async () => {
    const value = await api<Status>(apiBaseUrl, '/api/remote/status');
    if (!alive.current) return;
    setStatus(value); setHost(value.host);
    const snapshot = await api<{ devices: Device[]; self: string }>(apiBaseUrl, '/api/devices');
    if (alive.current) { setDevices(snapshot.devices ?? []); setSelfDeviceId(snapshot.self || 'self'); }
    const compared = await api<{ changes: Record<string, Array<{ id: string; status: string }>> }>(apiBaseUrl, '/api/settings/sync/compare', { method: 'POST', json: { target: {} } });
    if (alive.current) {
      setSyncChanges(compared.changes);
      setSelectedSyncItems(Object.entries(compared.changes).flatMap(([category, rows]) => rows.map((row) => `${category}:${row.id}`)));
    }
  };
  useEffect(() => { void load().catch((exc) => { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }); }, [alive, apiBaseUrl]);
  const start = async () => {
    setBusy(true); setError('');
    try {
      const value = await api<Grant>(apiBaseUrl, '/api/remote/access', { method: 'POST', json: { host: host.trim() || undefined, ttl_seconds: 8 * 60 * 60 } });
      const qrCode = await QRCode.toDataURL(value.url, { width: 220, margin: 1 });
      if (!alive.current) return;
      setGrant(value); setQr(qrCode); await load(); onToast(t("远程会话已开启，二维码有效 8 小时"));
    } catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const stop = async () => {
    setBusy(true); setError('');
    try {
      await api(apiBaseUrl, '/api/remote/stop', { method: 'POST', json: grant ? { session_id: grant.session_id } : {} });
      if (!alive.current) return;
      setGrant(null); setQr(''); await load(); onToast(t("远程会话凭据已撤销"));
    }
    catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const copy = async () => { if (grant) { await navigator.clipboard.writeText(grant.url); onToast(t("远程会话链接已复制")); } };
  const compareSnapshot = async (file?: File) => {
    if (!file) return;
    setSyncError(''); setSyncChanges(null);
    try {
      const target = JSON.parse(await file.text()) as { format?: string; version?: number; categories?: Record<string, Array<Record<string, unknown>>> };
      if (target.format !== 'atlas-sync' || target.version !== 1 || !target.categories || typeof target.categories !== 'object') throw new Error(t("文件格式无效"));
      const result = await api<{ changes: Record<string, Array<{ id: string; status: string }>> }>(apiBaseUrl, '/api/settings/sync/compare', { method: 'POST', json: { target: target.categories } });
      setSyncChanges(result.changes);
      setSelectedSyncItems(Object.entries(result.changes).flatMap(([category, rows]) => rows.filter((row) => row.status !== 'same').map((row) => `${category}:${row.id}`)));
    } catch (exc) { setSyncError(exc instanceof Error ? exc.message : String(exc)); }
  };
  const exportSelection = async () => {
    setBusy(true); setSyncError('');
    try {
      const itemIds = selectedSyncItems;
      const result = await api<{ format: string; version: number; categories: Record<string, unknown> }>(apiBaseUrl, '/api/settings/sync/export', { method: 'POST', json: { categories: syncCategories, item_ids: itemIds } });
      const blob = new Blob([`${JSON.stringify(result, null, 2)}\n`], { type: 'application/json' });
      const url = URL.createObjectURL(blob); const anchor = document.createElement('a');
      anchor.href = url; anchor.download = `atlas-sync-${new Date().toISOString().slice(0, 10)}.json`; anchor.click(); URL.revokeObjectURL(url);
    } catch (exc) { setSyncError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const pushSelection = async () => {
    if (!syncTarget || !devices.some((device) => device.device_id === syncTarget && device.trusted && device.online)) return;
    setBusy(true); setSyncError('');
    try {
      const itemIds = selectedSyncItems;
      const result = await api<{ format: string; version: number; categories: Record<string, unknown> }>(apiBaseUrl, '/api/settings/sync/export', { method: 'POST', json: { categories: syncCategories, item_ids: itemIds } });
      const bytes = new TextEncoder().encode(`${JSON.stringify(result, null, 2)}\n`);
      const digest = await crypto.subtle.digest('SHA-256', bytes);
      const sha256 = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, '0')).join('');
      const filename = `atlas-sync-${Date.now()}.json`;
      const row = await api<{ transfer: { id: string } }>(apiBaseUrl, '/api/devices/file-transfers', { method: 'POST', json: {
        source_device_id: selfDeviceId, target_device_id: syncTarget, filename, size: bytes.byteLength, sha256,
      } });
      setPendingSync({ transferId: row.transfer.id, bytes, filename });
      onToast(t("已创建安全清单传输请求；请在接收设备的设备页确认接收。"));
    } catch (exc) { setSyncError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const uploadAcceptedSync = async () => {
    if (!pendingSync) return;
    setBusy(true); setSyncError('');
    try {
      const rows = await api<{ transfers: Array<{ id: string; state: string }> }>(apiBaseUrl, `/api/devices/file-transfers?device_id=${encodeURIComponent(selfDeviceId)}`);
      const row = rows.transfers.find((item) => item.id === pendingSync.transferId);
      if (!row || row.state !== 'uploading') throw new Error(t("接收端尚未确认。请先在接收设备的设备页选择“接收并授权”，再重试。"));
      const chunkSize = 1024 * 1024;
      for (let offset = 0; offset < pendingSync.bytes.byteLength; offset += chunkSize) {
        await api(apiBaseUrl, `/api/devices/file-transfers/${encodeURIComponent(pendingSync.transferId)}/chunks/${offset}?device_id=${encodeURIComponent(selfDeviceId)}`, {
          method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: pendingSync.bytes.slice(offset, Math.min(offset + chunkSize, pendingSync.bytes.byteLength)),
        });
      }
      setPendingSync(null);
      onToast(t("安全清单已上传并完成 SHA-256 校验；接收端可在设备页下载后手动导入。"));
    } catch (exc) { setSyncError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  return <section className="grid gap-3 rounded-xl border border-line p-4" aria-label={t("本机远程会话")}>
    <div><h3 className="m-0 text-[13.5px] font-medium text-heading">{t(`本机远程会话`)}</h3><p className="mt-1 mb-0 text-[12px] text-fg-3">{t(`在同一局域网的手机浏览器查看并继续 Atlas 会话，处理待审批操作。临时链接有效 8 小时，密钥只在链接片段中传递。`)}</p></div>
    {error && <p role="alert" className="m-0 text-[12px] text-danger">{t(`连接失败：${error}。检查 Atlas 服务与网络后重试。`)}</p>}
    <div className="flex flex-wrap gap-2"><label className="grid min-w-[220px] flex-1 gap-1 text-[11px]">{t("手机可访问的本机地址")}<input value={host} onChange={(event) => setHost(event.target.value)} className="h-8 rounded-lg border border-line bg-surface px-2 text-[12px] text-fg" placeholder={t("例如 192.168.1.20")} /></label><div className="flex items-end gap-2"><button type="button" onClick={() => void load().catch((exc) => setError(String(exc)))} className="h-8 rounded-lg border border-line px-3 text-[12px]">{t(`重试连接`)}</button><button type="button" disabled={busy} onClick={() => void start()} className="h-8 rounded-lg bg-brand px-3 text-[12px] text-white">{busy ? t("正在连接…") : t("开启远程会话")}</button><button type="button" disabled={busy || !status?.active_sessions} onClick={() => void stop()} className="h-8 rounded-lg border border-line px-3 text-[12px]">{t(`停止访问`)}</button></div></div>
    {status && <p className="m-0 text-[11px] text-fg-3">{status.active_sessions ? t(`远程入口在线 · ${status.active_sessions} 个临时凭据`) : t("远程入口已停止")}{status.latest_expiry ? t(` · 最近凭据到期 ${new Date(status.latest_expiry * 1000).toLocaleString()}`) : ''}</p>}
    <div className="grid gap-1 rounded-lg border border-line p-3" aria-label={t("在线设备")}>
      <strong className="text-[12px] text-heading">{t(`已知设备`)}</strong>
      {devices.length ? devices.map((device) => {
        const freshness = device.freshness ?? (device.online ? 'fresh' : device.last_seen ? 'stale' : 'never_seen');
        return <div key={device.device_id} className="flex items-center justify-between gap-2 text-[11px]">
          <span className="truncate">{device.display_name || device.device_id}{device.kind ? ` · ${device.kind}` : ''}{device.os ? ` · ${device.os}` : ''}</span>
          <span className={freshness === 'fresh' ? 'text-ok' : 'text-fg-3'}>{freshness === 'fresh' ? t("在线 · 心跳新鲜") : freshness === 'stale' ? t(`心跳过期${device.heartbeat_age_seconds != null ? ` · ${Math.round(device.heartbeat_age_seconds)} 秒` : ''}`) : freshness === 'never_seen' ? t("未收到心跳") : t("离线")}</span>
        </div>;
      }) : <span className="text-[11px] text-fg-3">{t(`尚无已登记设备`)}</span>}
    </div>
    <div className="grid gap-2 rounded-lg border border-line p-3" aria-label={t("跨设备选择性同步")}>
      <div><strong className="text-[12px] text-heading">{t(`跨设备配置清单`)}</strong><p className="m-0 text-[11px] text-fg-3">{t(`可选类别逐项比较、导出或传给在线可信设备。密钥原文和扩展代码不会导出；偏好设置可导入现有设置工具。技能、插件和自定义命令只传送元数据清单，接收端不会自动安装或应用。`)}</p></div>
      <div className="flex flex-wrap gap-x-3 gap-y-1">{SYNC_CATEGORIES.map(([id, label]) => <label key={id} className="flex items-center gap-1 text-[11px]"><input type="checkbox" checked={syncCategories.includes(id)} onChange={(event) => setSyncCategories((current) => event.target.checked ? [...current, id] : current.filter((item) => item !== id))} />{label}</label>)}</div>
      <div className="flex flex-wrap items-center gap-2"><button type="button" disabled={busy || syncCategories.length === 0 || selectedSyncItems.length === 0} onClick={() => void exportSelection()} className="h-8 rounded-lg bg-brand px-3 text-[11px] text-white">{busy ? t("处理中…") : t("导出勾选项")}</button><label className="text-[11px]">{t("比较另一设备清单")}<input className="ml-2 max-w-[200px]" type="file" accept="application/json,.json" onChange={(event) => { void compareSnapshot(event.target.files?.[0]); event.target.value = ''; }} /></label><select aria-label={t("清单接收设备")} className="h-8 rounded-lg border border-line bg-surface px-2 text-[11px]" value={syncTarget} onChange={(event) => setSyncTarget(event.target.value)}><option value="">{t(`选择在线可信设备`)}</option>{devices.filter((device) => device.device_id !== 'self' && device.trusted && device.online && (device.freshness == null || device.freshness === 'fresh')).map((device) => <option key={device.device_id} value={device.device_id}>{device.display_name || device.device_id}</option>)}</select><button type="button" disabled={busy || !syncTarget || !selectedSyncItems.length} onClick={() => void pushSelection()} className="h-8 rounded-lg border border-line px-3 text-[11px]">{t(`发起安全清单推送`)}</button>{pendingSync && <button type="button" disabled={busy} onClick={() => void uploadAcceptedSync()} className="h-8 rounded-lg border border-line px-3 text-[11px]">{t(`接收方确认后上传`)}</button>}</div>
      {syncError && <p role="alert" className="m-0 text-[11px] text-danger">{syncError}</p>}
      {pendingSync && <p className="m-0 text-[11px] text-fg-3">{t(`传输文件：${pendingSync.filename}。接收端需先在设备页确认并下载；安全偏好文件可手动导入，扩展类别为元数据清单。`)}</p>}
      {syncChanges && <div className="grid gap-2 text-[11px]">{SYNC_CATEGORIES.filter(([id]) => syncCategories.includes(id)).map(([id, label]) => <fieldset key={id} className="grid gap-1 border-0 border-t border-line p-0 pt-2"><legend className="font-medium">{label}</legend>{syncChanges[id]?.length ? syncChanges[id].map((item) => { const key = `${id}:${item.id}`; return <label key={key} className="flex items-center gap-2"><input type="checkbox" checked={selectedSyncItems.includes(key)} onChange={(event) => setSelectedSyncItems((current) => event.target.checked ? [...current, key] : current.filter((entry) => entry !== key))} /><span>{item.id}</span><span className="text-fg-3">{item.status === 'new' ? t("新增") : item.status === 'upgrade' ? t("升级") : item.status === 'different' ? t("同版内容不同") : t("同版相同")}</span></label>; }) : <span className="text-fg-3">{t(`无可比较项目`)}</span>}</fieldset>)}</div>}
    </div>
    {grant && <div className="flex flex-wrap items-center gap-3 rounded-lg bg-sunken p-3">{qr && <img src={qr} alt={t("手机扫描以打开 Atlas Remote")} width={160} height={160} className="rounded bg-white p-1" />}<div className="grid min-w-0 flex-1 gap-2"><span className="break-all text-[11px] text-fg-2">{grant.url}</span><button type="button" onClick={() => void copy()} className="h-8 w-fit rounded-lg border border-line px-3 text-[11px]">{t(`复制链接`)}</button><small className="text-fg-3">{t(`凭据到期：${new Date(grant.expires_at * 1000).toLocaleString()}`)}</small></div></div>}
  </section>;
}

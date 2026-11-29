import { localizeTable, t } from '../../services/i18n';
import { useEffect, useState } from 'react';
import QRCode from 'qrcode';
import { api } from '../../services/api';
import { usePanelAlive } from './panelLifecycle';
import MobileRemotePairingWizard from './MobileRemotePairingWizard';
import RemotePromptTransferQueue from './RemotePromptTransferQueue';
import ExtensionContentSync from './ExtensionContentSync';

type Grant = { session_id: string; url: string; expires_at: number; host: string; client_mode?: string; generation?: number };
type Status = { active_sessions: number; latest_expiry: number | null; host: string; active_connections?: number };
type Device = { device_id: string; display_name: string; online?: boolean; trusted?: boolean; last_seen?: number; os?: string; kind?: string; freshness?: 'fresh' | 'stale' | 'offline' | 'never_seen'; heartbeat_age_seconds?: number | null };
type ConnectionRow = { connection_id: string; session_id: string | null; role: string; role_label?: string; transport: string; address: string; port: number | null; device_id: string | null; user_agent: string | null; connected_at: number; last_seen: number; session_label: string | null; principal_kind?: string | null; client_mode?: string | null; generation?: number | null; expires_at?: number | null };
type SessionRow = { session_id: string; principal?: { kind?: string; id?: string }; label?: string | null; created_at: number; expires_at: number; generation: number; client_mode: string; grants_count: number; limited: boolean };
type ConnectionsView = { connections: ConnectionRow[]; sessions: SessionRow[] };
type AttachmentLease = { attachmentId: string; sessionId: string | null; clientMode: string; hostKind: string; hostId?: string | null; hostGeneration?: number; workspacePath: string; workspaceIdentity: string; generation: number; capabilities: string[]; createdAt: number; lastSeen: number; expiresAt: number };
type LocalHostRow = { hostId: string; windowId: string; label: string; pid: number; status: string; online: boolean; generation: number; lastSeen: number; heartbeatAgeSeconds: number; clientMode: string; capabilities: string[] };
type SourceServerRow = { serverId: string; label: string; root: string; kind: string; status: string; entryCount: number; probeError?: string | null; workspaceIdentity: string };
const SYNC_CATEGORIES = localizeTable([
  ['credential_summaries', '凭据摘要'], ['model_endpoints', '模型端点'], ['skills', '技能'],
  ['plugins', '插件'], ['custom_commands', '自定义命令'], ['preferences', '偏好设置'],
  ['mcp_servers', 'MCP 服务'], ['hooks', 'Hooks'], ['subagents', '子 Agent'],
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
  const [connectionView, setConnectionView] = useState<ConnectionsView>({ connections: [], sessions: [] });
  const [relay, setRelay] = useState<{ device_id: string; channel: string; relay_path: string; expires_at: number } | null>(null);
  const [selfDeviceId, setSelfDeviceId] = useState('self');
  const [syncCategories, setSyncCategories] = useState<SyncCategory[]>(SYNC_CATEGORIES.map(([id]) => id));
  const [syncChanges, setSyncChanges] = useState<Record<string, Array<{ id: string; status: string; conflict?: boolean }>> | null>(null);
  const [selectedSyncItems, setSelectedSyncItems] = useState<string[]>([]);
  const [syncTarget, setSyncTarget] = useState('');
  const [pendingSync, setPendingSync] = useState<{ transferId: string; bytes: Uint8Array; filename: string } | null>(null);
  const [syncError, setSyncError] = useState('');
  const [attachments, setAttachments] = useState<AttachmentLease[]>([]);
  const [selectedAttachmentId, setSelectedAttachmentId] = useState('');
  const [attachmentWorkspace, setAttachmentWorkspace] = useState('');
  const [localHosts, setLocalHosts] = useState<LocalHostRow[]>([]);
  const [sourceServers, setSourceServers] = useState<SourceServerRow[]>([]);
  const [sourceLabel, setSourceLabel] = useState('');
  const [sourceRoot, setSourceRoot] = useState('');
  const load = async () => {
    const value = await api<Status>(apiBaseUrl, '/api/remote/status');
    if (!alive.current) return;
    setStatus(value); setHost(value.host);
    const snapshot = await api<{ devices: Device[]; self: string }>(apiBaseUrl, '/api/devices');
    if (alive.current) { setDevices(snapshot.devices ?? []); setSelfDeviceId(snapshot.self || 'self'); }
    const live = await api<ConnectionsView>(apiBaseUrl, '/api/remote/connections').catch(() => ({ connections: [], sessions: [] }));
    if (alive.current) setConnectionView({ connections: live.connections ?? [], sessions: live.sessions ?? [] });
    const leases = await api<{ attachments: AttachmentLease[]; selected_attachment_id?: string | null }>(apiBaseUrl, '/api/remote/attachments').catch(() => ({ attachments: [], selected_attachment_id: '' }));
    if (alive.current) {
      setAttachments(leases.attachments ?? []);
      setSelectedAttachmentId((current) => leases.selected_attachment_id ?? current);
    }
    const hosts = await api<{ hosts: LocalHostRow[] }>(apiBaseUrl, '/api/remote/hosts').catch(() => ({ hosts: [] }));
    if (alive.current) setLocalHosts(hosts.hosts ?? []);
    const sources = await api<{ servers: SourceServerRow[] }>(apiBaseUrl, '/api/remote/source-servers').catch(() => ({ servers: [] }));
    if (alive.current) setSourceServers(sources.servers ?? []);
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
  const stop = async (sessionId?: string) => {
    setBusy(true); setError('');
    try {
      await api(apiBaseUrl, '/api/remote/stop', { method: 'POST', json: sessionId ? { session_id: sessionId } : grant ? { session_id: grant.session_id } : {} });
      if (!alive.current) return;
      if (!sessionId || grant?.session_id === sessionId) { setGrant(null); setQr(''); }
      await load(); onToast(t("远程会话凭据已撤销"));
    }
    catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const disconnectConnection = async (connectionId: string) => {
    setBusy(true); setError('');
    try {
      await api(apiBaseUrl, `/api/remote/connections/${encodeURIComponent(connectionId)}/disconnect`, { method: 'POST' });
      if (!alive.current) return;
      await load(); onToast(t("已断开该连接"));
    } catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const startRelay = async (deviceId: string) => {
    setBusy(true); setError('');
    try {
      const value = await api<{ device_id: string; channel: string; relay_path: string; expires_at: number }>(apiBaseUrl, '/api/remote/pairing/relay-token', { method: 'POST', json: { device_id: deviceId } });
      if (!alive.current) return;
      setRelay(value);
      onToast(t("一次性中继凭据已生成，请在 60 秒内让手机加入。"));
    } catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const copy = async () => { if (grant) { await navigator.clipboard.writeText(grant.url); onToast(t("远程会话链接已复制")); } };
  const createAttachment = async () => {
    const workspace = attachmentWorkspace.trim();
    if (!workspace) { setError(t("请输入要共享的工作区路径")); return; }
    setBusy(true); setError('');
    try {
      const result = await api<{ attachment: AttachmentLease }>(apiBaseUrl, '/api/remote/attachments', { method: 'POST', json: { workspace, client_mode: 'mobile-replayable', ttl_seconds: 8 * 60 * 60 } });
      if (!alive.current) return;
      setAttachments((current) => [...current, result.attachment]);
      setSelectedAttachmentId(result.attachment.attachmentId);
      setAttachmentWorkspace('');
      onToast(t('共享附件通道已创建'));
    } catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const selectAttachment = async (attachmentId: string) => {
    setBusy(true); setError('');
    try {
      await api(apiBaseUrl, `/api/remote/attachments/${encodeURIComponent(attachmentId)}/select`, { method: 'POST' });
      if (!alive.current) return;
      setSelectedAttachmentId(attachmentId);
      onToast(t('已选择共享附件通道，生成配对二维码时会带上该通道'));
    } catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const registerSourceServer = async () => {
    const label = sourceLabel.trim(); const root = sourceRoot.trim();
    if (!root) { setError(t('请输入 Source Server 根目录')); return; }
    setBusy(true); setError('');
    try {
      await api(apiBaseUrl, '/api/remote/source-servers', { method: 'POST', json: { label: label || undefined, root } });
      if (!alive.current) return;
      setSourceLabel(''); setSourceRoot(''); await load(); onToast(t('Source Server 已登记'));
    } catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const removeSourceServer = async (serverId: string) => {
    setBusy(true); setError('');
    try {
      await api(apiBaseUrl, `/api/remote/source-servers/${encodeURIComponent(serverId)}`, { method: 'DELETE' });
      if (!alive.current) return;
      await load(); onToast(t('Source Server 已移除'));
    } catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const revokeDevice = async (deviceId: string) => {
    setBusy(true); setError('');
    try {
      await api(apiBaseUrl, `/api/remote/devices/${encodeURIComponent(deviceId)}/revoke`, { method: 'POST' });
      if (!alive.current) return;
      await load(); onToast(t('设备配对凭据已撤销'));
    } catch (exc) { if (alive.current) setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { if (alive.current) setBusy(false); }
  };
  const compareSnapshot = async (file?: File) => {
    if (!file) return;
    setSyncError(''); setSyncChanges(null);
    try {
      const target = JSON.parse(await file.text()) as { format?: string; version?: number; categories?: Record<string, Array<Record<string, unknown>>> };
      if (target.format !== 'atlas-sync' || target.version !== 1 || !target.categories || typeof target.categories !== 'object') throw new Error(t("文件格式无效"));
      const result = await api<{ changes: Record<string, Array<{ id: string; status: string; conflict?: boolean }>> }>(apiBaseUrl, '/api/settings/sync/compare', { method: 'POST', json: { target: target.categories } });
      setSyncChanges(result.changes);
      // Conflicts are never preselected: divergent content on both devices
      // needs a deliberate user choice instead of a silent overwrite.
      setSelectedSyncItems(Object.entries(result.changes).flatMap(([category, rows]) => rows.filter((row) => row.status !== 'same' && !row.conflict).map((row) => `${category}:${row.id}`)));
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
    <MobileRemotePairingWizard apiBaseUrl={apiBaseUrl} onToast={onToast} attachmentId={selectedAttachmentId || undefined} />
    <div><h3 className="m-0 text-[13.5px] font-medium text-heading">{t(`本机远程会话（旧版直连链接备用）`)}</h3><p className="mt-1 mb-0 text-[12px] text-fg-3">{t(`同一局域网内的手机浏览器可直接打开一个 8 小时临时链接，查看并继续 Atlas 会话、处理待审批操作。密钥只在链接片段中传递；没有向导时这是备用入口。`)}</p></div>
    {error && <p role="alert" className="m-0 text-[12px] text-danger">{t(`连接失败：${error}。检查 Atlas 服务与网络后重试。`)}</p>}
    <div className="flex flex-wrap gap-2"><label className="grid min-w-[220px] flex-1 gap-1 text-[11px]">{t("手机可访问的本机地址")}<input value={host} onChange={(event) => setHost(event.target.value)} className="h-8 rounded-lg border border-line bg-surface px-2 text-[12px] text-fg" placeholder={t("例如 192.168.1.20")} /></label><div className="flex items-end gap-2"><button type="button" onClick={() => void load().catch((exc) => setError(String(exc)))} className="h-8 rounded-lg border border-line px-3 text-[12px]">{t(`重试连接`)}</button><button type="button" disabled={busy} onClick={() => void start()} className="h-8 rounded-lg bg-brand px-3 text-[12px] text-white">{busy ? t("正在连接…") : t("开启远程会话")}</button><button type="button" disabled={busy || !status?.active_sessions} onClick={() => void stop()} className="h-8 rounded-lg border border-line px-3 text-[12px]">{t(`停止访问`)}</button></div></div>
    {status && <p className="m-0 text-[11px] text-fg-3">{status.active_sessions ? t(`远程入口在线 · ${status.active_sessions} 个临时凭据`) : t("远程入口已停止")}{typeof status.active_connections === 'number' ? t(` · ${status.active_connections} 个活跃连接`) : ''}{status.latest_expiry ? t(` · 最近凭据到期 ${new Date(status.latest_expiry * 1000).toLocaleString()}`) : ''}</p>}
    <div className="grid gap-1 rounded-lg border border-line p-3" aria-label={t("活跃连接")}>
      <div className="flex items-center justify-between gap-2"><strong className="text-[12px] text-heading">{t(`活跃连接`)}</strong><button type="button" disabled={busy} onClick={() => void load().catch((exc) => setError(String(exc)))} className="h-7 rounded-lg border border-line px-2 text-[11px]">{t(`刷新连接`)}</button></div>
      {connectionView.connections.length ? connectionView.connections.map((connection) => {
        const who = connection.device_id || connection.session_label || connection.session_id || connection.connection_id;
        return <div key={connection.connection_id} data-connection-id={connection.connection_id} className="grid gap-0.5 text-[11px]">
          <div className="flex items-center justify-between gap-2">
            <span className="min-w-0 truncate">{connection.role_label || connection.role} · {connection.address}{connection.port ? `:${connection.port}` : ''} · {who}</span>
            <button type="button" disabled={busy} aria-label={t(`断开连接 ${who}`)} onClick={() => void disconnectConnection(connection.connection_id)} className="h-7 shrink-0 rounded-lg border border-line px-2 text-[11px] text-danger">{t(`断开`)}</button>
          </div>
          <span className="text-fg-3">{t(`连接时间 ${new Date(connection.connected_at * 1000).toLocaleString()}`)} · {t(`最近活动 ${new Date(connection.last_seen * 1000).toLocaleTimeString()}`)}{connection.client_mode ? ` · ${connection.client_mode}` : ''}{connection.generation != null ? ` · 第 ${connection.generation} 代` : ''}{connection.user_agent ? ` · ${connection.user_agent}` : ''}</span>
        </div>;
      }) : <span className="text-[11px] text-fg-3">{t(`当前没有活跃连接`)}</span>}
      {connectionView.sessions.length > 0 && <div className="mt-1 grid gap-1 border-t border-line pt-2">
        <strong className="text-[11.5px] text-heading">{t(`临时凭据`)}</strong>
        {connectionView.sessions.map((session) => <div key={session.session_id} className="flex items-center justify-between gap-2 text-[11px]">
          <span className="min-w-0 truncate">{session.label || session.session_id} · {session.principal?.kind || 'owner'} · {session.client_mode} · 第 {session.generation} 代 · {t(`${session.grants_count} 项授权`)}</span>
          <button type="button" disabled={busy} aria-label={t(`撤销凭据 ${session.session_id}`)} onClick={() => void stop(session.session_id)} className="h-7 shrink-0 rounded-lg border border-line px-2 text-[11px]">{t(`撤销`)}</button>
        </div>)}
      </div>}
    </div>
    <div className="grid gap-1 rounded-lg border border-line p-3" aria-label={t("在线设备")}>
      <strong className="text-[12px] text-heading">{t(`已知设备`)}</strong>
      {devices.length ? devices.map((device) => {
        const freshness = device.freshness ?? (device.online ? 'fresh' : device.last_seen ? 'stale' : 'never_seen');
        return <div key={device.device_id} data-device-id={device.device_id} className="flex items-center justify-between gap-2 text-[11px]">
          <span className="truncate">{device.display_name || device.device_id}{device.kind ? ` · ${device.kind}` : ''}{device.os ? ` · ${device.os}` : ''}</span>
          <span className="flex shrink-0 items-center gap-2"><span className={freshness === 'fresh' ? 'text-ok' : 'text-fg-3'}>{freshness === 'fresh' ? t("在线 · 心跳新鲜") : freshness === 'stale' ? t(`心跳过期${device.heartbeat_age_seconds != null ? ` · ${Math.round(device.heartbeat_age_seconds)} 秒` : ''}`) : freshness === 'never_seen' ? t("未收到心跳") : t("离线")}</span>{device.trusted && <button type="button" disabled={busy} onClick={() => void startRelay(device.device_id)} className="h-7 rounded-lg border border-line px-2 text-[11px]">{t(`中继配对`)}</button>}{device.trusted && <button type="button" disabled={busy} aria-label={t(`撤销设备配对 ${device.device_id}`)} onClick={() => void revokeDevice(device.device_id)} className="h-7 rounded-lg border border-line px-2 text-[11px] text-danger">{t(`撤销配对`)}</button>}</span>
        </div>;
      }) : <span className="text-[11px] text-fg-3">{t(`尚无已登记设备`)}</span>}
    </div>
    {relay && <div className="grid gap-1 rounded-lg border border-line bg-sunken p-3" aria-label={t("中继配对")}>
      <strong className="text-[12px] text-heading">{t(`一次性中继连接 · ${relay.device_id}`)}</strong>
      <span className="break-all font-mono text-[10.5px] text-fg-2">{relay.relay_path}</span>
      <span className="text-[10.5px] text-fg-3">{t(`频道 ${relay.channel} · 凭据到期 ${new Date(relay.expires_at * 1000).toLocaleTimeString()}，使用一次后失效。`)}</span>
    </div>}
    <div className="grid gap-1 rounded-lg border border-line p-3" aria-label={t("共享附件通道")}>
      <strong className="text-[12px] text-heading">{t(`共享附件通道`)}</strong>
      <p className="m-0 text-[11px] text-fg-3">{t(`把本机的某个工作区登记为附件租约，并在生成配对二维码时携带当前选择；手机打开后会选中该通道并保活。`)}</p>
      <div className="flex flex-wrap gap-2"><input aria-label={t("共享工作区路径")} value={attachmentWorkspace} onChange={(event) => setAttachmentWorkspace(event.target.value)} className="h-8 min-w-[200px] flex-1 rounded-lg border border-line bg-surface px-2 text-[11px]" placeholder={t("例如 C:\\project 或 ssh://host/home/user/project")} /><button type="button" disabled={busy} onClick={() => void createAttachment()} className="h-8 rounded-lg border border-line px-3 text-[11px]">{t(`创建附件租约`)}</button></div>
      {attachments.length ? attachments.map((attachment) => <div key={attachment.attachmentId} data-attachment-id={attachment.attachmentId} className="flex items-center justify-between gap-2 text-[11px]">
        <span className="min-w-0 truncate">{attachment.hostKind} · {attachment.workspacePath} · {t(`${Math.max(0, Math.round((attachment.expiresAt * 1000 - Date.now()) / 60000))} 分钟后到期`)}</span>
        <button type="button" disabled={busy} aria-label={t(`选择附件通道 ${attachment.attachmentId}`)} onClick={() => void selectAttachment(attachment.attachmentId)} className={attachment.attachmentId === selectedAttachmentId ? 'h-7 shrink-0 rounded-lg bg-brand px-2 text-[11px] text-white' : 'h-7 shrink-0 rounded-lg border border-line px-2 text-[11px]'}>{attachment.attachmentId === selectedAttachmentId ? t('已选择') : t('选择')}</button>
      </div>) : <span className="text-[11px] text-fg-3">{t(`暂无共享附件租约`)}</span>}
    </div>
    <div className="grid gap-1 rounded-lg border border-line p-3" aria-label={t("本机 Host")}>
      <strong className="text-[12px] text-heading">{t(`本机 Host 进程`)}</strong>
      <p className="m-0 text-[11px] text-fg-3">{t(`每个桌面窗口登记一个本机 Host；渲染器重载复用同一个 hostId，进程断线后重连会递增代数并从事件尾部续订。`)}</p>
      {localHosts.length ? localHosts.map((item) => <div key={item.hostId} data-host-id={item.hostId} className="flex items-center justify-between gap-2 text-[11px]">
        <span className="min-w-0 truncate">{item.label || item.windowId} · {item.clientMode} · {t(`第 ${item.generation} 代`)}</span>
        <span className={item.online ? 'shrink-0 text-ok' : 'shrink-0 text-fg-3'}>{item.online ? t(`在线 · ${Math.round(item.heartbeatAgeSeconds)} 秒前心跳`) : t(`离线 · ${item.status}`)}</span>
      </div>) : <span className="text-[11px] text-fg-3">{t(`尚无本机 Host 登记`)}</span>}
    </div>
    <div className="grid gap-1 rounded-lg border border-line p-3" aria-label={t("Source Server 目录")}>
      <strong className="text-[12px] text-heading">{t(`Source Server 目录`)}</strong>
      <p className="m-0 text-[11px] text-fg-3">{t(`登记本机绝对目录或 ssh:// 根；远程访问只能浏览已通过附件租约共享的同一工作区。`)}</p>
      <div className="flex flex-wrap gap-2"><input aria-label={t("Source Server 名称")} value={sourceLabel} onChange={(event) => setSourceLabel(event.target.value)} className="h-8 w-[130px] rounded-lg border border-line bg-surface px-2 text-[11px]" placeholder={t("名称")} /><input aria-label={t("Source Server 根目录")} value={sourceRoot} onChange={(event) => setSourceRoot(event.target.value)} className="h-8 min-w-[200px] flex-1 rounded-lg border border-line bg-surface px-2 text-[11px]" placeholder={t("例如 C:\\project")} /><button type="button" disabled={busy} onClick={() => void registerSourceServer()} className="h-8 rounded-lg border border-line px-3 text-[11px]">{t(`登记`)}</button></div>
      {sourceServers.length ? sourceServers.map((server) => <div key={server.serverId} data-source-id={server.serverId} className="flex items-center justify-between gap-2 text-[11px]">
        <span className="min-w-0 truncate">{server.label} · {server.kind} · {server.status}{server.entryCount ? ` · ${server.entryCount} 项` : ''}</span>
        <button type="button" disabled={busy} aria-label={t(`移除 Source Server ${server.serverId}`)} onClick={() => void removeSourceServer(server.serverId)} className="h-7 shrink-0 rounded-lg border border-line px-2 text-[11px] text-danger">{t(`移除`)}</button>
      </div>) : <span className="text-[11px] text-fg-3">{t(`尚未登记 Source Server`)}</span>}
    </div>
    <RemotePromptTransferQueue apiBaseUrl={apiBaseUrl} attachmentId={selectedAttachmentId || undefined} onToast={onToast} />
    <div className="grid gap-2 rounded-lg border border-line p-3" aria-label={t("跨设备选择性同步")}>
      <div><strong className="text-[12px] text-heading">{t(`跨设备配置清单`)}</strong><p className="m-0 text-[11px] text-fg-3">{t(`可选类别逐项比较、导出或传给在线可信设备。密钥原文和扩展代码不会导出；偏好设置可导入现有设置工具。此清单只含元数据；需要实际内容或跨设备重建扩展时，用下方的扩展内容同步。`)}</p></div>
      <div className="flex flex-wrap gap-x-3 gap-y-1">{SYNC_CATEGORIES.map(([id, label]) => <label key={id} className="flex items-center gap-1 text-[11px]"><input type="checkbox" checked={syncCategories.includes(id)} onChange={(event) => setSyncCategories((current) => event.target.checked ? [...current, id] : current.filter((item) => item !== id))} />{label}</label>)}</div>
      <div className="flex flex-wrap items-center gap-2"><button type="button" disabled={busy || syncCategories.length === 0 || selectedSyncItems.length === 0} onClick={() => void exportSelection()} className="h-8 rounded-lg bg-brand px-3 text-[11px] text-white">{busy ? t("处理中…") : t("导出勾选项")}</button><label className="text-[11px]">{t("比较另一设备清单")}<input className="ml-2 max-w-[200px]" type="file" accept="application/json,.json" onChange={(event) => { void compareSnapshot(event.target.files?.[0]); event.target.value = ''; }} /></label><select aria-label={t("清单接收设备")} className="h-8 rounded-lg border border-line bg-surface px-2 text-[11px]" value={syncTarget} onChange={(event) => setSyncTarget(event.target.value)}><option value="">{t(`选择在线可信设备`)}</option>{devices.filter((device) => device.device_id !== 'self' && device.trusted && device.online && (device.freshness == null || device.freshness === 'fresh')).map((device) => <option key={device.device_id} value={device.device_id}>{device.display_name || device.device_id}</option>)}</select><button type="button" disabled={busy || !syncTarget || !selectedSyncItems.length} onClick={() => void pushSelection()} className="h-8 rounded-lg border border-line px-3 text-[11px]">{t(`发起安全清单推送`)}</button>{pendingSync && <button type="button" disabled={busy} onClick={() => void uploadAcceptedSync()} className="h-8 rounded-lg border border-line px-3 text-[11px]">{t(`接收方确认后上传`)}</button>}</div>
      {syncError && <p role="alert" className="m-0 text-[11px] text-danger">{syncError}</p>}
      {pendingSync && <p className="m-0 text-[11px] text-fg-3">{t(`传输文件：${pendingSync.filename}。接收端需先在设备页确认并下载；安全偏好文件可手动导入，扩展类别为元数据清单。`)}</p>}
      {syncChanges && <div className="grid gap-2 text-[11px]">{SYNC_CATEGORIES.filter(([id]) => syncCategories.includes(id)).map(([id, label]) => <fieldset key={id} className="grid gap-1 border-0 border-t border-line p-0 pt-2"><legend className="font-medium">{label}</legend>{syncChanges[id]?.length ? syncChanges[id].map((item) => { const key = `${id}:${item.id}`; return <label key={key} className="flex items-center gap-2"><input type="checkbox" checked={selectedSyncItems.includes(key)} onChange={(event) => setSelectedSyncItems((current) => event.target.checked ? [...current, key] : current.filter((entry) => entry !== key))} /><span>{item.id}</span>{item.conflict && <span className="rounded bg-danger-soft px-1 text-danger">{t("冲突")}</span>}<span className="text-fg-3">{item.status === 'new' ? t("新增") : item.status === 'upgrade' ? t("升级") : item.status === 'different' ? t("同版内容不同") : t("同版相同")}</span></label>; }) : <span className="text-fg-3">{t(`无可比较项目`)}</span>}</fieldset>)}</div>}
    </div>
    <ExtensionContentSync apiBaseUrl={apiBaseUrl} onToast={onToast} />
    {grant && <div className="flex flex-wrap items-center gap-3 rounded-lg bg-sunken p-3">{qr && <img src={qr} alt={t("手机扫描以打开 Atlas Remote")} width={160} height={160} className="rounded bg-white p-1" />}<div className="grid min-w-0 flex-1 gap-2"><span className="break-all text-[11px] text-fg-2">{grant.url}</span><button type="button" onClick={() => void copy()} className="h-8 w-fit rounded-lg border border-line px-3 text-[11px]">{t(`复制链接`)}</button><small className="text-fg-3">{t(`凭据到期：${new Date(grant.expires_at * 1000).toLocaleString()}`)}</small></div></div>}
  </section>;
}

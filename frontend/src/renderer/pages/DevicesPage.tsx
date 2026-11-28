import { t } from '../services/i18n';
import { useEffect, useState } from 'react';
import QRCode from 'qrcode';
import { CircleAlert, Laptop, LoaderCircle, Plus, RefreshCw, Smartphone, Trash2 } from 'lucide-react';
import { api } from '../services/api';
import { useAtlasStore } from '../store/useAtlasStore';
import { Button } from '../ui/Button';
import { cn } from '../ui/cn';
import TakeoverSection from './devices/TakeoverSection';
import ClusterControlPage from './ClusterControlPage';
import { field } from './agents/shared';

interface NodeCapabilityState {
  device_id: string;
  declared: string[];
  pending: string[];
  approved: string[];
  revoked: string[];
  updated_at?: string | null;
  generation: number;
  execution_available: boolean;
}
interface FileTransferRow { id: string; source_device: string; target_device: string; filename: string; expected_size: number; received_size: number; state: string; expected_sha256: string; expires_at: string; events: Array<{ event: string; actor_device: string; created_at: string }> }
interface PairingChallenge { challenge_id: string; code: string; expires_at: number; qr_payload: string }
interface PairingRequest { id: string; kind: 'device' | 'dm'; device_id: string; display_name: string; os: string; channel: string; status: string; expires: number }
interface DeviceCommand { id: string; prompt: string; status: string; result: string; created: number }

const panel = 'rounded-2xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]';
const codeChip = 'rounded bg-code px-1 py-0.5 font-mono text-[11.5px] text-fg-2';
const friendlyError = (text: string) => /failed to fetch/i.test(text)
  ? '后端暂时没有回应，确认 Atlas 后端已启动后再试一次。'
  : text;

/** 设备页：设备清单（本机 = atlas-laptop，其余是 ingress）+ 控制权 + 交接卡片 + 动态。 */
export default function DevicesPage({ onToast }: { onToast: (text: string) => void }) {
  const devices = useAtlasStore((state) => state.devices);
  const selfDeviceId = useAtlasStore((state) => state.selfDeviceId);
  const loading = useAtlasStore((state) => state.devicesLoading);
  const error = useAtlasStore((state) => state.devicesError);
  const loadDevices = useAtlasStore((state) => state.loadDevices);
  const patchDevice = useAtlasStore((state) => state.patchDevice);
  const removeDevice = useAtlasStore((state) => state.removeDevice);
  const registerDevice = useAtlasStore((state) => state.registerDevice);
  const apiBaseUrl = useAtlasStore((state) => state.apiBaseUrl);
  const [clusterView, setClusterView] = useState(false);

  const [form, setForm] = useState({ device_id: '', display_name: '', kind: 'phone', os: '', notes: '' });
  const [busy, setBusy] = useState(false);
  const [confirmId, setConfirmId] = useState('');
  const [nodeStates, setNodeStates] = useState<Record<string, NodeCapabilityState>>({});
  const [nodeDrafts, setNodeDrafts] = useState<Record<string, string>>({});
  const [nodeErrors, setNodeErrors] = useState<Record<string, string>>({});
  const [nodeBusy, setNodeBusy] = useState('');
  const [nodeReloadKey, setNodeReloadKey] = useState(0);
  const [transferRows, setTransferRows] = useState<FileTransferRow[]>([]);
  const [transferTarget, setTransferTarget] = useState('');
  const [transferFile, setTransferFile] = useState<File | null>(null);
  const [transferBusy, setTransferBusy] = useState('');
  const [transferTokens, setTransferTokens] = useState<Record<string, string>>({});
  const [pairingChallenge, setPairingChallenge] = useState<PairingChallenge | null>(null);
  const [pairingQr, setPairingQr] = useState('');
  const [pairingClock, setPairingClock] = useState(Date.now);
  const [pairingError, setPairingError] = useState('');
  const [pairingQrError, setPairingQrError] = useState(false);
  const remainingSeconds = pairingChallenge ? Math.max(0, Math.ceil(pairingChallenge.expires_at - pairingClock / 1000)) : 0;
  const [pairingBaseUrl, setPairingBaseUrl] = useState(apiBaseUrl);
  const [pairingRequests, setPairingRequests] = useState<PairingRequest[]>([]);
  const [pairingBusy, setPairingBusy] = useState('');
  const [pairingCredentials, setPairingCredentials] = useState<Record<string, string>>({});
  const [commandDrafts, setCommandDrafts] = useState<Record<string, string>>({});
  const [deviceCommands, setDeviceCommands] = useState<Record<string, DeviceCommand[]>>({});
  const [commandBusy, setCommandBusy] = useState('');
  const nodeDeviceIds = devices.filter((device) => device.kind !== 'atlas-laptop' && device.id !== selfDeviceId).map((device) => device.id).join('\n');
  useEffect(() => { void loadDevices(); }, [loadDevices]);
  const refreshPairing = async () => {
    try { const result = await api<{ requests: PairingRequest[] }>(apiBaseUrl, '/api/devices/pairing/requests'); setPairingRequests(result.requests); }
    catch { /* the page keeps device management available if pairing storage is temporarily unavailable */ }
  };
  useEffect(() => {
    void refreshPairing();
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') void refreshPairing(); }, 5000);
    return () => window.clearInterval(timer);
  }, [apiBaseUrl]);
  useEffect(() => {
    setPairingQr('');
    setPairingQrError(false);
    if (!pairingChallenge) return;
    let active = true;
    void QRCode.toDataURL(pairingChallenge.qr_payload, { width: 240, margin: 2, errorCorrectionLevel: 'M' })
      .then((url) => { if (active) setPairingQr(url); }).catch(() => { if (active) setPairingQrError(true); });
    return () => { active = false; };
  }, [pairingChallenge]);
  useEffect(() => {
    if (!pairingChallenge || remainingSeconds === 0) return;
    const timer = window.setTimeout(() => setPairingClock(Date.now()), Math.min(1000, Math.max(0, pairingChallenge.expires_at * 1000 - Date.now())));
    return () => window.clearTimeout(timer);
  }, [pairingChallenge, pairingClock, remainingSeconds]);
  useEffect(() => {
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') void loadDevices(); }, 20000);
    return () => window.clearInterval(timer);
  }, [loadDevices]);
  useEffect(() => {
    let active = true;
    const ids = nodeDeviceIds ? nodeDeviceIds.split('\n') : [];
    void Promise.all(ids.map(async (id) => {
      try { return [id, await api<NodeCapabilityState>(apiBaseUrl, `/api/devices/${encodeURIComponent(id)}/node-capabilities`)] as const; }
      catch (error) { return [id, error instanceof Error ? error.message : String(error)] as const; }
    })).then((results) => {
      if (!active) return;
      const states: Record<string, NodeCapabilityState> = {};
      const errors: Record<string, string> = {};
      for (const [id, value] of results) {
        if (typeof value === 'string') errors[id] = value;
        else states[id] = value;
      }
      setNodeStates(states);
      setNodeErrors(errors);
      setNodeDrafts((current) => Object.fromEntries(Object.entries(states).map(([id, state]) => [id, current[id] ?? state.declared.join('\n')])));
    });
    return () => { active = false; };
  }, [apiBaseUrl, nodeDeviceIds, nodeReloadKey]);
  const refreshTransfers = async () => {
    const ids = devices.filter((device) => device.trusted).map((device) => device.id);
    const results = await Promise.all(ids.map(async (id) => {
      try { return (await api<{ transfers: FileTransferRow[] }>(apiBaseUrl, `/api/devices/file-transfers?device_id=${encodeURIComponent(id)}`)).transfers; }
      catch { return []; }
    }));
    setTransferRows([...new Map(results.flat().map((row) => [row.id, row])).values()].sort((a, b) => b.expires_at.localeCompare(a.expires_at)));
  };
  useEffect(() => { void refreshTransfers(); }, [apiBaseUrl, nodeDeviceIds, devices.map((device) => `${device.id}:${device.trusted}`).join('|')]);

  const register = async () => {
    setBusy(true);
    const ok = await registerDevice({
      device_id: form.device_id.trim(), display_name: form.display_name.trim() || form.device_id.trim(),
      kind: form.kind, os: form.os.trim(), notes: form.notes.trim(),
    });
    setBusy(false);
    if (ok) { setForm({ device_id: '', display_name: '', kind: 'phone', os: '', notes: '' }); onToast(t("设备已登记")); }
    else onToast(friendlyError(useAtlasStore.getState().devicesError || t("登记失败")));
  };

  const updateNodeState = (id: string, state: NodeCapabilityState) => {
    setNodeStates((current) => ({ ...current, [id]: state }));
    setNodeDrafts((current) => ({ ...current, [id]: state.declared.join('\n') }));
    setNodeErrors((current) => ({ ...current, [id]: '' }));
  };

  const saveNodeDeclaration = async (id: string) => {
    setNodeBusy(id);
    try {
      const capabilities = (nodeDrafts[id] ?? '').split(/\r?\n/).map((name) => name.trim()).filter(Boolean);
      const state = await api<NodeCapabilityState>(apiBaseUrl, `/api/devices/${encodeURIComponent(id)}/node-capabilities`, {
        method: 'PUT', json: { capabilities },
      });
      updateNodeState(id, state);
      onToast(t("节点能力声明已保存；新能力仍需逐项批准"));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setNodeBusy('');
  };

  const approveNodeCapability = async (id: string, capability: string) => {
    setNodeBusy(id);
    try {
      const state = await api<NodeCapabilityState>(apiBaseUrl,
        `/api/devices/${encodeURIComponent(id)}/node-capabilities/${encodeURIComponent(capability)}/approve`, { method: 'POST' });
      updateNodeState(id, state);
      onToast(t(`已明确批准 ${capability} 声明`));
      void loadDevices();
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setNodeBusy('');
  };

  const revokeNodeCapability = async (id: string, capability: string) => {
    setNodeBusy(id);
    try {
      const state = await api<NodeCapabilityState>(apiBaseUrl,
        `/api/devices/${encodeURIComponent(id)}/node-capabilities/${encodeURIComponent(capability)}`, { method: 'DELETE' });
      updateNodeState(id, state);
      onToast(t(`已撤销 ${capability}`));
      void loadDevices();
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setNodeBusy('');
  };
  const rotateTransferCredential = async (id: string) => {
    setNodeBusy(id);
    try {
      const result = await api<{ token: string }>(apiBaseUrl, `/api/devices/${encodeURIComponent(id)}/file-transfer-credential`, { method: 'POST' });
      setTransferTokens((current) => ({ ...current, [id]: result.token }));
      onToast(t("新传输令牌已生成；请复制到配对设备，令牌仅显示这一次"));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setNodeBusy('');
  };
  const createPairingChallenge = async () => {
    if (pairingBusy) return;
    setPairingError('');
    setPairingBusy('challenge');
    try {
      const challenge = await api<PairingChallenge>(apiBaseUrl, '/api/devices/pairing/challenge', { method: 'POST', json: { ttl_seconds: 120, api_base_url: pairingBaseUrl.trim() } });
      setPairingClock(Date.now());
      setPairingChallenge(challenge);
    } catch (error) { setPairingError(friendlyError(error instanceof Error ? error.message : String(error))); }
    finally { setPairingBusy(''); }
  };
  const decidePairing = async (item: PairingRequest, action: 'approve' | 'reject' | 'revoke') => {
    if (pairingBusy) return;
    setPairingError('');
    setPairingBusy(item.id);
    try {
      await api(apiBaseUrl, `/api/devices/pairing/requests/${encodeURIComponent(item.id)}`, { method: 'POST', json: { action } });
      if (item.kind === 'device' && action === 'approve') void loadDevices();
      await refreshPairing();
      onToast(action === 'approve' ? t("配对请求已批准") : action === 'revoke' ? t("配对授权已撤销") : t("配对请求已拒绝"));
    } catch (error) { setPairingError(friendlyError(error instanceof Error ? error.message : String(error))); }
    finally { setPairingBusy(''); }
  };
  const rotatePairingCredential = async (id: string) => {
    setPairingBusy(id);
    try {
      const result = await api<{ credential: string }>(apiBaseUrl, `/api/devices/${encodeURIComponent(id)}/credential/rotate`, { method: 'POST' });
      setPairingCredentials((current) => ({ ...current, [id]: result.credential }));
      onToast(t("新设备凭据已生成；旧凭据立即失效，凭据仅显示这一次"));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setPairingBusy('');
  };
  const revokePairingCredential = async (id: string) => {
    setPairingBusy(id);
    try {
      await api(apiBaseUrl, `/api/devices/${encodeURIComponent(id)}/pairing/revoke`, { method: 'POST' });
      setPairingCredentials((current) => { const next = { ...current }; delete next[id]; return next; });
      onToast(t("设备配对凭据已撤销"));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setPairingBusy('');
  };
  const sendDeviceCommand = async (id: string) => {
    const prompt = (commandDrafts[id] ?? '').trim();
    if (!prompt) return;
    setCommandBusy(id);
    try {
      await api(apiBaseUrl, `/api/devices/commands?device_id=${encodeURIComponent(id)}`, { method: 'POST', json: { prompt } });
      setCommandDrafts((current) => ({ ...current, [id]: '' }));
      onToast(t("指令已放入配对设备收件箱"));
      const rows = await api<{ commands: DeviceCommand[] }>(apiBaseUrl, `/api/devices/${encodeURIComponent(id)}/commands`);
      setDeviceCommands((current) => ({ ...current, [id]: rows.commands }));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setCommandBusy('');
  };
  const refreshDeviceCommands = async (id: string) => {
    try { const rows = await api<{ commands: DeviceCommand[] }>(apiBaseUrl, `/api/devices/${encodeURIComponent(id)}/commands`); setDeviceCommands((current) => ({ ...current, [id]: rows.commands })); }
    catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
  };

  const startFileTransfer = async () => {
    if (!transferFile || !transferTarget || !selfDeviceId) return;
    if (transferFile.size > 100 * 1024 * 1024) { onToast(t("文件最大为 100 MiB")); return; }
    setTransferBusy('create');
    try {
      const digest = await crypto.subtle.digest('SHA-256', await transferFile.arrayBuffer());
      const sha256 = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, '0')).join('');
      await api(apiBaseUrl, '/api/devices/file-transfers', { method: 'POST', json: { source_device_id: selfDeviceId, target_device_id: transferTarget, filename: transferFile.name, size: transferFile.size, sha256 } });
      setTransferFile(null);
      await refreshTransfers();
      onToast(t("已向接收设备创建文件请求；接收方确认后即可开始传输"));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setTransferBusy('');
  };
  const acceptTransfer = async (row: FileTransferRow) => {
    setTransferBusy(row.id);
    try {
      await api(apiBaseUrl, `/api/devices/file-transfers/${encodeURIComponent(row.id)}/accept?device_id=${encodeURIComponent(row.target_device)}`, { method: 'POST' });
      await refreshTransfers();
      onToast(t("接收设备已确认；发送端可以开始上传"));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setTransferBusy('');
  };
  const uploadTransfer = async (row: FileTransferRow) => {
    if (!transferFile || row.source_device !== selfDeviceId || transferFile.name !== row.filename || transferFile.size !== row.expected_size) { onToast(t("请重新选择与请求文件同名且大小一致的文件")); return; }
    setTransferBusy(row.id);
    try {
      const chunkBytes = 1024 * 1024;
      for (let offset = 0; offset < transferFile.size; offset += chunkBytes) {
        const chunk = transferFile.slice(offset, Math.min(offset + chunkBytes, transferFile.size));
        await api(apiBaseUrl, `/api/devices/file-transfers/${encodeURIComponent(row.id)}/chunks/${offset}?device_id=${encodeURIComponent(row.source_device)}`, { method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: chunk });
        await refreshTransfers();
      }
      onToast(t("文件已上传并通过 SHA-256 校验，等待接收端取回"));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setTransferBusy('');
  };
  const cancelTransfer = async (row: FileTransferRow) => {
    setTransferBusy(row.id);
    try {
      const actor = row.source_device === selfDeviceId ? row.source_device : row.target_device;
      await api(apiBaseUrl, `/api/devices/file-transfers/${encodeURIComponent(row.id)}/cancel?device_id=${encodeURIComponent(actor)}`, { method: 'POST' });
      await refreshTransfers();
      onToast(t("文件传输已取消"));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setTransferBusy('');
  };
  const downloadTransfer = async (row: FileTransferRow) => {
    setTransferBusy(row.id);
    try {
      const response = await fetch(`${apiBaseUrl}/api/devices/file-transfers/${encodeURIComponent(row.id)}/download?device_id=${encodeURIComponent(row.target_device)}`);
      if (!response.ok) throw new Error(t(`下载失败：HTTP ${response.status}`));
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a'); anchor.href = url; anchor.download = row.filename; anchor.click(); URL.revokeObjectURL(url);
      await refreshTransfers();
      onToast(t("文件已保存到浏览器下载目录"));
    } catch (error) { onToast(friendlyError(error instanceof Error ? error.message : String(error))); }
    setTransferBusy('');
  };

  if (clusterView) return <ClusterControlPage apiBaseUrl={apiBaseUrl} onBack={() => setClusterView(false)} onToast={onToast} />;

  return <div className="screen page"><div className="page-inner">
    <header className="page-head">
      <div><h1>{t(`设备`)}</h1><p>{t(`配对和管理设备，查看各设备的在线状态与可用能力。`)}</p></div>
      <div className="btns">
        <Button variant="secondary" onClick={() => setClusterView(true)} aria-label={t("打开 Atlas 多机集群")}>{t(`Atlas 多机集群`)}</Button>
        <Button variant="ghost" size="icon" onClick={() => void loadDevices()} disabled={loading} aria-label={t("刷新设备")}>{loading ? <LoaderCircle className="animate-spin" /> : <RefreshCw />}</Button>
      </div>
    </header>

    {error && <div className="error-note" role="alert"><CircleAlert size={16} className="shrink-0" /><span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{friendlyError(error)}</span><Button variant="ghost" size="sm" disabled={loading} onClick={() => void loadDevices()}>{t(`重试`)}</Button></div>}

    <TakeoverSection selfDeviceId={selfDeviceId} onToast={onToast} />

    <section className={cn(panel, 'mt-4 p-4')} aria-label={t("设备扫码配对与私信配对请求")}>
      <h2 className="m-0 text-[15px] font-semibold text-heading">{t(`配对设备`)}</h2>
      <p className="mb-3 mt-1 text-[12px] leading-relaxed text-fg-2">{t(`填入另一台设备能访问的地址。扫码提交申请后，在这里批准。`)}</p>
      <form className="flex flex-wrap items-end gap-2" onSubmit={(event) => { event.preventDefault(); void createPairingChallenge(); }}>
        <label className="grid min-w-[min(230px,100%)] flex-1 gap-1.5 text-[12px] text-fg-2">{t("Atlas 地址")}
          <input aria-label={t("设备可访问的 Atlas 地址")} type="url" required value={pairingBaseUrl} disabled={Boolean(pairingBusy)} onChange={(event) => setPairingBaseUrl(event.target.value)}
            placeholder="http://192.168.1.10:8765" className={cn(field, 'min-w-0')} />
        </label>
        <Button type="submit" variant="primary" disabled={Boolean(pairingBusy)}>
          {pairingBusy === 'challenge' ? <><LoaderCircle size={13} className="animate-spin" />{t("生成中…")}</> : pairingChallenge ? t("重新生成二维码") : t("生成配对二维码")}
        </Button>
      </form>
      {pairingError && <p role="alert" className="mb-0 mt-3 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger [overflow-wrap:anywhere]">{pairingError}</p>}
      {pairingChallenge && (remainingSeconds === 0
        ? <p role="status" className="mb-0 mt-3 rounded-lg bg-sunken px-3 py-2 text-[12.5px] text-fg-2">{t(`配对码已过期，请重新生成二维码。`)}</p>
        : <div className="mt-3 flex flex-wrap items-center gap-4 rounded-xl bg-sunken p-3">
          {pairingQr ? <img src={pairingQr} alt={t("设备配对二维码")} width={160} height={160} className="size-40 rounded-lg bg-white p-1" />
            : !pairingQrError && <div role="status" className="grid size-40 place-items-center rounded-lg bg-card text-[12px] text-fg-2">{t(`正在生成二维码…`)}</div>}
          <div className="min-w-[min(190px,100%)] flex-1 text-[12px] text-fg-2">
            <p className="m-0">{pairingQrError ? t("二维码无法显示，可在配对设备上输入配对码。") : t("请用要配对的设备扫码，也可以输入配对码。")}</p>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <code className="select-all rounded-md bg-card px-2 py-1 font-mono text-[19px] font-medium tabular-nums tracking-[.12em] text-heading" aria-label={t("配对码")}>{pairingChallenge.code}</code>
              <span className="tabular-nums text-fg-2" aria-label={t("剩余有效时间")}>{t(`${Math.floor(remainingSeconds / 60)}:${String(remainingSeconds % 60).padStart(2, '0')} 后过期`)}</span>
            </div>
            <Button className="mt-1.5" size="sm" variant="ghost" onClick={() => setPairingChallenge(null)}>{t(`关闭二维码`)}</Button>
          </div>
        </div>)}
      <div className="mt-3 grid gap-2">
        {pairingRequests.map((item) => <article key={item.id} className="flex flex-wrap items-center gap-2 rounded-xl bg-sunken px-3 py-2 text-[12px]">
          <b className="min-w-0 truncate text-fg" title={item.kind === 'device' ? `设备：${item.display_name}` : `DM：${item.channel} / ${item.device_id}`}>{item.kind === 'device' ? t(`设备：${item.display_name}`) : `DM：${item.channel} / ${item.device_id}`}</b>
          {item.os && <span className="text-fg-3">{item.os}</span>}<span className="tabular-nums text-fg-3">{t(`${item.status === 'approved' ? '已批准' : '等待批准'} · 失效 ${new Date(item.expires * 1000).toLocaleString()}`)}</span><span className="flex-1" />
          {item.status === 'pending' && <><Button size="sm" variant="secondary" disabled={Boolean(pairingBusy)} onClick={() => void decidePairing(item, 'approve')}>{t(`批准`)}</Button><Button size="sm" variant="ghost" disabled={Boolean(pairingBusy)} onClick={() => void decidePairing(item, 'reject')}>{t(`拒绝`)}</Button></>}
          {item.kind === 'dm' && item.status === 'approved' && <Button size="sm" variant="ghost" disabled={Boolean(pairingBusy)} onClick={() => void decidePairing(item, 'revoke')}>{t(`撤销批准`)}</Button>}
        </article>)}
        {!pairingRequests.length && <p className="m-0 text-[11.5px] text-fg-3">{t(`当前没有待处理设备或 DM 配对请求。`)}</p>}
      </div>
    </section>

    <section className="mt-6" aria-label={t("设备列表")}>
      <h2 className="m-0 mb-2 px-1 text-[14px] font-semibold text-heading">{t(`设备清单`)}</h2>
      <div className="grid gap-3 sm:grid-cols-2">
        {devices.map((device) => {
          const self = device.id === selfDeviceId || device.kind === 'atlas-laptop';
          const online = Boolean(device.online);
          return <article key={device.id} className={cn(panel, 'min-w-0 p-4')}>
            <header className="flex min-w-0 items-center gap-2.5">
              {self ? <Laptop size={17} className="shrink-0 text-brand" /> : <Smartphone size={17} className="shrink-0 text-fg-3" />}
              <b className="min-w-0 truncate text-[14px] font-medium text-fg" title={device.display_name}>{device.display_name}</b>
              {self && <span className="shrink-0 rounded-full bg-brand-soft px-2 py-0.5 text-[11px] text-brand">{t(`本机 · atlas-laptop`)}</span>}
              <span className="flex-1" />
              <span className={cn('flex shrink-0 items-center gap-1 text-[12px]', online ? 'text-ok' : 'text-fg-3')}>
                <i className={cn('size-1.5 rounded-full', online ? 'bg-ok' : 'bg-fg-3')} />{online ? t("在线") : t("离线")}
              </span>
            </header>
            <p className="mb-2 mt-1.5 text-[12.5px] leading-[1.6] text-fg-3 [overflow-wrap:anywhere]">
              {device.kind}{device.os ? ` · ${device.os}` : ''}{device.notes ? ` · ${device.notes}` : ''}
              {device.presence?.activity ? t(` · 正在：${device.presence.activity}`) : ''}
            </p>
            <div className="flex items-center gap-2.5">
              <label className="flex items-center gap-1.5 text-[12.5px] text-fg-2">
                <input type="checkbox" checked={Boolean(device.trusted)} disabled={self}
                  onChange={(event) => void patchDevice(device.id, { trusted: event.target.checked }).then(() => onToast(t("已更新")))} />
                {t("信任这台设备")}
              </label>
              <span className="flex-1" />
              {!self && <Button size="sm" variant={confirmId === device.id ? 'danger' : 'ghost'}
                onClick={() => { if (confirmId !== device.id) { setConfirmId(device.id); return; } setConfirmId(''); void removeDevice(device.id).then(() => onToast(t("设备已移除"))); }}>
                <Trash2 />{confirmId === device.id ? t("确认移除") : t("移除")}
              </Button>}
            </div>
            {!self && <div className="mt-3 border-t border-line pt-3" aria-label={t(`${device.display_name}节点能力审批`)}>
              <div className="flex flex-wrap items-center gap-2 text-[12.5px]">
                <b className="font-medium text-fg">{t(`节点能力声明`)}</b>
                <span className="flex-1" />
                {nodeStates[device.id] && <><span className={cn('rounded-full px-2 py-0.5 text-[10.5px]', nodeStates[device.id].execution_available ? 'bg-ok-soft text-ok' : 'bg-sunken text-fg-3')}>{nodeStates[device.id].execution_available ? t("能力可调用") : t("等待在线与批准")}</span><span className="tabular-nums text-fg-3">generation {nodeStates[device.id].generation}</span></>}
              </div>
              <p className="mb-2 mt-1 text-[11.5px] leading-[1.5] text-fg-3">{t("在线配对浏览器节点可执行")} <code className={codeChip}>device.status</code>、<code className={codeChip}>notifications.send</code>、<code className={codeChip}>camera.capture</code>、<code className={codeChip}>location.read</code> 与 <code className={codeChip}>media.control</code>{t("。节点会报告浏览器实际支持的能力；在这里批准后，Agent 工具才可调用。摄像头、定位与通知使用设备浏览器自己的权限提示；相机帧和定位坐标会作为工具结果返回当前 Agent 运行。媒体播放需在节点页面点「启用本机媒体播放」。")}</p>
              {nodeErrors[device.id]
                ? <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">
                    <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{t(`无法读取节点能力：${friendlyError(nodeErrors[device.id])}`)}</span>
                    <Button variant="ghost" size="sm" className="text-danger hover:text-danger" onClick={() => setNodeReloadKey((value) => value + 1)}>{t(`重试`)}</Button>
                  </div>
                : <>
                  <label className="grid gap-1 text-[11.5px] text-fg-3">{t("每行一个能力标识")}
                    <textarea rows={2} value={nodeDrafts[device.id] ?? ''}
                      onChange={(event) => setNodeDrafts((current) => ({ ...current, [device.id]: event.target.value }))}
                      placeholder={'device.status\nnotifications.send\ncamera.capture\nlocation.read\nmedia.control\nfiles.send\nfiles.receive'} className={cn(field, 'h-auto min-h-20 resize-y py-2 font-mono text-[12px]')} />
                  </label>
                  <div className="mt-2 flex flex-wrap items-center gap-1.5">
                    <Button size="sm" variant="secondary" disabled={nodeBusy === device.id}
                      onClick={() => void saveNodeDeclaration(device.id)}>{t("保存声明")}</Button>
                    {nodeBusy === device.id && <LoaderCircle size={13} className="animate-spin text-fg-3" />}
                  </div>
                  {nodeStates[device.id]?.pending.map((capability) => <div key={`pending:${capability}`} className="mt-2 flex items-center gap-2 text-[12px]">
                    <span className="min-w-0 flex-1 text-fg-2">{t("待批准：")}<code className={codeChip}>{capability}</code></span>
                    <Button size="sm" variant="secondary" disabled={nodeBusy === device.id}
                      onClick={() => void approveNodeCapability(device.id, capability)}>{t("明确批准")}</Button>
                  </div>)}
                  {nodeStates[device.id]?.approved.map((capability) => <div key={`approved:${capability}`} className="mt-2 flex items-center gap-2 text-[12px]">
                    <span className="min-w-0 flex-1 text-ok">{t("已批准：")}<code className={codeChip}>{capability}</code></span>
                    <Button size="sm" variant="ghost" disabled={nodeBusy === device.id}
                      onClick={() => void revokeNodeCapability(device.id, capability)}>{t("撤销")}</Button>
                  </div>)}
                  {nodeStates[device.id]?.revoked.map((capability) => <div key={`revoked:${capability}`} className="mt-2 flex items-center gap-2 text-[12px]">
                    <span className="min-w-0 flex-1 text-fg-3">{t("已撤销：")}<code className={codeChip}>{capability}</code></span>
                    <Button size="sm" variant="ghost" disabled={nodeBusy === device.id}
                      onClick={() => void approveNodeCapability(device.id, capability)}>{t("重新批准")}</Button>
                  </div>)}
                  <div className="mt-2 border-t border-line pt-2">
                    <Button size="sm" variant="secondary" disabled={nodeBusy === device.id || !device.trusted} onClick={() => void rotateTransferCredential(device.id)}>{t(`生成 / 轮换传输令牌`)}</Button>
                    {transferTokens[device.id] && <label className="mt-2 grid gap-1 text-[11px] text-fg-3">{t("一次性传输令牌（请安全复制到配对设备；轮换会立即使旧令牌失效）")}<textarea readOnly rows={2} value={transferTokens[device.id]} onFocus={(event) => event.currentTarget.select()} className={cn(field, 'h-auto font-mono text-[11px]')} /></label>}
                  </div>
                </>}
            </div>}
            {!self && device.trusted && <div className="mt-3 grid gap-2 border-t border-line pt-3" aria-label={t(`${device.display_name}配对凭据与指令`)}>
              <div className="flex flex-wrap items-center gap-2"><b className="text-[12.5px] font-medium text-fg">{t(`安全配对凭据`)}</b><span className="flex-1" />
                <Button size="sm" variant="secondary" disabled={pairingBusy === device.id} onClick={() => void rotatePairingCredential(device.id)}>{t(`轮换设备凭据`)}</Button>
                <Button size="sm" variant="ghost" disabled={pairingBusy === device.id} onClick={() => void revokePairingCredential(device.id)}>{t(`撤销配对`)}</Button>
              </div>
              {pairingCredentials[device.id] && <label className="grid gap-1 text-[11px] text-fg-3">{t("一次性设备凭据（复制到该设备；轮换后旧凭据立即失效）")}<textarea readOnly rows={2} value={pairingCredentials[device.id]} onFocus={(event) => event.currentTarget.select()} className={cn(field, 'h-auto font-mono text-[11px]')} /></label>}
              <div className="flex flex-wrap items-end gap-2"><label className="grid min-w-[220px] flex-1 gap-1 text-[11px] text-fg-3">{t("向设备投递指令")}<textarea rows={2} maxLength={8000} value={commandDrafts[device.id] ?? ''} onChange={(event) => setCommandDrafts((current) => ({ ...current, [device.id]: event.target.value }))} placeholder={t("需要配对设备执行的内容")} className={cn(field, 'h-auto resize-y py-2')} /></label>
                <Button size="sm" variant="secondary" disabled={commandBusy === device.id || !(commandDrafts[device.id] ?? '').trim()} onClick={() => void sendDeviceCommand(device.id)}>{t(`发送指令`)}</Button>
                <Button size="sm" variant="ghost" disabled={commandBusy === device.id} onClick={() => void refreshDeviceCommands(device.id)}>{t(`刷新结果`)}</Button>
              </div>
              {(deviceCommands[device.id] ?? []).map((command) => <div key={command.id} className="rounded-lg bg-sunken p-2 text-[11.5px]"><div className="flex gap-2"><b>{command.status === 'completed' ? t("已完成") : command.status === 'delivered' ? t("已送达") : t("等待设备领取")}</b><span className="tabular-nums text-fg-3">{new Date(command.created * 1000).toLocaleString()}</span></div><p className="mb-1 mt-1 whitespace-pre-wrap text-fg-2">{command.prompt}</p>{command.result && <pre className="m-0 max-h-32 overflow-auto scroll-contain whitespace-pre-wrap border-t border-line pt-1 text-fg-3">{command.result}</pre>}</div>)}
            </div>}
          </article>;
        })}
        {!devices.length && !loading && <div className="px-6 py-10 text-center text-[13px] leading-relaxed text-fg-3 sm:col-span-2">
          <Laptop size={22} className="mx-auto mb-2.5 block text-fg-3" />
          <b className="mb-1 block text-[15px] font-medium text-fg">{t(`还没有登记任何设备`)}</b>
          <p className="mx-auto m-0 max-w-[440px]">{t(`Atlas 启动后会登记本机。其他设备配对成功后会显示在这里。`)}</p>
        </div>}
      </div>
    </section>

    <section className={cn(panel, 'mt-6 p-4')} aria-label={t("设备文件传输")}>
      <h2 className="m-0 text-[14px] font-semibold text-heading">{t(`配对设备文件传输`)}</h2>
      <p className="mb-3 mt-1 text-[11.5px] leading-[1.55] text-fg-3">{t("接收设备需可信并批准")} <code className={codeChip}>files.receive</code>{t("，发送节点需批准")} <code className={codeChip}>files.send</code>{t("；单文件最大 100 MiB，1 MiB 分块上传，SHA-256 完整性校验，请求 24 小时过期。接收确认后开始传输。")}</p>
      <div className="flex flex-wrap items-end gap-2">
        <label className="grid min-w-[220px] gap-1 text-[12px] text-fg-2">{t("接收设备")}<select className={field} value={transferTarget} onChange={(event) => setTransferTarget(event.target.value)}><option value="">{t(`选择已批准接收能力的设备`)}</option>{devices.filter((device) => device.id !== selfDeviceId && device.trusted && nodeStates[device.id]?.approved.includes('files.receive')).map((device) => <option key={device.id} value={device.id}>{device.display_name} · {device.id}</option>)}</select></label>
        <label className="grid gap-1 text-[12px] text-fg-2">{t("文件")}<input type="file" onChange={(event) => setTransferFile(event.target.files?.[0] ?? null)} /></label>
        <Button variant="secondary" disabled={transferBusy === 'create' || !transferFile || !transferTarget} onClick={() => void startFileTransfer()}>{transferBusy === 'create' ? <><LoaderCircle className="animate-spin" />{t("准备中…")}</> : t("请求发送")}</Button>
        <Button variant="ghost" onClick={() => void refreshTransfers()}>{t(`刷新传输`)}</Button>
      </div>
      <div className="mt-3 grid gap-2">{transferRows.map((row) => <article key={row.id} className="rounded-xl bg-sunken p-3 text-[12px]"><div className="flex flex-wrap items-center gap-2"><b className="min-w-0 truncate text-fg" title={row.filename}>{row.filename}</b><code className="font-mono text-[11px] text-fg-3">{row.id.slice(0, 10)}</code><span className="text-fg-3">{row.state}</span><span className="flex-1 text-right tabular-nums text-fg-3">{row.received_size}/{row.expected_size} bytes · {Math.floor(row.received_size / row.expected_size * 100)}%</span></div><div className="mt-1 h-1.5 overflow-hidden rounded-full bg-line" role="progressbar" aria-label={t("传输进度")} aria-valuemin={0} aria-valuemax={row.expected_size} aria-valuenow={row.received_size}><div className="h-full rounded-full bg-brand" style={{ width: `${Math.floor(row.received_size / row.expected_size * 100)}%` }} /></div><div className="mt-2 flex flex-wrap items-center gap-1.5">{row.state === 'awaiting_confirmation' && row.target_device === selfDeviceId && <Button size="sm" variant="secondary" disabled={transferBusy === row.id} onClick={() => void acceptTransfer(row)}>{t(`接收并授权`)}</Button>}{row.state === 'uploading' && row.source_device === selfDeviceId && <Button size="sm" variant="secondary" disabled={transferBusy === row.id || !transferFile || transferFile.name !== row.filename || transferFile.size !== row.expected_size} onClick={() => void uploadTransfer(row)}>{t(`上传文件分块`)}</Button>}{row.state === 'ready' && row.target_device === selfDeviceId && <Button size="sm" variant="secondary" disabled={transferBusy === row.id} onClick={() => void downloadTransfer(row)}>{t(`下载并完成`)}</Button>}{['awaiting_confirmation', 'uploading', 'ready'].includes(row.state) && <Button size="sm" variant="ghost" disabled={transferBusy === row.id} onClick={() => void cancelTransfer(row)}>{t(`取消`)}</Button>}<span className="flex-1" /><span className="min-w-0 truncate text-[10px] tabular-nums text-fg-3" title={row.expected_sha256}>{t(`SHA-256 ${row.expected_sha256.slice(0, 16)}… · 到期 ${new Date(row.expires_at).toLocaleString()}`)}</span></div><p className="mb-0 mt-1 text-[10px] text-fg-3 [overflow-wrap:anywhere]">{t(`审计：${row.events.map((event) => `${event.event}/${event.actor_device}`).join(' → ')}`)}</p></article>)}{!transferRows.length && <span className="text-[11px] text-fg-3">{t(`当前没有文件传输请求`)}</span>}</div>
    </section>

    <section className="mt-6 max-w-[620px]" aria-label={t("登记入口设备")}>
      <h2 className="m-0 mb-2 px-1 text-[14px] font-semibold text-heading">{t(`登记一台入口设备`)}</h2>
      <p className="m-0 mb-3 px-1 text-[12px] leading-[1.6] text-fg-3">{t(`登记设备后可单独标记为可信，并逐项审批文件传输能力；登记本身不会开放远程执行。`)}</p>
      <form className={cn(panel, 'grid gap-2.5 p-4')} onSubmit={(event) => { event.preventDefault(); void register(); }}>
        <div className="grid grid-cols-2 gap-2.5">
          <label className="grid gap-1 text-[12.5px] text-fg-2">{t("设备 ID")}
            <input required value={form.device_id} onChange={(event) => setForm({ ...form, device_id: event.target.value })}
              placeholder="my-phone" className={cn(field, 'font-mono text-[12.5px]')} />
          </label>
          <label className="grid gap-1 text-[12.5px] text-fg-2">{t("显示名")}
            <input value={form.display_name} onChange={(event) => setForm({ ...form, display_name: event.target.value })}
              placeholder={t("我的手机")} className={field} />
          </label>
        </div>
        <div className="grid grid-cols-2 gap-2.5">
          <label className="grid gap-1 text-[12.5px] text-fg-2">{t("类型")}
            <select value={form.kind} onChange={(event) => setForm({ ...form, kind: event.target.value })} className={field}>
              <option value="phone">{t(`手机`)}</option>
              <option value="laptop">{t(`电脑（ingress）`)}</option>
              <option value="ingress">{t(`其他入口`)}</option>
            </select>
          </label>
          <label className="grid gap-1 text-[12.5px] text-fg-2">{t("系统")}
            <input value={form.os} onChange={(event) => setForm({ ...form, os: event.target.value })} placeholder="iOS 19" className={field} />
          </label>
        </div>
        <div className="flex items-center gap-2">
          <Button type="submit" variant="primary" disabled={busy || !form.device_id.trim()}><Plus />{t("登记")}</Button>
          {busy && <LoaderCircle size={15} className="animate-spin text-fg-3" />}
        </div>
      </form>
    </section>
  </div></div>;
}
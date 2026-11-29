import { useEffect, useMemo, useState } from 'react';
import QRCode from 'qrcode';
import { api } from '../../services/api';
import { t } from '../../services/i18n';
import { usePanelAlive } from './panelLifecycle';

export type PairingTicket = {
  pairing_id: string;
  device_label: string;
  status: 'waiting' | 'claimed' | 'expired' | 'revoked';
  created_at: number;
  expires_at: number;
  session_ttl_seconds: number;
  client_mode: string;
  claimed_at: number | null;
  session_id: string | null;
  claimed_device_id: string | null;
  client_address: string | null;
  attachment_id: string | null;
};

type TicketResponse = PairingTicket & { token: string; url: string; host: string };

const field = 'h-8 rounded-lg border border-line bg-surface px-2 text-[12px] text-fg';

function remainingSeconds(ticket: PairingTicket | null, now: number): number {
  if (!ticket) return 0;
  return Math.max(0, Math.ceil(ticket.expires_at - now / 1000));
}

function statusLabel(status: PairingTicket['status']): string {
  if (status === 'claimed') return t('已配对');
  if (status === 'expired') return t('已过期');
  if (status === 'revoked') return t('已取消');
  return t('等待扫码');
}

export default function MobileRemotePairingWizard({
  apiBaseUrl, onToast, attachmentId,
}: {
  apiBaseUrl: string;
  onToast: (text: string) => void;
  attachmentId?: string;
}) {
  const alive = usePanelAlive();
  const [deviceLabel, setDeviceLabel] = useState('我的手机');
  const [ttlSeconds, setTtlSeconds] = useState(120);
  const [sessionTtlSeconds, setSessionTtlSeconds] = useState(8 * 60 * 60);
  const [ticket, setTicket] = useState<TicketResponse | null>(null);
  const [qr, setQr] = useState('');
  const [pairings, setPairings] = useState<PairingTicket[]>([]);
  const [now, setNow] = useState(Date.now);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const loadRecent = async () => {
    try {
      const result = await api<{ pairings: PairingTicket[] }>(apiBaseUrl, '/api/remote/pairing/wizard');
      if (alive.current) setPairings(result.pairings ?? []);
    } catch {
      // The wizard stays usable when status storage is unavailable; the
      // legacy direct-link section below is always available as fallback.
    }
  };

  useEffect(() => { void loadRecent(); }, [apiBaseUrl, alive]);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const active = ticket && ticket.status === 'waiting' && remainingSeconds(ticket, now) > 0;

  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => { void refreshStatus(); }, 3000);
    return () => window.clearInterval(timer);
  }, [active, ticket?.pairing_id, apiBaseUrl]);

  const refreshStatus = async () => {
    if (!ticket) return;
    try {
      const result = await api<PairingTicket>(apiBaseUrl, `/api/remote/pairing/wizard/${encodeURIComponent(ticket.pairing_id)}`);
      if (!alive.current) return;
      setTicket((current) => current ? { ...current, ...result, token: current.token, url: current.url } : current);
      if (result.status === 'claimed') {
        onToast(t(`设备已配对：${result.device_label}`));
        void loadRecent();
      }
      if (result.status === 'expired' || result.status === 'revoked') void loadRecent();
    } catch (exc) {
      if (alive.current && ticket.status === 'waiting') setError(exc instanceof Error ? exc.message : String(exc));
    }
  };

  const createTicket = async () => {
    const label = deviceLabel.trim();
    if (!label) { setError(t('请输入设备名称')); return; }
    setBusy(true); setError('');
    try {
      const result = await api<TicketResponse>(apiBaseUrl, '/api/remote/pairing/wizard', {
        method: 'POST',
        json: {
          device_label: label,
          ttl_seconds: ttlSeconds,
          session_ttl_seconds: sessionTtlSeconds,
          attachment_id: attachmentId || undefined,
        },
      });
      const image = await QRCode.toDataURL(result.url, { width: 220, margin: 1 });
      if (!alive.current) return;
      setTicket(result); setQr(image); setNow(Date.now()); await loadRecent();
      onToast(t(`配对二维码已生成，${ttlSeconds} 秒内有效`));
    } catch (exc) {
      if (alive.current) setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (alive.current) setBusy(false);
    }
  };

  const cancelTicket = async () => {
    if (!ticket) return;
    setBusy(true); setError('');
    try {
      await api(apiBaseUrl, `/api/remote/pairing/wizard/${encodeURIComponent(ticket.pairing_id)}`, { method: 'DELETE' });
      if (!alive.current) return;
      setTicket(null); setQr(''); await loadRecent();
      onToast(t('配对已取消'));
    } catch (exc) {
      if (alive.current) setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (alive.current) setBusy(false);
    }
  };

  const remaining = useMemo(() => remainingSeconds(ticket, now), [ticket, now]);
  const sessionExpiry = ticket?.status === 'claimed' && ticket.session_id
    ? new Date((ticket.claimed_at ?? 0) * 1000 + ticket.session_ttl_seconds * 1000).toLocaleString()
    : '';

  return <section className="grid gap-2 rounded-xl border border-line bg-sunken p-3" aria-label={t('手机配对向导')}>
    <div>
      <h4 className="m-0 text-[12.5px] font-medium text-heading">{t('手机配对向导')}</h4>
      <p className="m-0 mt-1 text-[11px] leading-relaxed text-fg-3">{t('在本机生成一次性配对二维码：用手机浏览器扫码后自动换取本机会话凭据。二维码按所选时间过期且只能使用一次；所有流量仍走局域网内的 Atlas 服务，不需要云端账号。')}</p>
    </div>
    <div className="flex flex-wrap items-end gap-2">
      <label className="grid min-w-[150px] flex-1 gap-1 text-[11px]">{t('设备名称')}<input aria-label={t('设备名称')} className={field} value={deviceLabel} maxLength={120} onChange={(event) => setDeviceLabel(event.target.value)} placeholder={t('例如 厨房手机')} /></label>
      <label className="grid gap-1 text-[11px]">{t('配对有效期')}<select aria-label={t('配对有效期')} className={field} value={ttlSeconds} onChange={(event) => setTtlSeconds(Number(event.target.value))}>
        <option value={60}>{t('60 秒')}</option>
        <option value={120}>{t('2 分钟')}</option>
        <option value={300}>{t('5 分钟')}</option>
        <option value={600}>{t('10 分钟')}</option>
      </select></label>
      <label className="grid gap-1 text-[11px]">{t('手机会话有效期')}<select aria-label={t('手机会话有效期')} className={field} value={sessionTtlSeconds} onChange={(event) => setSessionTtlSeconds(Number(event.target.value))}>
        <option value={2 * 60 * 60}>{t('2 小时')}</option>
        <option value={8 * 60 * 60}>{t('8 小时')}</option>
        <option value={24 * 60 * 60}>{t('24 小时')}</option>
      </select></label>
      <button type="button" disabled={busy} onClick={() => void createTicket()} className="h-8 rounded-lg bg-brand px-3 text-[12px] text-white">{busy ? t('正在生成…') : t('生成配对二维码')}</button>
    </div>
    {error && <p role="alert" className="m-0 text-[11px] text-danger">{error}</p>}
    {ticket && <div className="flex flex-wrap items-start gap-3 rounded-lg border border-line bg-surface p-3" data-pairing-id={ticket.pairing_id}>
      {qr && <img src={qr} alt={t('手机扫描配对二维码')} width={160} height={160} className="rounded bg-white p-1" />}
      <div className="grid min-w-0 flex-1 gap-1 text-[11px]">
        <strong className="text-heading">{ticket.device_label} · {statusLabel(ticket.status)}</strong>
        <span className="break-all font-mono text-[10.5px] text-fg-2">{ticket.url}</span>
        <span className="break-all text-[10.5px] text-fg-3">{t('一次性令牌')}：<code>{ticket.token}</code></span>
        <span className={ticket.status === 'waiting' && remaining <= 10 ? 'text-danger' : 'text-fg-3'}>
          {ticket.status === 'waiting' ? t(`剩余 ${remaining} 秒；过期后请重新生成`) : statusLabel(ticket.status)}
        </span>
        {ticket.status === 'claimed' && sessionExpiry && <span className="text-fg-3">{t(`会话到期：${sessionExpiry}`)}</span>}
        {ticket.attachment_id && <span className="text-fg-3">{t(`共享附件通道：${ticket.attachment_id}`)}</span>}
        <div className="flex flex-wrap gap-2 pt-1">
          <button type="button" disabled={busy} onClick={() => void refreshStatus()} className="h-7 rounded-lg border border-line px-2 text-[11px]">{t('刷新配对状态')}</button>
          {ticket.status === 'waiting' && <button type="button" disabled={busy} onClick={() => void cancelTicket()} className="h-7 rounded-lg border border-line px-2 text-[11px] text-danger">{t('取消配对')}</button>}
        </div>
      </div>
    </div>}
    {pairings.length > 0 && <div className="grid gap-0.5 text-[10.5px] text-fg-3">
      <strong className="text-[11px] text-heading">{t('最近的配对')}</strong>
      {pairings.slice(0, 5).map((item) => <div key={item.pairing_id} data-pairing-id={item.pairing_id} className="flex items-center justify-between gap-2">
        <span className="min-w-0 truncate">{item.device_label} · {statusLabel(item.status)}</span>
        <span className="shrink-0">{new Date(item.created_at * 1000).toLocaleTimeString()}</span>
      </div>)}
    </div>}
  </section>;
}

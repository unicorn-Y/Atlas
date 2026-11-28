import { t } from '../../services/i18n';
import { useEffect, useState, type FormEvent } from 'react';
import { api } from '../../services/api';
import styles from '../../App.module.css';
import { usePanelAlive } from './panelLifecycle';

type NetworkSettings = {
  proxy_configured: boolean;
  proxy_status: 'not_configured' | 'configured' | 'missing' | 'unavailable';
  proxy_label: string | null;
  ca_bundle_path: string;
  restart_required: boolean;
  supported_transports: string[];
  unsupported_transports: string[];
  tool_egress: Record<string, 'system_proxy' | 'model_proxy' | 'direct'>;
  egress_tools: string[];
};

export default function NetworkSettingsPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const alive = usePanelAlive();
  const [settings, setSettings] = useState<NetworkSettings | null>(null);
  const [proxyUrl, setProxyUrl] = useState('');
  const [clearProxy, setClearProxy] = useState(false);
  const [caBundlePath, setCaBundlePath] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [egress, setEgress] = useState<Record<string, 'system_proxy' | 'model_proxy' | 'direct'>>({});
  const [probe, setProbe] = useState<Record<string, string>>({});
  const field = 'h-9 w-full rounded-[9px] bg-sunken px-3 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)] disabled:opacity-60';

  const load = async () => {
    const result = await api<NetworkSettings>(apiBaseUrl, '/api/model-network-settings');
    if (!alive.current) return;
    setSettings(result);
    setCaBundlePath(result.ca_bundle_path);
    setEgress(result.tool_egress);
  };

  useEffect(() => {
    void load().catch((reason) => { if (alive.current) setError(reason instanceof Error ? reason.message : String(reason)); });
  }, [alive, apiBaseUrl]);

  const save = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const body: { proxy_url?: string; clear_proxy: boolean; ca_bundle_path: string; tool_egress: typeof egress } = {
        clear_proxy: clearProxy,
        ca_bundle_path: caBundlePath.trim(),
        tool_egress: egress,
      };
      if (proxyUrl.trim()) body.proxy_url = proxyUrl.trim();
      const updated = await api<NetworkSettings>(apiBaseUrl, '/api/model-network-settings', {
        method: 'PUT', json: body,
      });
      if (!alive.current) return;
      setSettings(updated);
      setProxyUrl('');
      setClearProxy(false);
      setCaBundlePath(updated.ca_bundle_path);
      setMessage(t("已保存。请重启 Atlas 后端；当前运行中的会话和 Atlas 辅助模型缓存不会即时更新。"));
    } catch (reason) {
      if (alive.current) setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (alive.current) setBusy(false);
    }
  };

  return <section className={styles.settingsCard} aria-label={t("模型网络设置")}>
    <div className={styles.settingsCardHeading}><h2>{t(`模型网络`)}</h2></div>
    <p>{t(`代理与 CA 只应用于 Atlas 的模型 HTTPX 请求，不会改写系统代理环境变量，也不会代理插件、更新或普通外联。设置保存在本机；代理地址凭据写入系统凭据库。保存后重启 Atlas 后端以重建主模型和辅助模型连接。`)}</p>
    {error && <p className={styles.settingsError} role="alert">{error}</p>}
    {message && <p className={styles.settingsSuccess} role="status">{message}</p>}
    <form onSubmit={(event) => void save(event)} className="grid gap-4">
      <label className="grid gap-1 text-[12px] text-fg-2">
        {t("模型代理 URL")}
        <input className={field} autoComplete="off" spellCheck={false} value={proxyUrl} onChange={(event) => setProxyUrl(event.target.value)} placeholder="http://127.0.0.1:7890" disabled={busy} />
        <span className="text-[11px] text-fg-3">
          {settings?.proxy_status === 'configured' ? t(`当前代理：${settings.proxy_label}。留空保持不变。`) : settings?.proxy_status === 'missing' || settings?.proxy_status === 'unavailable' ? t("当前代理凭据不可用；请重新填写或勾选清除。") : t("支持 http:// 和 https:// 代理地址。地址及其中的凭据不会从 API 返回。")}
        </span>
      </label>
      <div className="grid gap-3 rounded-lg border border-line p-3">
        <b className="text-xs text-fg">{t(`逐工具出网`)}</b>
        {settings?.egress_tools.map((tool) => <label key={tool} className="grid grid-cols-[1fr_180px_auto] items-center gap-2 text-xs text-fg-2">
          <span>{tool === 'model_requests' ? t("模型请求") : tool === 'web_search' ? t("网页搜索") : t("图像/视频/语音生成")}</span>
          <select aria-label={t(`${tool} 出网方式`)} className="h-8 rounded border border-line bg-sunken px-2" value={egress[tool] ?? (tool === 'model_requests' && settings.proxy_configured ? 'model_proxy' : 'system_proxy')} onChange={(event) => setEgress((current) => ({ ...current, [tool]: event.target.value as 'system_proxy' | 'model_proxy' | 'direct' }))}>
            <option value="system_proxy">{t(`系统代理`)}</option><option value="model_proxy">{t(`Atlas 模型代理`)}</option><option value="direct">{t(`直接连接`)}</option>
          </select>
          <button type="button" className="rounded border border-line px-2 py-1" disabled={busy} onClick={() => { setProbe((current) => ({ ...current, [tool]: '探测中…' })); void api<{ ok: boolean; public_ip?: string; mode: string }>(apiBaseUrl, '/api/model-network-settings/probe', { method: 'POST', json: { tool } }).then((result) => { if (alive.current) setProbe((current) => ({ ...current, [tool]: result.ok ? `${result.mode} · ${result.public_ip}` : '探测失败' })); }).catch((reason) => { if (alive.current) setProbe((current) => ({ ...current, [tool]: reason instanceof Error ? reason.message : String(reason) })); }); }}>{t(`探测出口 IP`)}</button>
          {probe[tool] && <small className="col-span-full text-fg-3" role="status">{probe[tool]}</small>}
        </label>)}
        <span className="text-[11px] text-fg-3">{t(`网页搜索和媒体生成请求使用所选出网方式；网页正文读取遵循现有网页抓取器路由。出口探测只在点击时访问 ipify。`)}</span>
      </div>
      <label className="flex items-center gap-2 text-[12px] text-fg-2">
        <input type="checkbox" checked={clearProxy} onChange={(event) => setClearProxy(event.target.checked)} disabled={busy || Boolean(proxyUrl.trim())} />
        {t("清除已保存的代理")}
      </label>
      <label className="grid gap-1 text-[12px] text-fg-2">
        {t("自定义 CA bundle 路径")}
        <input className={field} autoComplete="off" spellCheck={false} value={caBundlePath} onChange={(event) => setCaBundlePath(event.target.value)} placeholder={t("留空使用系统证书信任库")} disabled={busy} />
        <span className="text-[11px] text-fg-3">{t(`路径必须指向不大于 5 MiB、包含有效 PEM 证书的本机文件。留空会移除自定义 CA。`)}</span>
      </label>
      <div>
        <button className={styles.settingsActionSecondary} type="submit" disabled={busy}>{busy ? t("保存中…") : t("保存模型网络设置")}</button>
      </div>
    </form>
    {settings && <p className="mt-3 text-[11px] leading-relaxed text-fg-3">{t(`
 已接入：${settings.supported_transports.join('、')}。${settings.unsupported_transports.join(t(" 与 "))}未接入；配置启用时使用这些 transport 的模型会被明确拒绝，不会静默绕过代理/CA。
 `)}</p>}
  </section>;
}


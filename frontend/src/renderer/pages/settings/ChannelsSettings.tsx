import { localizeTable, t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { Download, LoaderCircle, Radio, RefreshCw, Save } from 'lucide-react';
import QRCode from 'qrcode';
import { channelsApi, type ChannelStatusRow } from '../../services/persistentApi';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { field } from '../agents/shared';
import BotsDialog from '../../components/BotsDialog';

/** 渠道字段的显隐表：secret 字段走系统凭据库（POST /credential），其余走 PUT /accounts。 */
interface ChannelField { key: string; label: string; secret?: boolean; placeholder?: string }
const CHANNEL_FIELDS: Record<string, ChannelField[]> = localizeTable({
  telegram: [{ key: 'bot_token', label: t("机器人密钥"), secret: true, placeholder: '123456:ABC-DEF…' }],
  slack: [
    { key: 'bot_token', label: 'Bot Token（xoxb…）', secret: true },
    { key: 'app_token', label: 'App Token（Socket Mode）', secret: true },
  ],
  webhook: [{ key: 'secret', label: t("HMAC 签名密钥"), secret: true }],
  email: [
    { key: 'account', label: t("邮箱地址"), placeholder: 'me@example.com' },
    { key: 'host', label: t("IMAP 服务器"), placeholder: 'imap.example.com' },
    { key: 'user', label: t("登录名") },
    { key: 'password', label: t("密码 / 授权码"), secret: true },
    { key: 'smtp_host', label: t("SMTP 服务器（可选）") },
  ],
  feishu: [
    { key: 'app_id', label: 'App ID' }, { key: 'app_secret', label: 'App Secret', secret: true },
    { key: 'mode', label: t("接收模式（websocket / webhook）"), placeholder: 'websocket' },
  ],
  dingtalk: [
    { key: 'client_id', label: 'Client ID' }, { key: 'client_secret', label: 'Client Secret', secret: true },
    { key: 'robot_code', label: t("Robot Code（可选）") },
  ],
  wecom: [
    { key: 'corp_id', label: 'Corp ID' }, { key: 'corp_secret', label: 'Corp Secret', secret: true },
    { key: 'agent_id', label: 'Agent ID' }, { key: 'token', label: t("回调 Token"), secret: true },
    { key: 'encoding_aes_key', label: 'Encoding AES Key', secret: true },
  ],
});

type ChannelPolicy = {
  dm_policy: 'disabled' | 'pairing' | 'open' | 'allowlist';
  dm_allowlist: string[];
  allow_when_empty: boolean;
  group_policy: 'disabled' | 'open' | 'allowlist';
  group_allowlist: string[];
  require_mention: boolean;
};
type ChannelStatusWithPolicy = ChannelStatusRow & { policy?: ChannelPolicy };
type WebhookBotHealth = Record<string, { accepted: number; failed: number; last_error: string; last_delivery_at: number | null }>;
type ManualDelivery = { idempotency_key: string; channel: string; target: string; status: string; attempts: number; next_retry_at?: number | null; message: string };
type ChannelCatalogRow = { id: string; label: string; status: string; registered: boolean; inbound: boolean; outbound: boolean; attachments: boolean; groups: boolean; mentions: boolean; dependency?: string | null; credentials: string[]; setup: string; docs: string };
type WhatsAppPairing = { state: string; qr: string; error: string };
type HandoffRow = { handoff_id: string; state: 'agent' | 'human' | 'paused'; source_channel: string; source_chat: string; human_channel: string; human_chat: string; updated_at: string; events: Array<{ event: string; actor: string; created_at: string }> };
type ChannelPolicyPatch = Partial<ChannelPolicy>;
const DEFAULT_CHANNEL_POLICY: ChannelPolicy = {
  dm_policy: 'open', dm_allowlist: ['*'], allow_when_empty: true,
  group_policy: 'open', group_allowlist: [], require_mention: false,
};
function cloneChannelPolicy(policy?: ChannelPolicy): ChannelPolicy {
  return { ...DEFAULT_CHANNEL_POLICY, ...policy,
    dm_allowlist: [...(policy?.dm_allowlist ?? DEFAULT_CHANNEL_POLICY.dm_allowlist)],
    group_allowlist: [...(policy?.group_allowlist ?? DEFAULT_CHANNEL_POLICY.group_allowlist)],
  };
}
/** 设置 → 渠道与 Gateway：网关状态 / 各渠道账号与凭据 / 测试发送。 */
export default function ChannelsSettings({ apiBaseUrl, onToast }: { apiBaseUrl: string; onToast: (text: string) => void }) {
  const [rows, setRows] = useState<ChannelStatusRow[]>([]);
  const [dispatcher, setDispatcher] = useState<boolean | null>(null);
  const [degraded, setDegraded] = useState('');
  const [loading, setLoading] = useState(true);
  const [enabled, setEnabled] = useState<Record<string, boolean>>({});
  const [policies, setPolicies] = useState<Record<string, ChannelPolicy>>({});
  const [values, setValues] = useState<Record<string, Record<string, string>>>({});
  const [busyChannel, setBusyChannel] = useState('');
  const [dependencyState, setDependencyState] = useState<Record<string, string>>({});
  const [installingDependency, setInstallingDependency] = useState('');
  const [test, setTest] = useState({ channel: '', chatId: '', text: t("Atlas 测试消息") });
  const [manualDraft, setManualDraft] = useState({ channel: '', target: '', text: '' });
  const [manualDelivery, setManualDelivery] = useState<ManualDelivery | null>(null);
  const [sendingManual, setSendingManual] = useState(false);
  const [sessionLinks, setSessionLinks] = useState<Array<{ session_key: string; conversation_id: string; linked_by: string; created_at: string }>>([]);
  const [catalog, setCatalog] = useState<ChannelCatalogRow[]>([]);
  const [handoffs, setHandoffs] = useState<HandoffRow[]>([]);
  const [linkDraft, setLinkDraft] = useState({ agent_id: 'main', channel: 'telegram', account: '', peer: '', conversation_id: '' });
  const [slackOAuth, setSlackOAuth] = useState({ clientId: '', clientSecret: '', redirectUri: '', secretConfigured: false, authorizeUrl: '' });
  const [whatsappPairing, setWhatsAppPairing] = useState<WhatsAppPairing>({ state: 'not_running', qr: '', error: '' });
  const [whatsappQrData, setWhatsAppQrData] = useState('');
  const [webhookBots, setWebhookBots] = useState<WebhookBotHealth>({});
  const [botsOpen, setBotsOpen] = useState(false);

  useEffect(() => {
    void api<{ client_id: string; client_secret_configured: boolean; redirect_uri: string }>(apiBaseUrl, '/api/channels/slack/oauth/config')
      .then((value) => setSlackOAuth((current) => ({ ...current, clientId: value.client_id, redirectUri: value.redirect_uri, secretConfigured: value.client_secret_configured })))
      .catch(() => undefined);
  }, [apiBaseUrl]);

  const reloadSessionLinks = useCallback(async () => {
    try {
      const result = await api<{ links: typeof sessionLinks }>(apiBaseUrl, '/api/channels/session-links');
      setSessionLinks(result.links);
    } catch { setSessionLinks([]); }
  }, [apiBaseUrl]);
  const reloadHandoffs = useCallback(async () => {
    try { setHandoffs((await api<{ handoffs: HandoffRow[] }>(apiBaseUrl, '/api/channels/handoffs')).handoffs); }
    catch { setHandoffs([]); }
  }, [apiBaseUrl]);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const status = await channelsApi.status(apiBaseUrl) as { channels: ChannelStatusWithPolicy[]; dispatcher_connected?: boolean };
      setRows(status.channels);
      const directory = await api<{ channels: ChannelCatalogRow[] }>(apiBaseUrl, '/api/channels/catalog');
      setCatalog(directory.channels);
      setPolicies((current) => {
        const next = { ...current };
        for (const row of status.channels) next[row.name] ??= cloneChannelPolicy(row.policy);
        return next;
      });
      setDispatcher(status.dispatcher_connected ?? null);
      void api<{ bots: WebhookBotHealth }>(apiBaseUrl, '/api/webhooks/bots/status').then((value) => setWebhookBots(value.bots ?? {})).catch(() => setWebhookBots({}));
      setDegraded('');
      setEnabled((current) => ({ ...Object.fromEntries(status.channels.map((row) => [row.name, row.enabled])), ...current }));
      await reloadSessionLinks();
      await reloadHandoffs();
    } catch (error) {
      setRows([]); setDegraded(error instanceof Error ? error.message : String(error));
      try { setCatalog((await api<{ channels: ChannelCatalogRow[] }>(apiBaseUrl, '/api/channels/catalog')).channels); } catch { setCatalog([]); }
    }
    setLoading(false);
  }, [apiBaseUrl, reloadSessionLinks, reloadHandoffs]);
  useEffect(() => { void reload(); }, [reload]);

  const loadWhatsAppPairing = useCallback(async () => {
    try { setWhatsAppPairing(await api<WhatsAppPairing>(apiBaseUrl, '/api/channels/whatsapp/pairing')); }
    catch (error) { setWhatsAppPairing({ state: 'unavailable', qr: '', error: error instanceof Error ? error.message : String(error) }); }
  }, [apiBaseUrl]);
  useEffect(() => {
    if (!(enabled.whatsapp ?? false)) { setWhatsAppPairing({ state: 'not_running', qr: '', error: '' }); return; }
    void loadWhatsAppPairing();
    const timer = window.setInterval(() => void loadWhatsAppPairing(), 1500);
    return () => window.clearInterval(timer);
  }, [enabled.whatsapp, loadWhatsAppPairing]);
  useEffect(() => {
    let stale = false;
    if (!whatsappPairing.qr) { setWhatsAppQrData(''); return; }
    void QRCode.toDataURL(whatsappPairing.qr, { errorCorrectionLevel: 'M', margin: 2, width: 240 })
      .then((data) => { if (!stale) setWhatsAppQrData(data); })
      .catch(() => { if (!stale) setWhatsAppQrData(''); });
    return () => { stale = true; };
  }, [whatsappPairing.qr]);

  const enabledRows = rows.filter((row) => row.enabled);

  const installDependencies = async (channel: string) => {
    setInstallingDependency(channel);
    setDependencyState((current) => ({ ...current, [channel]: channel === 'whatsapp' ? '正在安装本机 Baileys Bridge…' : '正在使用当前 Atlas Python 安装依赖…' }));
    const progressTimer = window.setInterval(() => {
      void api<{ status: string; channel?: string | null; message: string }>(apiBaseUrl, '/api/channels/dependencies/status')
        .then((status) => { if (status.channel === channel && status.message) setDependencyState((current) => ({ ...current, [channel]: status.message })); })
        .catch(() => undefined);
    }, 700);
    try {
      const result = await api<{ ok: boolean; output: string }>(apiBaseUrl, `/api/channels/dependencies/${encodeURIComponent(channel)}/install`, { method: 'POST' });
      await reload();
      setDependencyState((current) => ({ ...current, [channel]: result.output || '安装成功，适配器已重新注册。' }));
      onToast(t(`${channel} 依赖安装完成，目录状态已刷新`));
    } catch (error) {
      setDependencyState((current) => ({ ...current, [channel]: error instanceof Error ? error.message : String(error) }));
    } finally { window.clearInterval(progressTimer); setInstallingDependency(''); }
  };
  useEffect(() => {
    if (enabledRows.some((row) => row.name === test.channel)) return;
    setTest((current) => ({ ...current, channel: enabledRows[0]?.name ?? '' }));
  }, [rows, test.channel]);
  useEffect(() => {
    if (enabledRows.some((row) => row.name === manualDraft.channel)) return;
    setManualDraft((current) => ({ ...current, channel: enabledRows[0]?.name ?? '' }));
  }, [rows, manualDraft.channel]);
  useEffect(() => {
    if (!manualDelivery || ['delivered', 'dead'].includes(manualDelivery.status)) return;
    const timer = window.setInterval(() => {
      void api<ManualDelivery>(apiBaseUrl, `/api/channels/delivery/${encodeURIComponent(manualDelivery.idempotency_key)}`)
        .then(setManualDelivery).catch(() => undefined);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [apiBaseUrl, manualDelivery?.idempotency_key, manualDelivery?.status]);

  const saveChannel = async (name: string) => {
    setBusyChannel(name);
    let backendChanged = false;
    try {
      const fields = CHANNEL_FIELDS[name] ?? [];
      const wasEnabled = rowFor(name)?.enabled ?? false;
      const willEnable = enabled[name] ?? false;
      const config: Record<string, unknown> = { enabled: enabled[name] ?? false };
      if (name === 'feishu' && values.feishu?.topic_collaboration !== undefined) config.topic_collaboration = values.feishu.topic_collaboration === 'true';
      let credentialsChanged = false;
      let channelRestarted = false;
      if (!willEnable) {
        await channelsApi.putAccounts(apiBaseUrl, { [name]: config });
        backendChanged = true;
      }
      for (const spec of fields) {
        const value = (values[name]?.[spec.key] ?? '').trim();
        if (!value) continue;
        if (spec.secret) {
          const result = await channelsApi.setCredential(apiBaseUrl, name, spec.key, value) as { ok: boolean; set: boolean; restarted?: boolean };
          backendChanged = true;
          credentialsChanged = true;
          channelRestarted = channelRestarted || result.restarted === true;
        } else config[spec.key] = value;
      }
      if (willEnable) {
        await channelsApi.putAccounts(apiBaseUrl, { [name]: config });
        backendChanged = true;
      }
      setValues((current) => ({ ...current, [name]: {} }));
      await reload();
      if (!credentialsChanged) onToast(t(`${name} 设置已保存，状态已刷新`));
      else if (channelRestarted) onToast(t(`${name} 凭据已保存，已触发渠道重连；连接结果见 Gateway 状态`));
      else if (!wasEnabled && willEnable) onToast(t(`${name} 凭据已保存并提交启用；Gateway 状态已刷新`));
      else if (!willEnable) onToast(t(`${name} 凭据已保存；渠道未启用，启用时会读取新凭据`));
      else onToast(t(`${name} 凭据已保存；Gateway 未在线重连，新凭据会在下次启动时读取`));
    } catch (error) {
      if (backendChanged) await reload();
      onToast(error instanceof Error ? error.message : String(error));
    }
    setBusyChannel('');
  };

  const saveSlackOAuthConfig = async () => {
    setBusyChannel('__slack-oauth');
    try {
      const saved = await api<{ ok: boolean; client_id: string; client_secret_configured: boolean }>(apiBaseUrl, '/api/channels/slack/oauth/config', {
        method: 'POST', json: { client_id: slackOAuth.clientId, client_secret: slackOAuth.clientSecret },
      });
      setSlackOAuth((current) => ({ ...current, clientId: saved.client_id, clientSecret: '', secretConfigured: saved.client_secret_configured }));
      onToast(t("Slack OAuth 应用设置已保存；Client Secret 保存在系统凭据库"));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    finally { setBusyChannel(''); }
  };
  const startSlackOAuth = async () => {
    setBusyChannel('__slack-oauth');
    try {
      const result = await api<{ url: string; redirect_uri: string }>(apiBaseUrl, '/api/channels/slack/oauth/start', {
        method: 'POST', json: { client_id: slackOAuth.clientId, redirect_uri: slackOAuth.redirectUri },
      });
      setSlackOAuth((current) => ({ ...current, authorizeUrl: result.url, redirectUri: result.redirect_uri }));
      onToast(t("授权链接已生成，请打开链接并在 Slack 中批准 Atlas"));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    finally { setBusyChannel(''); }
  };

  const clearCredential = async (name: string, key: string) => {
    setBusyChannel(name);
    try {
      const result = await channelsApi.setCredential(apiBaseUrl, name, key, '') as { ok: boolean; set: boolean; restarted?: boolean };
      setValue(name, key, '');
      await reload();
      onToast(result.restarted
        ? t(`${name} 的 ${key} 已从系统凭据库清除并触发渠道重连；环境变量仍可能提供回退凭据`)
        : t(`${name} 的 ${key} 已从系统凭据库清除；未在线重连，环境变量仍可能提供回退凭据`));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    setBusyChannel('');
  };

  const sendTest = async () => {
    if (!test.channel) { onToast(t("没有已启用的渠道可发送测试消息")); return; }
    if (!test.chatId.trim()) { onToast(t("先填目标 chat id")); return; }
    setBusyChannel('__test');
    try {
      await channelsApi.sendTest(apiBaseUrl, test.channel, test.chatId.trim(), test.text);
      onToast(t("测试消息已进投递队列"));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    setBusyChannel('');
  };

  const sendManualMessage = async () => {
    setSendingManual(true);
    try {
      const result = await api<{ idempotency_key: string; status: string }>(apiBaseUrl, '/api/channels/send', {
        method: 'POST', json: manualDraft,
      });
      const delivery = await api<ManualDelivery>(apiBaseUrl, `/api/channels/delivery/${encodeURIComponent(result.idempotency_key)}`);
      setManualDelivery(delivery);
      onToast(t(`消息已提交：${delivery.message}`));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    setSendingManual(false);
  };

  const policyFor = (name: string) => policies[name] ?? cloneChannelPolicy();
  const updatePolicy = (name: string, patch: ChannelPolicyPatch) => setPolicies((current) => ({
    ...current, [name]: { ...cloneChannelPolicy(current[name]), ...patch },
  }));
  const parseAllowlist = (value: string) => [...new Set(value.split(/\r?\n/).map((entry) => entry.trim()).filter(Boolean))];
  const savePolicy = async (name: string) => {
    setBusyChannel(name);
    try {
      const saved = await api<{ ok: boolean; channel: string; policy: ChannelPolicy }>(apiBaseUrl, `/api/channels/${encodeURIComponent(name)}/policy`, {
        method: 'PUT', json: policyFor(name),
      });
      setPolicies((current) => ({ ...current, [name]: cloneChannelPolicy(saved.policy) }));
      onToast(t(`${name} 消息访问策略已保存并应用`));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    setBusyChannel('');
  };
  const rowFor = (name: string) => rows.find((row) => row.name === name);
  const setValue = (name: string, key: string, value: string) =>
    setValues((current) => ({ ...current, [name]: { ...current[name], [key]: value } }));

  const linkSession = async () => {
    try {
      await api(apiBaseUrl, '/api/channels/session-links', { method: 'PUT', json: linkDraft });
      setLinkDraft((current) => ({ ...current, peer: '', conversation_id: '' }));
      await reloadSessionLinks();
      onToast(t("渠道身份已绑定到既有会话"));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
  };
  const unlinkSession = async (key: string) => {
    try {
      await api(apiBaseUrl, `/api/channels/session-links?session_key=${encodeURIComponent(key)}`, { method: 'DELETE' });
      await reloadSessionLinks();
      onToast(t("渠道会话绑定已解除"));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
  };
  const setHandoffState = async (id: string, state: 'agent' | 'paused') => {
    try {
      await api(apiBaseUrl, `/api/channels/handoffs/${encodeURIComponent(id)}`, { method: 'PUT', json: { state } });
      await reloadHandoffs();
      onToast(state === 'agent' ? t("bot 自动回复已恢复") : t("接管已结束，bot 保持暂停"));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
  };

  return <div className="grid max-w-[680px] gap-5 text-[13px] text-fg-2">
    <section aria-label={t("Gateway 状态")} className="rounded-xl bg-sunken px-4 py-3.5 shadow-[inset_0_0_0_1px_var(--line)]">
      <header className="flex items-center gap-2.5">
        <Radio size={16} className="text-brand" />
        <b className="font-medium text-fg">{t(`渠道 Gateway`)}</b>
        <span className="flex-1" />
        <Button size="sm" variant="ghost" aria-label={t("打开 Bot 管理")} onClick={() => setBotsOpen(true)}>{t("Bot 管理")}</Button>
        <Button size="icon-sm" variant="ghost" aria-label={t("刷新状态")} onClick={() => void reload()}>{loading ? <LoaderCircle className="spin" /> : <RefreshCw />}</Button>
      </header>
      {degraded
        ? <p className="mb-0 mt-2 text-[12.5px] text-danger">{t(`网关没有就绪：${degraded}`)}</p>
        : <p className="mb-0 mt-1.5 text-[12.5px] text-fg-3">{t(`
 分发器${dispatcher ? t("已连接") : t("未连接")}；收到的消息先进持久队列再交给绑定的 Agent（绑定在 Agents → Channels 里配）。
 `)}</p>}
      <div className="mt-2.5 grid gap-1">
        {rows.map((row) => <div key={row.name} className="flex items-center gap-2.5 text-[12.5px]">
          <i className={cn('size-1.5 shrink-0 rounded-full', row.running ? 'bg-ok' : row.enabled ? 'bg-brand' : 'bg-current opacity-40')} />
          <b className="w-20 shrink-0 font-medium text-fg">{row.name}</b>
          <span className="min-w-0 flex-1 truncate text-fg-3">
            {row.running ? t("运行中") : row.enabled ? t("已配置未运行") : t("未启用")}
            {row.paused ? t(" · 已暂停") : ''}{row.last_error ? ` · ${row.last_error}` : ''}
          </span>
          {row.counts && <span className="shrink-0 tabular-nums text-fg-3">{t(`收 ${row.counts.received ?? 0} / 发 ${row.counts.delivered ?? 0}${row.counts.dropped ? ` / 丢 ${row.counts.dropped}` : ''}`)}</span>}
        </div>)}
      </div>
      <div className="mt-2.5 rounded-lg border border-line px-3 py-2">
        <b className="text-[11.5px] text-fg">{t(`多 Bot Webhook 投递`)}</b>
        <div className="mt-1 grid gap-1">{Object.entries(webhookBots).map(([bot, health]) => <div key={bot} className="flex flex-wrap gap-x-2 text-[10.5px] text-fg-3"><code className="text-fg-2">{bot}</code><span>{t(`成功 ${health.accepted} · 失败 ${health.failed}`)}</span>{health.last_delivery_at && <span>{t(`最近 ${new Date(health.last_delivery_at * 1000).toLocaleString()}`)}</span>}{health.last_error && <span className="text-danger">{t(`最近错误：${health.last_error}`)}</span>}</div>)}{!Object.keys(webhookBots).length && <span className="text-[10.5px] text-fg-3">{t(`尚无独立 Bot Webhook 投递记录`)}</span>}</div>
      </div>
    </section>

    <section aria-label={t("支持平台目录")} className="rounded-xl px-4 py-3.5 shadow-[inset_0_0_0_1px_var(--line)]">
      <b className="font-medium text-fg">{t(`支持平台目录`)}</b>
      <p className="mb-3 mt-1 text-[12px] text-fg-3">{t(`能力与状态来自后端渠道目录和当前适配器注册表。未实现的平台不会显示凭据输入项。`)}</p>
      <div className="grid gap-2 sm:grid-cols-2">{catalog.map((item) => <article key={item.id} className="rounded-lg bg-sunken p-3">
        <div className="flex items-center gap-2"><b className="text-fg">{item.label}</b><span className="text-[10px] text-fg-3">{item.status === 'available' ? t("已注册") : item.status === 'dependency_missing' ? t("缺少可选依赖") : item.status === 'optional' ? t("可选适配器") : t("未实现")}</span><span className="flex-1" /><a href={item.docs} target="_blank" rel="noreferrer" className="text-brand hover:underline">{t(`平台文档 ↗`)}</a></div>
        <p className="mb-1 mt-1.5 text-[11.5px] text-fg-3">{item.setup}</p>
        <p className="m-0 text-[10.5px] text-fg-3">{t(`入站 ${item.inbound ? '✓' : '—'} · 出站 ${item.outbound ? '✓' : '—'} · 附件 ${item.attachments ? '✓' : '—'} · 群组 ${item.groups ? '✓' : '—'} · 提及 ${item.mentions ? '✓' : '—'}${item.dependency ? ` · 依赖 ${item.dependency}` : ''}`)}</p>
        {item.registered && item.credentials.length > 0 && <p className="mb-0 mt-1 text-[10.5px] text-fg-3">{t(`凭据字段：${item.credentials.join('、')}`)}</p>}
        {item.status === 'dependency_missing' && <div className="mt-2 flex items-center gap-2"><Button size="sm" variant="secondary" disabled={Boolean(installingDependency)} onClick={() => void installDependencies(item.id)}>{installingDependency === item.id ? <LoaderCircle className="spin" size={13} /> : <Download size={13} />}{installingDependency === item.id ? t("正在安装…") : t("安装依赖")}</Button><span className="min-w-0 whitespace-pre-wrap break-words text-[10.5px] text-fg-3">{dependencyState[item.id] ?? ''}</span></div>}
        {item.id === 'whatsapp' && item.registered && <div className="mt-3 rounded-lg border border-line bg-panel p-3">
          <div className="flex flex-wrap items-center gap-2"><b className="text-[12px] text-fg">{t(`设备配对`)}</b><span className="text-[11px] text-fg-3">{whatsappPairing.state === 'connected' ? t("已连接") : whatsappPairing.state === 'pairing' ? t("等待扫码") : whatsappPairing.state === 'not_running' ? t("启用 WhatsApp 后开始") : whatsappPairing.state}</span><span className="flex-1" /><Button size="sm" variant="ghost" disabled={!enabled.whatsapp} onClick={() => void loadWhatsAppPairing()}><RefreshCw size={12} />{t("刷新状态")}</Button><Button size="sm" variant="ghost" disabled={!enabled.whatsapp || busyChannel === '__whatsapp-reset'} onClick={() => { setBusyChannel('__whatsapp-reset'); void api(apiBaseUrl, '/api/channels/whatsapp/pairing/reset', { method: 'POST' }).then(async () => { await reload(); await loadWhatsAppPairing(); onToast(t("WhatsApp 本机会话已解除，正在生成新二维码")); }).catch((error) => onToast(t(`无法重新配对：${error instanceof Error ? error.message : String(error)}`))).finally(() => setBusyChannel('')); }}>{t(`解除会话并重新配对`)}</Button></div>
          {whatsappPairing.qr && <div className="mt-2 flex flex-wrap items-center gap-3"><div className="rounded bg-white p-2">{whatsappQrData ? <img src={whatsappQrData} alt={t("WhatsApp 配对二维码")} width={240} height={240} /> : <span className="block p-8 text-[11px] text-black">{t(`正在生成二维码…`)}</span>}</div><div className="max-w-sm text-[11.5px] leading-5 text-fg-3">{t("在手机 WhatsApp 中打开")} <b>{t(`已关联设备 → 关联设备`)}</b>{t("，扫描二维码。二维码仅用于当前本机配对，扫码后会自动消失。")}{whatsappPairing.error && <p className="mb-0 mt-2 text-danger">{whatsappPairing.error}</p>}</div></div>}
          {!whatsappPairing.qr && whatsappPairing.error && <p className="mb-0 mt-2 whitespace-pre-wrap text-[11px] text-danger">{whatsappPairing.error}</p>}
        </div>}
        {(item.id === 'wechat_personal' || item.id === 'wechat-personal') && <div className="mt-3 rounded-lg border border-line bg-panel p-3">
          <b className="text-[12px] text-fg">{t(`个人微信`)}</b>
          <p className="mb-0 mt-1 text-[11.5px] text-fg-3">{t(`启用个人微信适配器后，在 Gateway 状态查看扫码登录、连接和重连状态；联系人与群组白名单在渠道访问策略中设置。`)}</p>
        </div>}
      </article>)}</div>
    </section>

    {rows.map(({ name }) => {
      const fields = CHANNEL_FIELDS[name] ?? [];
      const status = rowFor(name);
      const policy = policyFor(name);
      return <section key={name} aria-label={t(`${name} 渠道配置`)} className="rounded-xl px-4 py-3.5 shadow-[inset_0_0_0_1px_var(--line)]">
        <header className="flex items-center gap-2.5">
          <b className="font-medium text-fg">{name}</b>
          {status && <span className={cn('rounded-full px-2 py-0.5 text-[11px]', status.running ? 'bg-ok-soft text-fg' : 'bg-sunken text-fg-3')}>{status.running ? t("运行中") : t("未运行")}</span>}
          <span className="flex-1" />
          <label className="flex items-center gap-1.5 text-[12.5px]">
            <input type="checkbox" checked={enabled[name] ?? false} onChange={(event) => setEnabled((current) => ({ ...current, [name]: event.target.checked }))} />{t("启用")}
          </label>
        </header>
        <div className="mt-2.5 grid gap-2">
          {name === 'feishu' && <label className="flex items-start gap-2 text-[12.5px] text-fg-2"><input type="checkbox" checked={values.feishu?.topic_collaboration === 'true'} onChange={(event) => setValue('feishu', 'topic_collaboration', event.target.checked ? 'true' : 'false')} />{t("启用群组话题协作（按话题保留上下文并处理增量历史）")}</label>}
          {fields.map((spec) => <div key={spec.key} className="grid gap-1 text-[12.5px] text-fg-2">
            <label htmlFor={`${name}-${spec.key}`}>
              {spec.label}{spec.secret && <small className="ml-1.5 text-fg-3">{t(`保存在系统凭据库，不会回显`)}</small>}
            </label>
            <div className="flex gap-2">
              <input id={`${name}-${spec.key}`} type={spec.secret ? 'password' : 'text'} autoComplete="new-password" value={values[name]?.[spec.key] ?? ''}
                onChange={(event) => setValue(name, spec.key, event.target.value)} placeholder={spec.placeholder}
                className={cn(field, 'min-w-0 flex-1 font-mono text-[12.5px]')} />
              {spec.secret && <Button size="sm" variant="ghost" disabled={busyChannel === name} onClick={() => void clearCredential(name, spec.key)}>{t(`清除`)}</Button>}
            </div>
          </div>)}
          {!fields.length && <p className="m-0 text-[12px] text-fg-3">{t(`这个渠道没有额外配置，直接启用即可。`)}</p>}
        </div>
        {name === 'slack' && <div className="mt-4 grid gap-2 rounded-lg bg-sunken p-3">
          <b className="text-fg">{t(`Slack App 安装与授权`)}</b>
          <p className="m-0 text-[11.5px] text-fg-3">{t(`填写 Slack App 的 Client ID/Secret，保存后生成官方 OAuth 安装链接。请先把下方本机 Redirect URL 添加到 Slack App → OAuth & Permissions → Redirect URLs。Bot Token 会由 OAuth 安全写入渠道凭据库；Socket Mode 的 App Token（xapp-）需在上方单独配置。`)}</p>
          <label className="grid gap-1 text-[12px]">OAuth Client ID<input value={slackOAuth.clientId} onChange={(event) => setSlackOAuth((current) => ({ ...current, clientId: event.target.value }))} className={field} /></label>
          <label className="grid gap-1 text-[12px]">OAuth Client Secret<small className="text-fg-3">{slackOAuth.secretConfigured ? t("已保存；留空保留当前值") : t("保存在系统凭据库，不会回显")}</small><input type="password" autoComplete="new-password" value={slackOAuth.clientSecret} onChange={(event) => setSlackOAuth((current) => ({ ...current, clientSecret: event.target.value }))} className={field} /></label>
          <div className="rounded border border-line p-2"><span className="text-[11px] text-fg-3">{t(`Redirect URL（在 Slack App 中登记）`)}</span><code className="block break-all text-[11px]">{slackOAuth.redirectUri || t("读取本机回调地址…")}</code></div>
          <div className="flex flex-wrap gap-2"><Button size="sm" variant="secondary" disabled={busyChannel === '__slack-oauth' || !slackOAuth.clientId.trim()} onClick={() => void saveSlackOAuthConfig()}><Save size={13} />{t("保存 OAuth 设置")}</Button><Button size="sm" disabled={busyChannel === '__slack-oauth' || !slackOAuth.clientId.trim() || !slackOAuth.secretConfigured} onClick={() => void startSlackOAuth()}>{t(`生成授权链接`)}</Button>{slackOAuth.authorizeUrl && <a className="inline-flex items-center rounded-md bg-brand px-3 py-1.5 text-xs text-on-primary" href={slackOAuth.authorizeUrl} target="_blank" rel="noreferrer">{t(`打开 Slack 安装页 ↗`)}</a>}</div>
          <p className="m-0 text-[11px] text-fg-3">{t(`安装完成后回调页显示工作区、渠道启用状态和 Socket Mode 连通结果；若显示等待 App Token，请先保存 xapp- Token 后重试。`)}</p>
        </div>}
        <div className="mt-2.5 flex justify-end">
          <Button size="sm" variant="secondary" disabled={busyChannel === name} onClick={() => void saveChannel(name)}><Save size={13} />{t("保存")} {name}</Button>
        </div>
        <div className="mt-4 border-t border-line pt-3">
          <div className="flex items-center gap-2"><b className="font-medium text-fg">{t(`消息访问策略`)}</b><span className="flex-1" /><Button type="button" size="sm" variant="secondary" disabled={busyChannel === name} onClick={() => void savePolicy(name)}><Save size={13} />{t("保存策略")}</Button></div>
          <div className="mt-2.5 grid gap-3 md:grid-cols-2">
            <label className="grid gap-1 text-[12.5px] text-fg-2">{t("私聊策略")}
              <select value={policy.dm_policy} onChange={(event) => updatePolicy(name, { dm_policy: event.target.value as ChannelPolicy['dm_policy'] })} className={field}>
                <option value="disabled">{t(`禁用`)}</option><option value="open">{t(`开放（仍检查允许名单）`)}</option><option value="allowlist">{t(`仅允许名单`)}</option><option value="pairing">{t(`配对门控（设备页批准后允许私信）`)}</option>
              </select>
            </label>
            <label className="grid gap-1 text-[12.5px] text-fg-2">{t("私聊允许发送者 ID（每行一项；* 匹配所有人）")}
              <textarea rows={3} value={policy.dm_allowlist.join('\n')} onChange={(event) => updatePolicy(name, { dm_allowlist: parseAllowlist(event.target.value) })} className={cn(field, 'w-full resize-y font-mono text-[12px]')} />
            </label>
            <label className="flex items-start gap-2 text-[12.5px] text-fg-2"><input type="checkbox" checked={policy.allow_when_empty} onChange={(event) => updatePolicy(name, { allow_when_empty: event.target.checked })} />{t("空私聊允许名单时放行（仅影响开放 / 仅名单策略）")}</label>
            <label className="grid gap-1 text-[12.5px] text-fg-2">{t("群消息策略")}
              <select value={policy.group_policy} onChange={(event) => updatePolicy(name, { group_policy: event.target.value as ChannelPolicy['group_policy'] })} className={field}>
                <option value="disabled">{t(`禁用`)}</option><option value="open">{t(`开放`)}</option><option value="allowlist">{t(`仅允许名单`)}</option>
              </select>
            </label>
            <label className="grid gap-1 text-[12.5px] text-fg-2">{t("群消息允许发送者 ID（每行一项；* 匹配所有人）")}
              <textarea rows={3} value={policy.group_allowlist.join('\n')} onChange={(event) => updatePolicy(name, { group_allowlist: parseAllowlist(event.target.value) })} className={cn(field, 'w-full resize-y font-mono text-[12px]')} />
            </label>
            <label className="flex items-start gap-2 text-[12.5px] text-fg-2"><input type="checkbox" checked={policy.require_mention} onChange={(event) => updatePolicy(name, { require_mention: event.target.checked })} />{t("群消息要求提及或回复事件")}</label>
          </div>
          <p className="mb-0 mt-2 text-[11.5px] leading-[1.55] text-fg-3">{t(`群策略设为“仅允许名单”且群名单为空时，运行时回退到私聊允许名单；两者都空时，现有运行时会放行。提及检查使用事件的 is_mention 或 reply_to_event_id。DM 配对门控会创建 24 小时有效的申请，可在设备页批准或撤销。`)}</p>
        </div>
      </section>;
    })}

    <section aria-label={t("跨渠道会话绑定")} className="rounded-xl px-4 py-3.5 shadow-[inset_0_0_0_1px_var(--line)]">
      <b className="font-medium text-fg">{t(`跨渠道会话延续`)}</b>
      <p className="mb-3 mt-1 text-[12px] text-fg-3">{t(`将一个渠道账号中的 chat id 显式接到既有会话。绑定按渠道、账号、chat id 和 Agent 唯一；已有不同会话的身份必须先解除绑定。这里不合并消息记录。`)}</p>
      <div className="grid gap-2 md:grid-cols-2">
        <label className="grid gap-1">Agent ID<input className={field} value={linkDraft.agent_id} onChange={(event) => setLinkDraft({ ...linkDraft, agent_id: event.target.value })} /></label>
        <label className="grid gap-1">{t("渠道")}<select className={field} value={linkDraft.channel} onChange={(event) => setLinkDraft({ ...linkDraft, channel: event.target.value })}>{rows.map((row) => <option key={row.name} value={row.name}>{row.name}</option>)}</select></label>
        <label className="grid gap-1">{t("账号标签（可空）")}<input className={field} value={linkDraft.account} onChange={(event) => setLinkDraft({ ...linkDraft, account: event.target.value })} /></label>
        <label className="grid gap-1">chat id / peer<input className={field} value={linkDraft.peer} onChange={(event) => setLinkDraft({ ...linkDraft, peer: event.target.value })} /></label>
        <label className="grid gap-1 md:col-span-2">{t("既有会话 ID")}<input className={field} value={linkDraft.conversation_id} onChange={(event) => setLinkDraft({ ...linkDraft, conversation_id: event.target.value })} /></label>
      </div>
      <div className="mt-2 flex justify-end"><Button size="sm" variant="secondary" disabled={!linkDraft.peer.trim() || !linkDraft.conversation_id.trim()} onClick={() => void linkSession()}>{t(`绑定既有会话`)}</Button></div>
      <div className="mt-2 grid gap-1">{sessionLinks.map((item) => <div key={item.session_key} className="flex items-center gap-2 rounded-lg bg-sunken px-2.5 py-2 text-[11px]"><code className="min-w-0 flex-1 truncate">{item.session_key} → {item.conversation_id}</code><Button size="sm" variant="ghost" onClick={() => void unlinkSession(item.session_key)}>{t(`解除`)}</Button></div>)}{!sessionLinks.length && <span className="text-[11px] text-fg-3">{t(`尚无显式绑定`)}</span>}</div>
    </section>

    <section aria-label={t("真人接管状态")} className="rounded-xl px-4 py-3.5 shadow-[inset_0_0_0_1px_var(--line)]">
      <div className="flex items-center gap-2"><b className="font-medium text-fg">{t(`真人接管`)}</b><span className="flex-1" /><Button size="sm" variant="ghost" onClick={() => void reloadHandoffs()}>{t(`刷新`)}</Button></div>
      <p className="mb-3 mt-1 text-[12px] text-fg-3">{t("在渠道对话中发送")} <code>{t(`/takeover <人工目标>`)}</code>{t("，或")} <code>{t(`/takeover <渠道> <目标 chat id>`)}</code>{t("。接管期间 bot 不会把新消息交给模型；人工目标用")} <code>{t(`/reply 编号 内容`)}</code> {t("回传，双方可用")} <code>{t(`/resume 编号`)}</code> {t("恢复或")} <code>{t(`/end 编号`)}</code> {t("结束并保持暂停。")}</p>
      <div className="grid gap-2">{handoffs.map((item) => <article key={item.handoff_id} className="rounded-lg bg-sunken p-3"><div className="flex flex-wrap items-center gap-2"><code>{item.handoff_id}</code><b className="text-fg">{item.state === 'human' ? t("人工接管中") : item.state === 'paused' ? t("已结束 / bot 暂停") : t("bot 接管")}</b><span className="flex-1 text-[11px] text-fg-3">{item.source_channel}/{item.source_chat} ↔ {item.human_channel}/{item.human_chat}</span><Button size="sm" variant="secondary" disabled={item.state === 'agent'} onClick={() => void setHandoffState(item.handoff_id, 'agent')}>{t(`恢复 bot`)}</Button><Button size="sm" variant="ghost" disabled={item.state === 'paused'} onClick={() => void setHandoffState(item.handoff_id, 'paused')}>{t(`结束并暂停`)}</Button></div><p className="mb-0 mt-1 text-[10.5px] text-fg-3">{t(`操作记录：${item.events.map((event) => `${event.event} · ${event.actor} · ${new Date(event.created_at).toLocaleString()}`).join('；')}`)}</p></article>)}{!handoffs.length && <span className="text-[11px] text-fg-3">{t(`当前没有进行中或暂停的接管`)}</span>}</div>
    </section>

    <section aria-label={t("测试发送")} className="rounded-xl px-4 py-3.5 shadow-[inset_0_0_0_1px_var(--line)]">
      <b className="font-medium text-fg">{t(`测试发送`)}</b>
      <p className="mb-2 mt-1 text-[12px] text-fg-3">{t(`走正式投递队列发一条，验证凭据和目标都对。`)}</p>
      <div className="flex flex-wrap items-end gap-2">
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("渠道")}
          <select value={test.channel} onChange={(event) => setTest({ ...test, channel: event.target.value })} className={cn(field, 'w-32')}>
            {!enabledRows.length && <option value="">{t(`暂无已启用渠道`)}</option>}
            {enabledRows.map((row) => <option key={row.name} value={row.name}>{row.name}</option>)}
          </select>
        </label>
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("目标 chat id")}
          <input value={test.chatId} onChange={(event) => setTest({ ...test, chatId: event.target.value })} className={cn(field, 'w-40 font-mono text-[12.5px]')} />
        </label>
        <label className="grid min-w-[160px] flex-1 gap-1 text-[12.5px] text-fg-2">{t("内容")}
          <input value={test.text} onChange={(event) => setTest({ ...test, text: event.target.value })} className={field} />
        </label>
        <Button variant="secondary" disabled={busyChannel === '__test' || !enabledRows.length} onClick={() => void sendTest()}>{t(`发送测试`)}</Button>
      </div>
    </section>

    <section aria-label={t("主动渠道消息")} className="rounded-xl px-4 py-3.5 shadow-[inset_0_0_0_1px_var(--line)]">
      <b className="font-medium text-fg">{t(`主动发送消息`)}</b>
      <p className="mb-3 mt-1 text-[12px] text-fg-3">{t(`指定已启用渠道和平台目标。消息进入持久队列，页面会显示投递或重试状态。`)}</p>
      <div className="grid gap-2 md:grid-cols-2">
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("渠道")}
          <select value={manualDraft.channel} onChange={(event) => setManualDraft({ ...manualDraft, channel: event.target.value })} className={field}>
            {!enabledRows.length && <option value="">{t(`暂无已启用渠道`)}</option>}
            {enabledRows.map((row) => <option key={row.name} value={row.name}>{row.name}</option>)}
          </select>
        </label>
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("目标 chat id / user id")}
          <input value={manualDraft.target} onChange={(event) => setManualDraft({ ...manualDraft, target: event.target.value })} className={cn(field, 'font-mono')} maxLength={512} />
        </label>
        <label className="grid gap-1 text-[12.5px] text-fg-2 md:col-span-2">{t("消息内容")}
          <textarea value={manualDraft.text} onChange={(event) => setManualDraft({ ...manualDraft, text: event.target.value })} className={cn(field, 'min-h-20 resize-y')} maxLength={10000} />
        </label>
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2"><Button size="sm" variant="secondary" disabled={sendingManual || !enabledRows.length || !manualDraft.target.trim() || !manualDraft.text.trim()} onClick={() => void sendManualMessage()}>{t(`${sendingManual ? <LoaderCircle className="spin" size={13} /> : null}发送消息`)}</Button>
        {manualDelivery && <span role="status" className="text-[11.5px] text-fg-3">{t(`${manualDelivery.message} · ${manualDelivery.channel}/${manualDelivery.target} · 尝试 ${manualDelivery.attempts}${manualDelivery.next_retry_at ? ` · 下次重试 ${new Date(manualDelivery.next_retry_at * 1000).toLocaleTimeString()}` : ''} · key ${manualDelivery.idempotency_key.slice(0, 12)}`)}</span>}
      </div>
    </section>
    <BotsDialog apiBaseUrl={apiBaseUrl} open={botsOpen} onOpenChange={setBotsOpen} onToast={onToast} />
  </div>;
}

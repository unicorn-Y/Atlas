import { t } from '../services/i18n';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Bot, ClipboardCopy, ExternalLink, LoaderCircle, Plus, QrCode, RefreshCw, Trash2, X } from 'lucide-react';
import QRCode from 'qrcode';
import { api } from '../services/api';

export type ReplyGranularity = 'assistantChanges' | 'assistantToolcallsChanges' | 'summaryChanges' | 'streamingCard';

export type BotRecord = {
  id: string;
  name: string;
  provider: string;
  account?: string;
  enabled: boolean;
  reply_mode: 'final' | 'stream' | string;
  reply_granularity?: ReplyGranularity;
  allowed_commands: string[];
  allowed_workspaces: { mode: 'all' | 'selected' | string; paths: string[] };
  state?: BotState;
};

export type BotState = {
  bot_id: string;
  provider_user_id: string;
  chat_id: string;
  active_task_id: string;
  task_ids: string[];
  group_task_workspaces: Record<string, string>;
  model?: string;
  permission_mode?: string;
};

type BindCode = { bot_id: string; code: string; command: string; expires_at: number; ttl_seconds: number };
type BotGroup = {
  chat_id: string;
  thread_id: string;
  task_id: string;
  workspace: string;
  authorization_id?: string;
  active: boolean;
};
type BotPending = {
  request_id: string;
  kind: 'permission' | 'elicitation' | string;
  status: string;
  payload: Record<string, unknown>;
};

export type ProviderInfo = {
  id: string;
  label: string;
  registration: string;
  description?: string;
  setup?: string;
  external_blocked: boolean;
  available: boolean;
  registered: boolean;
  capabilities?: Record<string, unknown>;
  bot_count?: number;
};

export type BotRegistration = {
  session_id: string;
  provider: string;
  domain: string;
  state: string;
  qr: string;
  qr_url: string;
  hint: string;
  error: string;
  external_blocked: boolean;
  expires_at: number | null;
  poll_interval: number;
  credentials_saved: string[];
  masked_credentials: Record<string, string>;
};

const PROVIDERS = ['telegram', 'feishu', 'lark', 'weixin', 'wechat_personal', 'qqbot', 'webhook', 'slack'];
const REPLY_MODES = [['final', '完成后回复'], ['stream', '流式回复']] as const;
const GRANULARITIES: Array<[ReplyGranularity, string]> = [
  ['assistantChanges', '标准回复'],
  ['assistantToolcallsChanges', '完整回复'],
  ['summaryChanges', '摘要回复'],
  ['streamingCard', '流式卡片（飞书/Lark）'],
];
const STREAMING_CARD_PROVIDERS = new Set(['feishu', 'lark']);
const COMMAND_OPTIONS = ['/status', '/new', '/workspace', '/model', '/mode', '/reply'] as const;
const REGISTRATION_STATE_LABELS: Record<string, string> = {
  pending: '等待扫码',
  scanned: '已扫码，等待手机确认',
  success: '登录成功',
  expired: '二维码已过期，请重新开始',
  access_denied: '注册已被拒绝',
  error: '注册失败',
  manual: '手动配置',
  external_blocked: '外部阻塞',
  cancelled: '已取消',
};

function remainingSeconds(expiresAt: number): number {
  return Math.max(0, Math.ceil(expiresAt - Date.now() / 1000));
}

/**
 * Bot 管理（ZCode BotsDialog 等价物）：Bot 列表/新建/改名/启停/删除、30 秒
 * /bind 绑定码、allowedWorkspaces（全部/选定路径）、BotState 任务映射。
 *
 * The dialog is self-contained; SettingsPage/ChannelsSettings only need to
 * mount it. All mutations go through /api/channels/bots.
 */
export default function BotsDialog({
  apiBaseUrl, open, onOpenChange, onToast,
}: {
  apiBaseUrl: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onToast?: (text: string) => void;
}) {
  const [bots, setBots] = useState<BotRecord[]>([]);
  const [selectedId, setSelectedId] = useState('');
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [draft, setDraft] = useState({
    name: '', provider: 'telegram', reply_mode: 'final' as 'final' | 'stream',
    reply_granularity: 'assistantChanges' as ReplyGranularity,
  });
  const [bindCode, setBindCode] = useState<BindCode | null>(null);
  const [, setBindTick] = useState(0);
  const [workspaceMode, setWorkspaceMode] = useState<'all' | 'selected'>('all');
  const [workspacePaths, setWorkspacePaths] = useState('');
  const [taskId, setTaskId] = useState('');
  const [groups, setGroups] = useState<BotGroup[]>([]);
  const [pending, setPending] = useState<BotPending[]>([]);
  const [providerInfos, setProviderInfos] = useState<Record<string, ProviderInfo>>({});
  const [registration, setRegistration] = useState<BotRegistration | null>(null);
  const [registrationBusy, setRegistrationBusy] = useState(false);
  const [qrDataUrl, setQrDataUrl] = useState('');

  const selected = useMemo(() => bots.find((bot) => bot.id === selectedId), [bots, selectedId]);
  const selectedProvider = useMemo(
    () => providerInfos[selected?.provider ?? ''] ?? null, [providerInfos, selected?.provider],
  );
  const canStreamingCard = (provider?: string) => STREAMING_CARD_PROVIDERS.has(provider ?? '');

  const loadSelection = useCallback(async (botId: string) => {
    if (!botId) {
      setGroups([]); setPending([]);
      return;
    }
    try {
      const [groupBody, pendingBody] = await Promise.all([
        api<{ groups: BotGroup[] }>(apiBaseUrl, `/api/channels/bots/${encodeURIComponent(botId)}/groups`).catch(() => ({ groups: [] })),
        api<{ requests: BotPending[] }>(apiBaseUrl, `/api/channels/bots/${encodeURIComponent(botId)}/pending`).catch(() => ({ requests: [] })),
      ]);
      setGroups(Array.isArray(groupBody.groups) ? groupBody.groups : []);
      setPending(Array.isArray(pendingBody.requests) ? pendingBody.requests : []);
    } catch {
      setGroups([]); setPending([]);
    }
  }, [apiBaseUrl]);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const body = await api<{ bots: BotRecord[] }>(apiBaseUrl, '/api/channels/bots');
      setBots(body.bots ?? []);
      setError('');
      setSelectedId((current) => current || body.bots?.[0]?.id || '');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setLoading(false);
    }
  }, [apiBaseUrl]);

  useEffect(() => { if (open) void load(); }, [open, load]);
  useEffect(() => {
    if (!open) return;
    void api<{ providers: ProviderInfo[] }>(apiBaseUrl, '/api/channels/bot-providers')
      .then((body) => {
        const rows: Record<string, ProviderInfo> = {};
        for (const provider of body.providers ?? []) rows[provider.id] = provider;
        setProviderInfos(rows);
      })
      .catch(() => setProviderInfos({}));
  }, [open, apiBaseUrl]);
  useEffect(() => {
    if (!selected) { setGroups([]); setPending([]); return; }
    setWorkspaceMode(selected.allowed_workspaces?.mode === 'selected' ? 'selected' : 'all');
    setWorkspacePaths((selected.allowed_workspaces?.paths ?? []).join('\n'));
    setTaskId(selected.state?.active_task_id ?? '');
    setRegistration(null);
    void loadSelection(selected.id);
  }, [selected?.id, loadSelection]);
  useEffect(() => {
    if (!bindCode) return;
    const timer = window.setInterval(() => setBindTick((tick) => tick + 1), 1000);
    return () => window.clearInterval(timer);
  }, [bindCode]);
  useEffect(() => {
    const payload = registration?.qr || (selected?.provider === 'telegram' ? 'https://t.me/BotFather' : '');
    if (!payload) { setQrDataUrl(''); return; }
    let cancelled = false;
    void QRCode.toDataURL(payload, { errorCorrectionLevel: 'M', margin: 2, width: 220 })
      .then((url) => { if (!cancelled) setQrDataUrl(url); })
      .catch(() => { if (!cancelled) setQrDataUrl(''); });
    return () => { cancelled = true; };
  }, [registration?.qr, registration?.session_id, selected?.provider]);
  useEffect(() => {
    if (!open || !registration) return;
    if (!['pending', 'scanned'].includes(registration.state)) return;
    const delay = Math.max(1, Number(registration.poll_interval) || 2) * 1000;
    const timer = window.setTimeout(() => {
      void api<{ registration: BotRegistration }>(
        apiBaseUrl, `/api/channels/bot-providers/registration/${encodeURIComponent(registration.session_id)}`,
      ).then((body) => {
        setRegistration(body.registration);
        if (body.registration.state === 'success') {
          onToast?.(t('扫码注册成功，凭据已保存'));
        }
      }).catch((cause) => {
        setError(cause instanceof Error ? cause.message : String(cause));
      });
    }, delay);
    return () => window.clearTimeout(timer);
  }, [registration, open, apiBaseUrl, onToast]);

  const run = async (label: string, action: () => Promise<unknown>, done: string) => {
    setBusy(label);
    setError('');
    try {
      await action();
      await load();
      onToast?.(done);
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      setError(message);
      onToast?.(message);
    } finally {
      setBusy('');
    }
  };

  const createBot = async () => {
    if (!draft.name.trim()) return;
    const reply_granularity = draft.reply_granularity === 'streamingCard' && !canStreamingCard(draft.provider)
      ? 'assistantChanges' : draft.reply_granularity;
    await run('create', () => api(apiBaseUrl, '/api/channels/bots', {
      method: 'POST', json: { ...draft, name: draft.name.trim(), reply_granularity },
    }), t('Bot 已创建'));
    setDraft({
      name: '', provider: 'telegram', reply_mode: 'final',
      reply_granularity: 'assistantChanges',
    });
  };

  const patchSelected = async (patch: Record<string, unknown>, done: string) => {
    if (!selected) return;
    await run('patch', () => api(apiBaseUrl, `/api/channels/bots/${encodeURIComponent(selected.id)}`, {
      method: 'PATCH', json: patch,
    }), done);
  };

  const beginRegistration = async (provider: string) => {
    setRegistrationBusy(true);
    setError('');
    try {
      const body = await api<{ registration: BotRegistration }>(
        apiBaseUrl, `/api/channels/bot-providers/${encodeURIComponent(provider)}/registration`,
        {
          method: 'POST',
          json: { domain: provider === 'lark' ? 'lark' : '', bot_id: selected?.id ?? '' },
        },
      );
      setRegistration(body.registration);
      if (body.registration.external_blocked) {
        onToast?.(body.registration.error || t('该渠道的真实扫码注册需要外部服务，当前已标注为外部阻塞'));
      } else if (body.registration.state === 'manual') {
        onToast?.(body.registration.hint || t('该渠道需要手动配置'));
      } else {
        onToast?.(t('扫码注册已开始'));
      }
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause);
      setError(message);
      onToast?.(message);
    } finally {
      setRegistrationBusy(false);
    }
  };

  const cancelRegistration = async () => {
    if (!registration) return;
    try {
      const body = await api<{ registration: BotRegistration }>(
        apiBaseUrl, `/api/channels/bot-providers/registration/${encodeURIComponent(registration.session_id)}`,
        { method: 'DELETE' },
      );
      setRegistration(body.registration);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  };

  const saveWorkspaces = async () => {
    if (!selected) return;
    const paths = workspacePaths.split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
    await patchSelected({ allowed_workspaces: { mode: workspaceMode, paths: workspaceMode === 'selected' ? paths : [] } }, t('工作区范围已保存'));
  };

  const createBindCode = async () => {
    if (!selected) return;
    setBusy('bind-code');
    try {
      const created = await api<BindCode>(apiBaseUrl, `/api/channels/bots/${encodeURIComponent(selected.id)}/bind-code`, {
        method: 'POST', json: { ttl_seconds: 30 },
      });
      setBindCode(created);
      setBindTick(0);
      await navigator.clipboard?.writeText(created.command).catch(() => undefined);
      onToast?.(t(`绑定码已生成：${created.command}`));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy('');
    }
  };

  const bindTask = async () => {
    if (!selected || !taskId.trim()) return;
    await run('task', () => api(apiBaseUrl, `/api/channels/bots/${encodeURIComponent(selected.id)}/task`, {
      method: 'POST', json: { task_id: taskId.trim() },
    }), t('任务映射已保存'));
  };

  const toggleCommand = async (command: string, enabled: boolean) => {
    if (!selected) return;
    const allowed = new Set(selected.allowed_commands ?? []);
    if (enabled) allowed.add(command); else allowed.delete(command);
    await patchSelected({ allowed_commands: [...allowed] }, t('命令策略已保存'));
  };

  const unbindGroup = async (group: BotGroup) => {
    if (!selected) return;
    const query = new URLSearchParams({ chat_id: group.chat_id, thread_id: group.thread_id });
    await run('group', () => api(apiBaseUrl, `/api/channels/bots/${encodeURIComponent(selected.id)}/groups?${query.toString()}`, {
      method: 'DELETE',
    }), t('群绑定已移除'));
    await loadSelection(selected.id);
  };

  const resolvePending = async (request: BotPending, decision: 'approved' | 'denied') => {
    if (!selected) return;
    await run('pending', () => api(apiBaseUrl, `/api/channels/bots/${encodeURIComponent(selected.id)}/pending/${encodeURIComponent(request.request_id)}/resolve`, {
      method: 'POST', json: { decision },
    }), decision === 'approved' ? t('已批准') : t('已拒绝'));
    await loadSelection(selected.id);
  };

  if (!open) return null;
  const bindRemaining = bindCode ? remainingSeconds(bindCode.expires_at) : 0;
  const registrationLabel = selected?.provider === 'weixin' ? t("微信扫码登录")
    : selected?.provider === 'telegram' ? t("打开 BotFather") : t("扫码创建应用");
  const registrationStateLabel = registration
    ? t(REGISTRATION_STATE_LABELS[registration.state] ?? registration.state) : '';
  const supportsRegistration = Boolean(selected)
    && ['feishu', 'lark', 'weixin'].includes(selected?.provider ?? '');

  return <div role="dialog" aria-modal="true" aria-label={t("Bot 管理")} className="fixed inset-0 z-50 grid place-items-center bg-black/40 p-4">
    <section className="card-surface grid max-h-[86vh] w-full max-w-4xl gap-4 overflow-auto scroll-contain rounded-2xl p-5">
      <header className="flex items-center gap-2">
        <Bot size={18} className="text-brand" />
        <h2 className="m-0 text-[17px]">{t("Bot 管理")}</h2>
        <span className="flex-1" />
        <button type="button" className="btn ghost h-8" aria-label={t("刷新 Bot")} disabled={loading} onClick={() => void load()}>{loading ? <LoaderCircle size={14} className="spin" /> : <RefreshCw size={14} />}{t("刷新")}</button>
        <button type="button" className="btn ghost h-8" aria-label={t("关闭 Bot 管理")} onClick={() => onOpenChange(false)}><X size={15} /></button>
      </header>
      {error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-3 py-2 text-[12px] text-danger">{error}</p>}
      <div className="grid gap-3 sm:grid-cols-[240px_1fr]">
        <aside className="grid content-start gap-1" aria-label={t("Bot 列表")}>
          {bots.map((bot) => <button key={bot.id} type="button" data-bot-id={bot.id} aria-selected={bot.id === selectedId}
            className={`rounded-lg px-3 py-2 text-left text-[12.5px] ${bot.id === selectedId ? 'bg-brand-soft text-brand' : 'bg-sunken text-fg-2 hover:bg-hover'}`}
            onClick={() => { setSelectedId(bot.id); setBindCode(null); }}>
            <b className="block truncate">{bot.name}</b>
            <span className="text-[10.5px] text-fg-3">{bot.provider} · {bot.enabled ? t("启用") : t("停用")}</span>
          </button>)}
          {!bots.length && <p className="m-0 text-[12px] text-fg-3">{t("还没有 Bot。用右侧表单创建一个。")}</p>}
          <div className="mt-2 grid gap-2 rounded-lg border border-line p-2">
            <b className="text-[11.5px] text-fg">{t("新建 Bot")}</b>
            <input aria-label={t("Bot 名称")} value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} placeholder={t("名称")} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]" />
            <select aria-label={t("Bot provider")} value={draft.provider} onChange={(event) => setDraft({
              ...draft, provider: event.target.value,
              reply_granularity: draft.reply_granularity === 'streamingCard' && !canStreamingCard(event.target.value)
                ? 'assistantChanges' : draft.reply_granularity,
            })} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]">{PROVIDERS.map((provider) => <option key={provider} value={provider}>{provider}</option>)}</select>
            <select aria-label={t("回复模式")} value={draft.reply_mode} onChange={(event) => setDraft({ ...draft, reply_mode: event.target.value as 'final' | 'stream' })} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]">{REPLY_MODES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>
            <select aria-label={t("回复颗粒度")} data-testid="draft-reply-granularity" value={draft.reply_granularity} onChange={(event) => setDraft({ ...draft, reply_granularity: event.target.value as ReplyGranularity })} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]">{GRANULARITIES.map(([value, label]) => <option key={value} value={value} disabled={value === 'streamingCard' && !canStreamingCard(draft.provider)}>{label}</option>)}</select>
            <button type="button" className="btn h-8" aria-label={t("创建 Bot")} disabled={!draft.name.trim() || busy === 'create'} onClick={() => void createBot()}><Plus size={13} />{t("创建")}</button>
          </div>
        </aside>
        <div className="grid content-start gap-3">
          {selected ? <>
            <div className="grid gap-2 rounded-xl bg-sunken p-3">
              <div className="flex flex-wrap items-center gap-2">
                <input aria-label={t("Bot 显示名称")} defaultValue={selected.name} key={`${selected.id}-name`} onBlur={(event) => { if (event.target.value.trim() && event.target.value.trim() !== selected.name) void patchSelected({ name: event.target.value.trim() }, t('名称已保存')); }} className="h-8 min-w-[180px] flex-1 rounded-md border border-line bg-surface px-2 text-[12.5px]" />
                <label className="flex items-center gap-1.5 text-[12px]"><input type="checkbox" checked={selected.enabled} onChange={(event) => void patchSelected({ enabled: event.target.checked }, event.target.checked ? t('Bot 已启用') : t('Bot 已停用'))} />{t("启用")}</label>
                <select aria-label={t("回复模式")} value={selected.reply_mode} onChange={(event) => void patchSelected({ reply_mode: event.target.value }, t('回复模式已保存'))} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]">{REPLY_MODES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>
                <select aria-label={t("回复颗粒度")} data-testid="bot-reply-granularity" value={selected.reply_granularity ?? 'assistantChanges'} onChange={(event) => void patchSelected({ reply_granularity: event.target.value }, t('回复颗粒度已保存'))} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]">{GRANULARITIES.map(([value, label]) => <option key={value} value={value} disabled={value === 'streamingCard' && !canStreamingCard(selected.provider)}>{label}</option>)}</select>
                <button type="button" className="btn danger h-8" aria-label={t("删除 Bot")} disabled={busy === 'delete'} onClick={() => void run('delete', () => api(apiBaseUrl, `/api/channels/bots/${encodeURIComponent(selected.id)}`, { method: 'DELETE' }), t('Bot 已删除'))}><Trash2 size={13} />{t("删除")}</button>
              </div>
              <p className="m-0 text-[11px] text-fg-3">{t(`provider：${selected.provider} · 已绑定用户：${selected.state?.provider_user_id || '未绑定'} · 活动任务：${selected.state?.active_task_id || '无'}`)}</p>
            </div>

            <section className="grid gap-2 rounded-xl border border-line p-3" aria-label={t("绑定码")}>
              <b className="text-[12px] text-fg">{t("私聊绑定（/bind）")}</b>
              <p className="m-0 text-[11.5px] text-fg-3">{t("生成 30 秒有效的绑定码，在 Bot 私聊中发送 /bind <code> 完成绑定。")}</p>
              <div className="flex flex-wrap items-center gap-2">
                <button type="button" className="btn h-8" aria-label={t("生成绑定码")} disabled={busy === 'bind-code' || !selected.enabled} onClick={() => void createBindCode()}>{t("生成绑定码")}</button>
                {bindCode && <span data-bind-code={bindCode.code} className="rounded-lg bg-code px-3 py-1.5 font-mono text-[13px] text-fg">{bindCode.command}</span>}
                {bindCode && <span role="status" className="text-[11.5px] tabular-nums text-fg-3">{bindRemaining > 0 ? t(`${bindRemaining} 秒后失效`) : t("已失效，请重新生成")}</span>}
                {bindCode && bindRemaining > 0 && <button type="button" className="btn ghost h-8" aria-label={t("复制 /bind 命令")} onClick={() => void navigator.clipboard?.writeText(bindCode.command)}><ClipboardCopy size={13} />{t("复制")}</button>}
              </div>
              <p className="m-0 text-[11px] text-fg-3" data-testid="bot-state">{t(`绑定状态：${selected.state?.provider_user_id ? `已绑定 ${selected.state.provider_user_id}` : '等待绑定'}`)}</p>
            </section>

            <section className="grid gap-2 rounded-xl border border-line p-3" aria-label={t("渠道设置")} data-testid="provider-settings">
              <div className="flex flex-wrap items-center gap-2">
                <b className="text-[12px] text-fg">{t("渠道设置")}</b>
                <span className="text-[11px] text-fg-3">{selectedProvider?.label ?? selected.provider}</span>
              </div>
              {selectedProvider?.description && <p className="m-0 text-[11.5px] text-fg-3">{t(selectedProvider.description)}</p>}
              <div className="flex flex-wrap items-center gap-2">
                {selected.provider === 'telegram' && <a className="btn h-8" href="https://t.me/BotFather" target="_blank" rel="noreferrer" aria-label={t("打开 BotFather")}><ExternalLink size={13} />{t("打开 BotFather")}</a>}
                {supportsRegistration && <button type="button" className="btn h-8" aria-label={registrationLabel} disabled={registrationBusy || busy !== ''} onClick={() => void beginRegistration(selected.provider)}>{registrationBusy ? <LoaderCircle size={13} className="spin" /> : <QrCode size={13} />}{registrationLabel}</button>}
                {registration && !['success', 'cancelled', 'manual'].includes(registration.state) && <button type="button" className="btn ghost h-8" aria-label={t("取消扫码注册")} onClick={() => void cancelRegistration()}>{t("取消")}</button>}
              </div>
              {selected.provider === 'webhook' && <p className="m-0 text-[11.5px] text-fg-3">{t("Webhook 使用回调密钥校验入站请求；在下方生成 /bind 绑定码并在外部系统发送 text=/bind <code>。")}</p>}
              {qrDataUrl && <div className="flex items-center gap-3">
                <img data-testid="registration-qr" alt={t("注册二维码")} src={qrDataUrl} width={180} height={180} className="rounded-lg bg-white p-2" />
                <div className="grid gap-1 text-[11.5px] text-fg-3">
                  <span>{registration?.hint || selectedProvider?.setup || t("用微信 / 飞书 / Lark 扫码并确认。")}</span>
                  {registration?.qr_url && <a className="text-brand" href={registration.qr_url} target="_blank" rel="noreferrer"><ExternalLink size={12} />{t("打开扫码链接")}</a>}
                </div>
              </div>}
              {registration && <div data-registration-state={registration.state} className="grid gap-1 rounded-lg bg-sunken px-2 py-1.5 text-[11.5px]">
                <span role="status">{registrationStateLabel}</span>
                {registration.state === 'success' && <span data-testid="registration-saved">{t(`凭据已保存：${Object.entries(registration.masked_credentials).map(([key, value]) => `${key}=${value}`).join(' · ') || '无'}`)}</span>}
                {registration.external_blocked && <span className="text-danger" role="alert">{t(registration.error || '外部阻塞：需要外部扫码服务')}</span>}
                {registration.state === 'error' && registration.error && <span className="text-danger" role="alert">{registration.error}</span>}
                {registration.state === 'expired' && <span className="text-danger">{t("二维码已过期，请重新开始。")}</span>}
              </div>}
            </section>

            <section className="grid gap-2 rounded-xl border border-line p-3" aria-label={t("工作区访问")}>
              <b className="text-[12px] text-fg">{t("allowedWorkspaces")}</b>
              <label className="flex items-center gap-1.5 text-[12px]"><input type="radio" name="workspace-mode" checked={workspaceMode === 'all'} onChange={() => setWorkspaceMode('all')} />{t("全部工作区")}</label>
              <label className="flex items-center gap-1.5 text-[12px]"><input type="radio" name="workspace-mode" checked={workspaceMode === 'selected'} onChange={() => setWorkspaceMode('selected')} />{t("仅选定工作区")}</label>
              {workspaceMode === 'selected' && <textarea aria-label={t("工作区路径列表")} value={workspacePaths} onChange={(event) => setWorkspacePaths(event.target.value)} rows={3} placeholder={'C:\\Projects\\one\nC:\\Projects\\two'} className="rounded-md border border-line bg-surface px-2 py-1.5 font-mono text-[11.5px]" />}
              <div><button type="button" className="btn h-8" aria-label={t("保存工作区范围")} disabled={busy === 'patch'} onClick={() => void saveWorkspaces()}>{t("保存工作区范围")}</button></div>
            </section>

            <section className="grid gap-2 rounded-xl border border-line p-3" aria-label={t("任务映射")}>
              <b className="text-[12px] text-fg">{t("任务映射（activeTaskId）")}</b>
              <div className="flex flex-wrap gap-2">
                <input aria-label={t("活动任务 id")} value={taskId} onChange={(event) => setTaskId(event.target.value)} placeholder={t("task / conversation id")} className="h-8 min-w-[200px] flex-1 rounded-md border border-line bg-surface px-2 text-[12px]" />
                <button type="button" className="btn h-8" aria-label={t("保存任务映射")} disabled={!taskId.trim() || busy === 'task'} onClick={() => void bindTask()}>{t("保存任务映射")}</button>
              </div>
              <p className="m-0 text-[11px] text-fg-3 [overflow-wrap:anywhere]">{t(`已关联任务：${(selected.state?.task_ids ?? []).join(', ') || '无'}`)}</p>
            </section>

            <section className="grid gap-2 rounded-xl border border-line p-3" aria-label={t("命令策略")}>
              <b className="text-[12px] text-fg">{t("命令策略（allowedCommands）")}</b>
              <div className="flex flex-wrap gap-3">
                {COMMAND_OPTIONS.map((command) => <label key={command} className="flex items-center gap-1.5 text-[12px]">
                  <input type="checkbox" aria-label={t(`允许 ${command}`)}
                    checked={(selected.allowed_commands ?? []).includes(command)}
                    onChange={(event) => void toggleCommand(command, event.target.checked)} />
                  {command}
                </label>)}
              </div>
              <p className="m-0 text-[11px] text-fg-3">{t("/bind 始终可用；其余命令未勾选时私聊发送会被拒绝。")}</p>
            </section>

            <section className="grid gap-2 rounded-xl border border-line p-3" aria-label={t("已绑定群")}>
              <b className="text-[12px] text-fg">{t("已绑定群与话题")}</b>
              {groups.length === 0 && <p className="m-0 text-[11.5px] text-fg-3">{t("暂无绑定群。群消息需要先绑定到任务/工作区才会被处理。")}</p>}
              {groups.map((group) => <div key={`${group.chat_id}:${group.thread_id}`} className="flex items-center gap-2 rounded-lg bg-sunken px-2 py-1 text-[11.5px]"
                data-group-chat={group.chat_id} data-group-thread={group.thread_id}>
                <span className="min-w-0 flex-1 truncate" title={`${group.chat_id}${group.thread_id ? ` / ${group.thread_id}` : ''}`}>
                  {group.chat_id}{group.thread_id ? ` / ${group.thread_id}` : ''}{group.task_id ? ` · ${group.task_id}` : ''}
                </span>
                <button type="button" className="btn ghost h-7" aria-label={t(`移除群 ${group.chat_id}`)} onClick={() => void unbindGroup(group)}>{t("移除")}</button>
              </div>)}
            </section>

            <section className="grid gap-2 rounded-xl border border-line p-3" aria-label={t("待处理权限")}>
              <b className="text-[12px] text-fg">{t("待处理权限 / 询问")}</b>
              {pending.length === 0 && <p className="m-0 text-[11.5px] text-fg-3">{t("没有待处理的权限请求。")}</p>}
              {pending.map((request) => <div key={request.request_id} className="flex flex-wrap items-center gap-2 rounded-lg bg-sunken px-2 py-1 text-[11.5px]"
                data-pending-id={request.request_id}>
                <span className="min-w-0 flex-1 truncate">{request.kind} · {String(request.payload?.tool || request.payload?.prompt || request.request_id)}</span>
                <button type="button" className="btn h-7" aria-label={t(`批准 ${request.request_id}`)} disabled={busy === 'pending'} onClick={() => void resolvePending(request, 'approved')}>{t("批准")}</button>
                <button type="button" className="btn ghost h-7" aria-label={t(`拒绝 ${request.request_id}`)} disabled={busy === 'pending'} onClick={() => void resolvePending(request, 'denied')}>{t("拒绝")}</button>
              </div>)}
            </section>
          </> : <p className="m-0 text-[12px] text-fg-3">{t("选择左侧 Bot 查看绑定码、工作区与任务映射。")}</p>}
        </div>
      </div>
    </section>
  </div>;
}

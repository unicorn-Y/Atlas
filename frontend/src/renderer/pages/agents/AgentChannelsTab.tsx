import { t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { Plus, Radio, Trash2 } from 'lucide-react';
import { agentsApi, channelsApi, type AgentChannelBinding } from '../../services/persistentApi';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { field, SectionTitle } from './shared';
import type { PersistentAgentRecord } from '../../services/persistentApi';

interface ChannelForm { channel: string; target: string; account: string; mentionNames: string }
type WebhookBotHealth = Record<string, { accepted: number; failed: number; last_error: string; last_delivery_at: number | null }>;
const EMPTY_FORM: ChannelForm = { channel: '', target: '', account: '', mentionNames: '' };

/** Channels：这个 Agent 收得到消息的入站绑定（channel + target + 账号）。 */
export default function AgentChannelsTab({ apiBaseUrl, agent, onToast }: {
  apiBaseUrl: string; agent: PersistentAgentRecord; onToast: (text: string) => void;
}) {
  const [channels, setChannels] = useState<AgentChannelBinding[]>(agent.agent?.channels ?? []);
  const [gateway, setGateway] = useState<string[]>([]);
  const [form, setForm] = useState<ChannelForm>(EMPTY_FORM);
  const [busy, setBusy] = useState(false);
  const [webhookBots, setWebhookBots] = useState<WebhookBotHealth>({});
  const base = apiBaseUrl;
  const agentId = agent.id;

  const reload = useCallback(async () => {
    try { setChannels((await agentsApi.listChannels(base, agentId)).channels); } catch { /* 详情由列表兜底 */ }
  }, [base, agentId]);
  useEffect(() => { void reload(); }, [reload]);
  useEffect(() => {
    let active = true;
    api<{ bots?: WebhookBotHealth }>(base, '/api/webhooks/bots/status')
      .then((value) => { if (active) setWebhookBots(value.bots ?? {}); })
      .catch(() => { if (active) setWebhookBots({}); });
    return () => { active = false; };
  }, [base]);
  useEffect(() => {
    let active = true;
    channelsApi.status(base).then((status) => {
      if (!active) return;
      const registered = status.channels.map((row) => row.name);
      setGateway(registered);
      setForm((current) => Object.assign({}, current, { channel: registered.includes(current.channel) ? current.channel : registered[0] ?? '' }));
    }).catch(() => {
      if (!active) return;
      setGateway([]);
      setForm((current) => Object.assign({}, current, { channel: '' }));
    });
    return () => { active = false; };
  }, [base]);

  const patch = (value: Partial<ChannelForm>) => setForm((current) => Object.assign({}, current, value));

  const add = async () => {
    if (!form.channel || !gateway.includes(form.channel) || !form.target.trim()) return;
    setBusy(true);
    try {
      const binding: AgentChannelBinding = { channel: form.channel, target: form.target.trim() };
      if (form.account.trim()) binding.account = form.account.trim();
      if (form.mentionNames.trim()) binding.mention_names = form.mentionNames.split(',').map((name) => name.trim().replace(/^@/, '')).filter(Boolean);
      setChannels((await agentsApi.addChannel(base, agentId, binding)).channels);
      setForm({ channel: form.channel, target: '', account: '', mentionNames: '' });
      onToast(t("绑定已添加"));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    setBusy(false);
  };
  const remove = async (binding: AgentChannelBinding) => {
    setBusy(true);
    try {
      setChannels((await agentsApi.removeChannel(base, agentId, binding.channel, binding.target, binding.account)).channels);
      onToast(t("绑定已移除"));
    } catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    setBusy(false);
  };

  return <div className="grid max-w-[640px] gap-5">
    <p className="m-0 text-[12.5px] leading-[1.6] text-fg-3 [overflow-wrap:anywhere]">
      {t("绑定后，来自这个渠道 + 目标（群 / 聊天 ID）的消息会交给这个 Agent，而不是主 Atlas。渠道账号的密钥在「设置 → 渠道与 Gateway」里配。")}
    </p>
    {channels.some((binding) => binding.channel === 'feishu') && <p className="m-0 rounded-lg bg-sunken px-3 py-2 text-[11.5px] text-fg-3">{t(`飞书绑定按群组话题隔离上下文；群组话题协作与增量历史开关在「设置 → 渠道与 Gateway → 飞书」配置。`)}</p>}
    {!!Object.keys(webhookBots).length && <section aria-label={t("多 Bot Webhook 状态")} className="grid gap-1 rounded-xl bg-sunken px-3 py-2.5">
      <b className="text-[11.5px] text-fg">{t(`多 Bot Webhook 状态`)}</b>
      {Object.entries(webhookBots).map(([bot, health]) => <div key={bot} className="flex flex-wrap gap-x-2 text-[10.5px] text-fg-3"><code>{bot}</code><span>{t(`成功 ${health.accepted} · 失败 ${health.failed}`)}</span>{health.last_delivery_at && <span>{t(`最近 ${new Date(health.last_delivery_at * 1000).toLocaleString()}`)}</span>}{health.last_error && <span className="text-danger">{health.last_error}</span>}</div>)}
    </section>}

    <section className="grid gap-2" aria-label={t("已绑定渠道")}>
      <SectionTitle hint={<><span className="tabular-nums">{channels.length}</span> {t("条绑定")}</>}>{t(`入站绑定`)}</SectionTitle>
      <div className="overflow-hidden rounded-xl bg-sunken shadow-[inset_0_0_0_1px_var(--line)]">
        {channels.map((binding, index) => <div key={`${binding.channel}:${binding.target}:${index}`}
          className="flex items-center gap-2.5 border-t border-line px-3 py-2 text-[13px] first:border-t-0">
          <Radio size={14} className="shrink-0 text-brand" />
          <b className="shrink-0 font-medium text-fg">{binding.channel}</b>
          <span className="min-w-0 flex-1 truncate font-mono text-[12px] text-fg-2" title={binding.target}>{binding.target}</span>
          {!!binding.mention_names?.length && <span className="max-w-[40%] shrink-0 truncate text-[11.5px] text-fg-3" title={binding.mention_names.join(' / @')}>@{binding.mention_names.join(' / @')}</span>}
          {binding.account && <span className="max-w-[28%] shrink-0 truncate text-[11.5px] text-fg-3" title={binding.account}>{t(`账号 ${binding.account}`)}</span>}
          <Button size="icon-sm" variant="ghost" aria-label={t("移除绑定")} disabled={busy} onClick={() => void remove(binding)}><Trash2 /></Button>
        </div>)}
        {!channels.length && <p className="m-0 px-3 py-4 text-[12.5px] text-fg-3">{t(`还没有绑定。请选择已注册渠道并填写目标 chat id。`)}</p>}
      </div>
    </section>

    <form className="grid gap-2.5" onSubmit={(event) => { event.preventDefault(); void add(); }}>
      <SectionTitle hint={t("选一个已注册的渠道")}>{t(`添加绑定`)}</SectionTitle>
      <div className="flex flex-wrap items-end gap-2">
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("渠道")}
          <select value={form.channel} disabled={!gateway.length} onChange={(event) => patch({ channel: event.target.value })} className={cn(field, 'w-36')}>
            {!gateway.length && <option value="">{t(`暂无已注册渠道`)}</option>}{gateway.map((name) => <option key={name} value={name}>{name}</option>)}
          </select>
        </label>
        <label className="grid min-w-[180px] flex-1 gap-1 text-[12.5px] text-fg-2">{t("目标（chat id / 群 id）")}
          <input required value={form.target} onChange={(event) => patch({ target: event.target.value })} placeholder="123456789" className={cn(field, 'font-mono text-[12px]')} />
        </label>
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("账号（可选）")}
          <input value={form.account} onChange={(event) => patch({ account: event.target.value })} className={cn(field, 'w-36 text-[12.5px]')} />
        </label>
      </div>
      <div className="flex flex-wrap items-end gap-2">
        <label className="grid min-w-[200px] flex-1 gap-1 text-[12.5px] text-fg-2">{t("群聊提及名（逗号分隔）")}
          <input value={form.mentionNames} onChange={(event) => patch({ mentionNames: event.target.value })} placeholder={`@${agent.id}, ${agent.name}`} className={cn(field, 'text-[12.5px]')} />
        </label>
        <Button type="submit" variant="secondary" disabled={busy || !form.channel || !gateway.includes(form.channel) || !form.target.trim()}><Plus />{t("添加绑定")}</Button>
      </div>
    </form>
  </div>;
}

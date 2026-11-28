import { t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { HeartPulse, RefreshCw } from 'lucide-react';
import { agentsApi, type AgentHeartbeat as HeartbeatConfig, type AgentStatusProjection } from '../../services/persistentApi';
import { useAtlasStore } from '../../store/useAtlasStore';
import { relativeTime } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { field, fieldArea, SectionTitle } from './shared';
import type { PersistentAgentRecord } from '../../services/persistentApi';

const DEFAULTS: HeartbeatConfig = {
  enabled: false, interval_minutes: 30, active_hours: '', prompt: '', delivery: 'owner', isolated_session: true,
};

/** Heartbeat：开关 / 间隔 / 活跃时间 / 检查指令 / 投递；运行投影（最后活动、下次检查）来自 status。 */
export default function AgentHeartbeatTab({ apiBaseUrl, agent, onToast }: {
  apiBaseUrl: string; agent: PersistentAgentRecord; onToast: (text: string) => void;
}) {
  const automations = useAtlasStore((state) => state.automations);
  const loadAutomations = useAtlasStore((state) => state.loadAutomations);
  const [form, setForm] = useState<HeartbeatConfig>(() => Object.assign({}, DEFAULTS, agent.agent?.heartbeat ?? {}));
  const [status, setStatus] = useState<AgentStatusProjection | null>(null);
  const [busy, setBusy] = useState(false);
  const base = apiBaseUrl;
  const agentId = agent.id;

  useEffect(() => setForm(Object.assign({}, DEFAULTS, agent.agent?.heartbeat ?? {})), [agent.id, agent.agent?.heartbeat]);
  useEffect(() => { void loadAutomations(); }, [loadAutomations]);

  const reloadStatus = useCallback(async () => {
    try { setStatus(await agentsApi.status(base, agentId)); } catch { /* 列表状态兜底 */ }
  }, [base, agentId]);
  useEffect(() => { void reloadStatus(); }, [reloadStatus]);

  const patch = (value: Partial<HeartbeatConfig>) => setForm((current) => Object.assign({}, current, value));

  const save = async () => {
    setBusy(true);
    const ok = await useAtlasStore.getState().setAgentHeartbeat(agentId, {
      enabled: form.enabled,
      interval_minutes: Math.max(1, Math.floor(Number(form.interval_minutes) || 30)),
      active_hours: form.active_hours.trim(),
      prompt: form.prompt,
      delivery: form.delivery.trim() || 'owner',
      isolated_session: form.isolated_session,
    });
    setBusy(false);
    onToast(ok ? t("心跳配置已保存") : t("没有保存成功"));
  };

  // 心跳的「动作」来自自动化引擎：payload.kind == heartbeat 且归这个 agent 的条目。
  const heartbeatJobs = automations.filter((item) => item.payload?.kind === 'heartbeat' && item.payload?.agent_id === agentId);
  const nextCheck = heartbeatJobs.map((item) => item.next_run_at).filter(Boolean).sort()[0];
  const lastCheck = heartbeatJobs.map((item) => item.last_run_at).filter(Boolean).sort().at(-1);

  return <div className="grid max-w-[640px] gap-5">
    <div className="flex flex-wrap items-center gap-x-5 gap-y-2 rounded-xl bg-sunken px-4 py-3 text-[12.5px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)]">
      <span className="flex items-center gap-1.5">
        <HeartPulse size={14} className={form.enabled ? 'text-brand' : 'text-fg-3'} />
        <span className={form.enabled ? 'text-fg' : 'text-fg-3'}>{form.enabled ? t("心跳已开启") : t("心跳未开启")}</span>
      </span>
      <span className="tabular-nums">{t(`最后活动：${agent.agent?.last_activity_at ? relativeTime(agent.agent.last_activity_at) : '还没有'}`)}</span>
      <span className="tabular-nums">{t(`上次检查：${lastCheck ? relativeTime(lastCheck) : '—'}`)}</span>
      <span className="tabular-nums">{t(`下次检查：${nextCheck ? relativeTime(nextCheck) : '—'}`)}</span>
      {status?.error && <span className="w-full text-danger [overflow-wrap:anywhere]">{t(`上次出错：${status.error}`)}</span>}
      <Button size="sm" variant="ghost" onClick={() => void reloadStatus()} aria-label={t("刷新状态")}><RefreshCw size={13} />{t("刷新")}</Button>
    </div>

    <section className="grid gap-3" aria-label={t("心跳计划")}>
      <SectionTitle hint={t("它每隔一段时间自己醒来检查一次")}>{t(`计划`)}</SectionTitle>
      <label className="flex items-center gap-2.5 text-[13px] text-fg-2">
        <input type="checkbox" checked={form.enabled} onChange={(event) => patch({ enabled: event.target.checked })} />
        {t("开启心跳")}
      </label>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("间隔（分钟）")}
          <input type="number" min={1} max={1440} value={form.interval_minutes}
            onChange={(event) => patch({ interval_minutes: Number(event.target.value) })} className={cn(field, 'tabular-nums')} />
        </label>
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("活跃时间（留空 = 全天）")}
          <input value={form.active_hours} onChange={(event) => patch({ active_hours: event.target.value })}
            placeholder="09:00-23:00" className={cn(field, 'font-mono text-[12px] tabular-nums')} />
        </label>
      </div>
    </section>

    <section className="grid gap-3" aria-label={t("心跳内容与投递")}>
      <SectionTitle hint={t("醒来时问自己的问题")}>{t(`检查内容`)}</SectionTitle>
      <label className="grid gap-1 text-[12.5px] text-fg-2">{t("检查指令")}
        <textarea rows={3} value={form.prompt} onChange={(event) => patch({ prompt: event.target.value })}
          placeholder={t("检查收件箱和任务列表，有要我的事就整理出来")} className={cn(fieldArea, 'resize-y')} />
      </label>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="grid gap-1 text-[12.5px] text-fg-2">{t("检查结果投递")}
          <select value={form.delivery === 'owner' || form.delivery === 'none' || !form.delivery ? form.delivery : 'custom'}
            onChange={(event) => patch({ delivery: event.target.value === 'custom' ? 'channel:' : event.target.value })} className={field}>
            <option value="owner">{t(`发给我（默认会话）`)}</option>
            <option value="none">{t(`不打扰我`)}</option>
            <option value="custom">{t(`发到渠道…`)}</option>
          </select>
        </label>
        {form.delivery !== 'owner' && form.delivery !== 'none' && <label className="grid gap-1 text-[12.5px] text-fg-2">{t("渠道:目标")}
          <input value={form.delivery} onChange={(event) => patch({ delivery: event.target.value })}
            placeholder="telegram:123456789" className={cn(field, 'font-mono text-[12px]')} />
        </label>}
      </div>
      <label className="flex items-center gap-2.5 text-[13px] text-fg-2">
        <input type="checkbox" checked={form.isolated_session} onChange={(event) => patch({ isolated_session: event.target.checked })} />
        {t("每次心跳用独立会话（不弄脏聊天上下文）")}
      </label>
    </section>

    <div className="flex items-center gap-3 border-t border-line pt-4">
      <Button variant="secondary" disabled={busy} onClick={() => void save()}>{busy ? t("保存中…") : t("保存心跳")}</Button>
      <span className="text-[12px] text-fg-3">{t(`改完记得保存。`)}</span>
    </div>
  </div>;
}
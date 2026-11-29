import { localizeTable, t } from '../services/i18n';
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import type { UsageGroup, UsageReport, UsageRow } from '@atlas/backend-adapter';
import { backend, useAtlasStore } from '../store/useAtlasStore';
import { cn } from '../ui/cn';
import { api } from '../services/api';
import {
  appUsageRange, getCachedUsage,
  usageRhythm, usageRhythmFromHeatmap, type AppUsageHeatmap, type AppUsageSnapshot,
} from '../components/stats/stats-usage';
import UsageHeatmap from '../components/stats/UsageHeatmap';
import UsageModelPie, { MODEL_COLORS } from '../components/stats/UsageModelPie';
import styles from '../App.module.css';

const RANGES: Array<[string, number | null]> = localizeTable([['近 7 天', 7], ['近 30 天', 30], ['全部', null]]);
const GROUPS: Array<[UsageGroup, string]> = localizeTable([['day', '按天'], ['conversation', '按对话'], ['model', '按模型']]);

const tokens = (value: number) => value >= 1_000_000 ? `${(value / 1_000_000).toFixed(1)}M` : value >= 1000 ? `${(value / 1000).toFixed(value >= 10_000 ? 0 : 1)}k` : String(value);
const percent = (value: number | null) => value === null ? '—' : `${Math.round(value * 100)}%`;
const cost = (value: number | null) => value === null ? '价格未知' : `≈ ${value < 0.01 && value > 0 ? '<0.01' : value.toFixed(2)}`;

function isoDaysAgo(days: number): string {
  const date = new Date();
  date.setHours(0, 0, 0, 0);
  date.setDate(date.getDate() - days + 1);
  return date.toISOString().slice(0, 10);
}

interface UsagePanelProps {
  username?: string;
  onSaveUsername?: (username: string) => void;
  apiBaseUrl?: string;
  conversationId?: string | null;
  onOpenModels?: () => void;
}
interface ConversationStats {
  input_tokens: number; output_tokens: number; cached_input_tokens: number;
  cache_hit_rate: number | null; est_cost: number | null; duration_seconds: number | null;
  message_count: number; user_turns: number; runs: number; started_at: string | null; last_activity_at: string | null;
}
interface ProviderAccountBalance {
  currency?: string; total_balance?: string; granted_balance?: string; topped_up_balance?: string;
}
interface ProviderAccountUsage {
  provider_id: string; label: string; status: 'available' | 'unsupported' | 'unavailable' | 'error';
  status_text: string; account_url: string; balances: ProviderAccountBalance[];
  is_available: boolean | null; reset_at: string | null; checked_at: string | null;
}
type UsageReportWithBreakdowns = UsageReport & { by_provider?: UsageRow[] };

/** One model's token contribution on one day (the multi-series bar source). */
export interface UsageStatsDailyModel {
  input_tokens: number;
  output_tokens: number;
  tokens: number;
  turns: number;
  cost: number | null;
}
export interface UsageStatsDaily {
  date: string;
  models: Record<string, UsageStatsDailyModel>;
  totals: { input_tokens: number; output_tokens: number; tokens: number; turns: number; cost: number | null };
}
export interface UsageStatsTool {
  tool_name: string;
  count: number;
  duration_ms: number;
  avg_duration_ms: number;
  errors: number;
}
export interface UsageStatsSnapshot {
  source: string;
  generated_at?: string;
  range: { days: number; start: string; end: string };
  totals: {
    input_tokens: number; output_tokens: number; tokens: number; cost: number | null;
    known_cost?: number; turns: number; tools: number; tool_errors: number;
    tool_duration_ms: number; approvals: number; approval_wait_ms: number;
    approvals_allowed: number; approvals_rejected: number; avg_turn_latency_ms: number;
  };
  daily: UsageStatsDaily[];
  models: Array<{ model: string; input_tokens: number; output_tokens: number; tokens: number; turns: number; cost: number | null }>;
  tools: UsageStatsTool[];
  approvals?: {
    by_decision: Array<{ decision: string; count: number; wait_ms: number }>;
    allowed: number; rejected: number; cancelled: number; unavailable: number; wait_ms: number;
  };
}

function readLocalProfile(): { name: string; about: string } {
  try {
    const value = JSON.parse(localStorage.getItem('atlas.preference.profile-local') ?? '{}') as Record<string, unknown>;
    return { name: typeof value.name === 'string' ? value.name : '', about: typeof value.about === 'string' ? value.about : '' };
  } catch { return { name: '', about: '' }; }
}

/** Token usage and cost from the backend ledger: totals, a per-day bar chart, and the table behind it. */
export default function UsagePanel({ username, onSaveUsername, apiBaseUrl = '', conversationId, onOpenModels }: UsagePanelProps = {}) {
  const conversations = useAtlasStore((state) => state.conversations);
  const currentModel = useAtlasStore((state) => state.models.find((item) => item.id === state.model));
  const [savedProfile] = useState(readLocalProfile);
  const [displayName, setDisplayName] = useState(username ?? savedProfile.name ?? '');
  const [about, setAbout] = useState(savedProfile.about);
  const [profileMessage, setProfileMessage] = useState<string | null>(null);
  const [days, setDays] = useState<number | null>(7);
  const [group, setGroup] = useState<UsageGroup>('day');
  const [selectedModel, setSelectedModel] = useState('');
  const [report, setReport] = useState<UsageReport | null>(null);
  const [providerRows, setProviderRows] = useState<UsageRow[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [sessionStats, setSessionStats] = useState<ConversationStats | null>(null);
  const [providerAccounts, setProviderAccounts] = useState<ProviderAccountUsage[]>([]);
  const [providerAccountLoading, setProviderAccountLoading] = useState(false);
  const [providerAccountError, setProviderAccountError] = useState<string | null>(null);
  const [stats, setStats] = useState<UsageStatsSnapshot | null>(null);
  const [appStats, setAppStats] = useState<AppUsageSnapshot | null>(null);
  const [appHeatmap, setAppHeatmap] = useState<AppUsageHeatmap | null>(null);

  // Kernel facts come from the additive /api/usage/stats snapshot (agent-db);
  // any failure leaves stats null so the legacy /api/usage chart stays visible.
  useEffect(() => {
    if (days === null) { setStats(null); return; }
    let live = true;
    const query = new URLSearchParams({ days: String(days) });
    if (selectedModel) query.set('model', selectedModel);
    void api<UsageStatsSnapshot>(apiBaseUrl, `/api/usage/stats?${query.toString()}`)
      .then((value) => {
        if (!live) return;
        setStats(value && value.source === 'agent-db' && Array.isArray(value.daily) ? value : null);
      })
      .catch(() => { if (live) setStats(null); });
    return () => { live = false; };
  }, [apiBaseUrl, days, selectedModel]);

  // ZCode-shaped AppUsageSnapshot: canonical model_usage aggregation, including
  // the 52-week heatmap, per-day model trend and TTFT/summary KPIs.
  useEffect(() => {
    let live = true;
    const range = appUsageRange(days);
    const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
    void getCachedUsage(`usage:app:${range}:${timeZone}`, () =>
      api<AppUsageSnapshot>(apiBaseUrl,
        `/api/usage/app-stats?range=${range}&timeZone=${encodeURIComponent(timeZone)}`))
      .then((value) => {
        if (!live) return;
        setAppStats(value && value.source === 'agent-db' && value.heatmap ? value : null);
      })
      .catch(() => { if (live) setAppStats(null); });
    return () => { live = false; };
  }, [apiBaseUrl, days]);

  // The annual heatmap stays on range=all so the 52-week grid is comparable
  // regardless of the summary range selected above.
  useEffect(() => {
    let live = true;
    const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
    void getCachedUsage(`usage:app:all:${timeZone}`, () =>
      api<AppUsageSnapshot>(apiBaseUrl,
        `/api/usage/app-stats?range=all&timeZone=${encodeURIComponent(timeZone)}`))
      .then((value) => {
        if (!live) return;
        setAppHeatmap(value && value.source === 'agent-db' ? value.heatmap : null);
      })
      .catch(() => { if (live) setAppHeatmap(null); });
    return () => { live = false; };
  }, [apiBaseUrl]);

  useEffect(() => {
    if (!apiBaseUrl) return;
    let live = true;
    setProviderAccountLoading(true);
    setProviderAccountError(null);
    const providerId = currentModel?.atlas_provider || currentModel?.provider || '';
    void api<{ providers: ProviderAccountUsage[] }>(apiBaseUrl,
      `/api/providers/account-usage${providerId ? `?provider_id=${encodeURIComponent(providerId)}` : ''}`)
      .then((value) => { if (live) setProviderAccounts(value.providers ?? []); })
      .catch((exc: unknown) => { if (live) setProviderAccountError(exc instanceof Error ? exc.message : String(exc)); })
      .finally(() => { if (live) setProviderAccountLoading(false); });
    return () => { live = false; };
  }, [apiBaseUrl, currentModel?.provider, currentModel?.atlas_provider]);

  useEffect(() => {
    let live = true;
    setError(null);
    getCachedUsage(`usage:${group}:${days ?? 'all'}:${selectedModel}`, () =>
      backend.getUsage(group, days ? isoDaysAgo(days) : undefined, undefined, selectedModel || undefined))
      .then((value) => {
        if (!live) return;
        setReport(value);
        setProviderRows((value as UsageReportWithBreakdowns).by_provider ?? []);
      })
      .catch((exc: unknown) => { if (live) setError(exc instanceof Error ? exc.message : String(exc)); });
    return () => { live = false; };
  }, [group, days, selectedModel]);

  useEffect(() => {
    let live = true;
    setSessionStats(null);
    if (!conversationId || !apiBaseUrl) return () => { live = false; };
    void api<ConversationStats>(apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/stats`)
      .then((value) => { if (live) setSessionStats(value); })
      .catch(() => { if (live) setSessionStats(null); });
    return () => { live = false; };
  }, [apiBaseUrl, conversationId]);

  const [heat, setHeat] = useState<UsageReport | null>(null);
  const [modelRows, setModelRows] = useState<UsageRow[]>([]);

  // The model split is independent of the selected group: ZCode's dashboard
  // always shows which models consumed the window's tokens.
  useEffect(() => {
    let live = true;
    void getCachedUsage(`usage:model-pie:${days ?? 'all'}:${selectedModel}`, () =>
      backend.getUsage('model', days ? isoDaysAgo(days) : undefined, undefined, selectedModel || undefined))
      .then((value) => { if (live) setModelRows(value.rows ?? []); })
      .catch(() => { if (live) setModelRows([]); });
    return () => { live = false; };
  }, [days, selectedModel]);

  // The activity heatmap always reads a fixed 52-week daily window, independent of the range pills above,
  // so the view stays comparable no matter which range/group the rest of the panel is showing.
  useEffect(() => {
    let live = true;
    getCachedUsage('usage:heatmap:52w', () => backend.getUsage('day', isoDaysAgo(364)))
      .then((value) => { if (live) setHeat(value); })
      .catch(() => { /* keep the last successful annual view visible during a transient failure */ });
    return () => { live = false; };
  }, []);

  const titles = useMemo(() => new Map(conversations.map((item) => [item.id, item.title])), [conversations]);
  const modelOptions = useMemo(() => {
    const names = [...(report?.models ?? [])];
    for (const row of stats?.models ?? []) if (!names.includes(row.model)) names.push(row.model);
    for (const row of appStats?.models ?? []) {
      const name = row.modelId ?? '';
      if (name && !names.includes(name)) names.push(name);
    }
    return names;
  }, [report?.models, stats, appStats]);
  const label = (row: UsageRow) => group === 'conversation' ? titles.get(row.key) ?? '已删除的对话' : group === 'model' ? row.key.replace(/^[a-z]+\//, '') : row.key.slice(5);
  const rows = report?.rows ?? [];
  const totals = report?.totals;
  const noUsage = totals !== undefined && totals.input_tokens + totals.output_tokens === 0;
  const averageTokens = totals && totals.runs > 0 ? Math.round((totals.input_tokens + totals.output_tokens) / totals.runs) : 0;
  const rhythm = appHeatmap
    ? usageRhythmFromHeatmap(appHeatmap)
    : appStats ? usageRhythmFromHeatmap(appStats.heatmap) : usageRhythm(heat?.rows ?? []);
  const appModelRows: UsageRow[] = (appStats?.models ?? []).map((item) => ({
    key: item.modelId ?? '(unknown)',
    label: item.modelId ?? '(unknown)',
    runs: item.requestCount,
    input_tokens: item.inputTokens,
    output_tokens: item.outputTokens,
    cached_input_tokens: 0,
    cache_hit_rate: null,
    est_cost: null,
  }));
  const appDaily = useMemo<UsageStatsDaily[] | null>(() => {
    if (!appStats) return null;
    return appStats.dailyModelUsage.map((day) => {
      const models: Record<string, UsageStatsDailyModel> = {};
      for (const model of day.models) {
        models[model.modelId ?? '(unknown)'] = {
          input_tokens: 0, output_tokens: 0, tokens: model.totalTokens, turns: 0, cost: null,
        };
      }
      const total = day.models.reduce((sum, model) => sum + model.totalTokens, 0);
      return {
        date: day.date,
        models,
        totals: { input_tokens: 0, output_tokens: 0, tokens: total, turns: 0, cost: null },
      };
    });
  }, [appStats]);

  useEffect(() => { if (username !== undefined) setDisplayName(username); }, [username]);

  const saveProfile = (event: FormEvent) => {
    event.preventDefault();
    const name = displayName.trim().slice(0, 48) || 'User';
    setDisplayName(name);
    onSaveUsername?.(name);
    try { localStorage.setItem('atlas.preference.profile-local', JSON.stringify({ name, about: about.trim().slice(0, 240) })); } catch { /* storage unavailable */ }
    setProfileMessage('已保存在本机');
  };

  const pill = 'h-8 rounded-lg px-3 text-[12.5px] pressable';
  return <div className={`${styles.settingsPage} max-w-[760px] text-[13px] text-fg-2`}>
    <section aria-label={t("供应商账户用量")} className="rounded-2xl card-surface p-4">
      <div className="flex flex-wrap items-center gap-2"><h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`供应商账户订阅与余额`)}</h4><span className="rounded-full bg-sunken px-2 py-0.5 text-[10.5px] text-fg-3">{t(`只读 · 不会充值`)}</span></div>
      <p className="mb-0 mt-1 text-[11.5px] leading-[1.6] text-fg-3">{t(`以下是服务商账户数据，与 Atlas 本机调用量分开统计。Atlas 只在服务商提供官方接口且本机密钥可用时读取；不支持的账户状态会明确标出，周期额度和重置时间没有真实数据时不会推算。`)}</p>
      {providerAccountLoading && <p role="status" className="mb-0 mt-3 text-[12px] text-fg-3">{t(`正在读取服务商账户信息…`)}</p>}
      {providerAccountError && <p role="alert" className="mb-0 mt-3 text-[12px] text-danger [overflow-wrap:anywhere]">{t(`账户信息暂时无法读取：${providerAccountError}`)}</p>}
      {!providerAccountLoading && !providerAccountError && providerAccounts.length === 0 && <p className="mb-0 mt-3 text-[12px] text-fg-3">{t(`没有检测到已配置的服务商账号；当前用量仅来自下方 Atlas 本机账本。`)}</p>}
      <div className="mt-3 grid gap-2">
        {providerAccounts.map((account) => <article key={account.provider_id} className="rounded-xl bg-sunken px-3 py-2.5">
          <div className="flex flex-wrap items-center gap-2"><b className="text-[12.5px] font-medium text-fg">{account.label}</b><span className={cn('inline-flex items-center gap-1 rounded-lg px-2 py-0.5 text-[10.5px]', account.status === 'available' ? 'bg-ok-soft text-ok' : account.status === 'error' ? 'bg-danger-soft text-danger' : account.status === 'unsupported' ? 'bg-warn-soft text-warn' : 'bg-sunken text-fg-3')}><i className="size-1.5 rounded-full bg-current" aria-hidden />{account.status === 'available' ? t("已读取官方账户余额") : account.status === 'error' ? t("读取失败") : account.status === 'unavailable' ? t("缺少可用密钥") : t("暂不支持 API 查询")}</span><span className="flex-1" />{account.account_url ? <a href={account.account_url} target="_blank" rel="noopener noreferrer" className="text-[11.5px] text-brand underline">{t(`打开服务商用量 / 账单`)}</a> : <button type="button" onClick={onOpenModels} className="text-[11.5px] text-brand underline">{t(`查看模型端点设置`)}</button>}</div>
          <p className="mb-0 mt-1 text-[11.5px] leading-[1.55] text-fg-3">{account.status_text}</p>
          {account.balances.map((balance, index) => <div key={`${balance.currency}-${index}`} className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-[11.5px] tabular-nums sm:grid-cols-4">
            <span>{t("可用余额：")}<b className="text-fg">{balance.total_balance ?? t("未知")} {balance.currency ?? ''}</b></span>
            <span>{t(`赠送余额：${balance.granted_balance ?? '未知'} ${balance.currency ?? ''}`)}</span>
            <span>{t(`充值余额：${balance.topped_up_balance ?? '未知'} ${balance.currency ?? ''}`)}</span>
            <span>{t(`周期重置：${account.reset_at ? new Date(account.reset_at).toLocaleString() : '官方未提供'}`)}</span>
          </div>)}
          {account.checked_at && <p className="mb-0 mt-1 text-[10.5px] tabular-nums text-fg-3">{t(`官方接口读取时间：${new Date(account.checked_at).toLocaleString()} · 可继续在服务商页面管理订阅或充值。`)}</p>}
        </article>)}
      </div>
    </section>
    {conversationId && <section aria-label={t("本会话用量")} className="rounded-2xl card-surface p-4">
      <h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`本会话`)}</h4>
      {sessionStats ? <><div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-7">
        <Tile label={t("消息数")} value={sessionStats.message_count.toLocaleString()} hint={t(`${sessionStats.user_turns.toLocaleString()} 条用户消息`)} />
        <Tile label={t("运行次数")} value={sessionStats.runs.toLocaleString()} hint={t("根据用量账本中不同 run 统计，缺失 usage 的 run 不计入")} />
        <Tile label={t("输入 Token")} value={tokens(sessionStats.input_tokens)} />
        <Tile label={t("输出 Token")} value={tokens(sessionStats.output_tokens)} />
        <Tile label={t("缓存命中")} value={percent(sessionStats.cache_hit_rate)} />
        <Tile label={t("估算费用")} value={cost(sessionStats.est_cost)} />
        <Tile label={t("耗时")} value={sessionStats.duration_seconds === null ? '未知' : `${Math.floor(sessionStats.duration_seconds / 3600)}小时${Math.floor(sessionStats.duration_seconds % 3600 / 60)}分`} />
      </div><p className="mb-0 mt-2 text-[11px] tabular-nums text-fg-3">{t(`时间范围：${sessionStats.started_at ? new Date(sessionStats.started_at).toLocaleString() : '未知'} – ${sessionStats.last_activity_at ? new Date(sessionStats.last_activity_at).toLocaleString() : '未知'}；费用按当前模型价格估算。`)}</p></> : <p className="mt-2 mb-0 text-[12px] text-fg-3">{t(`正在读取本会话用量…`)}</p>}
      {sessionStats?.est_cost === null && <p className="mt-2 mb-0 text-[12px] text-fg-3">{t("该模型未配置价格，可在设置里填写。")} <button type="button" onClick={onOpenModels} className="text-brand underline">{t(`打开模型设置`)}</button></p>}
    </section>}
    <form onSubmit={saveProfile} className="rounded-2xl card-surface p-4">
      <div className="flex items-start justify-between gap-3">
        <div><h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`本机资料`)}</h4><p className="mt-1 mb-0 text-[12px] text-fg-3">{t(`用于这台电脑上的 Atlas 个性化显示，不是云账号或在线个人主页。`)}</p></div>
        <span className="shrink-0 rounded-full bg-sunken px-2.5 py-1 text-[11px] text-fg-3">{t(`仅本机`)}</span>
      </div>
      <div className="mt-3 grid gap-3 sm:grid-cols-[1fr_1.5fr_auto] sm:items-end">
        <label className="text-[12px] text-fg-3">{t("显示名称")}<input aria-label={t("本机显示名称")} value={displayName} maxLength={48} onChange={(event) => setDisplayName(event.target.value)} placeholder="User" className="mt-1 block h-9 w-full rounded-lg border border-line bg-[var(--sunken)] px-2.5 text-[13px] text-fg outline-none focus:border-brand" /></label>
        <label className="text-[12px] text-fg-3">{t("个人备注")}<textarea aria-label={t("本机个人备注")} rows={1} value={about} maxLength={240} onChange={(event) => setAbout(event.target.value)} placeholder={t("可选，只保存在本机")} className="mt-1 block min-h-9 w-full resize-y rounded-lg border border-line bg-[var(--sunken)] px-2.5 py-2 text-[13px] text-fg outline-none focus:border-brand" /></label>
        <button type="submit" className="pressable h-8 rounded-lg bg-brand px-3 text-[12px] font-medium text-on-primary">{t(`保存`)}</button>
      </div>
      {profileMessage && <p role="status" className="mt-2 mb-0 text-[11.5px] text-fg-3">{profileMessage}</p>}
    </form>

    <div className="flex flex-wrap items-center gap-3">
      <div role="radiogroup" aria-label={t("时间范围")} className="flex gap-1 rounded-lg bg-sunken p-1">
        {RANGES.map(([text, value]) => <button key={text} role="radio" aria-checked={days === value} onClick={() => setDays(value)}
          className={cn(pill, days === value ? 'bg-selected text-fg' : 'text-fg-3 hover:text-fg')}>{text}</button>)}
      </div>
      <div role="radiogroup" aria-label={t("分组方式")} className="flex gap-1 rounded-lg bg-sunken p-1">
        {GROUPS.map(([value, text]) => <button key={value} role="radio" aria-checked={group === value} onClick={() => setGroup(value)}
          className={cn(pill, group === value ? 'bg-selected text-fg' : 'text-fg-3 hover:text-fg')}>{text}</button>)}
      </div>
      <label className="flex items-center gap-2 text-[12px] text-fg-3">{t("模型筛选")}<select aria-label={t("按模型筛选用量")} value={selectedModel} onChange={(event) => setSelectedModel(event.target.value)} className="h-9 max-w-[220px] rounded-lg border border-line bg-[var(--sunken)] px-2 text-fg outline-none focus:border-brand"><option value="">{t(`全部模型`)}</option>{modelOptions.map((model) => <option key={model} value={model}>{model}</option>)}</select></label>
      <span className="text-[11px] tabular-nums text-fg-3">{t(`统计范围：${days ? `${days} 天（${isoDaysAgo(days)} 至 ${new Date().toISOString().slice(0, 10)}）` : '全部历史'} · 费用沿用模型价格估算`)}</span>
    </div>

    {error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-3 py-2 text-danger [overflow-wrap:anywhere]">{t(`没能读取用量：${error}`)}</p>}

    {appStats && <AppUsageSummaryPanel app={appStats} />}

    {stats && <UsageFactsSummary stats={stats} />}

    {totals && <><h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`Atlas 本机调用量`)}</h4><div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
      <Tile label={t("当前范围任务轮次")} value={String(totals.runs)} hint={t("按上方选择的时间范围统计")} />
      <Tile label={t("每轮平均 Token")} value={tokens(averageTokens)} hint={t("当前范围输入与输出 Token 总量除以任务轮次")} />
      <Tile label={t("个人资料范围")} value={t("本机")} hint={t("资料保存在当前设备浏览器存储中")} />
    </div></>}

    {totals && <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
      <Tile label={t("输入")} value={tokens(totals.input_tokens)} />
      <Tile label={t("输出")} value={tokens(totals.output_tokens)} />
      <Tile label={t("缓存命中")} value={percent(totals.cache_hit_rate)} hint={t("输入里由模型服务缓存提供的比例，越高越省钱")} />
      <Tile label={t("估算费用")} value={cost(totals.est_cost)} hint={t("按模型设置里填的价格估算；有模型没填价格时显示「价格未知」")} />
      <Tile label={t("连续使用")} value={t(`${rhythm.longestStreak} 天`)} hint={t("最近 52 周内连续有调用的最长天数")} />
      <Tile label={t("峰值日")} value={rhythm.peakDay ? `${rhythm.peakDay.key.slice(5)} · ${tokens(rhythm.peakDay.tokens)}` : '—'} hint={t("最近 52 周单日最高 Token")} />
    </div>}
    {totals?.est_cost === null && <p className="m-0 rounded-2xl card-surface px-4 py-3 text-[12px] text-fg-3">{t("该模型未配置价格，可在模型设置里填写。")} <button type="button" onClick={onOpenModels} className="text-brand underline">{t(`打开模型设置`)}</button></p>}

    {noUsage && <p className="m-0 rounded-2xl card-surface px-4 py-3 text-fg-3">{t(`这段时间还没有用量记录。新的任务跑完后会出现在这里。`)}</p>}

    {group === 'day' && <DailyUsageChart stats={stats} appDaily={appDaily} legacyRows={noUsage ? [] : days ? fillDays(rows, days) : rows} label={label} />}
    {((appModelRows.length ? appModelRows : modelRows).length > 0) && (!noUsage || (appStats?.summary.totalTokens ?? 0) > 0) && <UsageModelPie rows={appModelRows.length ? appModelRows : modelRows} />}
    {providerRows.length > 0 && <section aria-label={t("按供应商用量")} className="rounded-2xl card-surface p-4">
      <h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`按供应商汇总`)}</h4>
      <div className="mt-2 grid gap-2 sm:grid-cols-2">{providerRows.map((row) => <div key={row.key} className="flex items-center justify-between gap-3 rounded-lg bg-sunken px-3 py-2 text-[12px]">
        <b className="truncate text-fg">{row.key}</b><span className="shrink-0 tabular-nums text-fg-3">{tokens(row.input_tokens + row.output_tokens)} · {cost(row.est_cost)}</span>
      </div>)}</div>
      <p className="mb-0 mt-2 text-[10.5px] text-fg-3">{t(`供应商按模型标识中的前缀归类；未带前缀的模型列为“未标注供应商”。`)}</p>
    </section>}
    <UsageHeatmap rows={heat?.rows ?? []} heatmap={appHeatmap ?? appStats?.heatmap} />

    {rows.length > 0 && !noUsage && <div className="overflow-hidden rounded-2xl card-surface">
      <table className="w-full border-collapse text-[12.5px]">
        <thead><tr className="text-left text-fg-3">
          {[GROUPS.find(([value]) => value === group)?.[1].replace('按', '') ?? '', '任务', '输入', '输出', '缓存命中', '估算费用'].map((head, index) =>
            <th key={head} className={cn('px-3 py-2 font-medium', index > 0 && 'text-right')}>{head}</th>)}
        </tr></thead>
        <tbody>{rows.map((row) => <tr key={row.key} className="border-t border-line">
          <td className="max-w-[260px] truncate px-3 py-2 text-fg" title={row.key}>{label(row)}</td>
          <td className="px-3 py-2 text-right tabular-nums">{row.runs}</td>
          <td className="px-3 py-2 text-right tabular-nums">{tokens(row.input_tokens)}</td>
          <td className="px-3 py-2 text-right tabular-nums">{tokens(row.output_tokens)}</td>
          <td className="px-3 py-2 text-right tabular-nums">{percent(row.cache_hit_rate)}
            {row.cache_miss_reason && <div className="mt-0.5 whitespace-normal text-left text-[11px] font-normal leading-[1.5] text-fg-3" title={t("最近一次请求的缓存未命中原因")}>{row.cache_miss_reason}</div>}
          </td>
          <td className="px-3 py-2 text-right tabular-nums">{cost(row.est_cost)}</td>
        </tr>)}</tbody>
      </table>
    </div>}

    <p className="m-0 text-[12px] leading-[1.7] text-fg-3">{t(`缓存命中一直是 0？如果用的是第三方中转网关，它可能没有转回模型服务的缓存信息。换成模型官方接口通常能看到命中，重复内容也更便宜。`)}</p>
  </div>;
}

/** One stacked daily column set built from the agent-db snapshot. */
export interface DailyModelSeries {
  models: string[];
  totals: Record<string, number>;
  max: number;
  days: Array<{
    date: string;
    label: string;
    total: number;
    segments: Array<{ model: string; tokens: number; color: string }>;
  }>;
}

/** Pure series builder so the chart and its tests share one grouping rule. */
export function dailyModelSeries(daily: UsageStatsDaily[]): DailyModelSeries {
  const models: string[] = [];
  const totals: Record<string, number> = {};
  for (const day of daily) {
    for (const [model, value] of Object.entries(day.models ?? {})) {
      if (!models.includes(model)) models.push(model);
      totals[model] = (totals[model] ?? 0) + (value.tokens ?? 0);
    }
  }
  // Stable colour order: the biggest consumer gets the brand colour.
  models.sort((left, right) => (totals[right] ?? 0) - (totals[left] ?? 0));
  const days = daily.map((day) => {
    const segments = models.map((model, index) => ({
      model,
      tokens: day.models?.[model]?.tokens ?? 0,
      color: MODEL_COLORS[index % MODEL_COLORS.length],
    })).filter((segment) => segment.tokens > 0);
    const total = day.totals?.tokens
      ?? Object.values(day.models ?? {}).reduce((sum, value) => sum + (value.tokens ?? 0), 0);
    return { date: day.date, label: day.date.slice(5), total, segments };
  });
  return { models, totals, max: Math.max(...days.map((day) => day.total), 0), days };
}

const duration = (value: number) => value >= 60_000
  ? `${(value / 60_000).toFixed(1)}m`
  : value >= 1000 ? `${(value / 1000).toFixed(1)}s` : `${Math.round(value)}ms`;

/** Daily tokens split by model: one stacked bar per day, one legend entry per model. */
export function ModelDayBars({ daily }: { daily: UsageStatsDaily[] }) {
  const { models, totals, days, max } = dailyModelSeries(daily);
  const [hover, setHover] = useState<number | null>(null);
  if (!models.length || max <= 0) return null;
  const height = 160;
  return <figure data-usage-model-chart aria-label={t("每日多模型 Token 柱图")} className="m-0 rounded-2xl card-surface px-4 pt-3 pb-2">
    <figcaption className="mb-2 text-[12px] text-fg-3">{t(`每天 Token 按模型分组堆叠（输入 + 输出，来自 agent-db）`)}</figcaption>
    <div className="relative flex items-end gap-[2px] border-b border-line" style={{ height }} onMouseLeave={() => setHover(null)}>
      {days.map((day, index) => {
        const barHeight = day.total > 0 ? Math.max(2, (day.total / max) * (height - 22)) : 0;
        return <div key={day.date} data-usage-day={day.date} className="relative flex h-full min-w-0 flex-1 items-end justify-center"
          onMouseEnter={() => setHover(index)}
          aria-label={t(`${day.label}：${tokens(day.total)} token`)}>
          <div className="flex w-full max-w-[40px] flex-col-reverse overflow-hidden rounded-t-[4px]"
            style={{ height: barHeight, opacity: hover === null || hover === index ? 1 : 0.55 }}>
            {day.segments.map((segment) => <div key={segment.model} data-usage-series={segment.model}
              title={`${segment.model} · ${tokens(segment.tokens)}`}
              style={{ height: `${day.total > 0 ? (segment.tokens / day.total) * 100 : 0}%`, background: segment.color }} />)}
          </div>
          {hover === index && <div role="tooltip" className="pop pointer-events-none absolute bottom-full left-1/2 z-10 mb-1 min-w-40 -translate-x-1/2 rounded-lg px-2.5 py-1.5 text-[12px] tabular-nums text-fg">
            <div><b className="font-medium">{day.label}</b>　{tokens(day.total)} {t("tokens")}</div>
            {day.segments.map((segment) => <div key={segment.model} className="mt-0.5 flex items-center gap-1.5">
              <span className="size-2 rounded-full" style={{ background: segment.color }} />
              <span className="min-w-0 flex-1 truncate">{segment.model.replace(/^[a-z]+\//, '')}</span>
              <span>{tokens(segment.tokens)}</span>
            </div>)}
          </div>}
        </div>;
      })}
    </div>
    <div className="mt-1 flex justify-between text-[11px] tabular-nums text-fg-3">
      <span>{days[0]?.label}</span>{days.length > 1 && <span>{days[days.length - 1]?.label}</span>}
    </div>
    <ul aria-label={t("模型图例")} className="m-0 mt-2 flex list-none flex-wrap gap-x-4 gap-y-1 p-0 text-[11.5px] text-fg-3">
      {models.map((model, index) => <li key={model} data-usage-legend={model} className="flex items-center gap-1.5">
        <span className="size-2.5 shrink-0 rounded-[3px]" style={{ background: MODEL_COLORS[index % MODEL_COLORS.length] }} />
        <span className="truncate text-fg" title={model}>{model.replace(/^[a-z]+\//, '')}</span>
        <span className="tabular-nums">{tokens(totals[model] ?? 0)}</span>
      </li>)}
    </ul>
  </figure>;
}

/** Stats when available; the legacy /api/usage rows remain the fallback path. */
export function DailyUsageChart({ stats, appDaily, legacyRows, label }: {
  stats: UsageStatsSnapshot | null; appDaily?: UsageStatsDaily[] | null;
  legacyRows: UsageRow[]; label: (row: UsageRow) => string;
}) {
  if (appDaily && appDaily.some((day) => (day.totals?.tokens ?? 0) > 0)) return <ModelDayBars daily={appDaily} />;
  if (stats && stats.daily.some((day) => (day.totals?.tokens ?? 0) > 0)) return <ModelDayBars daily={stats.daily} />;
  if (legacyRows.length > 0) return <DayBars rows={legacyRows} label={label} />;
  return null;
}

/** AppUsageSnapshot summary: model-request, TTFT and streak KPIs from model_usage. */
export function AppUsageSummaryPanel({ app }: { app: AppUsageSnapshot }) {
  const { summary } = app;
  const favorite = summary.favoriteModel?.modelId ?? '—';
  return <section aria-label={t("应用用量快照")} data-usage-app-summary className="rounded-2xl card-surface p-4">
    <div className="flex flex-wrap items-baseline gap-2">
      <h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`应用用量总览`)}</h4>
      <span className="rounded-full bg-sunken px-2 py-0.5 text-[10.5px] text-fg-3">{t(`来源：agent-db · model_usage`)}</span>
      <span className="text-[11px] tabular-nums text-fg-3">{`${app.range} · ${app.timeZone}`}</span>
    </div>
    <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
      <Tile label={t("总 Token")} value={tokens(summary.totalTokens)} hint={t("model_usage 事实表输入 + 输出")} />
      <Tile label={t("模型请求")} value={String(summary.modelRequestCount ?? '—')} hint={t("每次逻辑请求的 attempt 记一行")} />
      <Tile label={t("轮次")} value={summary.totalTurns.toLocaleString()} hint={t("终结 turn 事实")} />
      <Tile label={t("工具调用")} value={summary.toolCallCount.toLocaleString()} hint={`${t("失败率")} ${percent(summary.toolErrorRate)}`} />
      <Tile label={t("平均 TTFT")} value={summary.avgTimeToFirstTokenMs === null ? '—' : duration(summary.avgTimeToFirstTokenMs)} hint={t("首个非空内容返回时间")} />
      <Tile label={t("缓存命中")} value={percent(summary.cacheHitRate)} />
      <Tile label={t("活跃天数")} value={String(summary.activeDays)} hint={`${t("当前连续")} ${summary.currentStreakDays} · ${t("最长连续")} ${summary.longestStreakDays}`} />
      <Tile label={t("常用模型")} value={favorite.replace(/^[a-z]+\//, '')} hint={summary.favoriteModel ? `${tokens(summary.favoriteModel.totalTokens)} · ${Math.round(summary.favoriteModel.share * 100)}%` : undefined} />
    </div>
  </section>;
}

/** Turn / tool / approval roll-up plus the busiest tools from the agent db. */
export function UsageFactsSummary({ stats }: { stats: UsageStatsSnapshot }) {
  const { totals, approvals } = stats;
  const topTools = stats.tools.slice(0, 6);
  const allowed = approvals?.allowed ?? totals.approvals_allowed;
  const rejected = approvals?.rejected ?? totals.approvals_rejected;
  return <section aria-label={t("内核事实统计")} data-usage-facts className="rounded-2xl card-surface p-4">
    <div className="flex flex-wrap items-baseline gap-2">
      <h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`任务轮次 / 工具 / 审批`)}</h4>
      <span className="rounded-full bg-sunken px-2 py-0.5 text-[10.5px] text-fg-3">{t(`来源：agent-db`)}</span>
      <span className="text-[11px] tabular-nums text-fg-3">{`${stats.range.start} → ${stats.range.end}`}</span>
    </div>
    <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
      <Tile label={t("Turn 轮次")} value={totals.turns.toLocaleString()} hint={t("每个回合只记一次终结事实")} />
      <Tile label={t("工具调用")} value={totals.tools.toLocaleString()} hint={`${t("失败")} ${totals.tool_errors}`} />
      <Tile label={t("审批决策")} value={totals.approvals.toLocaleString()} hint={`${t("允许")} ${allowed} · ${t("拒绝")} ${rejected}`} />
      <Tile label={t("平均轮次耗时")} value={duration(totals.avg_turn_latency_ms)} />
      <Tile label={t("输入 Token")} value={tokens(totals.input_tokens)} />
      <Tile label={t("输出 Token")} value={tokens(totals.output_tokens)} />
      <Tile label={t("估算费用")} value={cost(totals.cost)} hint={t("按每轮的模型价格估算；有未定价模型时显示未知")} />
      <Tile label={t("工具总耗时")} value={duration(totals.tool_duration_ms)} />
    </div>
    {topTools.length > 0 && <div className="mt-3">
      <h5 className="m-0 text-[12px] font-medium text-fg-3">{t(`工具耗时`)}</h5>
      <div className="mt-1 grid gap-1">
        {topTools.map((tool) => <div key={tool.tool_name} data-usage-tool={tool.tool_name} className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-sunken px-3 py-1.5 text-[12px]">
          <b className="truncate text-fg">{tool.tool_name}</b>
          <span className="tabular-nums text-fg-3">{tool.count} {t("次")} · {duration(tool.avg_duration_ms)} {t("平均")}</span>
          {tool.errors > 0 && <span className="text-danger">{t(`失败 ${tool.errors}`)}</span>}
        </div>)}
      </div>
    </div>}
  </section>;
}

/** Every day of the range, zero where nothing ran, so the axis reads as time. */
function fillDays(rows: UsageRow[], days: number): UsageRow[] {
  const byDay = new Map(rows.map((row) => [row.key, row]));
  const empty = { runs: 0, input_tokens: 0, output_tokens: 0, cached_input_tokens: 0, cache_hit_rate: null, est_cost: 0 };
  return Array.from({ length: days }, (_, index) => {
    const date = new Date();
    date.setDate(date.getDate() - (days - 1 - index));
    const key = `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
    return byDay.get(key) ?? { key, label: key, ...empty };
  });
}

function Tile({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return <div className="rounded-xl card-surface px-4 py-3" title={hint}>
    <div className="text-[12px] text-fg-3">{label}</div>
    <div className="mt-1 text-[20px] font-semibold tabular-nums text-heading">{value}</div>
  </div>;
}

/** Fallback single series (tokens per day) for old databases without fact rows; the table below is the full view. */
function DayBars({ rows, label }: { rows: UsageRow[]; label: (row: UsageRow) => string }) {
  const [hover, setHover] = useState<number | null>(null);
  const values = rows.map((row) => row.input_tokens + row.output_tokens);
  const max = Math.max(...values, 1);
  const height = 140;
  return <figure data-usage-day-bars className="m-0 rounded-2xl card-surface px-4 pt-3 pb-2">
    <figcaption className="mb-2 text-[12px] text-fg-3">{t(`每天调用次数与估算费用趋势（柱高为输入 + 输出 Token）`)}</figcaption>
    <div className="relative flex items-end gap-[2px] border-b border-line" style={{ height }} onMouseLeave={() => setHover(null)}>
      {rows.map((row, index) => {
        const barHeight = values[index] ? Math.max(2, (values[index] / max) * (height - 18)) : 0;
        return <div key={row.key} className="relative flex h-full min-w-0 flex-1 items-end justify-center" onMouseEnter={() => setHover(index)}
          aria-label={t(`${label(row)}：${row.runs} 次调用，${cost(row.est_cost)}`)}>
          <div className={cn('w-full max-w-[36px] rounded-t-[4px] transition-opacity', hover !== null && hover !== index && 'opacity-50')}
            style={{ height: barHeight, background: 'var(--brand)' }} />
          {hover === index && <div role="tooltip" className="pop pointer-events-none absolute bottom-full left-1/2 z-10 mb-1 -translate-x-1/2 whitespace-nowrap rounded-lg px-2.5 py-1.5 text-[12px] tabular-nums text-fg">
            <b className="font-medium">{label(row)}</b>　{row.runs} {t("次调用 · 费用")} {cost(row.est_cost)} · {tokens(values[index])} {t("tokens · 缓存")} {percent(row.cache_hit_rate)}{row.est_cost === null && <span>{t(` · 缺少模型价格`)}</span>}
          </div>}
        </div>;
      })}
    </div>
    <div className="mt-1 flex justify-between text-[11px] tabular-nums text-fg-3">
      <span>{label(rows[0])}</span>{rows.length > 1 && <span>{label(rows[rows.length - 1])}</span>}
    </div>
  </figure>;
}

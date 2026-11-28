import { localizeTable, t } from '../../services/i18n';
import { useCallback, useEffect, useRef, useState } from 'react';
import { LoaderCircle } from 'lucide-react';
import { agentsApi, automationsApi, type AutomationRun } from '../../services/persistentApi';
import { useAtlasStore } from '../../store/useAtlasStore';
import { relativeTime } from '../../services/api';
import { describeAutomation } from '../automations/describe';
import { EmptyState, SectionTitle, StatusBadge } from './shared';
import type { PersistentAgentRecord } from '../../services/persistentApi';

interface ActivityRow { at: string; text: string; detail?: string }
const RUN_LABEL: Record<string, string> = localizeTable({
  completed: '完成', failed: '失败', running: '运行中', cancelled: '已停止', error: '出错',
});

/** Activity：状态投影（当前/最后活动/最后错误）+ 该 Agent 名下自动化的运行历史。 */
export default function AgentActivityTab({ apiBaseUrl, agent }: { apiBaseUrl: string; agent: PersistentAgentRecord }) {
  const automations = useAtlasStore((state) => state.automations);
  const loadAutomations = useAtlasStore((state) => state.loadAutomations);
  const [statusError, setStatusError] = useState('');
  const [runs, setRuns] = useState<Record<string, AutomationRun[]>>({});
  const [loading, setLoading] = useState(true);
  const base = apiBaseUrl;
  const agentId = agent.id;

  useEffect(() => { void loadAutomations(); }, [loadAutomations]);

  const mine = automations.filter((item) => item.owner_agent_id === agentId || (item.payload?.kind === 'heartbeat' && item.payload?.agent_id === agentId));
  const mineRef = useRef(mine);
  mineRef.current = mine;

  const reload = useCallback(async () => {
    setLoading(true);
    try { setStatusError((await agentsApi.status(base, agentId)).error || ''); } catch { /* 状态读不到就用列表兜底 */ }
    const next: Record<string, AutomationRun[]> = {};
    await Promise.all(mineRef.current.map(async (item) => {
      next[item.id] = await automationsApi.runs(base, item.id, 10).then((body) => body.runs).catch(() => []);
    }));
    setRuns(next);
    setLoading(false);
  }, [base, agentId]);
  useEffect(() => { void reload(); }, [reload, automations.length]);

  const rows: ActivityRow[] = [];
  if (agent.agent?.last_activity_at) rows.push({ at: agent.agent.last_activity_at, text: t("最后活动"), detail: t(`状态 ${agent.status ?? 'unknown'}`) });
  if (statusError) rows.push({ at: agent.agent?.last_activity_at ?? '', text: t("错误"), detail: statusError });
  for (const item of mine) {
    for (const run of runs[item.id] ?? []) {
      rows.push({
        at: String(run.started_at ?? ''),
        text: t(`运行 ${item.name}`),
        detail: `${RUN_LABEL[String(run.status ?? '')] ?? String(run.status ?? 'unknown')}${run.workflow_run_id ? ` · ${String(run.workflow_run_id)}` : ''}`,
      });
    }
  }
  rows.sort((a, b) => (b.at || '').localeCompare(a.at || ''));

  return <div className="grid max-w-[680px] gap-4">
    <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl bg-sunken px-4 py-3 text-[12.5px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)]">
      <StatusBadge status={agent.status} />
      <span className="tabular-nums">{t(`最后活动：${agent.agent?.last_activity_at ? relativeTime(agent.agent.last_activity_at) : '还没有'}`)}</span>
      {agent.agent?.last_error && <span className="w-full text-danger [overflow-wrap:anywhere]">{t(`上次出错：${agent.agent.last_error}`)}</span>}
    </div>

    <section className="grid gap-2" aria-label={t("活动时间线")}>
      <SectionTitle hint={t("按时间倒序")}>{t(`活动`)}</SectionTitle>
      <div className="overflow-hidden rounded-xl bg-sunken shadow-[inset_0_0_0_1px_var(--line)]">
        {rows.map((row, index) => <div key={`${row.at}:${row.text}:${index}`} className="grid grid-cols-[76px_minmax(0,1fr)] items-baseline gap-x-3 px-3.5 py-2 text-[13px] [&+&]:border-t [&+&]:border-line">
          <span className="tabular-nums text-right text-[11.5px] text-fg-3">{relativeTime(row.at) || '—'}</span>
          <div className="min-w-0">
            <b className="block font-medium text-fg-2">{row.text}</b>
            {row.detail && <span className="block truncate text-[12px] text-fg-3" title={row.detail}>{row.detail}</span>}
          </div>
        </div>)}
        {!rows.length && <EmptyState icon={<LoaderCircle size={20} className={loading ? 'spin' : undefined} />} title={loading ? '正在读取活动…' : '还没有活动'} className="py-10">{t(`聊一句、跑一次心跳或自动化，这里就会有记录。`)}</EmptyState>}
      </div>
    </section>

    {mine.length > 0 && <details className="rounded-xl bg-sunken px-3.5 py-2.5 shadow-[inset_0_0_0_1px_var(--line)]">
      <summary className="cursor-pointer select-none text-[12.5px] text-fg-3 hover:text-fg-2">{t("它名下的自动化（")}<span className="tabular-nums">{mine.length}</span> {t("条）")}</summary>
      <div className="mt-2 grid">
        {mine.map((item) => <p key={item.id} className="m-0 border-t border-line py-2 text-[12.5px] leading-[1.6] text-fg-2 [overflow-wrap:anywhere]">{item.name} · {describeAutomation(item)}</p>)}
      </div>
    </details>}
  </div>;
}
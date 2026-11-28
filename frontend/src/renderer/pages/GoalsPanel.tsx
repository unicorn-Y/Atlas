import { localizeTable, t } from '../services/i18n';
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { CircleCheck, CircleDashed, LoaderCircle, Pause, Pencil, Play, Plus, RefreshCw, Target, X } from 'lucide-react';
import { api, relativeTime } from '../services/api';
import { describeSchedule } from './AutomationPage';

interface Goal {
  id: string;
  name: string;
  goal: string;
  trigger_type: string;
  trigger_args: Record<string, unknown>;
  goal_status?: string;
  goal_progress?: { subgoals?: string[]; turns_used?: number; max_turns?: number; last_verdict?: string; last_reason?: string; paused_reason?: string; last_evaluation?: { reason?: string; verdict?: string }; completed_subgoals?: number[]; completed_count?: number; needs_plan?: boolean; decomposition_required?: boolean; plan_attempts?: number; max_plan_attempts?: number };
  last_run_at?: string | null;
  next_run_at?: string | null;
  run_count?: number;
}
interface GoalEvent { event_id: string; sequence: number; event: string; timestamp: string; data?: Record<string, unknown> }

const STATUS: Record<string, { label: string; tone: string }> = localizeTable({
  active: { label: t("进行中"), tone: 'text-brand' },
  paused: { label: t("已暂停"), tone: 'text-fg-3' },
  done: { label: t("已达成"), tone: 'text-ok' },
  blocked: { label: t("卡住了"), tone: 'text-danger' },
  cleared: { label: t("已清除"), tone: 'text-fg-3' },
});
const EVENT: Record<string, string> = localizeTable({
  'goal.created': '创建目标',
  'goal.replaced': '改了目标',
  'goal.paused': '暂停',
  'goal.resumed': '恢复',
  'goal.triggered': '开始一轮',
  'goal.evaluated': '目标评价',
  'goal.planning_turn': '规划轮',
  'goal.evaluation_failed': '检查未通过',
  'goal.replanned': '重新规划',
  'goal.verified': '目标达成',
  'goal.failed': '执行失败',
  'goal.interrupted': '被中断',
  'goal.retry_requested': '要求重试',
  'goal.continuation_pending': '等待继续',
  'goal.outcome_persist_failed': '结果保存失败',
  'goal.cleared': '清除目标',
  'execution.error': '推进失败',
});
const CRON_DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
const WEEKDAYS = localizeTable(['一', '二', '三', '四', '五', '六', '日']);
type Freq = 'hours' | 'daily' | 'weekly';

const eventDetail = (event: GoalEvent) => {
  const data = event.data ?? {};
  if (event.event === 'goal.planning_turn') {
    const attempt = typeof data.attempt === 'number' ? data.attempt : 0;
    const max = typeof data.max_attempts === 'number' ? data.max_attempts : 0;
    const parts = [`第 ${attempt}${max ? `/${max}` : ''} 轮拆解`];
    if (typeof data.milestones === 'number') parts.push(`已有 ${data.milestones} 个里程碑`);
    if (data.expiring === true) parts.push('下一轮仍未拆解就不再拦');
    return parts.join(' · ');
  }
  const text = data.reason ?? data.detail ?? (typeof data.replan_count === 'number' ? `第 ${data.replan_count} 次重新规划` : '');
  return typeof text === 'string' ? text : '';
};

/** Goals use Atlas lifecycle state and advance when their schedule triggers. */
export default function GoalsPanel({ apiBaseUrl, connected, onToast }: { apiBaseUrl: string; connected: boolean; onToast: (text: string) => void }) {
  const [goals, setGoals] = useState<Goal[]>([]);
  const [selected, setSelected] = useState('');
  const [trace, setTrace] = useState<GoalEvent[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState('');
  const [form, setForm] = useState({ name: '', goal: '', freq: 'hours' as Freq, hours: '2', time: '09:00', weekday: 0 });
  const patchForm = (patch: Partial<typeof form>) => setForm((current) => Object.assign({}, current, patch));

  const refresh = useCallback(async () => {
    if (!connected) return;
    setBusy(true);
    try {
      const body = await api<{ goals: Goal[] }>(apiBaseUrl, '/api/goals');
      setGoals(body.goals);
      setSelected((current) => current && body.goals.some((goal) => goal.id === current) ? current : body.goals[0]?.id ?? '');
      setError('');
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
  }, [apiBaseUrl, connected]);
  useEffect(() => { void refresh(); }, [refresh]);
  useEffect(() => {
    if (!selected || !connected) { setTrace([]); return; }
    let stale = false;
    api<{ events: GoalEvent[] }>(apiBaseUrl, `/api/goals/${encodeURIComponent(selected)}/trace`)
      .then((body) => { if (!stale) setTrace(body.events.slice().reverse()); })
      .catch(() => { if (!stale) setTrace([]); });
    return () => { stale = true; };
  }, [apiBaseUrl, connected, selected, goals]);

  const create = async (event: FormEvent) => {
    event.preventDefault();
    const [hour, minute] = form.time.split(':').map((part) => Number(part) || 0);
    const trigger = form.freq === 'hours'
      ? { trigger_type: 'interval', trigger_args: { hours: Math.max(1, Number(form.hours) || 1) } }
      : { trigger_type: 'cron', trigger_args: form.freq === 'weekly' ? { day_of_week: CRON_DAYS[form.weekday], hour, minute } : { hour, minute } };
    const id = `goal-${Date.now().toString(36)}`;
    setBusy(true);
    try {
      await api(apiBaseUrl, '/api/goals', { method: 'POST', json: Object.assign({ id, name: form.name.trim() || form.goal.trim().slice(0, 24), goal: form.goal.trim() }, trigger) });
      setCreating(false);
      setSelected(id);
      patchForm({ name: '', goal: '' });
      onToast(t("已创建目标"));
      setError('');
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
    await refresh();
  };
  const runNow = async (goal: Goal) => {
    setBusy(true);
    try { await api(apiBaseUrl, `/api/goals/${encodeURIComponent(goal.id)}/run`, { method: 'POST' }); onToast(t("已开始新一轮")); setError(''); }
    catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
    await refresh();
  };

  const act = async (task: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try { await task(); onToast(done); setError(''); }
    catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
    await refresh();
  };
  const current = goals.find((goal) => goal.id === selected);
  const paused = current?.goal_status === 'paused';
  const subgoals = current?.goal_progress?.subgoals ?? [];
  const currentStatus = current?.goal_status === 'paused' && current.goal_progress?.last_verdict === 'blocked'
    ? 'blocked' : current?.goal_status;

  return <>
    <div className="mb-3 flex items-center justify-end gap-1.5">
      <button type="button" className="btn ghost h-8" onClick={() => void refresh()} disabled={busy || !connected} aria-label={t("刷新目标")}>{busy ? <LoaderCircle size={15} className="spin" /> : <RefreshCw size={15} />}</button>
      <button type="button" className={`btn h-8 ${creating ? '' : 'primary'}`} disabled={!connected || busy} onClick={() => setCreating(true)}><Plus size={15} />{t("新建目标")}</button>
    </div>
    {error && <div className="error-note" role="alert"><span>{error}</span><button type="button" className="iconbtn" aria-label={t("关闭错误提示")} onClick={() => setError('')}><X size={15} /></button></div>}

    {creating && <form className="card form" onSubmit={(event) => void create(event)}>
      <h2>{t(`新建持续目标`)}</h2>
      <label>{t("要达成的结果")}<textarea required autoFocus value={form.goal} onChange={(event) => patchForm({ goal: event.target.value })} placeholder={t("写清楚怎样算完成，例如：让 Atlas 仓库的前端测试全部通过，并且 npm run build 成功")} /></label>
      <div className="two">
        <label>{t("名称")}<input value={form.name} onChange={(event) => patchForm({ name: event.target.value })} placeholder={t("留空则用目标开头")} /></label>
        <label>{t("多久推进一轮")}<select value={form.freq} onChange={(event) => patchForm({ freq: event.target.value as Freq })}><option value="hours">{t(`每隔几小时`)}</option><option value="daily">{t(`每天`)}</option><option value="weekly">{t(`每周`)}</option></select></label>
      </div>
      <div className="two">
        {form.freq === 'hours'
          ? <label>{t("间隔（小时）")}<input type="number" min={1} max={168} value={form.hours} onChange={(event) => patchForm({ hours: event.target.value })} /></label>
          : <label>{t("时间")}<input type="time" required value={form.time} onChange={(event) => patchForm({ time: event.target.value })} /></label>}
        {form.freq === 'weekly' && <label>{t("星期")}<select value={form.weekday} onChange={(event) => patchForm({ weekday: Number(event.target.value) })}>{WEEKDAYS.map((day, index) => <option key={day} value={index}>{t(`星期${day}`)}</option>)}</select></label>}
      </div>
      <div className="foot"><button type="button" className="btn ghost h-8" onClick={() => setCreating(false)}>{t(`取消`)}</button><button type="submit" className="btn primary h-8" disabled={busy || !form.goal.trim()}>{t(`创建目标`)}</button></div>
    </form>}

    <div className="split">
      <div className="list" role="listbox" aria-label={t("持续目标")}>
        {goals.map((goal) => {
          const value = goal.goal_status === 'paused' && goal.goal_progress?.last_verdict === 'blocked'
            ? 'blocked' : goal.goal_status;
          const status = STATUS[value ?? ''] ?? { label: value ?? t("未开始"), tone: 'text-fg-3' };
          return <button type="button" className="row" role="option" key={goal.id} aria-selected={goal.id === selected} onClick={() => setSelected(goal.id)}>
            <span className="ico brass" aria-hidden="true"><Target size={17} /></span>
            <span className="min-w-0"><p title={goal.name}>{goal.name}</p><small title={goal.goal}>{goal.goal}</small></span>
            <span className="when"><b className={status.tone}>{status.label}</b><span className="tabular-nums">{t(`已推进 ${goal.run_count ?? 0} 轮`)}</span></span>
          </button>;
        })}
        {!goals.length && <div className="empty"><Target size={22} /><b>{t(`还没有持续目标`)}</b>{t("目标会一轮轮推进，直到 Atlas 检查确认完成。比如「让测试全部通过」。")}<div className="mt-3"><button type="button" className="btn h-8" disabled={!connected} onClick={() => setCreating(true)}><Plus size={14} />{t("新建目标")}</button></div></div>}
      </div>
      {current ? <aside className="detail" aria-label={t("目标详情")}>
        <h2>{current.name}</h2>
        <div className="sub">{t(`${STATUS[currentStatus ?? '']?.label ?? '未开始'}，${describeSchedule(current)}推进一轮`)}</div>
        <dl>
          <div><dt>{t(`目标`)}</dt><dd>{editing
            ? <form onSubmit={(event) => { event.preventDefault(); const goal = editing.trim(); if (goal) void act(() => api(apiBaseUrl, `/api/goals/${encodeURIComponent(current.id)}`, { method: 'PUT', json: { goal } }), '目标已更新，会从头重新推进').then(() => setEditing('')); }}>
              <textarea autoFocus value={editing} onChange={(event) => setEditing(event.target.value)} rows={3} className="w-full rounded-lg bg-sunken px-2.5 py-2 text-[12.5px] text-fg ring-1 ring-line outline-none focus:ring-brand" />
              <div className="btns mt-2"><button type="submit" className="btn primary h-8" disabled={busy || !editing.trim()}>{t(`保存`)}</button><button type="button" className="btn ghost h-8" onClick={() => setEditing('')}>{t(`取消`)}</button></div>
            </form>
            : current.goal}</dd></div>
          {(current.goal_progress?.last_reason || (currentStatus === 'blocked' && current.goal_progress?.paused_reason)) && <div><dt>{currentStatus === 'blocked' ? t("卡住原因") : t("上次评价")}</dt><dd>{currentStatus === 'blocked' ? current.goal_progress?.paused_reason : current.goal_progress?.last_reason}</dd></div>}
          {current.goal_progress && <div><dt>{t(`推进轮数`)}</dt><dd className="tabular-nums">{current.goal_progress.turns_used ?? 0} / {current.goal_progress.max_turns ?? 20}</dd></div>}
          {current.goal_progress?.needs_plan
            ? <div><dt>{t(`当前阶段`)}</dt><dd className="text-brand tabular-nums">{t(`规划中 · 下一轮先拆解里程碑再动手（已用 ${current.goal_progress.plan_attempts ?? 0}/${current.goal_progress.max_plan_attempts ?? 2} 轮）`)}</dd></div>
            : subgoals.length > 0
              ? <div><dt>{t(`当前阶段`)}</dt><dd className="tabular-nums">{t(`执行中 · 里程碑 ${current.goal_progress?.completed_count ?? 0}/${subgoals.length} 完成`)}</dd></div>
              : current.goal_progress?.decomposition_required === false
                ? <div><dt>{t(`当前阶段`)}</dt><dd className="text-fg-3">{t(`直接执行（已关闭拆解检查）`)}</dd></div>
                : <div><dt>{t(`当前阶段`)}</dt><dd className="text-fg-3">{t(`直接执行（拆解轮次已用尽，未保存里程碑）`)}</dd></div>}
          <div><dt>{t(`下一轮`)}</dt><dd className="tabular-nums">{current.next_run_at ? `${new Date(current.next_run_at).toLocaleString()}（${relativeTime(current.next_run_at)}）` : t("未排期")}</dd></div>
        </dl>
        {subgoals.length > 0 && <>
          <h3 className="mb-1.5 mt-3.5 text-[12.5px] font-semibold text-fg-2">{t(`检查条件`)}</h3>
          <ol className="m-0 grid list-none gap-1.5 p-0 text-[12.5px]">
            {subgoals.map((item, index) => {
              const done = (current.goal_progress?.completed_subgoals ?? []).includes(index + 1);
              return <li key={`${index}:${item}`} className="flex items-start gap-2">
                {done ? <CircleCheck size={15} className="mt-0.5 shrink-0 text-ok" /> : <CircleDashed size={15} className="mt-0.5 shrink-0 text-fg-3" />}
                <span className={done ? 'text-fg-3 line-through' : 'text-fg-2'}>{item}</span>
              </li>;
            })}
          </ol>
        </>}
        {trace.length > 0 && <>
          <h3 className="mb-1.5 mt-3.5 text-[12.5px] font-semibold text-fg-2">{t(`推进记录`)}</h3>
          <ul className="m-0 grid max-h-[220px] list-none gap-1.5 overflow-auto scroll-contain p-0 text-[12px]">
            {trace.slice(0, 40).map((event) => <li key={event.event_id}>
              <b className="font-medium text-fg-2">{EVENT[event.event] ?? event.event}</b>
              <span className="tabular-nums text-fg-3"> · {relativeTime(event.timestamp)}</span>
              {eventDetail(event) && <div className="text-fg-3">{eventDetail(event)}</div>}
            </li>)}
          </ul>
        </>}
        <div className="btns">
          <button type="button" className="btn h-8" disabled={busy || paused || currentStatus === 'done' || currentStatus === 'cleared'} onClick={() => void runNow(current)}><Play size={14} />{currentStatus === 'blocked' ? t("重试") : t("立即推进一轮")}</button>
          <button type="button" className="btn ghost h-8" disabled={busy} onClick={() => void act(() => api(apiBaseUrl, `/api/goals/${encodeURIComponent(current.id)}/${paused ? 'resume' : 'pause'}`, { method: 'POST' }), paused ? '已恢复' : '已暂停，不会再自动推进')}>{paused ? <Play size={14} /> : <Pause size={14} />}{paused ? t("恢复") : t("暂停")}</button>
          {!editing && <button type="button" className="btn ghost h-8" disabled={busy} onClick={() => setEditing(current.goal)}><Pencil size={14} />{t("改目标")}</button>}
        </div>
      </aside> : <div className="rounded-2xl bg-card p-6 text-center text-[12.5px] text-fg-3 ring-1 ring-line">{t(`选择左侧一个持续目标，查看进度、检查条件和推进记录。`)}</div>}
    </div>
  </>;
}
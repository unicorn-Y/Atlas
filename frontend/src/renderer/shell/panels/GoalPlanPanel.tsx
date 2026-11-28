import { t } from '../../services/i18n';
import { useEffect, useMemo, useState } from 'react';
import { CircleCheck, CircleDashed, LoaderCircle, Pause, Play, RefreshCw, Target, X } from 'lucide-react';
import type { AgentEvent } from '../../../types/runtime';
import { api } from '../../services/api';
import { cn } from '../../ui/cn';
import { Empty } from './Empty';
import {
  completedSubgoals, goalActionState, goalBudget, goalStatusMeta, planProgressFromEvents,
  type ConversationGoalState, type GoalProgressShape, type StandingGoal,
} from './goalPlan';

function messageOf(reason: unknown): string {
  return reason instanceof Error ? reason.message : String(reason);
}

function ProgressBar({ value, label }: { value: number; label: string }) {
  return <div role="progressbar" aria-label={label} aria-valuemin={0} aria-valuemax={100} aria-valuenow={value}
    className="inspector-progress-track h-2 w-full overflow-hidden">
    <div className="inspector-progress-fill h-full" style={{ width: `${Math.max(0, Math.min(100, value))}%` }} />
  </div>;
}

function MilestoneList({ subgoals, completed }: { subgoals: string[]; completed: number[] }) {
  return <ol className="m-0 grid list-none gap-1.5 p-0">
    {subgoals.map((item, index) => {
      const done = completed.includes(index + 1);
      return <li key={`${index}:${item}`} className="flex items-start gap-2 text-[12px] leading-[1.5]">
        {done ? <CircleCheck size={14} className="mt-0.5 shrink-0 text-ok" /> : <CircleDashed size={14} className="mt-0.5 shrink-0 text-fg-3" />}
        <span className={done ? 'text-fg-3 line-through' : 'text-fg-2'}>{item}</span>
      </li>;
    })}
  </ol>;
}

function GoalProgressDetails({ progress }: { progress?: GoalProgressShape }) {
  if (!progress) return null;
  const planAttempts = typeof progress.plan_attempts === 'number' ? progress.plan_attempts : 0;
  const maxPlanAttempts = typeof progress.max_plan_attempts === 'number' ? progress.max_plan_attempts : 2;
  return <div className="grid gap-1 text-[11.5px] text-fg-3">
    {progress.needs_plan && <span>{t(`规划中 · 下一轮先拆解里程碑再动手（已用 ${planAttempts}/${maxPlanAttempts} 轮）`)}</span>}
    {!progress.needs_plan && progress.decomposition_required === false && <span>{t(`直接执行（已关闭拆解检查）`)}</span>}
    {(progress.last_reason || progress.paused_reason) && <span>{t(`上次评价：${progress.paused_reason ?? progress.last_reason}`)}</span>}
    {(progress.subgoals?.length ?? 0) > 0 && <span>{t(`里程碑 ${progress.completed_count ?? completedSubgoals(progress).length}/${progress.subgoals!.length} 完成`)}</span>}
  </div>;
}

/** Plan Mode steps plus the conversation goal and standing goals, with real pause/resume routes. */
export default function GoalPlanPanel({ apiBaseUrl, connected, conversationId, events, onToast, refreshKey = '' }: {
  apiBaseUrl: string;
  connected: boolean;
  conversationId: string;
  events: AgentEvent[];
  onToast: (text: string) => void;
  refreshKey?: string;
}) {
  const [conversationGoal, setConversationGoal] = useState<ConversationGoalState | null>(null);
  const [goals, setGoals] = useState<StandingGoal[] | null>(null);
  const [error, setError] = useState('');
  const [actionError, setActionError] = useState('');
  const [busyId, setBusyId] = useState('');
  const [reload, setReload] = useState(0);
  const plan = useMemo(() => planProgressFromEvents(events), [events]);

  useEffect(() => {
    if (!connected) { setConversationGoal(null); setGoals([]); setError(''); return; }
    let stale = false;
    setError('');
    void Promise.allSettled([
      api<{ goal: ConversationGoalState | null }>(apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/goal`),
      api<{ goals: StandingGoal[] }>(apiBaseUrl, '/api/goals'),
    ]).then(([goalResult, listResult]) => {
      if (stale) return;
      const failures: string[] = [];
      if (goalResult.status === 'fulfilled') setConversationGoal(goalResult.value.goal ?? null);
      else { setConversationGoal(null); failures.push(t(`会话目标读取失败：${messageOf(goalResult.reason)}`)); }
      if (listResult.status === 'fulfilled') setGoals(Array.isArray(listResult.value.goals) ? listResult.value.goals : []);
      else { setGoals([]); failures.push(t(`持续目标读取失败：${messageOf(listResult.reason)}`)); }
      setError(failures.join('；'));
    });
    return () => { stale = true; };
  }, [apiBaseUrl, connected, conversationId, refreshKey, reload]);

  const act = async (key: string, task: () => Promise<unknown>, done: string) => {
    if (busyId) return;
    setBusyId(key);
    setActionError('');
    try { await task(); onToast(done); setReload((value) => value + 1); }
    catch (reason) { setActionError(messageOf(reason)); }
    finally { setBusyId(''); }
  };

  const conversationAction = goalActionState({ connected, hasGoal: conversationGoal !== null, status: conversationGoal?.status, busy: busyId === 'conversation' });
  const toggleConversation = () => {
    const action = conversationAction.action;
    if (!action || conversationAction.disabled) return;
    void act('conversation', () => api(apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/goal`, {
      method: 'POST', json: { command: action },
    }), action === 'pause' ? '会话目标已暂停' : '会话目标已继续');
  };

  const conversationBudget = goalBudget({ turns_used: conversationGoal?.turns_used, max_turns: conversationGoal?.max_turns });
  const conversationMeta = goalStatusMeta(conversationGoal?.status);

  return <div className="inspector-panel grid gap-4" data-inspector-goal-plan>
    <section className="grid gap-2" aria-label={t("计划模式步骤")}>
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="inspector-panel-title m-0">{t(`计划模式`)}</h3>
        <span className="inspector-meta">{plan.source === 'plan' ? t("来自运行计划") : plan.source === 'todos' ? t("来自待办清单") : t("暂无计划")}</span>
        <span className="inspector-meta ml-auto tabular-nums">{t(`${plan.completed}/${plan.total} 步完成`)}</span>
      </div>
      {plan.total > 0 ? <>
        <ProgressBar value={plan.percent} label={t(`计划完成 ${plan.percent}%`)} />
        <ol className="m-0 grid list-none gap-1.5 p-0">
          {plan.steps.map((step) => <li key={step.id} className="flex items-start gap-2 text-[12px] leading-[1.5]"
            data-plan-state={step.state}>
            {step.state === 'done' ? <CircleCheck size={14} className="mt-0.5 shrink-0 text-ok" />
              : step.state === 'running' ? <LoaderCircle size={14} className="spin mt-0.5 shrink-0 text-brand" />
                : step.state === 'failed' ? <X size={14} className="mt-0.5 shrink-0 text-danger" />
                  : <CircleDashed size={14} className="mt-0.5 shrink-0 text-fg-3" />}
            <span className={step.state === 'done' ? 'text-fg-3 line-through' : 'text-fg-2'}>{step.title}</span>
          </li>)}
        </ol>
      </> : <p className="m-0 text-[12px] text-fg-3">{t(`当前运行还没有 Plan Mode 步骤；规划时或发布待办后会出现在这里。`)}</p>}
    </section>

    <section className="grid gap-2" aria-label={t("当前会话目标")}>
      <div className="flex flex-wrap items-center gap-2">
        <Target size={14} className="shrink-0 text-brand" />
        <h3 className="inspector-panel-title m-0">{t(`会话目标`)}</h3>
        {conversationGoal && <span className="rounded-full bg-sunken px-2 py-0.5 text-[11px]" style={{ color: conversationMeta.cssVar }}>{conversationMeta.label}</span>}
      </div>
      {conversationGoal ? <>
        <p className="m-0 whitespace-pre-wrap break-words text-[12.5px] leading-[1.6] text-fg-2">{conversationGoal.text}</p>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11.5px] text-fg-3">
          <span className="tabular-nums">{t(`第 ${conversationBudget.used} / ${conversationBudget.max} 轮`)}</span>
          <span className="tabular-nums">{t(`剩余 ${conversationBudget.remaining} 轮`)}</span>
        </div>
        <ProgressBar value={conversationBudget.percent} label={t(`目标轮次预算已用 ${conversationBudget.percent}%`)} />
        {(conversationGoal.subgoals?.length ?? 0) > 0 && <MilestoneList subgoals={conversationGoal.subgoals!} completed={conversationGoal.completed_subgoals ?? []} />}
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" disabled={conversationAction.disabled} title={conversationAction.reason}
            onClick={toggleConversation}
            className="inline-flex h-7 items-center gap-1 rounded-lg bg-sunken px-2.5 text-[12px] text-fg-2 hover:bg-hover disabled:cursor-not-allowed disabled:opacity-50">
            {busyId === 'conversation' ? <LoaderCircle size={12} className="spin" /> : conversationAction.action === 'resume' ? <Play size={12} /> : <Pause size={12} />}
            {conversationAction.label}
          </button>
          {conversationAction.disabled && conversationAction.reason && <span className="text-[11px] text-fg-3">{conversationAction.reason}</span>}
        </div>
      </> : <p className="m-0 text-[12px] text-fg-3">{t(`这个会话还没有持续目标。在输入框发送 /goal 可以设置目标与轮次预算。`)}</p>}
    </section>

    <section className="grid gap-2" aria-label={t("持续目标")}>
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="inspector-panel-title m-0">{t(`持续目标`)}</h3>
        <span className="inspector-meta">{goals === null ? t("读取中") : t(`${goals.length} 个`)}</span>
        <button type="button" aria-label={t("刷新目标")} title={t("刷新目标")} disabled={!connected || Boolean(busyId)}
          onClick={() => setReload((value) => value + 1)}
          className="ml-auto grid size-7 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-50">
          {busyId ? <LoaderCircle size={13} className="spin" /> : <RefreshCw size={13} />}
        </button>
      </div>
      {!connected ? <p className="m-0 text-[12px] text-fg-3">{t(`后端未连接，无法读取或暂停持续目标。`)}</p>
        : goals === null ? <p role="status" className="m-0 text-[12px] text-fg-3">{t(`正在读取持续目标…`)}</p>
          : goals.length === 0 ? <Empty title={t("还没有持续目标")} body={t("在「计划任务」里创建的目标会一轮轮推进，直到 Atlas 检查确认完成。")} />
            : <div className="grid gap-2">{goals.map((goal) => {
              const budget = goalBudget(goal.goal_progress);
              const meta = goalStatusMeta(goal.goal_status, goal.goal_progress?.last_verdict);
              const action = goalActionState({ connected, hasGoal: true, status: goal.goal_status, busy: busyId === goal.id });
              return <article key={goal.id} className="grid gap-1.5 rounded-xl card-surface p-2.5" data-standing-goal={goal.id}>
                <div className="flex flex-wrap items-center gap-2">
                  <b className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-fg" title={goal.name}>{goal.name}</b>
                  <span className="rounded-full bg-sunken px-2 py-0.5 text-[11px]" style={{ color: meta.cssVar }}>{meta.label}</span>
                </div>
                <p className="m-0 whitespace-pre-wrap break-words text-[11.5px] leading-[1.55] text-fg-3">{goal.goal}</p>
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11.5px] text-fg-3">
                  <span className="tabular-nums">{t(`第 ${budget.used} / ${budget.max} 轮`)}</span>
                  <span className="tabular-nums">{t(`剩余 ${budget.remaining} 轮`)}</span>
                  {typeof goal.run_count === 'number' && <span>{t(`已推进 ${goal.run_count} 轮`)}</span>}
                </div>
                <ProgressBar value={budget.percent} label={t(`${goal.name} 轮次预算已用 ${budget.percent}%`)} />
                <GoalProgressDetails progress={goal.goal_progress} />
                <div className="flex flex-wrap items-center gap-2">
                  <button type="button" disabled={action.disabled} title={action.reason}
                    onClick={() => {
                      if (!action.action || action.disabled) return;
                      void act(goal.id, () => api(apiBaseUrl, `/api/goals/${encodeURIComponent(goal.id)}/${action.action}`, { method: 'POST' }),
                        action.action === 'pause' ? `已暂停「${goal.name}」` : `已继续「${goal.name}」`);
                    }}
                    className={cn('inline-flex h-7 items-center gap-1 rounded-lg px-2.5 text-[12px] disabled:cursor-not-allowed disabled:opacity-50', action.action === 'resume' ? 'bg-ok-soft text-ok' : 'bg-sunken text-fg-2 hover:bg-hover')}>
                    {busyId === goal.id ? <LoaderCircle size={12} className="spin" /> : action.action === 'resume' ? <Play size={12} /> : <Pause size={12} />}
                    {action.label}
                  </button>
                  {action.disabled && action.reason && <span className="text-[11px] text-fg-3">{action.reason}</span>}
                </div>
              </article>;
            })}</div>}
    </section>

    {error && <div role="alert" className="inspector-error flex items-center gap-2 px-2.5 py-1.5 text-[11.5px]">
      <span className="min-w-0 flex-1">{error}</span>
      <button type="button" onClick={() => setReload((value) => value + 1)} className="shrink-0 underline underline-offset-2">{t(`重试`)}</button>
    </div>}
    {actionError && <div role="alert" className="inspector-error flex items-center gap-2 px-2.5 py-1.5 text-[11.5px]">
      <span className="min-w-0 flex-1">{actionError}</span>
      <button type="button" aria-label={t("关闭目标操作错误")} onClick={() => setActionError('')} className="shrink-0 text-fg-3 hover:text-fg"><X size={12} /></button>
    </div>}
  </div>;
}
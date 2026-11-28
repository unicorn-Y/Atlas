import { localizeTable, t } from '../services/i18n';
import * as Popover from '@radix-ui/react-popover';
import { useEffect, useMemo, useRef, useState } from 'react';
import { Check, ChevronDown, CircleDashed, Clock3, Coins, Gauge, LoaderCircle, Pause, Square, X } from 'lucide-react';
import type { AgentEvent, AgentRun } from '../../types/runtime';
import { cn } from '../ui/cn';
import { duration, type TimelineItem } from './timeline';
import { TimelineProjection } from './timelineProjection';
import { clock, formatTokens, latestTodos, usageSummary } from './runInsights';

type StepState = 'pending' | 'running' | 'done' | 'failed' | 'cancelled';
interface ProgressStep { id: string; text: string; detail?: string; state: StepState; time?: string }

const TERMINAL = new Set(['completed', 'failed', 'cancelled']);

/** Prefer the Agent's own todo list, then an approved plan, then the tool steps it actually took. */
function progressSteps(events: AgentEvent[], timelineItems: TimelineItem[]): { steps: ProgressStep[]; source: 'todos' | 'plan' | 'tools' } {
  const todos = latestTodos(events);
  if (todos?.todos.length) return {
    source: 'todos',
    steps: todos.todos.map((item) => ({ id: item.id, text: item.text,
      state: item.status === 'completed' ? 'done' : item.status === 'in_progress' ? 'running' : item.status === 'cancelled' ? 'cancelled' : 'pending' })),
  };
  const plan = [...events].reverse().find((event) => event.type === 'run.plan.updated')?.data;
  const subtasks = plan && typeof plan.plan === 'object' && plan.plan ? (plan.plan as { subtasks?: unknown }).subtasks : plan?.subtasks;
  if (Array.isArray(subtasks) && subtasks.length) return {
    source: 'plan',
    steps: subtasks.map((raw, index) => {
      const step = (raw ?? {}) as { id?: string; title?: string; status?: string };
      return { id: String(step.id ?? index), text: String(step.title ?? step.id ?? t(`步骤 ${index + 1}`)),
        state: step.status === 'completed' ? 'done' : step.status === 'running' || step.status === 'in_progress' ? 'running' : step.status === 'failed' ? 'failed' : 'pending' };
    }),
  };
  const steps = timelineItems.flatMap((item) => item.kind === 'steps' ? item.steps : []);
  return {
    source: 'tools',
    steps: steps.map((step) => ({ id: step.id, text: step.verb, detail: step.target, state: step.state === 'running' ? 'running' : step.state,
      time: step.state === 'running' ? undefined : duration(step.startedAt, step.endedAt) })),
  };
}

type IndicatorStyle = 'static' | 'spin' | 'subtle';

function StatusDot({ state, indicatorStyle }: { state: string; indicatorStyle: IndicatorStyle }) {
  if (state === 'completed') return <span aria-hidden className="grid size-[16px] shrink-0 place-items-center rounded-full bg-ok text-[var(--on-primary)]"><Check size={10} strokeWidth={3} /></span>;
  if (state === 'failed') return <span aria-hidden className="grid size-[16px] shrink-0 place-items-center rounded-full bg-danger text-[var(--on-primary)]"><X size={10} strokeWidth={3} /></span>;
  if (state === 'cancelled') return <span aria-hidden className="grid size-[16px] shrink-0 place-items-center rounded-full bg-fg-3 text-[var(--on-primary)]"><Square size={7} fill="currentColor" /></span>;
  return <span aria-hidden className={cn('size-[7px] shrink-0 rounded-full bg-brand', indicatorStyle === 'subtle' && 'animate-pulse')} />;
}

function StepIcon({ state, live, indicatorStyle }: { state: StepState; live: boolean; indicatorStyle: IndicatorStyle }) {
  if (state === 'done') return <Check size={13} className="text-ok" strokeWidth={2.6} />;
  if (state === 'failed') return <X size={13} className="text-danger" strokeWidth={2.6} />;
  if (state === 'cancelled') return <X size={13} className="text-fg-3" />;
  if (state === 'running') return live && indicatorStyle === 'spin'
    ? <LoaderCircle size={13} className="animate-spin text-brand" />
    : <i className={cn('size-[7px] rounded-full bg-brand', live && indicatorStyle === 'subtle' && 'animate-pulse')} />;
  return <CircleDashed size={13} className="text-fg-3" />;
}

const RUN_TEXT: Record<string, string> = localizeTable({ completed: '已完成', failed: '没有完成', cancelled: '已停止', paused: '已暂停', waiting: '等你确认', planning: '正在规划' });

/** Floating pill at the top-right of the conversation: where the task is now; click for every step. */
export default function ProgressCapsule({ run, events, onShowAll, indicatorStyle = 'spin' }: { run: AgentRun; events: AgentEvent[]; onShowAll: () => void; indicatorStyle?: IndicatorStyle }) {
  const live = !TERMINAL.has(run.status);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!live) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [live]);

  const projectionRef = useRef<{ runId: string; projection: TimelineProjection } | null>(null);
  const timelineItems = useMemo(() => {
    if (projectionRef.current?.runId !== run.id) projectionRef.current = { runId: run.id, projection: new TimelineProjection() };
    return projectionRef.current.projection.project(events);
  }, [events, run.id]);
  const { steps, source } = useMemo(() => progressSteps(events, timelineItems), [events, timelineItems]);
  const usage = useMemo(() => usageSummary(events), [events]);
  const endedAt = useMemo(() => [...events].reverse().find((event) => event.type === 'run.completed' || event.type === 'run.failed' || event.type === 'run.cancelled')?.timestamp, [events]);
  const startedAt = events.find((event) => event.type === 'run.started')?.timestamp ?? run.startedAt;
  const elapsed = clock(startedAt, live ? now : endedAt ?? run.updatedAt);

  const planned = source !== 'tools';
  const countable = steps.filter((step) => step.state !== 'cancelled');
  const done = countable.filter((step) => step.state === 'done').length;
  const current = steps.find((step) => step.state === 'running') ?? (planned ? steps.find((step) => step.state === 'pending') : undefined);
  const ratio = planned && countable.length ? done / countable.length : null;
  const headline = live && run.status === 'running'
    ? current ? `${current.text}${current.detail ? ` ${current.detail}` : ''}` : '正在思考'
    : RUN_TEXT[run.status] ?? '正在处理';
  const shownSteps = planned ? steps : steps.slice(-30);

  return <Popover.Root>
    <Popover.Trigger asChild>
      <button type="button" aria-label={t("任务进展")} title={headline}
        className="pressable group no-drag flex size-8 shrink-0 items-center justify-center gap-2 rounded-full bg-raised @min-[560px]:w-auto @min-[560px]:max-w-[min(260px,36cqw)] @min-[560px]:pr-2.5 @min-[560px]:pl-1.5 text-[12.5px] text-fg-2 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge),0_1px_2px_rgba(0,0,0,.05)] transition-shadow duration-150 ease-[var(--ease-out)] hover:text-fg data-[state=open]:text-fg">
        <StatusDot state={run.status} indicatorStyle={indicatorStyle} />
        {run.status === 'paused' && <Pause size={12} className="hidden shrink-0 text-fg-3 @min-[560px]:block" />}
        <span className={cn('hidden min-w-0 truncate @min-[560px]:block', live && run.status === 'running' && 'text-fg')}>{headline}</span>
        {planned && countable.length > 0 && <span className="hidden shrink-0 tabular-nums text-fg-2 @min-[560px]:block">{done}/{countable.length}</span>}
        <span className="hidden h-3 w-px shrink-0 bg-line-strong @min-[560px]:block" />
        <span className="hidden shrink-0 tabular-nums text-fg-2 @min-[560px]:block">{elapsed}</span>
        <ChevronDown size={12} className="hidden shrink-0 text-fg-3 @min-[560px]:block transition-transform duration-150 ease-[var(--ease-out)] group-data-[state=open]:rotate-180" />
      </button>
    </Popover.Trigger>
    <Popover.Portal>
      <Popover.Content side="bottom" align="end" sideOffset={8} collisionPadding={12}
        className="pop anim-pop scroll-contain z-[60] w-[360px] origin-[var(--radix-popover-content-transform-origin)] overflow-hidden rounded-2xl outline-none">
        <div className="px-4 pt-3.5 pb-3">
          <div className="flex items-center gap-2">
            <StatusDot state={run.status} indicatorStyle={indicatorStyle} />
            <b className="text-[14px] font-semibold text-heading">{t(`任务进展`)}</b>
            <span className="text-[12px] text-fg-2">{live ? (RUN_TEXT[run.status] ?? t("进行中")) : RUN_TEXT[run.status]}</span>
            <span className="flex-1" />
            {planned && countable.length > 0 && <span className="text-[12px] tabular-nums text-fg-2">{done} / {countable.length}</span>}
          </div>
          {ratio !== null && <span className="mt-2.5 block h-1 overflow-hidden rounded-full bg-sunken">
            <i className={cn('block h-full origin-left rounded-full transition-transform duration-300 ease-[var(--ease-out)]', run.status === 'completed' ? 'bg-ok' : 'bg-brand')} style={{ transform: `scaleX(${ratio})` }} />
          </span>}
          <div className="mt-2.5 flex flex-wrap gap-x-3.5 gap-y-1 text-[11.5px] text-fg-2">
            <span className="inline-flex items-center gap-1"><Clock3 size={11} />{t("用时")} <b className="font-medium tabular-nums text-fg-2">{elapsed}</b></span>
            {usage && <span className="inline-flex items-center gap-1"><Coins size={11} /><b className="font-medium tabular-nums text-fg-2">{formatTokens(usage.input + usage.output)}</b> tokens · {usage.requests} {t("次调用")}</span>}
            {usage?.context && <span className={cn('inline-flex items-center gap-1', usage.context.percent >= 80 && 'text-danger')}><Gauge size={11} />{t("上下文")} <b className="font-medium tabular-nums">{usage.context.percent}%</b></span>}
          </div>
        </div>
        <div className="border-t border-line">
          {shownSteps.length === 0
            ? <p className="m-0 px-4 py-4 text-[12.5px] text-fg-2">{live ? t("Atlas 还在想，第一步马上开始…") : t("这次没有用到工具。")}</p>
            : <ol className="scroll-contain m-0 max-h-[46vh] list-none overflow-y-auto px-2 py-2">
              {!planned && steps.length > shownSteps.length && <li className="px-2 pb-1 text-[11.5px] tabular-nums text-fg-2">{t(`前面还有 ${steps.length - shownSteps.length} 步`)}</li>}
              {shownSteps.map((step) => <li key={step.id}
                className={cn('flex items-start gap-2.5 rounded-lg px-2 py-[5px]', step.state === 'running' && 'bg-brand-soft ring-1 ring-brand/20')}>
                <span className="mt-[3px] grid size-[13px] shrink-0 place-items-center"><StepIcon state={step.state} live={live} indicatorStyle={indicatorStyle} /></span>
                <span className="min-w-0 flex-1 text-[12.5px] leading-[1.55]">
                  <span className={cn(step.state === 'done' || step.state === 'cancelled' || step.state === 'pending' ? 'text-fg-2' : step.state === 'failed' ? 'text-danger' : 'font-medium text-fg',
                    step.state === 'cancelled' && 'line-through')}>{step.text}</span>
                  {step.detail && <code className="ml-1.5 rounded-[4px] bg-code px-1 font-mono text-[11px] [overflow-wrap:anywhere] text-fg-2">{step.detail}</code>}
                </span>
                {step.time && <span className="mt-[2px] shrink-0 text-[11px] tabular-nums text-fg-2">{step.time}</span>}
              </li>)}
            </ol>}
        </div>
        <div className="flex items-center border-t border-line px-4 py-2 text-[12px]">
          <span className="text-fg-2">{source === 'todos' ? t("按 Atlas 的待办清单") : source === 'plan' ? t("按批准的计划") : t("按实际执行的步骤")}</span>
          <span className="flex-1" />
          <Popover.Close asChild><button type="button" onClick={onShowAll} className="pressable rounded-md px-1.5 py-0.5 text-fg-2 hover:text-fg">{t(`在任务面板查看 →`)}</button></Popover.Close>
        </div>
      </Popover.Content>
    </Popover.Portal>
  </Popover.Root>;
}

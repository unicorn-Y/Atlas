import { t } from '../../services/i18n';
import type { AgentEvent } from '../../../types/runtime';

/* Plan Mode progress ------------------------------------------------- */

export type PlanStepState = 'pending' | 'running' | 'done' | 'failed' | 'cancelled';

export interface PlanStep {
  id: string;
  title: string;
  state: PlanStepState;
}

export interface PlanProgress {
  steps: PlanStep[];
  source: 'plan' | 'todos' | 'none';
  completed: number;
  total: number;
  percent: number;
}

const PLAN_STATE: Record<string, PlanStepState> = {
  completed: 'done', complete: 'done', done: 'done', success: 'done',
  running: 'running', in_progress: 'running', active: 'running',
  failed: 'failed', error: 'failed',
  cancelled: 'cancelled', canceled: 'cancelled',
  pending: 'pending', queued: 'pending', todo: 'pending',
};

function asRecord(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
}

function stepState(value: unknown): PlanStepState {
  return PLAN_STATE[String(value ?? '').toLowerCase()] ?? 'pending';
}

function parsePlanItems(value: unknown): PlanStep[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item, index): PlanStep[] => {
    if (typeof item === 'string') return [{ id: String(index), title: item, state: 'pending' }];
    const record = asRecord(item);
    if (!record) return [];
    const title = typeof record.title === 'string' ? record.title
      : typeof record.description === 'string' ? record.description
        : typeof record.text === 'string' ? record.text
          : typeof record.content === 'string' ? record.content : '';
    if (!title.trim()) return [];
    return [{ id: String(record.id ?? index), title, state: stepState(record.status ?? record.state) }];
  });
}

/** The plan snapshot lives under `data.plan`; older/todo frames place the list directly in `data`. */
function planStepsOf(data: Record<string, unknown>): PlanStep[] | undefined {
  // The kernel emits a plan snapshot whose payload nests the plan one level
  // deeper ({"plan": {"plan": {"subtasks": ...}}}); the older callback emits
  // the plan directly. Accept both, like the progress capsule does.
  const outer = asRecord(data.plan) ?? data;
  const plan = asRecord(outer.plan) ?? outer;
  const steps = plan.subtasks ?? plan.steps;
  return Array.isArray(steps) ? parsePlanItems(steps) : undefined;
}

/** Latest Plan Mode steps, falling back to the Agent's todo list (the same order the capsule uses). */
export function planProgressFromEvents(events: readonly AgentEvent[]): PlanProgress {
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index];
    if (event.type !== 'run.plan.updated' && event.type !== 'run.plan.proposed') continue;
    const steps = planStepsOf(event.data);
    if (!steps) continue;
    if (steps.length) return progressOf(steps, 'plan');
    break;
  }
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index];
    if (event.type !== 'run.todos' || !Array.isArray(event.data.todos)) continue;
    const todos = parsePlanItems(event.data.todos);
    if (todos.length) return progressOf(todos, 'todos');
    break;
  }
  return { steps: [], source: 'none', completed: 0, total: 0, percent: 0 };
}

function progressOf(steps: PlanStep[], source: 'plan' | 'todos'): PlanProgress {
  const completed = steps.filter((step) => step.state === 'done').length;
  return {
    steps, source, completed, total: steps.length,
    percent: steps.length ? Math.round(completed / steps.length * 100) : 0,
  };
}

/* Goal budget and controls ------------------------------------------- */

export interface GoalProgressShape {
  turns_used?: number;
  max_turns?: number;
  subgoals?: string[];
  completed_subgoals?: number[];
  completed_count?: number;
  needs_plan?: boolean;
  decomposition_required?: boolean;
  plan_attempts?: number;
  max_plan_attempts?: number;
  last_verdict?: string | null;
  last_reason?: string | null;
  paused_reason?: string | null;
}

export interface ConversationGoalState {
  text: string;
  status: string;
  turns_used?: number;
  max_turns?: number;
  subgoals?: string[];
  completed_subgoals?: number[];
  goal_id?: string;
  revision?: number;
}

export interface StandingGoal {
  id: string;
  name: string;
  goal: string;
  goal_status?: string;
  goal_progress?: GoalProgressShape;
  next_run_at?: string | null;
  run_count?: number;
}

export interface GoalBudget {
  used: number;
  max: number;
  remaining: number;
  percent: number;
  overBudget: boolean;
}

const numberOr = (value: unknown, fallback: number): number =>
  typeof value === 'number' && Number.isFinite(value) ? Math.max(0, Math.floor(value)) : fallback;

/** Turn budget of a goal; an absent/zero max falls back to the engine's 20-turn default. */
export function goalBudget(progress?: GoalProgressShape | null, fallbackMax = 20): GoalBudget {
  const used = numberOr(progress?.turns_used, 0);
  const configured = numberOr(progress?.max_turns, fallbackMax);
  const max = configured > 0 ? configured : fallbackMax;
  return {
    used,
    max,
    remaining: Math.max(0, max - used),
    percent: max > 0 ? Math.min(100, Math.round(used / max * 100)) : 0,
    overBudget: used >= max,
  };
}

export type GoalAction = 'pause' | 'resume';

export interface GoalActionState {
  action: GoalAction | null;
  disabled: boolean;
  label: string;
  reason?: string;
}

export interface GoalActionInput {
  connected: boolean;
  hasGoal: boolean;
  status?: string | null;
  busy?: boolean;
}

/** The button state is data-driven; when it cannot act it carries the reason instead of guessing. */
export function goalActionState({ connected, hasGoal, status, busy = false }: GoalActionInput): GoalActionState {
  if (!connected) return { action: null, disabled: true, label: t("暂停"), reason: '后端未连接，无法暂停或继续目标。' };
  if (!hasGoal) return { action: null, disabled: true, label: t("暂停"), reason: '当前没有可以暂停的目标。' };
  if (busy) return { action: null, disabled: true, label: t("处理中"), reason: '正在处理上一个操作。' };
  switch (status) {
    case 'active': return { action: 'pause', disabled: false, label: t("暂停") };
    case 'paused': return { action: 'resume', disabled: false, label: t("继续") };
    case 'done': return { action: null, disabled: true, label: t("暂停"), reason: '目标已达成，不能再暂停或继续。' };
    case 'cleared': return { action: null, disabled: true, label: t("暂停"), reason: '目标已清除，不能再暂停或继续。' };
    default: return { action: null, disabled: true, label: t("暂停"), reason: '目标状态未知，暂不能操作。' };
  }
}

export interface GoalStatusMeta { label: string; cssVar: string; blocked: boolean }

/** `blocked` is a derived presentation of paused + a blocked verdict, matching the Goals page. */
export function goalStatusMeta(status?: string | null, verdict?: string | null): GoalStatusMeta {
  if (status === 'paused' && verdict === 'blocked') return { label: t("卡住了"), cssVar: 'var(--danger)', blocked: true };
  switch (status) {
    case 'active': return { label: t("进行中"), cssVar: 'var(--brand)', blocked: false };
    case 'paused': return { label: t("已暂停"), cssVar: 'var(--fg-3)', blocked: false };
    case 'done': return { label: t("已达成"), cssVar: 'var(--ok)', blocked: false };
    case 'cleared': return { label: t("已清除"), cssVar: 'var(--fg-3)', blocked: false };
    default: return { label: t("未开始"), cssVar: 'var(--fg-3)', blocked: false };
  }
}

/** Completed milestone indices are 1-based, as the backend stores them. */
export function completedSubgoals(progress?: GoalProgressShape | null): number[] {
  return Array.isArray(progress?.completed_subgoals)
    ? progress!.completed_subgoals!.filter((value): value is number => typeof value === 'number' && Number.isInteger(value) && value > 0)
    : [];
}

import { describe, expect, it } from 'vitest';
import type { AgentEvent } from '../../../types/runtime';
import {
  completedSubgoals, goalActionState, goalBudget, goalStatusMeta, planProgressFromEvents,
} from './goalPlan';

let sequence = 0;
function event(type: AgentEvent['type'], data: Record<string, unknown>): AgentEvent {
  sequence += 1;
  return { id: `e${sequence}`, runId: 'r', sequence, type, timestamp: '2026-11-21T10:00:00.000Z', data };
}

describe('Plan Mode progress', () => {
  it('reads the latest plan snapshot and its step states', () => {
    const progress = planProgressFromEvents([
      event('run.plan.updated', { plan: { subtasks: [{ id: '1', title: '旧计划', status: 'pending' }] } }),
      event('run.plan.updated', { plan: { subtasks: [
        { id: 'a', title: '改接口', status: 'completed' },
        { id: 'b', title: '跑测试', status: 'in_progress' },
        { id: 'c', title: '写文档', status: 'pending' },
      ] } }),
    ]);
    expect(progress.source).toBe('plan');
    expect(progress.steps.map((step) => [step.title, step.state])).toEqual([
      ['改接口', 'done'], ['跑测试', 'running'], ['写文档', 'pending'],
    ]);
    expect(progress).toMatchObject({ completed: 1, total: 3, percent: 33 });
  });

  it('reads the kernel snapshot that nests the plan one level deeper', () => {
    const progress = planProgressFromEvents([
      event('run.plan.updated', { plan: { plan: { subtasks: [{ title: '嵌套步骤', status: 'completed' }] }, mode: 'plan' } }),
    ]);
    expect(progress.steps.map((step) => step.title)).toEqual(['嵌套步骤']);
    expect(progress.completed).toBe(1);
  });

  it('falls back to run.todos and accepts string steps', () => {
    const progress = planProgressFromEvents([
      event('run.todos', { todos: [
        { id: '1', text: '检查入口', status: 'completed' },
        { id: '2', text: '修复入口', status: 'pending' },
      ] }),
    ]);
    expect(progress.source).toBe('todos');
    expect(progress.steps.map((step) => step.title)).toEqual(['检查入口', '修复入口']);
    expect(progress.percent).toBe(50);

    const strings = planProgressFromEvents([event('run.plan.proposed', { plan: { steps: ['先读代码', '再改代码'] } })]);
    expect(strings.steps.map((step) => step.state)).toEqual(['pending', 'pending']);
  });

  it('reports no plan without inventing steps', () => {
    expect(planProgressFromEvents([])).toEqual({ steps: [], source: 'none', completed: 0, total: 0, percent: 0 });
    expect(planProgressFromEvents([event('run.plan.updated', { plan: { subtasks: [] } })])).toMatchObject({ source: 'none', total: 0 });
  });

  it('does not resurrect steps after an explicit empty snapshot', () => {
    expect(planProgressFromEvents([
      event('run.plan.updated', { plan: { subtasks: ['旧计划'] } }),
      event('run.todos', { todos: ['旧待办'] }),
      event('run.plan.updated', { plan: { subtasks: [] } }),
      event('run.todos', { todos: [] }),
    ])).toMatchObject({ source: 'none', total: 0 });
  });
});

describe('Goal budget and actions', () => {
  it('derives used / max / remaining / percent from goal_progress', () => {
    expect(goalBudget({ turns_used: 3, max_turns: 20 })).toEqual({
      used: 3, max: 20, remaining: 17, percent: 15, overBudget: false,
    });
    expect(goalBudget({ turns_used: 25, max_turns: 20 })).toEqual({
      used: 25, max: 20, remaining: 0, percent: 100, overBudget: true,
    });
    // A missing/zero max keeps the engine's default of 20 turns.
    expect(goalBudget({ turns_used: 1, max_turns: 0 }).max).toBe(20);
    expect(goalBudget(null).max).toBe(20);
  });

  it('maps goal status and the blocked derivative', () => {
    expect(goalStatusMeta('active')).toMatchObject({ label: '进行中', blocked: false });
    expect(goalStatusMeta('paused')).toMatchObject({ label: '已暂停', blocked: false });
    expect(goalStatusMeta('paused', 'blocked')).toMatchObject({ label: '卡住了', blocked: true, cssVar: 'var(--danger)' });
    expect(goalStatusMeta(undefined).label).toBe('未开始');
  });

  it('carries a disabled reason whenever the action cannot run', () => {
    expect(goalActionState({ connected: false, hasGoal: true, status: 'active' })).toMatchObject({
      action: null, disabled: true, reason: '后端未连接，无法暂停或继续目标。',
    });
    expect(goalActionState({ connected: true, hasGoal: false, status: 'active' })).toMatchObject({
      action: null, disabled: true, reason: '当前没有可以暂停的目标。',
    });
    expect(goalActionState({ connected: true, hasGoal: true, status: 'active', busy: true })).toMatchObject({
      action: null, disabled: true, reason: '正在处理上一个操作。',
    });
    expect(goalActionState({ connected: true, hasGoal: true, status: 'active' })).toMatchObject({ action: 'pause', disabled: false, label: '暂停' });
    expect(goalActionState({ connected: true, hasGoal: true, status: 'paused' })).toMatchObject({ action: 'resume', disabled: false, label: '继续' });
    expect(goalActionState({ connected: true, hasGoal: true, status: 'done' })).toMatchObject({ action: null, disabled: true });
    expect(goalActionState({ connected: true, hasGoal: true, status: 'cleared' }).reason).toContain('已清除');
    expect(goalActionState({ connected: true, hasGoal: true, status: 'mystery' }).reason).toContain('未知');
  });

  it('keeps only valid 1-based completed milestone indices', () => {
    expect(completedSubgoals({ completed_subgoals: [1, 2, 0, -1, 3.5] })).toEqual([1, 2]);
    expect(completedSubgoals(null)).toEqual([]);
  });
});

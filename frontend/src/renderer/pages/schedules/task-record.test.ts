import { describe, expect, it } from 'vitest';
import type { AtlasScheduleRecord } from './task-record.ts';
import {
  isAgentTurn, isSchedulableTrigger, recordTimeZone, taskLastRunAt, taskName, taskNextRunAt,
  taskPrompt, taskStatus, triggerFrequencyKind,
} from './task-record.ts';
import { projectScheduledTurn, scheduleTasksForConversation } from './schedule-turn.ts';
import { selectSessionScheduleFacts, sameSessionScheduleFacts } from './session-schedule-state.ts';

const NOW = Date.UTC(2026, 0, 1, 0, 0, 0);

function record(overrides: Partial<AtlasScheduleRecord> = {}): AtlasScheduleRecord {
  return {
    id: 'task-1',
    name: '测试任务',
    enabled: true,
    trigger: { kind: 'cron', cron_expr: '0 9 * * *', tz: 'UTC' },
    payload: { kind: 'agent_turn', message: '第一行\n第二行' },
    ...overrides,
  };
}

describe('task-record projections', () => {
  it('falls back to the id when the name is empty', () => {
    expect(taskName({ name: '  ', id: 'abc' })).toBe('abc');
    expect(taskName({ name: '早报', id: 'abc' })).toBe('早报');
  });

  it('reads the prompt and its first line', () => {
    expect(taskPrompt(record())).toBe('第一行\n第二行');
  });

  it('prefers the API next_run_at projection over the state copy', () => {
    expect(taskNextRunAt({ next_run_at: '2026-01-02T00:00:00Z', state: { next_run_at: '2026-01-01T00:00:00Z' } }))
      .toBe('2026-01-02T00:00:00Z');
    expect(taskNextRunAt({ next_run_at: '', state: { next_run_at: '2026-01-01T00:00:00Z' } }))
      .toBe('2026-01-01T00:00:00Z');
    expect(taskNextRunAt({ next_run_at: '', state: {} })).toBe('');
    expect(taskLastRunAt({ last_run_at: '2026-01-01T00:00:00Z', state: { last_run_at: 'other' } }))
      .toBe('2026-01-01T00:00:00Z');
  });

  it('derives status from enabled and paused_reason', () => {
    expect(taskStatus({ enabled: true, state: {} })).toBe('active');
    expect(taskStatus({ enabled: true, state: { paused_reason: 'user' } })).toBe('paused');
    expect(taskStatus({ enabled: false, state: {} })).toBe('disabled');
  });

  it('treats missing payload kind as agent_turn and recognizes schedulable triggers', () => {
    expect(isAgentTurn({ payload: {} })).toBe(true);
    expect(isAgentTurn({ payload: { kind: 'heartbeat' } })).toBe(false);
    expect(isSchedulableTrigger({ kind: 'cron' })).toBe(true);
    expect(isSchedulableTrigger({ kind: 'event' })).toBe(false);
  });

  it('detects guided frequency kinds', () => {
    const kind = (trigger: AtlasScheduleRecord['trigger']) => triggerFrequencyKind({ trigger });
    expect(kind({ kind: 'date', at: '2026-01-01T00:00:00Z' })).toBe('once');
    expect(kind({ kind: 'interval', every_seconds: 3_600 })).toBe('hourly');
    expect(kind({ kind: 'interval', every_seconds: 600 })).toBe('minutely');
    expect(kind({ kind: 'interval', every_seconds: 90 })).toBe('advanced');
    expect(kind({ kind: 'cron', cron_expr: '0 9 * * *' })).toBe('daily');
    expect(kind({ kind: 'cron', cron_expr: '0 9 * * 1,3' })).toBe('weekly');
    expect(kind({ kind: 'cron', cron_expr: '0 9 15 * *' })).toBe('monthly');
    expect(kind({ kind: 'cron', cron_expr: '0 */2 * * *' })).toBe('hourly');
    expect(kind({ kind: 'cron', cron_expr: '*/15 * * * *' })).toBe('minutely');
    expect(kind({ kind: 'cron', cron_expr: '15 * * * *' })).toBe('advanced');
    expect(kind({ kind: 'event', event_path: 'x' })).toBe('advanced');
  });

  it('exposes the rule time zone only for cron', () => {
    expect(recordTimeZone(record())).toBe('UTC');
    expect(recordTimeZone(record({ trigger: { kind: 'cron', cron_expr: '0 9 * * *', tz: '' } }))).toBeUndefined();
    expect(recordTimeZone(record({ trigger: { kind: 'interval', every_seconds: 60 } }))).toBeUndefined();
  });
});

describe('schedule-turn projection', () => {
  it('projects an agent turn into a read-only card model', () => {
    const projection = projectScheduledTurn(record({
      next_run_at: new Date(NOW + 3_600_000).toISOString(),
      last_status: 'ok',
    }), NOW, 'UTC');
    expect(projection).toMatchObject({
      taskId: 'task-1',
      title: '测试任务',
      promptFirstLine: '第一行',
      status: 'active',
      frequency: '每天 09:00',
      lastStatus: 'ok',
    });
    expect(projection?.nextRunRelative).toBe('(还有 1 小时)');
  });

  it('does not project non-agent or empty-prompt records', () => {
    expect(projectScheduledTurn(record({ payload: { kind: 'heartbeat', message: 'x' } }), NOW)).toBeUndefined();
    expect(projectScheduledTurn(record({ payload: { kind: 'agent_turn', message: '   ' } }), NOW)).toBeUndefined();
  });

  it('selects cards for one conversation', () => {
    const records = [
      record({ id: 'a', payload: { kind: 'agent_turn', message: 'a', conversation_id: 'c1' } }),
      record({ id: 'b', payload: { kind: 'agent_turn', message: 'b', conversation_id: 'c2' } }),
      record({ id: 'c', payload: { kind: 'agent_turn', message: 'c' } }),
    ];
    expect(scheduleTasksForConversation(records, 'c1', NOW).map((item) => item.taskId)).toEqual(['a']);
  });
});

describe('session-schedule-state', () => {
  it('selects active agent tasks targeting the conversation', () => {
    const records = [
      record({ id: 'active', payload: { kind: 'agent_turn', message: 'x', conversation_id: 'c1' } }),
      record({ id: 'paused', enabled: true, state: { paused_reason: 'user' }, payload: { kind: 'agent_turn', message: 'x', conversation_id: 'c1' } }),
      record({ id: 'other', payload: { kind: 'agent_turn', message: 'x', conversation_id: 'c2' } }),
      record({ id: 'new-each', payload: { kind: 'agent_turn', message: 'x' } }),
    ];
    const facts = selectSessionScheduleFacts(records, 'c1');
    expect(facts.hasActive).toBe(true);
    expect(facts.records.map((item) => item.id)).toEqual(['active']);
    expect(sameSessionScheduleFacts(facts, selectSessionScheduleFacts(records, 'c1'))).toBe(true);
    expect(selectSessionScheduleFacts(records, '').hasActive).toBe(false);
  });
});
import { describe, expect, it } from 'vitest';
import type { AgentEvent } from '../../../types/runtime';
import {
  aggregateHooksByTurn, aggregateJournalHooksByTurn, buildTimeline, formatHookDuration,
  hookEventsFromSessionJournal, hookRunEntry, summarizeHookRuns,
  type HookRunEntry, type SessionJournalRow,
} from '../timeline';

let sequence = 0;
function event(type: AgentEvent['type'], data: Record<string, unknown>, id = ''): AgentEvent {
  sequence += 1;
  return { id: id || `event-${sequence}`, runId: 'run-1', sequence, type, timestamp: '2026-11-27T00:00:00.000Z', data };
}
function hook(data: Record<string, unknown>, id = ''): AgentEvent {
  return event('hook.ran', data, id);
}
function entries(...events: AgentEvent[]): HookRunEntry[] {
  return events.flatMap((item) => {
    const entry = hookRunEntry(item);
    return entry ? [entry] : [];
  });
}

describe('hook run normalization', () => {
  it('maps exit codes to visible statuses and keeps only name/event/source/status/duration', () => {
    const entry = hookRunEntry(hook({
      hook_id: 'lint-check', event: 'PostToolUse', source: 'atlas', exit_code: 1,
      duration_ms: 1250.4, output: 'SECRET_TOKEN', stderr: 'C:\\secret\\key.txt',
      command: 'rm -rf C:\\secret', path: 'C:\\secret\\script.py',
    }, 'hook-1'))!;
    expect(entry).toEqual({
      id: 'hook-1', name: 'lint-check', event: 'PostToolUse', sourceKind: 'user',
      status: 'failed', durationMs: 1250.4,
    });
    expect(JSON.stringify(entry)).not.toContain('SECRET_TOKEN');
    expect(JSON.stringify(entry)).not.toContain('secret');
    expect(entry).not.toHaveProperty('output');
    expect(hookRunEntry(event('tool.started', { name: 'read_file' }))).toBeNull();
  });

  it('keeps source kinds without exposing the path-bearing raw source', () => {
    expect(hookRunEntry(hook({ event: 'Stop', source: 'claude:project:C:\\Users\\me\\.claude\\settings.json' }))!.sourceKind).toBe('project');
    expect(hookRunEntry(hook({ event: 'Stop', source: 'claude:user:C:\\Users\\me\\.claude\\settings.json' }))!.sourceKind).toBe('user');
    expect(hookRunEntry(hook({ event: 'Stop', source: 'plugin:atlas-demo' }))!.sourceKind).toBe('plugin');
    expect(hookRunEntry(hook({ event: 'Stop', source: 'custom:thing' }))!.sourceKind).toBe('unknown');
    expect(hookRunEntry(hook({ event: 'Stop', hook_id: 'C:\\secret\\hook' }))!.name).toBe('Stop');
  });

  it('treats exit 2 as executed block, explicit timeout/cancel as their own states, and missing codes as running', () => {
    expect(hookRunEntry(hook({ exit_code: 0 }))!.status).toBe('success');
    expect(hookRunEntry(hook({ exit_code: 2 }))!.status).toBe('blocked');
    expect(hookRunEntry(hook({ exit_code: 3 }))!.status).toBe('failed');
    expect(hookRunEntry(hook({ status: 'timed_out' }))!.status).toBe('timed_out');
    expect(hookRunEntry(hook({ status: 'cancelled' }))!.status).toBe('cancelled');
    expect(hookRunEntry(hook({}))!.status).toBe('running');
  });

  it('counts failed, blocked, cancelled and running executions', () => {
    const aggregate = summarizeHookRuns(entries(
      hook({ hook_id: 'a', exit_code: 0, duration_ms: 12 }),
      hook({ hook_id: 'b', exit_code: 2 }),
      hook({ hook_id: 'c', exit_code: 1 }),
      hook({ hook_id: 'd', status: 'timed_out' }),
      hook({ hook_id: 'e', status: 'cancelled' }),
      hook({ hook_id: 'f' }),
    ));
    expect(aggregate).toMatchObject({ total: 6, failed: 2, blocked: 1, cancelled: 1, running: 1 });
    expect(aggregate.hooks).toHaveLength(6);
  });

  it('formats durations with the documented ms/s scale', () => {
    expect(formatHookDuration(undefined)).toBe('');
    expect(formatHookDuration(8)).toBe('8ms');
    expect(formatHookDuration(999)).toBe('999ms');
    expect(formatHookDuration(1000)).toBe('1.00s');
    expect(formatHookDuration(8340)).toBe('8.34s');
    expect(formatHookDuration(12500)).toBe('12.5s');
  });
});

describe('journal hook history', () => {
  const rows: SessionJournalRow[] = [
    { seq: 1, event_type: 'turn/start', payload: { turn_id: 'run-a' } },
    {
      seq: 2, event_type: 'hook.ran', created_at: '2026-11-27T00:00:01.000Z',
      payload: {
        event: 'SessionStart', name: 'boot', sourceKind: 'user',
        status: 'success', duration_ms: 12, run_id: 'run-a', turn_id: 'run-a',
      },
    },
    {
      seq: 3, event_type: 'hook.ran', created_at: '2026-11-27T00:00:02.000Z',
      payload: {
        event: 'PreToolUse', sourceKind: 'project', status: 'failed',
        exit_code: 1, duration_ms: 1250, run_id: 'run-a', turn_id: 'run-a',
      },
    },
    { seq: 4, event_type: 'turn/start', payload: { turn_id: 'run-b' } },
    {
      seq: 5, event_type: 'hook.ran', created_at: '2026-11-27T00:00:03.000Z',
      payload: { event: 'Stop', sourceKind: 'plugin', status: 'blocked', run_id: 'run-b', turn_id: 'run-b' },
    },
    { seq: 6, event_type: 'message/append', payload: { message_id: 'm-1' } },
  ];

  it('rebuilds hook.ran events from durable journal rows and ignores other events', () => {
    const events = hookEventsFromSessionJournal(rows);
    expect(events.map((event) => event.type)).toEqual(['hook.ran', 'hook.ran', 'hook.ran']);
    expect(events.map((event) => event.sequence)).toEqual([2, 3, 5]);
    expect(events[0].data).toMatchObject({ event: 'SessionStart', sourceKind: 'user' });
    const items = buildTimeline(events);
    expect(items.filter((item) => item.kind === 'hooks')).toHaveLength(1);
  });

  it('aggregates journal hooks per durable turn, not per process', () => {
    const groups = aggregateJournalHooksByTurn(rows);
    expect(groups).toHaveLength(2);
    expect(groups[0]).toMatchObject({ total: 2, failed: 1, blocked: 0 });
    expect(groups[0].hooks.map((hook) => [hook.name, hook.sourceKind, hook.status])).toEqual([
      ['boot', 'user', 'success'],
      ['PreToolUse', 'project', 'failed'],
    ]);
    expect(groups[1]).toMatchObject({ total: 1, blocked: 1 });
    expect(groups[1].hooks[0].durationMs).toBeUndefined();
  });

  it('groups rows by turn_id/run_id when the journal has no turn markers', () => {
    const groups = aggregateJournalHooksByTurn([
      { seq: 1, event_type: 'hook.ran', payload: { event: 'SessionStart', run_id: 'run-1', exit_code: 0 } },
      { seq: 2, event_type: 'hook.ran', payload: { event: 'Stop', run_id: 'run-1', exit_code: 1 } },
      { seq: 3, event_type: 'hook.ran', payload: { event: 'SessionStart', run_id: 'run-2', exit_code: 0 } },
    ]);
    expect(groups.map((group) => group.total)).toEqual([2, 1]);
  });
});

describe('turn hook aggregation', () => {
  it('splits executions at run.started and run.steered boundaries', () => {
    const groups = aggregateHooksByTurn([
      event('run.started', { content: 'first' }),
      hook({ hook_id: 'a', exit_code: 0 }),
      event('tool.started', { name: 'read_file', tool_call_id: 't1' }),
      event('run.steered', { content: 'second' }),
      hook({ hook_id: 'b', exit_code: 1 }),
      hook({ hook_id: 'c', exit_code: 2 }),
      event('run.completed', { result: 'ok' }),
    ]);
    expect(groups).toHaveLength(2);
    expect(groups[0]).toMatchObject({ total: 1, failed: 0 });
    expect(groups[1]).toMatchObject({ total: 2, failed: 1, blocked: 1 });
  });

  it('emits no group for a turn with no executed hooks and none for a bare run', () => {
    expect(aggregateHooksByTurn([
      event('run.started', { content: 'only tools' }),
      event('tool.started', { name: 'read_file', tool_call_id: 't1' }),
      event('run.completed', { result: 'ok' }),
    ])).toEqual([]);
  });
});

describe('timeline hook anchor', () => {
  it('aggregates hook.ran into one footer item instead of ordinary tool steps', () => {
    const items = buildTimeline([
      event('run.started', { content: 'run hooks' }, 'start-1'),
      hook({ hook_id: 'a', event: 'SessionStart', source: 'atlas', exit_code: 0, duration_ms: 12 }, 'hook-1'),
      event('tool.started', { name: 'read_file', tool_call_id: 't1', arguments: { path: 'a.txt' } }, 'tool-1'),
      hook({ hook_id: 'b', event: 'PreToolUse', source: 'claude:project:C:\\secret\\settings.json', exit_code: 1, duration_ms: 1250 }, 'hook-2'),
      event('run.completed', { result: 'ok' }, 'done-1'),
    ]);
    const hookItems = items.filter((item) => item.kind === 'hooks');
    expect(hookItems).toHaveLength(1);
    expect(hookItems[0].aggregate).toMatchObject({ total: 2, failed: 1, blocked: 0 });
    expect(hookItems[0].aggregate.hooks.map((item) => item.event)).toEqual(['SessionStart', 'PreToolUse']);
    const steps = items.flatMap((item) => item.kind === 'steps' ? item.steps : []);
    expect(steps.some((step) => step.toolName === 'hook.ran')).toBe(false);
    // The anchor stays at the turn footer, after the done line.
    expect(items.at(-1)?.kind).toBe('hooks');
  });

  it('starts a fresh anchor for the next user turn', () => {
    const items = buildTimeline([
      event('run.started', { content: 'first' }, 'start-1'),
      hook({ hook_id: 'a', exit_code: 0 }, 'hook-1'),
      event('run.steered', { content: 'second' }, 'steer-1'),
      hook({ hook_id: 'b', exit_code: 1 }, 'hook-2'),
      hook({ hook_id: 'c', exit_code: 0 }, 'hook-3'),
    ]);
    const hookItems = items.filter((item) => item.kind === 'hooks');
    expect(hookItems.map((item) => item.aggregate.total)).toEqual([1, 2]);
    const hookPositions = items.flatMap((item, index) => item.kind === 'hooks' ? [index] : []);
    const userPositions = items.flatMap((item, index) => item.kind === 'user' ? [index] : []);
    expect(hookPositions[0]).toBeGreaterThan(userPositions[0]);
    expect(hookPositions[1]).toBeGreaterThan(userPositions[1]);
  });

  it('does not create an empty container when no hook actually ran', () => {
    const items = buildTimeline([
      event('run.started', { content: 'no hooks' }, 'start-1'),
      event('run.completed', { result: 'ok' }, 'done-1'),
    ]);
    expect(items.some((item) => item.kind === 'hooks')).toBe(false);
  });
});
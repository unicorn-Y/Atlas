import { describe, expect, it } from 'vitest';
import type { AgentEvent } from '../../../types/runtime';
import { buildTrajectorySummary, normalizeToolName, trajectoryPayload, trajectorySummaryId } from './trajectorySnapshot';

function event(sequence: number, type: AgentEvent['type'], data: Record<string, unknown>, at = sequence * 1000): AgentEvent {
  return {
    id: `e${sequence}`, runId: 'run-1', sequence, type,
    timestamp: new Date(1_763_000_000_000 + at).toISOString(), data,
  };
}

const SECRET_TEXT = '我的银行卡密码是 hunter2，请记住 sk-live-9f8e7d';
const SECRET_PATH = 'D:/Users/me/private/contract.pdf';

const EVENTS: AgentEvent[] = [
  event(1, 'run.started', { turn: 4 }),
  event(2, 'message.delta', { content: SECRET_TEXT }),
  event(3, 'tool.started', { name: 'read_file', args: { path: SECRET_PATH, token: 'sk-live-9f8e7d' } }),
  event(4, 'tool.completed', { name: 'read_file', output: SECRET_TEXT }),
  event(5, 'tool.started', { name: 'D:/Users/me/secret-tool.exe' }),
  event(6, 'tool.completed', { name: 'terminal', is_error: true, output: 'boom' }),
  event(7, 'run.failed', { error: SECRET_TEXT }),
];

describe('desensitized trajectory summary', () => {
  it('contains only structural facts, never message text, arguments or paths', () => {
    const summary = buildTrajectorySummary(EVENTS);
    const serialized = JSON.stringify(summary);
    for (const secret of [SECRET_TEXT, SECRET_PATH, 'sk-live-9f8e7d', 'hunter2', 'contract.pdf', 'secret-tool']) {
      expect(serialized).not.toContain(secret);
    }
    expect(summary.turn).toBe(4);
    expect(summary.events).toBe(7);
    expect(summary.tools).toEqual(['read_file', 'other', 'terminal']);
    expect(summary.errors).toBe(2);
    expect(summary.duration_ms).toBe(6000);
    expect(summary.id).toMatch(/^traj_[0-9a-f]{16}$/);
  });

  it('derives a stable id from the structure and a different id when the structure differs', () => {
    const first = buildTrajectorySummary(EVENTS);
    const second = buildTrajectorySummary(EVENTS.map((item) => ({ ...item })));
    expect(second.id).toBe(first.id);

    const changed = buildTrajectorySummary([...EVENTS, event(8, 'tool.completed', { name: 'write_file' })]);
    expect(changed.id).not.toBe(first.id);
    // Changing only the transcript text must not change the id: it is not part
    // of the structural summary at all.
    const differentText = buildTrajectorySummary(EVENTS.map((item) => item.type === 'message.delta'
      ? { ...item, data: { content: '完全不同的一句话' } }
      : item));
    expect(differentText.id).toBe(first.id);
  });

  it('normalizes identifiers and caps the tool list', () => {
    expect(normalizeToolName('Read_File')).toBe('read_file');
    expect(normalizeToolName('external:my-agent')).toBe('external:my-agent');
    expect(normalizeToolName('D:/secret.exe')).toBe('other');
    expect(normalizeToolName('x'.repeat(80))).toBe('other');
    expect(normalizeToolName(undefined)).toBe('other');

    const many = Array.from({ length: 30 }, (_, index) => event(index + 1, 'tool.started', { name: `tool_${index}` }));
    expect(buildTrajectorySummary(many).tools).toHaveLength(24);
  });

  it('is deterministic for hand-built structural input', () => {
    const structural = { turn: 1, events: 3, tools: ['a', 'b'], errors: 0, duration_ms: 20 };
    expect(trajectorySummaryId(structural)).toBe(trajectorySummaryId(structural));
    expect(trajectorySummaryId({ ...structural, errors: 1 })).not.toBe(trajectorySummaryId(structural));
  });

  it('builds the backend payload with identity and structure only', () => {
    const payload = trajectoryPayload(buildTrajectorySummary(EVENTS));
    expect(payload.trajectory_summary_id).toBe(buildTrajectorySummary(EVENTS).id);
    expect(Object.keys(payload.trajectory_summary).sort())
      .toEqual(['duration_ms', 'errors', 'events', 'tools', 'turn']);
    expect(JSON.stringify(payload)).not.toContain(SECRET_TEXT);
  });

  it('handles an empty turn without inventing numbers', () => {
    const summary = buildTrajectorySummary([]);
    expect(summary).toMatchObject({ turn: null, events: 0, tools: [], errors: 0, duration_ms: null });
    expect(summary.id).toMatch(/^traj_[0-9a-f]{16}$/);
  });
});
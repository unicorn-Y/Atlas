import { describe, expect, it } from 'vitest';
import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent } from '../../../types/runtime';
import {
  buildSessionTimeline, filterSessionTimeline, safeJson, sessionTypeSuggestions, summarizeSession,
} from './sessionInspector';

function message(id: string, role: string, content: string, createdAt?: string, extra: Record<string, unknown> = {}): ConversationMessage {
  return { id, conversation_id: 'c1', role, content, ...(createdAt ? { created_at: createdAt } : {}), ...extra };
}

function event(id: string, type: AgentEvent['type'], timestamp: string, data: Record<string, unknown> = {}): AgentEvent {
  return { id, runId: 'r1', sequence: Number(id.replace(/\D/g, '')) || 0, type, timestamp, data };
}

describe('session inspector model', () => {
  const messages = [
    message('u1', 'user', '帮我检查构建', '2026-11-24T10:00:00.000Z'),
    message('a1', 'assistant', '我先运行测试', '2026-11-24T10:02:00.000Z'),
  ];
  const events = [
    event('e1', 'run.started', '2026-11-24T10:01:00.000Z', { phase: 'planning' }),
    event('e2', 'tool.started', '2026-11-24T10:03:00.000Z', { name: 'shell', status: 'running' }),
  ];

  it('merges transcript and events chronologically under the owning user turn', () => {
    const rows = buildSessionTimeline(messages, events);
    expect(rows.map((row) => row.key)).toEqual(['u1', 'e1', 'a1', 'e2']);
    expect(rows[0]).toMatchObject({ kind: 'message', depth: 0, type: 'user' });
    expect(rows[1]).toMatchObject({ kind: 'event', parent: 'u1', depth: 1, type: 'run.started' });
    expect(rows[2]).toMatchObject({ kind: 'message', parent: 'u1', depth: 1 });
    expect(rows[3].label).toContain('tool.started');
    expect(rows[3].label).toContain('shell');
    expect(rows[3].preview).toBe('shell');
  });

  it('keeps matching events and their turn context under a type filter', () => {
    const rows = buildSessionTimeline(messages, events);
    const result = filterSessionTimeline(rows, '*tool*');
    expect(result.matches).toEqual(new Set(['e2']));
    expect(result.rows.map((row) => row.key)).toEqual(['u1', 'e2']);
    expect(result.rows[0].disclosure).toBe('open');
    expect(sessionTypeSuggestions(rows)).toEqual(['assistant', 'run.started', 'tool.started', 'user']);
  });

  it('summarizes loaded counts even when no statistics snapshot exists', () => {
    const summary = summarizeSession(undefined, messages, events);
    expect(summary).toMatchObject({
      turns: 0, steps: 0, messages: 2, events: 2, toolCalls: 0, failures: 0,
      outputTokens: null, contextTokens: null, wallMs: null,
    });
  });

  it('serializes wire payloads without throwing on bigint or cycles', () => {
    expect(safeJson({ count: 3n })).toBe('{"count":"3"}');
    const cyclic: Record<string, unknown> = {};
    cyclic.self = cyclic;
    expect(safeJson(cyclic)).toBe('[object Object]');
  });

  it('groups timestamp-less messages ahead of events and keeps an explicit parent', () => {
    const rows = buildSessionTimeline([
      message('note', 'assistant', 'note'),
      message('child', 'assistant', 'child', undefined, { parent_id: 'note' }),
    ], [event('e1', 'run.started', '2026-11-24T10:00:00.000Z')]);
    expect(rows.map((row) => row.key)).toEqual(['note', 'child', 'e1']);
    expect(rows[1].parent).toBe('note');
    expect(rows[2].depth).toBe(0);
  });
});
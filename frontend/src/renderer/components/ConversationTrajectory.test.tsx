import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import type { AgentEvent } from '../../types/runtime';
import ConversationTrajectory from './ConversationTrajectory';

describe('ConversationTrajectory', () => {
  it('uses the shared trajectory view to pair a tool call with its result', () => {
    const events = [
      { id: 'start', type: 'tool.started', data: { tool_call_id: 'call-1', tool_name: 'read_file', arguments: '{"path":"src/main.ts"}' } },
      { id: 'result', type: 'tool.completed', data: { tool_call_id: 'call-1', tool_name: 'read_file', content: 'source contents' } },
    ].map((event, index) => ({ ...event, runId: 'run-1', sequence: index + 1, timestamp: `2026-11-14T12:00:0${index}Z` })) as AgentEvent[];
    const html = renderToStaticMarkup(<ConversationTrajectory events={events} conversationId="session-1" />);
    expect(html).toContain('aria-label="会话轨迹"');
    expect(html).toContain('read_file');
    expect(html).toContain('完成工具 · read_file');
    expect(html.match(/data-trajectory-entry=/g)).toHaveLength(1);
    expect(html).toContain('入参/出参');
    expect(html).not.toContain('[object Object]');
  });
});

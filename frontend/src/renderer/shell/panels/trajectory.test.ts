import type { ConversationMessage } from '@atlas/backend-adapter';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AgentEvent } from '../../../types/runtime';
import {
  buildTrajectoryTurns, describeTrajectoryEvent, emitAtlasNavigate, formatDurationMs,
  navigationTargetFromArguments, previewValue, scrubSecrets,
} from './trajectory';

describe('trajectory event descriptions', () => {
  it('turns tool lifecycle events into readable steps', () => {
    expect(describeTrajectoryEvent({ event: 'tool.started', data: { name: 'local_file', action: 'read' } }).label)
      .toBe('开始工具 · local_file');
    expect(describeTrajectoryEvent({ event: 'tool.completed', data: { name: 'local_file', is_error: true } }).label)
      .toBe('工具失败 · local_file');
  });

  it('summarizes message, approval, and unknown events without losing the event name', () => {
    expect(describeTrajectoryEvent({ event: 'message.completed', data: { role: 'assistant', content: 'Done' } }))
      .toEqual({ label: '助手回复', detail: 'Done' });
    expect(describeTrajectoryEvent({ event: 'approval.required', data: { tool_name: 'terminal' } }).label)
      .toBe('等待审批 · terminal');
    expect(describeTrajectoryEvent({ event: 'custom.event' }).label).toBe('custom.event');
  });

  it('accepts live runtime events that carry the name in `type`, identically to archived `event` rows', () => {
    // Live runtime frames (renderer AgentEvent) use `type`; archived rollout rows use `event`.
    expect(describeTrajectoryEvent({ type: 'tool.started', data: { name: 'terminal', arguments: { command: 'ls' } } }))
      .toEqual({ label: '开始工具 · terminal', detail: '{"command":"ls"}' });
    expect(describeTrajectoryEvent({ type: 'message.delta', data: { content: '正在写' } }))
      .toEqual({ label: '生成回复', detail: '正在写' });
    expect(describeTrajectoryEvent({ type: 'run.completed' }).label).toBe('运行完成');
    expect(describeTrajectoryEvent({ type: 'tool.completed', data: { name: 'local_file', result: { lines: 3 } } }))
      .toEqual({ label: '完成工具 · local_file', detail: '{"lines":3}' });
    // `type` wins when both keys are present, so live frames never fall through to replay spelling.
    expect(describeTrajectoryEvent({ type: 'run.failed', event: 'run.completed', data: { error: 'boom' } }))
      .toEqual({ label: '运行失败', detail: 'boom' });
    expect(describeTrajectoryEvent({}).label).toBe('unknown');
  });
});

let sequence = 0;
function event(type: AgentEvent['type'], timestamp: string, data: Record<string, unknown>): AgentEvent {
  sequence += 1;
  return { id: `event-${sequence}`, runId: 'run-1', sequence, type, timestamp, data };
}

const message = (role: string, content: string, createdAt: string): ConversationMessage => ({
  id: `message-${++sequence}`, conversation_id: 'conversation-1', role, content, created_at: createdAt,
});

describe('Inspector trajectory turns', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('groups one run by user turn, pairs tool calls, and redacts credentials', () => {
    const events = [
      event('run.started', '2026-11-21T10:00:00.000Z', { content: '修复登录' }),
      event('tool.started', '2026-11-21T10:00:02.000Z', {
        tool_call_id: 'call-1', name: 'write_file',
        arguments: { path: 'src/auth.ts', line: 42, api_key: 'sk-abcdefghijklmnop', password: 'hunter2' },
      }),
      event('tool.completed', '2026-11-21T10:00:05.000Z', {
        tool_call_id: 'call-1', name: 'write_file', result: [{ type: 'text', text: 'saved' }],
      }),
      event('tool.started', '2026-11-21T10:00:06.000Z', {
        tool_call_id: 'call-2', name: 'local_shell', arguments: { command: 'npm test' },
      }),
      event('tool.completed', '2026-11-21T10:00:09.000Z', {
        tool_call_id: 'call-2', name: 'local_shell', is_error: true,
        result: [{ type: 'text', text: 'exit 1' }], execution: { stderr: '2 tests failed' },
      }),
      event('message.completed', '2026-11-21T10:00:11.000Z', { role: 'assistant', content: '测试失败了' }),
      event('run.completed', '2026-11-21T10:00:12.000Z', {}),
    ];
    const messages = [message('user', '修复登录', '2026-11-21T10:00:00.000Z')];
    const turns = buildTrajectoryTurns({ events, messages, runStatus: 'completed' });

    // The run.started frame repeats the user message; it must not open a second turn.
    expect(turns).toHaveLength(1);
    expect(turns[0]).toMatchObject({
      number: 1, prompt: '修复登录', eventCount: 7, toolCount: 2, errorCount: 1,
    });
    expect(turns[0].durationMs).toBe(12_000);

    const write = turns[0].entries.find((entry) => entry.label === '完成工具 · write_file');
    expect(write).toBeDefined();
    expect(write!.durationMs).toBe(3000);
    expect(write!.state).toBe('ok');
    expect(write!.file).toEqual({ path: 'src/auth.ts', line: 42 });
    expect(write!.tool?.inputPreview).toContain('src/auth.ts');
    expect(write!.tool?.inputPreview).toContain('***');
    expect(write!.tool?.inputPreview).not.toContain('sk-abcdefghijklmnop');
    expect(write!.tool?.inputPreview).not.toContain('hunter2');

    const shell = turns[0].entries.find((entry) => entry.label === '工具失败 · local_shell');
    expect(shell).toBeDefined();
    expect(shell!.state).toBe('failed');
    expect(shell!.durationMs).toBe(3000);
    expect(shell!.tool?.outputPreview).toContain('exit 1');
    expect(shell!.tool?.outputPreview).toContain('2 tests failed');

    const reply = turns[0].entries.find((entry) => entry.label === '助手回复');
    expect(reply?.detail).toBe('测试失败了');
  });

  it('assigns events to the latest user message before them', () => {
    const events = [
      event('tool.started', '2026-11-21T10:00:05.000Z', { tool_call_id: 'a', name: 'read_file', arguments: { path: 'a.ts' } }),
      event('tool.completed', '2026-11-21T10:00:07.000Z', { tool_call_id: 'a', name: 'read_file', result: 'ok' }),
      event('tool.started', '2026-11-21T10:01:05.000Z', { tool_call_id: 'b', name: 'read_file', arguments: { path: 'b.ts' } }),
      event('tool.completed', '2026-11-21T10:01:06.000Z', { tool_call_id: 'b', name: 'read_file', result: 'ok' }),
    ];
    const messages = [
      message('user', '第一轮', '2026-11-21T10:00:00.000Z'),
      message('user', '第二轮', '2026-11-21T10:01:00.000Z'),
    ];
    const turns = buildTrajectoryTurns({ events, messages });
    expect(turns.map((turn) => turn.number)).toEqual([1, 2]);
    expect(turns.map((turn) => turn.prompt)).toEqual(['第一轮', '第二轮']);
    expect(turns.map((turn) => turn.toolCount)).toEqual([1, 1]);
    expect(turns[0].entries[0].file?.path).toBe('a.ts');
    expect(turns[1].entries[0].file?.path).toBe('b.ts');
  });

  it('folds still-running tools into cancelled once the run has ended', () => {
    const events = [
      event('tool.started', '2026-11-21T10:00:02.000Z', { tool_call_id: 'a', name: 'local_shell', arguments: { command: 'sleep 99' } }),
    ];
    expect(buildTrajectoryTurns({ events, runStatus: 'cancelled' })[0].entries[0].state).toBe('cancelled');
    expect(buildTrajectoryTurns({ events, runStatus: 'running' })[0].entries[0].state).toBe('running');
  });

  it('keeps plan, approval, and artifact entries inside the right turn', () => {
    const events = [
      event('run.plan.proposed', '2026-11-21T10:00:01.000Z', { plan: { subtasks: [{ title: '改接口', status: 'pending' }] } }),
      event('approval.required', '2026-11-21T10:00:02.000Z', {
        approval_id: 'approval:1', name: 'local_shell', arguments: { path: 'scripts/build.py' },
      }),
      event('approval.responded', '2026-11-21T10:00:04.000Z', { approval_id: 'approval:1', outcome: 'deny' }),
      event('artifact.updated', '2026-11-21T10:00:05.000Z', { name: '报告', path: 'out/report.md' }),
    ];
    const turn = buildTrajectoryTurns({ events, runStatus: 'completed' })[0];
    expect(turn.entries.find((entry) => entry.type === 'run.plan.proposed')?.detail).toContain('改接口');
    const approval = turn.entries.find((entry) => entry.type === 'approval.required');
    expect(approval?.state).toBe('failed');
    expect(approval?.file).toEqual({ path: 'scripts/build.py' });
    expect(approval?.detail).toBe('deny');
    expect(turn.entries.find((entry) => entry.type === 'artifact.updated')?.file).toEqual({ path: 'out/report.md' });
  });

  it('returns no turns when there are no events', () => {
    expect(buildTrajectoryTurns({ events: [] })).toEqual([]);
  });
});

describe('trajectory preview helpers', () => {
  it('scrubs credential shapes and masks sensitive object keys', () => {
    expect(scrubSecrets('token sk-1234567890abcdef and Bearer abcdefghijklmnop')).not.toContain('sk-1234567890abcdef');
    expect(previewValue({ authorization: 'Bearer abcdefghijklmnop', nested: { api_key: 'value' } }))
      .not.toContain('abcdefghijklmnop');
    const text = previewValue('x'.repeat(20), 5);
    expect(text).toBe('xxxxx…（已截断，原长 20 字符）');
  });

  it('reads file/line navigation targets from tool arguments only', () => {
    expect(navigationTargetFromArguments({ path: 'src/a.ts', line: 7 })).toEqual({ path: 'src/a.ts', line: 7 });
    expect(navigationTargetFromArguments('{"file_path":"b.py","start_line":"12"}')).toEqual({ path: 'b.py', line: 12 });
    expect(navigationTargetFromArguments({ command: 'npm test' })).toBeUndefined();
    expect(navigationTargetFromArguments({ path: 'a.ts', line: 0 })).toEqual({ path: 'a.ts' });
  });

  it('formats elapsed milliseconds for the timeline', () => {
    expect(formatDurationMs(undefined)).toBe('');
    expect(formatDurationMs(500)).toBe('不到 1 秒');
    expect(formatDurationMs(3200)).toBe('3 秒');
    expect(formatDurationMs(65_000)).toBe('1 分 5 秒');
    expect(formatDurationMs(120_000)).toBe('2 分');
  });

  it('publishes the atlas:navigate contract without inventing a handler', () => {
    const dispatchEvent = vi.fn();
    vi.stubGlobal('window', { dispatchEvent });
    expect(emitAtlasNavigate({ target: 'file', path: 'src/a.ts', line: 7 })).toBe(true);
    expect(dispatchEvent).toHaveBeenCalledTimes(1);
    const dispatched = dispatchEvent.mock.calls[0][0] as CustomEvent;
    expect(dispatched.type).toBe('atlas:navigate');
    expect(dispatched.detail).toEqual({ target: 'file', path: 'src/a.ts', line: 7 });

    expect(emitAtlasNavigate({ target: 'chat-turn', conversationId: 'c1', turnNumber: 2 })).toBe(true);
    expect((dispatchEvent.mock.calls[1][0] as CustomEvent).detail)
      .toEqual({ target: 'chat-turn', conversationId: 'c1', turnNumber: 2 });
  });
});
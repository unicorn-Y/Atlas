import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AgentEvent } from '../../../types/runtime';
import TrajectoryPanel from './TrajectoryPanel';

let sequence = 0;
function event(type: AgentEvent['type'], timestamp: string, data: Record<string, unknown>): AgentEvent {
  sequence += 1;
  return { id: `event-${sequence}`, runId: 'run-1', sequence, type, timestamp, data };
}

const EVENTS: AgentEvent[] = [
  event('tool.started', '2026-11-21T10:00:02.000Z', {
    tool_call_id: 'call-1', name: 'write_file', arguments: { path: 'src/auth.ts', line: 42, api_key: 'sk-secretsecret' },
  }),
  event('tool.completed', '2026-11-21T10:00:05.000Z', { tool_call_id: 'call-1', name: 'write_file', result: 'saved' }),
  event('tool.started', '2026-11-21T10:01:02.000Z', { tool_call_id: 'call-2', name: 'local_shell', arguments: { command: 'npm test' } }),
  event('tool.completed', '2026-11-21T10:01:09.000Z', {
    tool_call_id: 'call-2', name: 'local_shell', is_error: true, result: 'exit 1', execution: { stderr: '2 failed' },
  }),
];

const MESSAGES = [
  { id: 'm1', conversation_id: 'c1', role: 'user', content: '第一轮', created_at: '2026-11-21T10:00:00.000Z' },
  { id: 'm2', conversation_id: 'c1', role: 'user', content: '第二轮', created_at: '2026-11-21T10:01:00.000Z' },
];

function textOf(renderer: ReactTestRenderer): string {
  const flatten = (node: unknown): string => {
    if (node === null || node === undefined) return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(flatten).join('');
    if (typeof node === 'object' && 'children' in node) return flatten((node as { children: unknown }).children);
    return '';
  };
  const tree = renderer.toJSON();
  return `${JSON.stringify(tree)}\n${flatten(tree)}`;
}

afterEach(() => { vi.unstubAllGlobals(); });

describe('TrajectoryPanel', () => {
  it('renders per-turn headers with durations and opens the latest turn by default', async () => {
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<TrajectoryPanel events={EVENTS} messages={MESSAGES} conversationId="c1" runStatus="completed" />);
    });
    const text = textOf(renderer);
    expect(text).toContain('2 轮执行轨迹');
    expect(text).toContain('第 1 轮');
    expect(text).toContain('第 2 轮');
    expect(text).toContain('2 次工具');
    expect(text).toContain('1 处失败');
    // The latest turn is expanded; the older one is collapsed.
    const first = renderer.root.findByProps({ 'aria-label': '第 1 轮执行轨迹' });
    expect(first.findByProps({ 'aria-expanded': false })).toBeTruthy();
    expect(text).toContain('工具失败 · local_shell');
    expect(text).toContain('入参预览（已脱敏）');
    expect(text).not.toContain('sk-secretsecret');

    await act(async () => { first.findAllByType('button')[0].props.onClick(); });
    expect(textOf(renderer)).toContain('完成工具 · write_file');
    const detail = renderer.root.findByProps({ 'aria-label': '第 1 轮执行轨迹' })
      .findAllByType('button').find((button) => button.children.includes('入参/出参'))!;
    await act(async () => { detail.props.onClick(); });
    expect(textOf(renderer)).toContain('src/auth.ts');
    expect(textOf(renderer)).not.toContain('sk-secretsecret');
  });

  it('emits atlas:navigate for a file and for a chat turn', async () => {
    const dispatchEvent = vi.fn();
    vi.stubGlobal('window', { dispatchEvent });
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<TrajectoryPanel events={EVENTS} messages={MESSAGES} conversationId="c1" runStatus="completed" />);
    });
    const rendererRoot = renderer.root;
    const secondTurn = rendererRoot.findByProps({ 'aria-label': '第 2 轮执行轨迹' });
    const failedEntry = secondTurn.findAllByProps({ 'data-trajectory-state': 'failed' })[0];
    expect(failedEntry.findAllByType('button').find((button) => button.children.includes('定位文件'))).toBeUndefined();

    const firstTurn = rendererRoot.findByProps({ 'aria-label': '第 1 轮执行轨迹' });
    await act(async () => { firstTurn.findAllByType('button')[0].props.onClick(); });
    const locate = rendererRoot.findByProps({ 'aria-label': '第 1 轮执行轨迹' })
      .findAllByType('button').find((button) => button.children.includes('定位文件'))!;
    await act(async () => { locate.props.onClick(); });
    const fileEvent = dispatchEvent.mock.calls.at(-1)![0] as CustomEvent;
    expect(fileEvent.type).toBe('atlas:navigate');
    expect(fileEvent.detail).toEqual({ target: 'file', path: 'src/auth.ts', line: 42 });

    const chatTurn = secondTurn.findAllByType('button').find((button) => button.children.includes('定位到聊天轮次'))!;
    await act(async () => { chatTurn.props.onClick(); });
    const chatEvent = dispatchEvent.mock.calls.at(-1)![0] as CustomEvent;
    expect(chatEvent.detail).toEqual({ target: 'chat-turn', conversationId: 'c1', turnNumber: 2 });
  });

  it('shows an empty state before any event exists', async () => {
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<TrajectoryPanel events={[]} conversationId="c1" />);
    });
    expect(textOf(renderer)).toContain('这次还没有执行轨迹');
  });
});
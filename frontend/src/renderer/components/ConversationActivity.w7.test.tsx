// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AgentEvent } from '../../types/runtime';
import { TimelineRow, type TimelineRowContext } from './ConversationActivity';
import type { TimelineItem } from './timeline';

vi.mock('../services/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../services/api')>()),
  api: vi.fn(async () => ({})),
}));

const event = (id: string, type: AgentEvent['type'], data: Record<string, unknown>, runId = 'run-1'): AgentEvent =>
  ({ id, runId, sequence: Number(id.replace(/\D/g, '')) || 1, timestamp: '', type, data });

let view: ReactTestRenderer | undefined;
afterEach(() => { if (view) act(() => view!.unmount()); view = undefined; vi.restoreAllMocks(); });

function context(events: AgentEvent[], store: Record<string, unknown>): TimelineRowContext {
  return { events, store: store as unknown as TimelineRowContext['store'], username: 'User', setTab: vi.fn(), busy: false };
}

describe('in-stream approval state', () => {
  it('switches a pending approval card to the decided state when approval.responded arrives', () => {
    const request = event('req-1', 'approval.required', { tool: 'local_shell', input: { command: 'rm -rf build' }, allow_always_available: true });
    const response = event('ans-1', 'approval.responded', { event_id: 'req-1', choice: 'allow_once' });
    const store = { getRun: () => ({ status: 'waiting', events: [request, response] }), respondToApproval: vi.fn(), answers: {} };
    const item: TimelineItem = { kind: 'approval', id: request.id, event: request };
    act(() => { view = create(<TimelineRow item={item} context={context([request, response], store)} firstInTurn last={false} />); });
    const markup = JSON.stringify(view!.toJSON());
    expect(markup).toContain('已允许一次');
    expect(markup).not.toContain('拒绝并说明');
  });

  it('keeps the pending actions and sends the decision for an unanswered approval', () => {
    const request = event('req-2', 'approval.required', { tool: 'local_edit', input: { path: 'src/app.ts' } });
    const respond = vi.fn();
    const store = { getRun: () => ({ status: 'waiting', events: [request] }), respondToApproval: respond, answers: {} };
    const item: TimelineItem = { kind: 'approval', id: request.id, event: request };
    act(() => { view = create(<TimelineRow item={item} context={context([request], store)} firstInTurn last={false} />); });
    const allow = view!.root.findAllByType('button').find((button) => button.children.includes('允许一次'))!;
    act(() => allow.props.onClick());
    expect(respond).toHaveBeenCalledWith('req-2', 'allow_once');
  });
});

describe('in-stream run failure strip', () => {
  it('offers a retry button that reuses the run prompt', () => {
    const failed = event('fail-1', 'run.failed', { reason: 'rate_limit', detail: '请求过快', retry_after_seconds: 30, status: 429 });
    const retryRun = vi.fn();
    const store = { getRun: () => ({ events: [failed] }), retryRun, runPrompts: { 'run-1': { content: 'do it' } }, answers: {} };
    const item: TimelineItem = { kind: 'failed', id: failed.id, detail: '请求过快', reason: 'rate_limit', retryAfterSeconds: 30, status: 429 };
    act(() => { view = create(<TimelineRow item={item} context={context([failed], store)} firstInTurn last />); });
    expect(JSON.stringify(view!.toJSON())).toContain('约 30 秒后可以重试');
    const retry = view!.root.findAllByType('button').find((button) => button.props['aria-label'] === '重试这次任务')!;
    act(() => retry.props.onClick());
    expect(retryRun).toHaveBeenCalledWith('run-1');
  });
});
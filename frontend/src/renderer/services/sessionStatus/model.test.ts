import { describe, expect, it, vi } from 'vitest';
import type { AgentEvent, AgentRun } from '../../../types/runtime.js';
import { SessionStatusModel } from './model.js';

function event(type: AgentEvent['type'], id: string, data: Record<string, unknown> = {}): AgentEvent {
  return { id, runId: 'run-1', sequence: 1, type, timestamp: '2026-01-01T00:00:00Z', data };
}

function run(overrides: Partial<AgentRun> = {}): AgentRun {
  return {
    id: 'run-1', conversationId: 'conversation-1', title: 'Example', status: 'completed', phase: 'final',
    startedAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:01:00Z', lastEventSequence: 4,
    events: [event('run.completed', 'done')], ...overrides,
  };
}

describe('SessionStatusModel', () => {
  it('projects active, pending interaction, background, and terminal status from canonical runs', () => {
    const model = new SessionStatusModel();
    model.sync([
      run({ id: 'active', conversationId: 'active-c', status: 'running', background: true, events: [] }),
      run({ id: 'waiting', conversationId: 'waiting-c', status: 'waiting', events: [event('approval.required', 'approval', { approval_id: 'a1' })] }),
      run(),
    ]);
    expect(model.getSnapshot().get('active-c')).toMatchObject({ activity: 'active', background: true, unread: false });
    expect(model.getSnapshot().get('waiting-c')).toMatchObject({ activity: 'pending', pendingKind: 'approval' });
    expect(model.getSnapshot().get('conversation-1')).toMatchObject({ activity: 'completed', unread: true });
  });

  it('hydrates host acknowledgement across model reload and keeps a new run unread', () => {
    const receipts = [{ conversation_id: 'conversation-1', run_id: 'run-1' }];
    const first = new SessionStatusModel();
    first.sync([run()]);
    first.confirmReceipts(receipts);
    expect(first.getSnapshot().get('conversation-1')?.unread).toBe(false);

    const reloaded = new SessionStatusModel();
    reloaded.confirmReceipts(receipts);
    reloaded.sync([run()]);
    expect(reloaded.getSnapshot().get('conversation-1')?.unread).toBe(false);
    reloaded.sync([run({ lastEventSequence: 5 })]);
    expect(reloaded.getSnapshot().get('conversation-1')?.unread).toBe(false);
    reloaded.sync([run({ id: 'run-2', lastEventSequence: 5 })]);
    expect(reloaded.getSnapshot().get('conversation-1')?.unread).toBe(true);
  });

  it('notifies subscribers on changes but does not retain a competing run copy', () => {
    const model = new SessionStatusModel();
    const changed = vi.fn();
    model.subscribe(changed);
    model.sync([run({ status: 'running', events: [] })]);
    model.sync([run({ status: 'running', events: [] })]);
    expect(changed).toHaveBeenCalledTimes(1);
  });
});

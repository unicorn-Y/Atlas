import type { AgentEvent, AgentRun } from '../../../types/runtime.js';

export type SessionActivity = 'idle' | 'active' | 'pending' | 'completed' | 'failed' | 'cancelled';

export interface SessionStatusRecord {
  conversationId: string;
  runId: string;
  title: string;
  activity: SessionActivity;
  background: boolean;
  unread: boolean;
  pendingKind?: 'approval' | 'question' | 'plan' | 'trust' | 'input';
  updatedAt: string;
  completionId?: string;
}

export type SessionStatusSnapshot = ReadonlyMap<string, SessionStatusRecord>;

const TERMINAL = new Set(['completed', 'failed', 'cancelled']);

export interface SessionReadReceipt {
  conversation_id: string;
  run_id: string;
}

const receiptKey = (conversationId: string, runId: string) => JSON.stringify([conversationId, runId]);

/** One projection over canonical AgentRun data; only user acknowledgements are persisted. */
export class SessionStatusModel {
  private snapshot: SessionStatusSnapshot = new Map();
  private acknowledged = new Set<string>();
  private listeners = new Set<() => void>();

  getSnapshot = (): SessionStatusSnapshot => this.snapshot;
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  /** Replace the projection from the store's current run list; no parallel run state is retained. */
  sync(runs: readonly AgentRun[]): void {
    const latest = new Map<string, AgentRun>();
    for (const run of runs) {
      const previous = latest.get(run.conversationId);
      if (!previous || run.updatedAt >= previous.updatedAt) latest.set(run.conversationId, run);
    }
    const next = new Map<string, SessionStatusRecord>();
    for (const [conversationId, run] of latest) {
      const pendingKind = run.status === 'waiting' ? pendingInteraction(run.events) ?? 'input' : undefined;
      const activity: SessionActivity = pendingKind ? 'pending'
        : run.status === 'completed' ? 'completed'
          : run.status === 'failed' ? 'failed'
            : run.status === 'cancelled' ? 'cancelled'
              : !TERMINAL.has(run.status) && run.status !== 'paused' ? 'active'
                : run.status === 'paused' ? 'active' : 'idle';
      const completionId = TERMINAL.has(run.status) ? run.id : undefined;
      const unread = completionId !== undefined && !this.acknowledged.has(receiptKey(conversationId, completionId));
      next.set(conversationId, {
        conversationId, runId: run.id, title: run.title, activity,
        background: Boolean(run.background), unread, ...(pendingKind ? { pendingKind } : {}),
        updatedAt: run.updatedAt, ...(completionId ? { completionId } : {}),
      });
    }
    if (sameSnapshot(this.snapshot, next)) return;
    this.snapshot = next;
    for (const listener of [...this.listeners]) listener();
  }

  /** Apply read receipts confirmed by the host. */
  confirmReceipts(receipts: readonly SessionReadReceipt[]): void {
    for (const { conversation_id, run_id } of receipts) {
      this.acknowledged.add(receiptKey(conversation_id, run_id));
    }
    const next = new Map(this.snapshot);
    for (const [id, record] of next) {
      if (record.unread && record.completionId && this.acknowledged.has(receiptKey(id, record.completionId))) {
        next.set(id, { ...record, unread: false });
      }
    }
    if (sameSnapshot(this.snapshot, next)) return;
    this.snapshot = next;
    for (const listener of [...this.listeners]) listener();
  }
}

function pendingInteraction(events: readonly AgentEvent[]): SessionStatusRecord['pendingKind'] {
  const pending = new Map<string, SessionStatusRecord['pendingKind']>();
  for (const event of events) {
    const key = typeof event.data.approval_id === 'string' ? event.data.approval_id : event.id;
    if (event.type === 'approval.required') pending.set(key, 'approval');
    else if (event.type === 'input.required') pending.set(event.id, 'question');
    else if (event.type === 'run.plan.proposed') pending.set(event.id, 'plan');
    else if (event.type === 'rules.trust_required') pending.set(event.id, 'trust');
    else if (event.type === 'approval.responded') {
      const responded = typeof event.data.approval_id === 'string' ? event.data.approval_id
        : typeof event.data.event_id === 'string' ? event.data.event_id : event.id;
      pending.delete(responded);
    }
    else if (event.type === 'run.completed' || event.type === 'run.failed' || event.type === 'run.cancelled') pending.clear();
  }
  if (pending.size) return [...pending.values()][0];
  return undefined;
}

function sameSnapshot(left: SessionStatusSnapshot, right: SessionStatusSnapshot): boolean {
  if (left.size !== right.size) return false;
  for (const [id, value] of right) {
    const old = left.get(id);
    if (!old || old.runId !== value.runId || old.title !== value.title || old.activity !== value.activity
      || old.background !== value.background || old.unread !== value.unread || old.pendingKind !== value.pendingKind
      || old.updatedAt !== value.updatedAt || old.completionId !== value.completionId) return false;
  }
  return true;
}

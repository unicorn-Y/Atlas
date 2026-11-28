import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent, AgentRun, AgentRunPhase, AgentRunStatus } from '../../types/runtime';
import { createIncrementalTimeline, type TimelineItem } from '../components/timeline';
import { MAX_RUN_EVENTS, reduceAttemptText, trimRunEvents, type AttemptTextState } from '../services/runtimeEvents';

/**
 * Read-only conversation projection cache.
 *
 * The runtime owns the authoritative stream. This store keeps the render-ready view for one
 * conversation (ordered messages, run state, the normalized timeline, streaming attempt text)
 * and folds snapshot/delta updates into it:
 *
 * - renderers never re-fold `run.events` themselves; they read `getSnapshot(conversationId)`;
 * - snapshots (conversation switch / history reload / reconnect recovery) replace the cache;
 * - deltas are normalized events and are only applied while `seq` is contiguous. Duplicates and
 *   expired deltas are dropped, a forward jump marks the projection `stale` and reports a gap.
 *
 * Sequence/epoch are derived on the renderer because the wire does not carry a conversation
 * epoch: `epoch` is derived from the run id (`run:<id>`, or `idle`), `seq` comes from
 * `AgentEvent.sequence`. A missing sequence is treated as 0: such events are accepted by event id
 * (never by ordering) and a later snapshot always resets the baseline.
 */

export const IDLE_PROJECTION_EPOCH = 'idle';

/** Epoch of a run: a new run id is a new projection epoch; no run is the idle epoch. */
export function projectionEpochForRunId(runId: string | null | undefined): string {
  return runId ? `run:${runId}` : IDLE_PROJECTION_EPOCH;
}

export interface ProjectionRunState {
  runId: string;
  status: AgentRunStatus;
  phase: AgentRunPhase | null;
  startedAt: string;
  updatedAt: string;
  background: boolean;
  eventsTruncated: boolean;
  droppedEventCount: number;
  lastEventSequence: number;
}

/** One stored message in conversation order. `message` is the raw row the thread renders. */
export interface ProjectionMessage {
  id: string;
  /** Position in the snapshot message list (0-based), stable for the life of that snapshot. */
  index: number;
  role: string;
  content: string;
  createdAt: string;
  metadata: Record<string, unknown> | null;
  message: ConversationMessage;
}

/** Text streamed by the current run, grouped by the runtime's rebuilt attempt id. */
export interface ProjectionAttempt {
  attemptId: string;
  text: string;
  active: boolean;
}

export type ProjectionGapReason = 'sequence-gap' | 'epoch-change';

export interface ProjectionGap {
  conversationId: string;
  epoch: string;
  reason: ProjectionGapReason;
  expectedSeq: number;
  receivedSeq: number;
}

export interface ConversationProjectionSnapshot {
  conversationId: string;
  epoch: string;
  /** Last contiguous event sequence folded into this projection (0 when the stream has none). */
  seq: number;
  /** The projection missed a delta/epoch transition; deltas are refused until a snapshot resyncs. */
  stale: boolean;
  gap: ProjectionGap | null;
  /** Monotonic version of this object; lets selectors compare without deep equality. */
  revision: number;
  /** False until the first snapshot; callers should fall back to their raw history until then. */
  hasSnapshot: boolean;
  messages: readonly ProjectionMessage[];
  run: ProjectionRunState | null;
  /** Normalized nodes (user/reply/reasoning/steps/approval/hook/component/...) for this run. */
  timeline: readonly TimelineItem[];
  attempts: readonly ProjectionAttempt[];
  /** Concatenated text of the active attempts; empty once the reply completed. */
  streamingText: string;
}

/** Snapshot input for the run part: the store's AgentRun mapped down to what rendering needs. */
export interface ProjectionRunInput {
  runId: string;
  status: AgentRunStatus;
  phase?: AgentRunPhase | null;
  startedAt?: string;
  updatedAt?: string;
  background?: boolean;
  eventsTruncated?: boolean;
  droppedEventCount?: number;
  lastEventSequence?: number;
  events?: readonly AgentEvent[];
}

export interface ConversationProjectionSnapshotInput {
  /** Conversation order (the caller's current message list, usually conversationMessages). */
  messages?: readonly ConversationMessage[];
  run?: ProjectionRunInput | null;
  /** Fallback event list when the caller has no run record. */
  events?: readonly AgentEvent[];
}

export interface ProjectionStamp {
  /** `AgentEvent.sequence`; omitted/0 means the wire has no sequence for this update. */
  seq?: number | null;
  /** Run-id derived epoch; omitted keeps the current epoch. */
  epoch?: string | null;
}

export type ProjectionDeltaResult =
  | 'applied'
  | 'duplicate'
  | 'gap'
  | 'stale'
  | 'epoch-change'
  | 'no-snapshot';

export type ProjectionGapListener = (gap: ProjectionGap) => void;

const EMPTY_ITEMS: readonly TimelineItem[] = Object.freeze([]);
const EMPTY_ATTEMPTS: readonly ProjectionAttempt[] = Object.freeze([]);
const EMPTY_MESSAGES: readonly ProjectionMessage[] = Object.freeze([]);

const EMPTY_SNAPSHOT: ConversationProjectionSnapshot = Object.freeze({
  conversationId: '',
  epoch: IDLE_PROJECTION_EPOCH,
  seq: 0,
  stale: false,
  gap: null,
  revision: 0,
  hasSnapshot: false,
  messages: EMPTY_MESSAGES,
  run: null,
  timeline: EMPTY_ITEMS,
  attempts: EMPTY_ATTEMPTS,
  streamingText: '',
});

const RUN_STATUSES = new Set<AgentRunStatus>(['idle', 'planning', 'running', 'waiting', 'paused', 'completed', 'failed', 'cancelled']);
const RUN_PHASES = new Set<AgentRunPhase>(['planning', 'reasoning', 'execution', 'verification', 'final']);
const MAX_PROJECTIONS = 8;
const MAX_SEEN_EVENT_IDS = 4_096;

function sequenceOf(value: unknown): number {
  const numeric = typeof value === 'number' ? value : Number.NaN;
  return Number.isFinite(numeric) && numeric > 0 ? Math.floor(numeric) : 0;
}

function mergedSequenceRange(event: AgentEvent): [number, number] | null {
  const range = event.data?.merged_sequence_range;
  if (!Array.isArray(range) || range.length !== 2) return null;
  const first = sequenceOf(range[0]);
  const last = sequenceOf(range[1]);
  return first && last ? [Math.min(first, last), Math.max(first, last)] : null;
}

function recordOf(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function projectMessages(messages: readonly ConversationMessage[] | undefined): ProjectionMessage[] {
  const projected: ProjectionMessage[] = [];
  const seen = new Set<string>();
  for (const message of messages ?? []) {
    if (!message || typeof message !== 'object') continue;
    const id = String(message.id ?? '');
    if (!id || seen.has(id)) continue;
    seen.add(id);
    projected.push({
      id,
      index: projected.length,
      role: String(message.role ?? ''),
      content: typeof message.content === 'string' ? message.content : '',
      createdAt: String(message.created_at ?? ''),
      metadata: recordOf(message.metadata),
      message,
    });
  }
  return projected;
}

function projectRunState(input: ProjectionRunInput, seq: number): ProjectionRunState {
  const status = RUN_STATUSES.has(input.status) ? input.status : 'idle';
  const phase = input.phase && RUN_PHASES.has(input.phase) ? input.phase : null;
  const events = input.events ?? [];
  return {
    runId: input.runId,
    status,
    phase,
    startedAt: input.startedAt ?? '',
    updatedAt: input.updatedAt ?? events.at(-1)?.timestamp ?? '',
    background: Boolean(input.background),
    eventsTruncated: Boolean(input.eventsTruncated),
    droppedEventCount: input.droppedEventCount ?? 0,
    lastEventSequence: input.lastEventSequence ?? seq,
  };
}

/** Map the store's AgentRun down to the snapshot input without copying the event list. */
export function projectionRunFromAgentRun(run: AgentRun): ProjectionRunInput {
  return {
    runId: run.id,
    status: run.status,
    phase: run.phase,
    startedAt: run.startedAt,
    updatedAt: run.updatedAt,
    background: Boolean(run.background),
    eventsTruncated: Boolean(run.eventsTruncated),
    droppedEventCount: run.droppedEventCount ?? 0,
    lastEventSequence: run.lastEventSequence,
    events: run.events,
  };
}

interface AttemptFold {
  attemptState: AttemptTextState;
  currentAttemptId: string | null;
}

function foldAttemptEvent(fold: AttemptFold, event: AgentEvent): AttemptFold {
  const attemptState = reduceAttemptText(fold.attemptState, event.type, event.data);
  let currentAttemptId = fold.currentAttemptId;
  if (event.type === 'message.delta') {
    const attemptId = String(event.data.attempt_id ?? '');
    if (attemptId) currentAttemptId = attemptId;
  } else if (event.type === 'message.completed') {
    currentAttemptId = null;
  } else if (event.type === 'message.rollback') {
    const attemptId = String(event.data.attempt_id ?? '');
    if (attemptId && currentAttemptId === attemptId) currentAttemptId = null;
  }
  if (currentAttemptId && !(currentAttemptId in (attemptState.attemptChunks ?? {}))) currentAttemptId = null;
  return { attemptState, currentAttemptId };
}

function projectAttempts(fold: AttemptFold): ProjectionAttempt[] {
  const chunks = fold.attemptState.attemptChunks ?? {};
  return Object.entries(chunks).map(([attemptId, text]) => ({
    attemptId,
    text,
    active: attemptId === fold.currentAttemptId,
  }));
}

function advanceRunState(
  status: AgentRunStatus,
  phase: AgentRunPhase | null,
  event: AgentEvent,
): { status: AgentRunStatus; phase: AgentRunPhase | null } {
  const data = event.data ?? {};
  let nextStatus = status;
  let nextPhase = phase;
  if (event.type === 'run.status' && typeof data.status === 'string' && RUN_STATUSES.has(data.status as AgentRunStatus)) {
    nextStatus = data.status as AgentRunStatus;
  }
  if (event.type === 'run.phase' && typeof data.phase === 'string' && RUN_PHASES.has(data.phase as AgentRunPhase)) {
    nextPhase = data.phase as AgentRunPhase;
  }
  if (event.type === 'run.paused') nextStatus = 'paused';
  if (event.type === 'run.resumed') nextStatus = 'running';
  if (event.type === 'run.cancelled') nextStatus = 'cancelled';
  if (event.type === 'approval.required' || event.type === 'input.required'
    || event.type === 'run.plan.proposed' || event.type === 'rules.trust_required') nextStatus = 'waiting';
  if ((event.type === 'message.delta' || event.type === 'tool.started') && nextStatus === 'waiting') nextStatus = 'running';
  if (event.type === 'run.completed') { nextStatus = 'completed'; nextPhase = 'final'; }
  if (event.type === 'run.failed') nextStatus = 'failed';
  return { status: nextStatus, phase: nextPhase };
}

function deriveRunState(conversationId: string, events: readonly AgentEvent[], seq: number): ProjectionRunState | null {
  if (!events.length) return null;
  let status: AgentRunStatus = 'planning';
  let phase: AgentRunPhase | null = 'planning';
  let background = false;
  for (const event of events) {
    ({ status, phase } = advanceRunState(status, phase, event));
    if (event.type === 'run.background' && typeof event.data.background === 'boolean') background = event.data.background;
  }
  const first = events[0];
  return {
    runId: first?.runId ?? conversationId,
    status,
    phase,
    startedAt: events.find((event) => event.type === 'run.started')?.timestamp ?? first?.timestamp ?? '',
    updatedAt: events.at(-1)?.timestamp ?? '',
    background,
    eventsTruncated: false,
    droppedEventCount: 0,
    lastEventSequence: seq,
  };
}

interface ProjectionEntry {
  conversationId: string;
  epoch: string;
  seq: number;
  stale: boolean;
  gap: ProjectionGap | null;
  revision: number;
  hasSnapshot: boolean;
  messages: ProjectionMessage[];
  run: ProjectionRunState | null;
  events: AgentEvent[];
  timeline: readonly TimelineItem[];
  attempts: ProjectionAttempt[];
  attemptState: AttemptTextState;
  currentAttemptId: string | null;
  streamingText: string;
  incremental: ReturnType<typeof createIncrementalTimeline>;
  seenEventIds: Set<string>;
  snapshot: ConversationProjectionSnapshot;
}

function createEntry(conversationId: string): ProjectionEntry {
  return {
    conversationId,
    epoch: IDLE_PROJECTION_EPOCH,
    seq: 0,
    stale: false,
    gap: null,
    revision: 0,
    hasSnapshot: false,
    messages: [],
    run: null,
    events: [],
    timeline: EMPTY_ITEMS,
    attempts: [],
    attemptState: { text: '', attemptChunks: {} },
    currentAttemptId: null,
    streamingText: '',
    incremental: createIncrementalTimeline(),
    seenEventIds: new Set(),
    snapshot: EMPTY_SNAPSHOT,
  };
}

/** Replace a growing event list with the same bounded tail the store keeps. */
function boundEvents(events: AgentEvent[]): { events: AgentEvent[]; dropped: number } {
  if (events.length <= MAX_RUN_EVENTS) return { events, dropped: 0 };
  return trimRunEvents(events);
}

/**
 * Read-only projection cache with one entry per conversation. Instances are cheap: the exported
 * singleton is what the app uses; tests can create isolated stores.
 */
export class ConversationProjectionStore {
  private readonly entries = new Map<string, ProjectionEntry>();
  private readonly listeners = new Map<string, Set<() => void>>();
  private readonly gapListeners = new Set<ProjectionGapListener>();
  private readonly order: string[] = [];

  getSnapshot(conversationId: string): ConversationProjectionSnapshot {
    return this.entries.get(conversationId)?.snapshot ?? EMPTY_SNAPSHOT;
  }

  /** True once a snapshot made this conversation renderable. */
  has(conversationId: string): boolean {
    return Boolean(this.entries.get(conversationId)?.hasSnapshot);
  }

  subscribe(conversationId: string, listener: () => void): () => void {
    let set = this.listeners.get(conversationId);
    if (!set) {
      set = new Set();
      this.listeners.set(conversationId, set);
    }
    set.add(listener);
    return () => {
      const current = this.listeners.get(conversationId);
      if (!current) return;
      current.delete(listener);
      if (!current.size) this.listeners.delete(conversationId);
    };
  }

  /** Observe gap/epoch transitions; the consumer is expected to resync from a snapshot. */
  onGap(listener: ProjectionGapListener): () => void {
    this.gapListeners.add(listener);
    return () => { this.gapListeners.delete(listener); };
  }

  /**
   * Replace the projection with an authoritative snapshot (conversation switch, history reload,
   * reconnect recovery). A snapshot always wins: it resets `seq`, clears `stale` and rebuilds the
   * timeline/attempts from the provided run events.
   */
  applySnapshot(
    conversationId: string,
    snapshot: ConversationProjectionSnapshotInput,
    stamp: ProjectionStamp = {},
  ): ConversationProjectionSnapshot {
    if (!conversationId) throw new Error('conversationProjection.applySnapshot: conversationId is required');
    const entry = this.entries.get(conversationId) ?? createEntry(conversationId);
    this.entries.set(conversationId, entry);
    this.touch(conversationId);

    const input = snapshot.run ?? null;
    const events = [...(input?.events ?? snapshot.events ?? [])];
    const lastEventSeq = events.reduce((max, event) => Math.max(max, sequenceOf(event.sequence)), 0);
    const epoch = stamp.epoch ?? projectionEpochForRunId(input?.runId);
    const seq = Math.max(sequenceOf(stamp.seq), sequenceOf(input?.lastEventSequence), lastEventSeq);

    entry.epoch = epoch;
    entry.seq = seq;
    entry.stale = false;
    entry.gap = null;
    entry.hasSnapshot = true;
    entry.messages = projectMessages(snapshot.messages);
    entry.events = events;
    entry.run = input ? projectRunState({ ...input, events, lastEventSequence: seq }, seq) : deriveRunState(conversationId, events, seq);
    const folded = events.reduce<AttemptFold>(foldAttemptEvent, { attemptState: { text: '', attemptChunks: {} }, currentAttemptId: null });
    entry.attemptState = folded.attemptState;
    entry.currentAttemptId = folded.currentAttemptId;
    entry.attempts = projectAttempts(folded);
    entry.streamingText = folded.attemptState.text;
    entry.incremental = createIncrementalTimeline();
    entry.timeline = entry.incremental.project(entry.events);
    entry.seenEventIds = new Set(entry.events.map((event) => event.id).filter(Boolean));
    this.publish(entry);
    this.prune(conversationId);
    return entry.snapshot;
  }

  /**
   * Fold one normalized runtime event as a delta.
   *
   * `seq` is taken from the stamp (falling back to `event.sequence`). A delta at or below the
   * projection sequence is a duplicate/expired replay and is dropped. A forward jump marks the
   * projection stale and emits a gap; while stale, every further delta is refused until a
   * snapshot arrives. A different epoch clears the old run projection and emits an epoch gap.
   * Events without a sequence (0) are accepted by event id and never advance the baseline.
   */
  applyDelta(conversationId: string, delta: AgentEvent, stamp: ProjectionStamp = {}): ProjectionDeltaResult {
    const entry = this.entries.get(conversationId);
    if (!entry || !entry.hasSnapshot) return 'no-snapshot';

    const seq = sequenceOf(stamp.seq) || sequenceOf(delta.sequence);
    const epoch = stamp.epoch ?? entry.epoch;

    if (epoch !== entry.epoch) {
      this.changeEpoch(entry, epoch, seq);
      return 'epoch-change';
    }
    if (entry.stale) return 'stale';

    const range = mergedSequenceRange(delta);
    if (seq > 0) {
      const first = range?.[0] ?? seq;
      const last = range?.[1] ?? seq;
      if (last <= entry.seq) return 'duplicate';
      if (first > entry.seq + 1) {
        this.markGap(entry, entry.seq + 1, seq);
        return 'gap';
      }
    } else if (entry.seenEventIds.has(delta.id)) {
      return 'duplicate';
    }

    const currentRun = entry.run;
    const run = currentRun ?? {
      runId: delta.runId,
      status: 'planning' as AgentRunStatus,
      phase: null,
      startedAt: '',
      updatedAt: '',
      background: false,
      eventsTruncated: false,
      droppedEventCount: 0,
      lastEventSequence: 0,
    };
    const advanced = advanceRunState(run.status, run.phase, delta);
    const events = this.appendEvent(entry, delta);
    const folded = foldAttemptEvent({ attemptState: entry.attemptState, currentAttemptId: entry.currentAttemptId }, delta);
    const bounded = boundEvents(events.events);
    entry.events = bounded.events;
    entry.seq = seq > 0 ? Math.max(entry.seq, range?.[1] ?? seq) : entry.seq;
    entry.timeline = entry.incremental.project(entry.events);
    entry.attemptState = folded.attemptState;
    entry.currentAttemptId = folded.currentAttemptId;
    entry.attempts = projectAttempts(folded);
    entry.streamingText = folded.attemptState.text;
    entry.run = {
      ...run,
      status: advanced.status,
      phase: advanced.phase,
      background: delta.type === 'run.background' && typeof delta.data.background === 'boolean' ? delta.data.background : run.background,
      updatedAt: delta.timestamp || run.updatedAt,
      eventsTruncated: run.eventsTruncated || events.dropped + bounded.dropped > 0,
      droppedEventCount: run.droppedEventCount + events.dropped + bounded.dropped,
      lastEventSequence: entry.seq,
    };
    this.addSeenEventId(entry, delta.id);
    this.publish(entry);
    this.touch(conversationId);
    return 'applied';
  }

  /** Drop one conversation's projection (conversation deleted/closed); subscribers see EMPTY. */
  resetConversation(conversationId: string): void {
    if (!this.entries.delete(conversationId)) return;
    const at = this.order.indexOf(conversationId);
    if (at >= 0) this.order.splice(at, 1);
    this.emit(conversationId);
  }

  /** Test/teardown helper: forget every projection but keep gap listeners. */
  resetAll(): void {
    const ids = [...this.entries.keys()];
    this.entries.clear();
    this.order.length = 0;
    for (const id of ids) this.emit(id);
  }

  /** Run-id derived epoch helper for callers that only have the run id. */
  epochForRun(runId: string | null | undefined): string {
    return projectionEpochForRunId(runId);
  }

  private appendEvent(entry: ProjectionEntry, event: AgentEvent): { events: AgentEvent[]; dropped: number } {
    const seq = sequenceOf(event.sequence);
    // Argument-growth updates replace the previous preparing row for the same call.
    if (event.type === 'tool.preparing' && seq > entry.seq) {
      let previous: AgentEvent | undefined;
      for (let index = entry.events.length - 1; index >= 0; index -= 1) {
        const candidate = entry.events[index];
        if (candidate.type === 'tool.started' || candidate.type === 'run.started') break;
        if (candidate.type === 'tool.preparing'
          && candidate.data.index === event.data.index && candidate.data.attempt === event.data.attempt) {
          previous = candidate;
          break;
        }
      }
      if (previous) {
        const kept = { ...event, data: { ...event.data, started_at: previous.data.started_at ?? previous.timestamp } };
        return { events: [...entry.events.filter((candidate) => candidate !== previous), kept], dropped: 0 };
      }
    }
    return { events: [...entry.events, event], dropped: 0 };
  }

  private addSeenEventId(entry: ProjectionEntry, id: string): void {
    if (!id) return;
    entry.seenEventIds.add(id);
    while (entry.seenEventIds.size > MAX_SEEN_EVENT_IDS) {
      const oldest = entry.seenEventIds.values().next().value;
      if (oldest === undefined) break;
      entry.seenEventIds.delete(oldest);
    }
  }

  private changeEpoch(entry: ProjectionEntry, epoch: string, receivedSeq: number): void {
    const previousSeq = entry.seq;
    entry.epoch = epoch;
    entry.seq = 0;
    entry.stale = true;
    entry.gap = { conversationId: entry.conversationId, epoch, reason: 'epoch-change', expectedSeq: previousSeq, receivedSeq };
    entry.messages = [];
    entry.run = null;
    entry.events = [];
    entry.timeline = EMPTY_ITEMS;
    entry.attempts = [];
    entry.attemptState = { text: '', attemptChunks: {} };
    entry.currentAttemptId = null;
    entry.streamingText = '';
    entry.incremental = createIncrementalTimeline();
    entry.seenEventIds.clear();
    this.publish(entry);
    this.emitGap(entry.gap);
  }

  private markGap(entry: ProjectionEntry, expectedSeq: number, receivedSeq: number): void {
    entry.stale = true;
    entry.gap = { conversationId: entry.conversationId, epoch: entry.epoch, reason: 'sequence-gap', expectedSeq, receivedSeq };
    this.publish(entry);
    this.emitGap(entry.gap);
  }

  private publish(entry: ProjectionEntry): void {
    entry.revision += 1;
    entry.snapshot = Object.freeze({
      conversationId: entry.conversationId,
      epoch: entry.epoch,
      seq: entry.seq,
      stale: entry.stale,
      gap: entry.gap,
      revision: entry.revision,
      hasSnapshot: entry.hasSnapshot,
      messages: entry.messages,
      run: entry.run,
      timeline: entry.timeline,
      attempts: entry.attempts,
      streamingText: entry.streamingText,
    });
    this.emit(entry.conversationId);
  }

  private emit(conversationId: string): void {
    const listeners = this.listeners.get(conversationId);
    if (!listeners) return;
    for (const listener of [...listeners]) listener();
  }

  private emitGap(gap: ProjectionGap): void {
    for (const listener of [...this.gapListeners]) listener(gap);
  }

  private touch(conversationId: string): void {
    const at = this.order.indexOf(conversationId);
    if (at >= 0) this.order.splice(at, 1);
    this.order.push(conversationId);
  }

  private prune(activeConversationId: string): void {
    while (this.entries.size > MAX_PROJECTIONS) {
      const oldest = this.order.find((id) => id !== activeConversationId && this.entries.has(id));
      if (!oldest) break;
      this.entries.delete(oldest);
      const at = this.order.indexOf(oldest);
      if (at >= 0) this.order.splice(at, 1);
      this.emit(oldest);
    }
  }
}

/** The app-wide projection cache. */
export const conversationProjectionStore = new ConversationProjectionStore();

/** Module-level aliases so callers can depend on the store without importing the class. */
export function applyConversationSnapshot(
  conversationId: string,
  snapshot: ConversationProjectionSnapshotInput,
  stamp: ProjectionStamp = {},
): ConversationProjectionSnapshot {
  return conversationProjectionStore.applySnapshot(conversationId, snapshot, stamp);
}

export function applyConversationDelta(
  conversationId: string,
  delta: AgentEvent,
  stamp: ProjectionStamp = {},
): ProjectionDeltaResult {
  return conversationProjectionStore.applyDelta(conversationId, delta, stamp);
}

export function getConversationProjection(conversationId: string): ConversationProjectionSnapshot {
  return conversationProjectionStore.getSnapshot(conversationId);
}

export function subscribeConversationProjection(
  conversationId: string,
  listener: () => void,
): () => void {
  return conversationProjectionStore.subscribe(conversationId, listener);
}

export function onConversationProjectionGap(listener: ProjectionGapListener): () => void {
  return conversationProjectionStore.onGap(listener);
}

export { EMPTY_SNAPSHOT as EMPTY_CONVERSATION_PROJECTION };
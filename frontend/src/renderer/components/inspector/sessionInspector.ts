/**
 * Read-only projection for the Session Inspector: a merged transcript/event
 * timeline, a compact session summary, and the type vocabulary used by the
 * filter suggestions. Nothing here fetches, subscribes, or emits runtime data.
 */

import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent } from '../../../types/runtime';
import type { StatsSnapshot } from '../stats/stats-contract';
import { aggregateTotals, type StatsTotals } from '../stats/stats-aggregate';
import { DataViewTypeFilter, type DataViewFilterResult, type DataViewRow } from '../../services/uiDataView';

export type SessionTimelineKind = 'message' | 'event';

export interface SessionTimelineRow extends DataViewRow {
  /** Stable identity: message id or event id. */
  readonly key: string;
  /** Owning user-message turn, when the row belongs to one. */
  readonly parent?: string;
  readonly depth: number;
  readonly kind: SessionTimelineKind;
  /** Event type (`tool.completed`) or message role (`user`). */
  readonly type: string;
  readonly label: string;
  /** Bounded one-line preview; full payloads are read only for the selected row. */
  readonly preview: string;
  readonly timestamp: string;
  readonly message?: ConversationMessage;
  readonly event?: AgentEvent;
}

export interface SessionInspectorSummary {
  readonly turns: number;
  readonly steps: number;
  readonly messages: number;
  readonly events: number;
  readonly toolCalls: number;
  readonly failures: number;
  readonly outputTokens: number | null;
  readonly contextTokens: number | null;
  readonly cacheReadTokens: number | null;
  readonly cacheWriteTokens: number | null;
  readonly wallMs: number | null;
  readonly toolWallMs: number | null;
}

const PREVIEW_LIMIT = 140;
/** Payload text shown for one selected event; keeps detail rendering bounded. */
export const DETAIL_LIMIT = 4_000;

function textOf(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function timeOf(value: unknown): number {
  if (typeof value !== 'string') return Number.NaN;
  return Date.parse(value);
}

function messageType(message: ConversationMessage): string {
  const type = message.type ?? message.kind ?? message.event_type;
  return typeof type === 'string' && type !== '' ? type : message.role;
}

function messageParent(message: ConversationMessage): string | undefined {
  const parent = message.parent_id ?? message.parentId;
  return typeof parent === 'string' && parent !== '' ? parent : undefined;
}

function eventLabel(event: AgentEvent): string {
  const data = event.data;
  const name = textOf(data.name) || textOf(data.tool_name) || textOf(data.tool);
  const phase = textOf(data.phase);
  const status = textOf(data.status);
  const message = textOf(data.message) || textOf(data.text) || textOf(data.preview);
  const bits = [event.type, name, phase, status, message].filter((part) => part !== '');
  return bits.join(' · ');
}

function eventPreview(event: AgentEvent): string {
  const data = event.data;
  const preferred = textOf(data.message) || textOf(data.text) || textOf(data.summary)
    || textOf(data.delta) || textOf(data.name) || textOf(data.phase) || textOf(data.status);
  if (preferred !== '') return preferred.slice(0, PREVIEW_LIMIT);
  // Fallback stays cheap for large event windows: a few scalar fields instead of
  // serializing every payload. The full JSON is only produced for the selected row.
  const parts: string[] = [];
  for (const [key, value] of Object.entries(data).slice(0, 4)) {
    if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
      parts.push(`${key}=${String(value).slice(0, 40)}`);
    }
  }
  return parts.join(' ').slice(0, PREVIEW_LIMIT);
}

function messagePreview(content: unknown): string {
  const value = typeof content === 'string' ? content : content === undefined ? '' : safeJson(content);
  return value.replace(/\s+/g, ' ').trim().slice(0, PREVIEW_LIMIT);
}

/** JSON for wire payloads; never throws on a partially typed object. */
export function safeJson(value: unknown): string {
  try {
    return JSON.stringify(value, (_key, entry: unknown) => typeof entry === 'bigint' ? String(entry) : entry) ?? '';
  } catch {
    return String(value);
  }
}

interface TimelineEntry {
  readonly kind: SessionTimelineKind;
  readonly message?: ConversationMessage;
  readonly event?: AgentEvent;
  readonly time: number;
  readonly order: number;
}

/**
 * Merge the loaded transcript and current-run events into one chronological
 * timeline. Rows that follow a user message become its children, so a type
 * filter that keeps one event also keeps the turn that explains it.
 */
export function buildSessionTimeline(
  messages: readonly ConversationMessage[],
  events: readonly AgentEvent[],
): SessionTimelineRow[] {
  const entries: TimelineEntry[] = [];
  messages.forEach((message, order) => {
    entries.push({ kind: 'message', message, time: timeOf(message.created_at), order });
  });
  events.forEach((event, order) => {
    entries.push({ kind: 'event', event, time: timeOf(event.timestamp), order: messages.length + order });
  });
  entries.sort((left, right) => {
    // Missing timestamps keep source order instead of jumping to the end: the
    // transcript's own order is the only ordering information available.
    const leftTime = Number.isFinite(left.time) ? left.time : left.order;
    const rightTime = Number.isFinite(right.time) ? right.time : right.order;
    if (leftTime !== rightTime) return leftTime - rightTime;
    return left.order - right.order;
  });

  const rows: SessionTimelineRow[] = [];
  let turn: string | undefined;
  for (const entry of entries) {
    if (entry.kind === 'message' && entry.message) {
      const message = entry.message;
      const isUser = message.role === 'user';
      if (isUser) turn = message.id;
      const explicitParent = messageParent(message);
      const parent = explicitParent ?? (isUser ? undefined : turn);
      rows.push({
        key: message.id,
        ...(parent === undefined ? {} : { parent }),
        depth: parent === undefined ? 0 : 1,
        kind: 'message',
        type: messageType(message),
        label: `${message.role}${messageType(message) === message.role ? '' : ` · ${messageType(message)}`}`,
        preview: messagePreview(message.content),
        timestamp: typeof message.created_at === 'string' ? message.created_at : '',
        message,
      });
      continue;
    }
    if (entry.kind === 'event' && entry.event) {
      const event = entry.event;
      rows.push({
        key: event.id,
        ...(turn === undefined ? {} : { parent: turn }),
        depth: turn === undefined ? 0 : 1,
        kind: 'event',
        type: event.type,
        label: eventLabel(event),
        preview: eventPreview(event),
        timestamp: event.timestamp,
        event,
      });
    }
  }
  return rows;
}

/** Apply a confirmed type fragment while retaining structural ancestors. */
export function filterSessionTimeline(rows: readonly SessionTimelineRow[], query: string): DataViewFilterResult<SessionTimelineRow> {
  const types = new Map(rows.map((row) => [row.key, row.type]));
  return new DataViewTypeFilter(query).apply(rows, (key) => types.get(key));
}

/** Distinct confirmed types for the suggestion menu, sorted for scanning. */
export function sessionTypeSuggestions(rows: readonly SessionTimelineRow[]): string[] {
  return [...new Set(rows.map((row) => row.type))].sort((left, right) => left.localeCompare(right));
}

/** Compact counts/totals shown above the timeline; missing numbers stay null. */
export function summarizeSession(
  stats: StatsSnapshot | null | undefined,
  messages: readonly ConversationMessage[],
  events: readonly AgentEvent[],
): SessionInspectorSummary {
  const turns = stats?.turns ?? [];
  const totals: StatsTotals | null = turns.length > 0 ? aggregateTotals(turns) : null;
  let toolCalls = 0;
  let failures = 0;
  for (const turn of turns) {
    for (const tool of turn.tools) toolCalls += tool.count;
    for (const step of turn.steps) failures += step.toolErrors;
  }
  return {
    turns: turns.length,
    steps: stats?.stepCount ?? 0,
    messages: messages.length,
    events: events.length,
    toolCalls,
    failures,
    outputTokens: totals?.output ?? null,
    contextTokens: totals?.context ?? null,
    cacheReadTokens: totals?.cacheRead ?? null,
    cacheWriteTokens: totals?.cacheWrite ?? null,
    wallMs: totals?.wall ?? null,
    toolWallMs: totals?.toolWall ?? null,
  };
}
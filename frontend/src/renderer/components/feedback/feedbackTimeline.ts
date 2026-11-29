/** Derived event timeline for one local feedback ticket. */

import type { TicketStatus } from './FeedbackTicketsPanel';

export type FeedbackTimelineKind =
  | 'created' | 'status' | 'comment' | 'attachment' | 'attachment_removed'
  | 'diagnostics' | 'submitted';

export interface FeedbackTimelineEvent {
  readonly id: string;
  readonly kind: FeedbackTimelineKind;
  readonly at: string;
  readonly title: string;
  readonly detail?: string;
  readonly fromStatus?: TicketStatus;
  readonly toStatus?: TicketStatus;
  readonly author?: string;
}

export interface FeedbackComment {
  readonly id: string;
  readonly author: string;
  readonly body: string;
  readonly created_at: string;
}

/** One durable event from `GET /api/feedback/tickets/{id}/events`. */
export interface FeedbackServerEvent {
  readonly id: number;
  readonly ticket_id: string;
  readonly kind: FeedbackTimelineKind;
  readonly at: string;
  readonly detail: string;
  readonly from_status: string;
  readonly to_status: string;
}

export interface TimelineTicket {
  readonly id: string;
  readonly title: string;
  readonly status: TicketStatus;
  readonly created_at: string;
  readonly updated_at?: string;
  readonly attachment_paths: readonly string[];
  readonly diagnostics?: Record<string, unknown> | null;
}

const STATUS_TEXT: Record<TicketStatus, string> = {
  open: '待处理',
  in_progress: '处理中',
  pending_confirmation: '待确认',
  planned: '已排期',
  deferred: '已搁置',
  duplicate: '重复',
  rejected: '不予处理',
  resolved: '已解决',
  closed: '已关闭',
};

/** Synthetic event for a status move made in this window. */
export function statusChangeEvent(
  ticketId: string,
  fromStatus: TicketStatus,
  toStatus: TicketStatus,
  at: string,
  note = '',
): FeedbackTimelineEvent {
  return {
    id: `status-${ticketId}-${at}-${toStatus}`,
    kind: 'status',
    at,
    title: `状态：${STATUS_TEXT[fromStatus]} → ${STATUS_TEXT[toStatus]}`,
    ...(note ? { detail: note } : {}),
    fromStatus,
    toStatus,
  };
}

/** Convert a backend event row into the shared timeline shape. */
export function serverEventToTimeline(event: FeedbackServerEvent): FeedbackTimelineEvent {
  const fromStatus = event.from_status as TicketStatus | '';
  const toStatus = event.to_status as TicketStatus | '';
  return {
    id: `event-${event.ticket_id}-${event.id}`,
    kind: event.kind,
    at: event.at,
    title: event.kind === 'status'
      ? `状态：${fromStatus ? STATUS_TEXT[fromStatus as TicketStatus] : '新建'} → ${STATUS_TEXT[toStatus as TicketStatus] ?? toStatus}`
      : event.kind === 'created'
        ? '创建了工单'
        : event.kind === 'comment'
          ? '新增评论'
          : event.kind === 'attachment'
            ? '添加了附件路径'
            : event.kind === 'attachment_removed'
              ? '移除了附件路径'
            : event.kind === 'diagnostics'
              ? '更新了诊断信息'
              : '提交了反馈',
    ...(event.detail ? { detail: event.detail } : {}),
    ...(fromStatus ? { fromStatus: fromStatus as TicketStatus } : {}),
    ...(toStatus ? { toStatus: toStatus as TicketStatus } : {}),
  };
}

/** Snapshot event when a ticket is first created. */
export function createdEvent(ticket: TimelineTicket): FeedbackTimelineEvent {
  return {
    id: `created-${ticket.id}`,
    kind: 'created',
    at: ticket.created_at,
    title: '创建了工单',
    detail: ticket.title,
  };
}

/** Deterministic base timeline when no history is available from the backend. */
export function buildTicketTimeline(
  ticket: TimelineTicket,
  options: {
    readonly events?: readonly FeedbackTimelineEvent[];
    readonly comments?: readonly FeedbackComment[];
  } = {},
): FeedbackTimelineEvent[] {
  const events: FeedbackTimelineEvent[] = [createdEvent(ticket)];
  for (const [index, path] of ticket.attachment_paths.entries()) {
    events.push({
      id: `attachment-${ticket.id}-${index}`,
      kind: 'attachment',
      at: ticket.updated_at ?? ticket.created_at,
      title: '添加了附件路径',
      detail: path,
    });
  }
  if (ticket.diagnostics && Object.keys(ticket.diagnostics).length > 0) {
    events.push({
      id: `diagnostics-${ticket.id}`,
      kind: 'diagnostics',
      at: ticket.updated_at ?? ticket.created_at,
      title: '附带诊断信息',
      detail: `${Object.keys(ticket.diagnostics).length} 项`,
    });
  }
  events.push({
    id: `current-status-${ticket.id}`,
    kind: 'status',
    at: ticket.updated_at ?? ticket.created_at,
    title: `当前状态：${STATUS_TEXT[ticket.status]}`,
    toStatus: ticket.status,
  });
  for (const comment of options.comments ?? []) {
    events.push({
      id: `comment-${comment.id}`,
      kind: 'comment',
      at: comment.created_at,
      title: comment.author,
      detail: comment.body,
      author: comment.author,
    });
  }
  events.push(...(options.events ?? []));
  return dedupeTimeline(events).sort((left, right) => {
    const delta = left.at.localeCompare(right.at);
    return delta || left.id.localeCompare(right.id);
  });
}

/** Drop duplicate ids (a live status event may also be synthesized from the ticket). */
export function dedupeTimeline(events: readonly FeedbackTimelineEvent[]): FeedbackTimelineEvent[] {
  const seen = new Set<string>();
  const result: FeedbackTimelineEvent[] = [];
  for (const event of events) {
    if (seen.has(event.id)) continue;
    seen.add(event.id);
    result.push(event);
  }
  return result;
}

/** Append a status move to a per-ticket live timeline. */
export function appendStatusEvent(
  current: Readonly<Record<string, readonly FeedbackTimelineEvent[]>>,
  ticketId: string,
  fromStatus: TicketStatus,
  toStatus: TicketStatus,
  at = new Date().toISOString(),
): Record<string, readonly FeedbackTimelineEvent[]> {
  return {
    ...current,
    [ticketId]: [...(current[ticketId] ?? []), statusChangeEvent(ticketId, fromStatus, toStatus, at)],
  };
}

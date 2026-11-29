/** Local status-change notifications for feedback tickets (no OS notification side effects). */

import type { TicketStatus } from './FeedbackTicketsPanel';

export interface FeedbackStatusNotification {
  readonly id: string;
  readonly ticketId: string;
  readonly title: string;
  readonly fromStatus: TicketStatus | null;
  readonly toStatus: TicketStatus;
  readonly at: string;
  readonly read: boolean;
}

const TERMINAL: readonly TicketStatus[] = ['resolved', 'closed', 'rejected', 'duplicate'];

/**
 * Compare two status maps and emit one notification per changed ticket.
 * `previous` comes from the last poll; a missing entry means "new ticket".
 */
export function statusNotifications(
  previous: Readonly<Record<string, TicketStatus>>,
  tickets: readonly { id: string; title: string; status: TicketStatus }[],
  at = new Date().toISOString(),
): FeedbackStatusNotification[] {
  const result: FeedbackStatusNotification[] = [];
  for (const ticket of tickets) {
    const before = previous[ticket.id] ?? null;
    if (before === ticket.status) continue;
    result.push({
      id: `status-${ticket.id}-${before ?? 'new'}-${ticket.status}-${at}`,
      ticketId: ticket.id,
      title: ticket.title,
      fromStatus: before,
      toStatus: ticket.status,
      at,
      read: false,
    });
  }
  return result;
}

/** Newest first, de-duplicated by ticket + target status. */
export function mergeStatusNotifications(
  existing: readonly FeedbackStatusNotification[],
  incoming: readonly FeedbackStatusNotification[],
): FeedbackStatusNotification[] {
  const seen = new Set<string>();
  const merged: FeedbackStatusNotification[] = [];
  for (const item of [...incoming, ...existing]) {
    const key = `${item.ticketId}\u0000${item.toStatus}`;
    if (seen.has(key)) continue;
    seen.add(key);
    merged.push(item);
  }
  return merged.sort((left, right) => right.at.localeCompare(left.at));
}

export function unreadNotificationCount(notifications: readonly FeedbackStatusNotification[]): number {
  return notifications.filter((item) => !item.read).length;
}

export function markNotificationsRead(
  notifications: readonly FeedbackStatusNotification[],
  ticketId?: string,
): FeedbackStatusNotification[] {
  return notifications.map((item) => (
    !item.read && (ticketId === undefined || item.ticketId === ticketId) ? { ...item, read: true } : item
  ));
}

/** Terminal statuses deserve a stronger visual cue in a notification list. */
export function notificationTone(status: TicketStatus): 'ok' | 'brand' | 'neutral' {
  if (status === 'resolved') return 'ok';
  if (TERMINAL.includes(status)) return 'neutral';
  return 'brand';
}

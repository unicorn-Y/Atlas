import { describe, expect, it } from 'vitest';
import {
  markNotificationsRead, mergeStatusNotifications, notificationTone, statusNotifications,
  unreadNotificationCount,
} from './feedbackNotifications';

describe('feedback status notifications', () => {
  it('emits only changed tickets and marks new ones with a null previous status', () => {
    const result = statusNotifications(
      { ft_1: 'open' },
      [
        { id: 'ft_1', title: '不变', status: 'open' },
        { id: 'ft_2', title: '新工单', status: 'open' },
        { id: 'ft_3', title: '已解决', status: 'resolved' },
      ],
      '2026-11-29T12:00:00Z',
    );
    expect(result.map((item) => item.ticketId)).toEqual(['ft_2', 'ft_3']);
    expect(result[0].fromStatus).toBeNull();
    expect(result[1].toStatus).toBe('resolved');
  });

  it('dedupes by ticket and target status, newest first', () => {
    const first = statusNotifications({}, [{ id: 'ft_1', title: 'A', status: 'open' }], '2026-11-29T10:00:00Z');
    const second = statusNotifications({ ft_1: 'open' }, [{ id: 'ft_1', title: 'A', status: 'in_progress' }], '2026-11-29T11:00:00Z');
    const merged = mergeStatusNotifications(first, second);
    expect(merged).toHaveLength(2);
    expect(merged[0].toStatus).toBe('in_progress');
    expect(mergeStatusNotifications(merged, second)).toHaveLength(2);
  });

  it('counts and marks unread notifications', () => {
    const list = statusNotifications({}, [
      { id: 'ft_1', title: 'A', status: 'open' },
      { id: 'ft_2', title: 'B', status: 'resolved' },
    ]);
    expect(unreadNotificationCount(list)).toBe(2);
    const read = markNotificationsRead(list, 'ft_1');
    expect(unreadNotificationCount(read)).toBe(1);
    expect(unreadNotificationCount(markNotificationsRead(read))).toBe(0);
    expect(notificationTone('resolved')).toBe('ok');
    expect(notificationTone('in_progress')).toBe('brand');
  });
});

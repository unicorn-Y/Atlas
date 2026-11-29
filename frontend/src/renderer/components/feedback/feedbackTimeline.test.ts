import { describe, expect, it } from 'vitest';
import { appendStatusEvent, buildTicketTimeline, statusChangeEvent } from './feedbackTimeline';

const ticket = {
  id: 'ft_1',
  title: '导出失败',
  status: 'in_progress' as const,
  created_at: '2026-11-29T10:00:00Z',
  updated_at: '2026-11-29T11:00:00Z',
  attachment_paths: ['data/logs/a.log'],
  diagnostics: { route: 'export' },
};

describe('feedback ticket timeline', () => {
  it('derives creation, attachment, diagnostics and current status events', () => {
    const timeline = buildTicketTimeline(ticket);
    expect(timeline.map((event) => event.kind)).toEqual(['created', 'attachment', 'status', 'diagnostics']);
    expect(timeline[1].detail).toBe('data/logs/a.log');
    expect(timeline[2].title).toContain('处理中');
  });

  it('merges comments and status moves in chronological order', () => {
    const change = statusChangeEvent('ft_1', 'open', 'in_progress', '2026-11-29T10:30:00Z');
    const timeline = buildTicketTimeline(ticket, {
      events: [change],
      comments: [{ id: 'c1', author: 'Atlas', body: '已定位', created_at: '2026-11-29T10:45:00Z' }],
    });
    const kinds = timeline.map((event) => event.kind);
    expect(kinds[0]).toBe('created');
    expect(kinds).toContain('comment');
    expect(kinds.filter((kind) => kind === 'status').length).toBe(2);
    const times = timeline.map((event) => event.at);
    expect([...times].sort()).toEqual(times);
  });

  it('appends per-ticket status events without touching other tickets', () => {
    const state = appendStatusEvent({}, 'ft_1', 'open', 'resolved', '2026-11-29T12:00:00Z');
    expect(state.ft_1).toHaveLength(1);
    expect(state.ft_1[0].toStatus).toBe('resolved');
    expect(state.ft_2).toBeUndefined();
  });
});

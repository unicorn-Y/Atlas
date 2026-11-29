import { describe, expect, it } from 'vitest';
import {
  filterShares, paginateShares, remainingShareTime, restoreSharePayload, shareStatus, sortShares,
  type ShareSummary,
} from './shareManagement';

const NOW = Date.parse('2026-11-29T12:00:00Z');

const shares: ShareSummary[] = [
  { id: 's1', title: '有效分享', conversation_id: 'c1', created_at: '2026-11-29T10:00:00Z', expires_at: '2026-12-02T12:00:00Z' },
  { id: 's2', title: '过期分享', conversation_id: 'c2', created_at: '2026-11-20T10:00:00Z', expires_at: '2026-11-21T10:00:00Z' },
  { id: 's3', title: '撤销分享', conversation_id: 'c3', created_at: '2026-11-28T10:00:00Z', expires_at: '2026-12-28T10:00:00Z', revoked: true },
];

describe('share management helpers', () => {
  it('derives active / expired / revoked status', () => {
    expect(shares.map((share) => shareStatus(share, NOW))).toEqual(['active', 'expired', 'revoked']);
  });

  it('formats remaining lifetime', () => {
    expect(remainingShareTime(shares[0], NOW)).toBe('还剩 3 天');
    expect(remainingShareTime(shares[1], NOW)).toBe('已过期');
    expect(remainingShareTime(shares[2], NOW)).toBe('已撤销');
  });

  it('filters by status and query then sorts active first', () => {
    expect(filterShares(shares, { status: 'active' }, NOW).map((share) => share.id)).toEqual(['s1']);
    expect(filterShares(shares, { query: '过期' }, NOW).map((share) => share.id)).toEqual(['s2']);
    expect(sortShares(shares, NOW).map((share) => share.id)).toEqual(['s1', 's2', 's3']);
  });

  it('paginates with a cursor', () => {
    const page = paginateShares(shares, 0, 2);
    expect(page.items.map((share) => share.id)).toEqual(['s1', 's2']);
    expect(page.nextCursor).toBe(2);
    expect(paginateShares(shares, 2, 2).nextCursor).toBeNull();
  });

  it('builds a restore payload only when a conversation id exists', () => {
    expect(restoreSharePayload(shares[0], 90)).toEqual({ conversation_id: 'c1', title: '有效分享', retention_days: 90 });
    expect(restoreSharePayload({ id: 'x', title: '孤立分享' })).toBeNull();
  });
});

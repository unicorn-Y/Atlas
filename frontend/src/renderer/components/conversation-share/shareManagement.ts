/** Share list status, expiry copy, filtering and cursor pagination helpers. */

export interface ShareSummary {
  readonly id: string;
  readonly title: string;
  readonly conversation_id?: string;
  readonly url?: string;
  readonly created_at?: string;
  readonly expires_at?: string;
  readonly revoked?: boolean;
  readonly revoked_at?: string;
  readonly password_protected?: boolean;
}

export type ShareStatus = 'active' | 'expired' | 'revoked';

export const SHARE_PAGE_SIZE = 10;

export function shareStatus(share: ShareSummary, now: number | Date = Date.now()): ShareStatus {
  if (share.revoked || share.revoked_at) return 'revoked';
  const expires = Date.parse(String(share.expires_at ?? ''));
  if (Number.isFinite(expires) && expires <= (typeof now === 'number' ? now : now.getTime())) return 'expired';
  return 'active';
}

/** Remaining lifetime in compact Chinese ("还剩 3 天 2 小时"). */
export function remainingShareTime(share: ShareSummary, now: number | Date = Date.now()): string {
  const status = shareStatus(share, now);
  if (status === 'revoked') return '已撤销';
  if (status === 'expired') return '已过期';
  const expires = Date.parse(String(share.expires_at ?? ''));
  if (!Number.isFinite(expires)) return '长期有效';
  const millis = Math.max(0, expires - (typeof now === 'number' ? now : now.getTime()));
  const minutes = Math.floor(millis / 60_000);
  if (minutes < 1) return '不到 1 分钟';
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor((minutes % 1440) / 60);
  const mins = minutes % 60;
  if (days > 0) return `还剩 ${days} 天${hours > 0 ? ` ${hours} 小时` : ''}`;
  if (hours > 0) return `还剩 ${hours} 小时${mins > 0 ? ` ${mins} 分钟` : ''}`;
  return `还剩 ${mins} 分钟`;
}

export interface ShareFilter {
  readonly status?: ShareStatus | 'all';
  readonly query?: string;
}

export function filterShares(
  shares: readonly ShareSummary[],
  filter: ShareFilter = {},
  now: number | Date = Date.now(),
): ShareSummary[] {
  const status = filter.status ?? 'all';
  const query = filter.query?.trim().toLocaleLowerCase() ?? '';
  return shares.filter((share) => {
    if (status !== 'all' && shareStatus(share, now) !== status) return false;
    if (!query) return true;
    return `${share.title} ${share.id} ${share.conversation_id ?? ''}`.toLocaleLowerCase().includes(query);
  });
}

/** Newest first; active shares before revoked/expired when timestamps tie. */
export function sortShares(shares: readonly ShareSummary[], now: number | Date = Date.now()): ShareSummary[] {
  const rank: Record<ShareStatus, number> = { active: 0, expired: 1, revoked: 2 };
  return [...shares].sort((left, right) => {
    const statusDelta = rank[shareStatus(left, now)] - rank[shareStatus(right, now)];
    if (statusDelta) return statusDelta;
    return String(right.created_at ?? '').localeCompare(String(left.created_at ?? ''));
  });
}

export interface SharePage {
  readonly items: ShareSummary[];
  readonly cursor: number;
  readonly nextCursor: number | null;
  readonly total: number;
}

/** Cursor pagination over a filtered/sorted list; the cursor is an array offset. */
export function paginateShares(
  shares: readonly ShareSummary[],
  cursor = 0,
  pageSize = SHARE_PAGE_SIZE,
): SharePage {
  const total = shares.length;
  const start = Math.min(Math.max(0, Math.floor(cursor)), total);
  const size = Math.max(1, Math.floor(pageSize));
  const items = shares.slice(start, start + size);
  const next = start + size;
  return { items, cursor: start, nextCursor: next < total ? next : null, total };
}

/** What a "restore" action submits: a fresh share of the same conversation. */
export interface RestoreSharePayload {
  readonly conversation_id: string;
  readonly title: string;
  readonly retention_days: number;
}

export function restoreSharePayload(share: ShareSummary, retentionDays = 30): RestoreSharePayload | null {
  if (!share.conversation_id) return null;
  const days = Math.min(365, Math.max(1, Math.floor(retentionDays)));
  return { conversation_id: share.conversation_id, title: share.title, retention_days: days };
}

/** Permission model exposed by the share dialog (Atlas supports the first two today). */
export type SharePermission = 'only-me' | 'link-view' | 'link-import';

export interface SharePermissionOption {
  readonly id: SharePermission;
  readonly label: string;
  readonly description: string;
}

export const SHARE_PERMISSIONS: readonly SharePermissionOption[] = [
  { id: 'only-me', label: '仅自己可见', description: '不生成公开链接；分享保留在本机分享列表。' },
  { id: 'link-view', label: '链接只读', description: '持有链接的人可以查看选中的轮次，不能导入。' },
  { id: 'link-import', label: '链接可导入', description: '持有链接的人可以把选中的轮次导入自己的 Atlas。' },
];

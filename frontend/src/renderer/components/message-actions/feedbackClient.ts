import { localizeTable, t } from '../../services/i18n';
/**
 * HTTP client for `/api/feedback` (see `core/atlas/api/feedback_router.py`).
 *
 * A conflict is a first-class result rather than an exception: the backend's
 * compare-and-set reply carries the authoritative item, and the UI re-syncs
 * from it instead of refetching the whole conversation.
 */

export type FeedbackRating = 'positive' | 'negative';

export const FEEDBACK_REASONS = localizeTable([
  { id: 'task-result', label: '答非所问' },
  { id: 'instruction-following', label: '没按指示' },
  { id: 'product-interaction', label: '交互难用' },
  { id: 'service-stability', label: '服务不稳定' },
  { id: 'resource-cost', label: '太慢或太费' },
  { id: 'security-privacy-permission', label: '安全与隐私' },
  { id: 'other', label: '其他' },
] as const);

export type FeedbackReason = typeof FEEDBACK_REASONS[number]['id'];

export interface FeedbackItem {
  id: string;
  conversation_id: string;
  message_id: string;
  rating: FeedbackRating;
  reasons: string[];
  note: string;
  run_id?: string | null;
  trajectory_summary_id?: string | null;
  trajectory_summary?: Record<string, unknown> | null;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface FeedbackPutBody {
  conversation_id: string;
  message_id: string;
  rating: FeedbackRating;
  reasons?: string[];
  note?: string;
  run_id?: string | null;
  trajectory_summary_id?: string | null;
  trajectory_summary?: Record<string, unknown> | null;
  expected_version?: number | null;
}

export type FeedbackResult =
  | { ok: true; item: FeedbackItem }
  | { ok: false; code: 'version-conflict'; current: FeedbackItem | null; message: string }
  | { ok: false; code: 'target-not-found' | 'invalid' | 'network' | 'server'; message: string };

export type FeedbackListResult =
  | { ok: true; items: FeedbackItem[] }
  | { ok: false; message: string };

interface RawResponse {
  status: number;
  body: unknown;
}

async function request(apiBaseUrl: string, path: string, init: RequestInit & { json?: unknown } = {}): Promise<RawResponse> {
  const { json, ...rest } = init;
  const response = await fetch(`${apiBaseUrl}${path}`, {
    ...rest,
    headers: json === undefined ? rest.headers : { 'Content-Type': 'application/json', ...rest.headers },
    body: json === undefined ? rest.body : JSON.stringify(json),
  });
  let body: unknown = null;
  try { body = await response.json(); } catch { /* empty or non-JSON body */ }
  return { status: response.status, body };
}

function detailMessage(body: unknown, fallback: string): string {
  if (typeof body !== 'object' || body === null) return fallback;
  const detail = (body as { detail?: unknown }).detail;
  if (typeof detail === 'string') return detail;
  if (typeof detail === 'object' && detail !== null) {
    const code = (detail as { code?: unknown }).code;
    if (code === 'version-conflict') return t("反馈已在另一个窗口更新，已同步为最新状态。");
    if (code === 'target-not-found') return t("这条反馈已经不在了，状态已同步。");
  }
  return fallback;
}

function isItem(value: unknown): value is FeedbackItem {
  return typeof value === 'object' && value !== null
    && typeof (value as FeedbackItem).id === 'string'
    && typeof (value as FeedbackItem).message_id === 'string'
    && ((value as FeedbackItem).rating === 'positive' || (value as FeedbackItem).rating === 'negative');
}

export async function listFeedback(apiBaseUrl: string, conversationId: string): Promise<FeedbackListResult> {
  try {
    const { status, body } = await request(apiBaseUrl, `/api/feedback?conversation_id=${encodeURIComponent(conversationId)}&limit=1000`);
    if (status !== 200) return { ok: false, message: detailMessage(body, t(`读取反馈失败（HTTP ${status}）`)) };
    const items = (body as { items?: unknown }).items;
    return { ok: true, items: Array.isArray(items) ? items.filter(isItem) : [] };
  } catch (error) {
    return { ok: false, message: error instanceof Error ? error.message : t("读取反馈失败") };
  }
}

export async function putFeedback(apiBaseUrl: string, payload: FeedbackPutBody): Promise<FeedbackResult> {
  try {
    const { status, body } = await request(apiBaseUrl, '/api/feedback', { method: 'PUT', json: payload });
    if (status === 200 && isItem(body)) return { ok: true, item: body };
    if (status === 409) {
      const detail = (body as { detail?: { current?: unknown } }).detail;
      const current = detail?.current;
      return {
        ok: false,
        code: 'version-conflict',
        current: isItem(current) ? current : null,
        message: t("反馈已在另一个窗口更新，已同步为最新状态。"),
      };
    }
    if (status === 404) return { ok: false, code: 'target-not-found', message: t("这条消息不是可反馈的持久化消息。") };
    if (status === 422) return { ok: false, code: 'invalid', message: detailMessage(body, t("反馈内容不合法")) };
    return { ok: false, code: status >= 500 ? 'server' : 'invalid', message: detailMessage(body, t(`提交反馈失败（HTTP ${status}）`)) };
  } catch (error) {
    return { ok: false, code: 'network', message: error instanceof Error ? error.message : t("提交反馈失败") };
  }
}

export type FeedbackDeleteResult =
  | { ok: true; removed: FeedbackItem | null }
  | { ok: false; code: 'version-conflict'; current: FeedbackItem | null; message: string }
  | { ok: false; code: 'network' | 'server' | 'missing'; message: string };

export async function deleteFeedback(
  apiBaseUrl: string,
  conversationId: string,
  messageId: string,
  expectedVersion?: number,
): Promise<FeedbackDeleteResult> {
  const query = new URLSearchParams({ conversation_id: conversationId, message_id: messageId });
  if (expectedVersion !== undefined) query.set('expected_version', String(expectedVersion));
  try {
    const { status, body } = await request(apiBaseUrl, `/api/feedback?${query.toString()}`, { method: 'DELETE' });
    if (status === 200) return { ok: true, removed: isItem(body) ? body : null };
    if (status === 409) {
      const detail = (body as { detail?: { current?: unknown } }).detail;
      return {
        ok: false, code: 'version-conflict',
        current: isItem(detail?.current) ? detail.current : null,
        message: t("反馈已在另一个窗口更新，已同步为最新状态。"),
      };
    }
    if (status === 404) return { ok: false, code: 'missing', message: t("这条反馈已经不在了。") };
    return { ok: false, code: status >= 500 ? 'server' : 'missing', message: detailMessage(body, t(`撤销反馈失败（HTTP ${status}）`)) };
  } catch (error) {
    return { ok: false, code: 'network', message: error instanceof Error ? error.message : t("撤销反馈失败") };
  }
}

export interface FeedbackAuditRow {
  id: string;
  event: 'put' | 'delete' | string;
  at: string;
  feedback_id: string;
  conversation_id: string;
  message_id: string;
  rating: FeedbackRating;
  reasons: string[];
  note_present: boolean;
  note_length: number;
  trajectory_summary_id: string | null;
  version: number;
}

export interface FeedbackAuditSummary {
  total_events: number;
  total_items: number;
  positive: number;
  negative: number;
  by_reason: Record<string, number>;
  trajectory_linked: number;
  items: FeedbackAuditRow[];
}

export type FeedbackAuditResult =
  | { ok: true; audit: FeedbackAuditSummary }
  | { ok: false; message: string };

/** Read the append-only audit ledger (counts + newest mutations). */
export async function fetchFeedbackAudit(apiBaseUrl: string, limit = 20): Promise<FeedbackAuditResult> {
  try {
    const { status, body } = await request(apiBaseUrl, `/api/feedback/audit?limit=${limit}`);
    if (status !== 200) return { ok: false, message: detailMessage(body, t(`读取反馈审计失败（HTTP ${status}）`)) };
    const value = body as Partial<FeedbackAuditSummary>;
    return {
      ok: true,
      audit: {
        total_events: typeof value.total_events === 'number' ? value.total_events : 0,
        total_items: typeof value.total_items === 'number' ? value.total_items : 0,
        positive: typeof value.positive === 'number' ? value.positive : 0,
        negative: typeof value.negative === 'number' ? value.negative : 0,
        by_reason: typeof value.by_reason === 'object' && value.by_reason ? value.by_reason as Record<string, number> : {},
        trajectory_linked: typeof value.trajectory_linked === 'number' ? value.trajectory_linked : 0,
        items: Array.isArray(value.items) ? value.items as FeedbackAuditRow[] : [],
      },
    };
  } catch (error) {
    return { ok: false, message: error instanceof Error ? error.message : t("读取反馈审计失败") };
  }
}

export const feedbackKey = (conversationId: string, messageId: string): string => `${conversationId}\u0000${messageId}`;
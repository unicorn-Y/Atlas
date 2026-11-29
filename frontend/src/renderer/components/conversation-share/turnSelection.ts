/**
 * Turn selection for conversation sharing.
 *
 * The backend export endpoint already accepts `turn_ids` (and
 * `start_turn`/`end_turn`). These helpers turn a flat transcript into stable
 * 1-based user turns and manage the checkbox/range selection used by the
 * share dialog. Max 500 ids mirrors the backend's guard.
 */

export interface ShareTranscriptMessage {
  readonly id?: string;
  readonly role?: string;
  readonly content?: unknown;
  readonly created_at?: string;
  readonly turn_id?: string;
}

export interface ShareTurn {
  /** Stable 1-based id understood by `/api/shared/{token}/export`. */
  readonly id: string;
  /** Position (1-based) in the transcript. */
  readonly index: number;
  readonly title: string;
  readonly preview: string;
  readonly messageCount: number;
  readonly createdAt: string;
  readonly roles: readonly string[];
}

export const MAX_SHARE_TURNS = 500;

function textOf(content: unknown): string {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  const parts: string[] = [];
  for (const block of content) {
    if (!block || typeof block !== 'object') continue;
    const record = block as Record<string, unknown>;
    const text = record.text ?? record.content;
    if (typeof text === 'string' && text.trim()) parts.push(text);
  }
  return parts.join('\n');
}

function compact(value: string, limit: number): string {
  const clean = value.replace(/\s+/g, ' ').trim();
  return clean.length > limit ? `${clean.slice(0, limit).trim()}…` : clean;
}

/** Group a flat transcript into turns; a user message starts a new turn unless `turn_id` is explicit. */
export function buildShareTurns(messages: readonly ShareTranscriptMessage[]): ShareTurn[] {
  const buckets = new Map<string, ShareTranscriptMessage[]>();
  const order: string[] = [];
  let current = 0;
  for (const message of messages) {
    const role = String(message.role ?? 'assistant');
    const explicit = String(message.turn_id ?? '').trim();
    let turnId = explicit;
    if (!turnId) {
      if (role === 'user' || current === 0) current += 1;
      turnId = String(current);
    }
    if (!buckets.has(turnId)) {
      buckets.set(turnId, []);
      order.push(turnId);
    }
    buckets.get(turnId)!.push(message);
  }
  return order.map((id, position) => {
    const items = buckets.get(id) ?? [];
    const user = items.find((item) => item.role === 'user');
    const first = user ?? items[0];
    const title = compact(textOf(first?.content), 80) || `第 ${position + 1} 轮`;
    const last = items[items.length - 1];
    return {
      id,
      index: position + 1,
      title,
      preview: compact(textOf(last?.content), 160),
      messageCount: items.length,
      createdAt: String(first?.created_at ?? ''),
      roles: [...new Set(items.map((item) => String(item.role ?? 'assistant')))],
    };
  });
}

/** Toggle one turn while keeping transcript order. */
export function toggleTurnSelection(selected: ReadonlySet<string>, turnId: string): Set<string> {
  const next = new Set(selected);
  if (next.has(turnId)) next.delete(turnId);
  else next.add(turnId);
  return next;
}

/** Select or clear an inclusive 1-based range. */
export function selectTurnRange(turns: readonly ShareTurn[], first: number, last: number): Set<string> {
  const low = Math.max(1, Math.min(first, last));
  const high = Math.min(turns.length, Math.max(first, last));
  const ids = new Set<string>();
  for (const turn of turns) {
    if (turn.index >= low && turn.index <= high) ids.add(turn.id);
  }
  return ids;
}

/** Whether a selection stays within the backend's 500-id guard. */
export function validateTurnSelection(selected: ReadonlySet<string>): { ok: boolean; message: string } {
  if (selected.size === 0) return { ok: false, message: '至少选择一轮再分享。' };
  if (selected.size > MAX_SHARE_TURNS) {
    return { ok: false, message: `一次最多分享 ${MAX_SHARE_TURNS} 轮，请减少选择。` };
  }
  return { ok: true, message: '' };
}

/** Comma-joined `turn_ids` query value in transcript order. */
export function selectedTurnIds(turns: readonly ShareTurn[], selected: ReadonlySet<string>): string[] {
  return turns.filter((turn) => selected.has(turn.id)).map((turn) => turn.id);
}

/** Query string fragment accepted by the share export endpoint. */
export function turnSelectionQuery(turns: readonly ShareTurn[], selected: ReadonlySet<string>): string {
  const ids = selectedTurnIds(turns, selected);
  return ids.length ? `turn_ids=${encodeURIComponent(ids.join(','))}` : '';
}

/** Human summary for the dialog footer. */
export function turnSelectionSummary(turns: readonly ShareTurn[], selected: ReadonlySet<string>): string {
  const chosen = turns.filter((turn) => selected.has(turn.id));
  const messages = chosen.reduce((sum, turn) => sum + turn.messageCount, 0);
  if (!chosen.length) return `共 ${turns.length} 轮，尚未选择`;
  return `已选 ${chosen.length}/${turns.length} 轮 · ${messages} 条消息`;
}

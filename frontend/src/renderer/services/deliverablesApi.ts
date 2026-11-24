/**
 * Conversation deliverables: the backend already owns classification,
 * persistence (SQLite), boundary checks and the safe-open policy. This module
 * is only the thin renderer-facing read/delete/open seam so the UI never
 * re-implements path trust or launch rules.
 */
import { api } from './api';

export type DeliverableKind = 'document' | 'code' | 'image' | 'data' | 'archive' | 'other' | string;

/** One row of `GET /api/conversations/{id}/deliverables`. */
export interface DeliverableRecord {
  deliverable_id: string;
  conversation_id: string;
  run_id: string;
  path: string;
  title: string;
  summary: string;
  kind: DeliverableKind;
  mime: string;
  size: number | null;
  sha256: string;
  source_tool: string;
  presented: boolean | number;
  exists_on_disk: boolean | number;
  created_at: string;
  updated_at: string;
}

export interface DeliverableListResponse {
  conversation_id: string;
  count: number;
  deliverables: DeliverableRecord[];
}

/** Outcome of `POST /api/deliverables/open`; `downgraded` means the backend
 * moved an unsafe launch to Explorer reveal instead of executing the file. */
export interface DeliverableOpenResult {
  path: string;
  mode: string;
  requested_mode: string;
  downgraded: boolean;
  downgraded_reason: string;
  opened: boolean;
  kind: string;
}

export type DeliverableOpenMode = 'default' | 'reveal' | 'vscode';

export function listDeliverables(baseUrl: string, conversationId: string, signal?: AbortSignal): Promise<DeliverableListResponse> {
  return api(baseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/deliverables`, { signal });
}

export function deleteDeliverable(baseUrl: string, conversationId: string, deliverableId: string): Promise<{ deleted: boolean; deliverable_id: string }> {
  return api(baseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/deliverables/${encodeURIComponent(deliverableId)}`, { method: 'DELETE' });
}

export function openDeliverable(baseUrl: string, body: {
  path: string;
  mode?: DeliverableOpenMode;
  conversation_id?: string;
  deliverable_id?: string;
}, signal?: AbortSignal): Promise<DeliverableOpenResult> {
  return api(baseUrl, '/api/deliverables/open', { method: 'POST', json: body, signal });
}

export function isDeliverablePresent(record: DeliverableRecord): boolean {
  return Boolean(record.exists_on_disk);
}

/** Sort newest first while keeping the backend's order as a stable tie-break. */
export function sortDeliverables(items: readonly DeliverableRecord[]): DeliverableRecord[] {
  return [...items].sort((left, right) => (right.updated_at || right.created_at || '').localeCompare(left.updated_at || left.created_at || ''));
}

export function formatDeliverableSize(size: number | null): string {
  if (!size || size <= 0) return '';
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

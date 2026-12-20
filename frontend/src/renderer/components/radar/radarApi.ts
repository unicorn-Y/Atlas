import { api } from '../../services/api';
export type Item = {
  id: string;
  cluster_id: string;
  source_id: string;
  platform: string;
  url: string;
  title: string;
  summary: string;
  published_at: string;
  fetched_at: string;
  priority: string;
  category: string;
  score_reasons: string[];
  source_count?: number;
  is_read: boolean;
  is_starred: boolean;
  saved_to_cortex: boolean;
  mentions?: { source_id: string; platform: string; url: string; title: string }[];
};
export type Board = {
  platform: string;
  count: number;
  sources: { id: string; name: string; count: number; last_success_at: string | null }[];
  items: Item[];
};
export type Source = {
  id: string;
  name: string;
  kind: string;
  category: string;
  enabled: boolean;
  poll_interval_sec: number;
  has_credentials: boolean;
  config_json: {
    url?: string;
    bridge_url?: string;
    query?: string;
    list_id?: string;
    channels?: string[];
  };
};
export type Brief = {
  mode: string;
  window_hours: number;
  effective_window_hours: number;
  fallback_used: boolean;
  points: { cluster_id: string; text: string }[];
};
export type Health = { errors: { source_id: string; name: string; last_error: string }[] };
export type Filters = {
  priority: string;
  hours: string;
  q: string;
  category: string;
  starred_only: string;
};
export type Run = (op: () => Promise<unknown>) => Promise<void>;
export const call = <T>(base: string, path: string, method = 'GET', json?: unknown) =>
  api<T>(base, '/api/radar' + path, { method, json });
export const eid = encodeURIComponent;
export const href = (raw: string) => {
  try {
    const u = new URL(raw);
    return ['https:', 'http:'].includes(u.protocol) && !u.username && !u.password
      ? u.href
      : undefined;
  } catch {
    return undefined;
  }
};
export const sourceNames: Record<string, string> = {
  hn: 'Hacker News',
  github: 'GitHub',
  hf_papers: 'HF Papers',
  hf_models: 'HF Models',
  arxiv: 'arXiv',
  telegram: 'Telegram',
  rss: 'RSS / Atom',
  x_latest: 'X Latest',
  playwright: '授权网页',
};

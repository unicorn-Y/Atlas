/**
 * Per-workspace recent browser visits.
 *
 * Mirrors ZCode's `browserRecentVisitsStore`: at most 20 visits per scope and
 * at most 50 scopes, deduplicated by URL (re-visiting moves the entry to the
 * top).  Only HTTP(S) pages are stored; no page content, cookies or titles
 * from private schemes.
 */

export interface BrowserVisitRecord {
  url: string;
  title: string;
  origin: string;
  visitedAt: number;
}

interface VisitScopeRecord {
  updatedAt: number;
  visits: BrowserVisitRecord[];
}

interface VisitsDocument {
  version: 1;
  scopes: Record<string, VisitScopeRecord>;
}

export interface BrowserVisitStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem?(key: string): void;
}

export const BROWSER_RECENT_VISITS_KEY = 'atlas.browser.recentVisits.v1';
export const MAX_BROWSER_RECENT_VISITS = 20;
export const MAX_BROWSER_VISIT_SCOPES = 50;

/** Normalize a URL to the stable dedupe key, or null when it is not a web page. */
export function normalizeBrowserVisitUrl(value: unknown): { url: string; origin: string } | null {
  if (typeof value !== 'string' || !value.trim() || value.length > 8192) return null;
  try {
    const parsed = new URL(value.trim());
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    if (!parsed.hostname || parsed.username || parsed.password) return null;
    parsed.hash = '';
    return { url: parsed.href, origin: parsed.origin };
  } catch {
    return null;
  }
}

function memoryStorage(): BrowserVisitStorage {
  const values = new Map<string, string>();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, value); },
    removeItem: (key) => { values.delete(key); },
  };
}

function defaultStorage(): BrowserVisitStorage {
  try {
    if (typeof window !== 'undefined' && window.localStorage) return window.localStorage;
  } catch { /* privacy modes can throw on access */ }
  return memoryStorage();
}

function sanitizeRecord(raw: unknown): BrowserVisitRecord | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const normalized = normalizeBrowserVisitUrl(record.url);
  if (!normalized) return null;
  const visitedAt = typeof record.visitedAt === 'number' && Number.isFinite(record.visitedAt)
    ? record.visitedAt : 0;
  return {
    url: normalized.url,
    origin: normalized.origin,
    title: typeof record.title === 'string' ? record.title.slice(0, 200) : '',
    visitedAt,
  };
}

function sanitizeDocument(raw: unknown): VisitsDocument {
  const document: VisitsDocument = { version: 1, scopes: {} };
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return document;
  const scopes = (raw as Record<string, unknown>).scopes;
  if (!scopes || typeof scopes !== 'object' || Array.isArray(scopes)) return document;
  for (const [scope, value] of Object.entries(scopes as Record<string, unknown>)) {
    if (!scope || typeof value !== 'object' || value === null || Array.isArray(value)) continue;
    const record = value as Record<string, unknown>;
    const visits = Array.isArray(record.visits)
      ? record.visits.map(sanitizeRecord).filter((item): item is BrowserVisitRecord => item !== null)
        .slice(0, MAX_BROWSER_RECENT_VISITS)
      : [];
    if (!visits.length) continue;
    document.scopes[scope.slice(0, 500)] = {
      updatedAt: typeof record.updatedAt === 'number' && Number.isFinite(record.updatedAt) ? record.updatedAt : 0,
      visits,
    };
  }
  return document;
}

export class BrowserRecentVisitsStore {
  private readonly storage: BrowserVisitStorage;
  private readonly now: () => number;

  constructor(storage?: BrowserVisitStorage, now: () => number = Date.now) {
    this.storage = storage ?? defaultStorage();
    this.now = now;
  }

  private read(): VisitsDocument {
    try {
      const raw = this.storage.getItem(BROWSER_RECENT_VISITS_KEY);
      return raw ? sanitizeDocument(JSON.parse(raw)) : { version: 1, scopes: {} };
    } catch {
      return { version: 1, scopes: {} };
    }
  }

  private write(document: VisitsDocument): void {
    // Keep the newest scopes only; this also bounds localStorage growth.
    const entries = Object.entries(document.scopes)
      .sort((left, right) => right[1].updatedAt - left[1].updatedAt)
      .slice(0, MAX_BROWSER_VISIT_SCOPES);
    document.scopes = Object.fromEntries(entries);
    try { this.storage.setItem(BROWSER_RECENT_VISITS_KEY, JSON.stringify(document)); } catch { /* quota */ }
  }

  list(scope: string): BrowserVisitRecord[] {
    return [...(this.read().scopes[scope]?.visits ?? [])];
  }

  record(scope: string, url: unknown, title = ''): BrowserVisitRecord | null {
    const normalized = normalizeBrowserVisitUrl(url);
    if (!normalized) return null;
    const document = this.read();
    const record: BrowserVisitRecord = {
      url: normalized.url,
      origin: normalized.origin,
      title: String(title || '').slice(0, 200),
      visitedAt: this.now(),
    };
    const existing = document.scopes[scope]?.visits ?? [];
    const visits = [record, ...existing.filter((item) => item.url !== record.url)]
      .slice(0, MAX_BROWSER_RECENT_VISITS);
    document.scopes[scope] = { updatedAt: record.visitedAt, visits };
    this.write(document);
    return record;
  }

  remove(scope: string, url: string): boolean {
    const document = this.read();
    const current = document.scopes[scope];
    if (!current) return false;
    const normalized = normalizeBrowserVisitUrl(url)?.url ?? url;
    const visits = current.visits.filter((item) => item.url !== normalized);
    if (visits.length === current.visits.length) return false;
    if (visits.length) document.scopes[scope] = { ...current, visits, updatedAt: this.now() };
    else delete document.scopes[scope];
    this.write(document);
    return true;
  }

  clear(scope?: string): void {
    const document = this.read();
    if (scope === undefined) document.scopes = {};
    else delete document.scopes[scope];
    this.write(document);
  }
}

let singleton: BrowserRecentVisitsStore | null = null;

export function browserRecentVisitsStore(): BrowserRecentVisitsStore {
  if (!singleton) singleton = new BrowserRecentVisitsStore();
  return singleton;
}

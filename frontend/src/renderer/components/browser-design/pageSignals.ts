import { localizeTable, t } from '../../services/i18n';
/**
 * Continuous page signals for the design overlay.
 *
 * The guest script observes DOM mutations, layout shifts, long tasks, clicks and
 * inputs and buffers bounded events inside the page. The renderer drains that
 * buffer with `executeJavaScript` and batch-POSTs it to
 * `/api/forge/design/signals`; the guest never talks to the network itself.
 *
 * Privacy: input values are never read (only the field name, input type and
 * value length), attribute values are dropped, free text is redacted (e-mail,
 * long digit runs, bearer tokens/JWTs, URL query secrets) and everything is
 * length-capped. The same rules are applied here and again on the backend.
 */

export type PageSignalType = 'dom_mutation' | 'layout_shift' | 'long_task' | 'click' | 'input' | 'performance';

export const PAGE_SIGNAL_TYPES: PageSignalType[] = [
  'dom_mutation', 'layout_shift', 'long_task', 'click', 'input', 'performance',
];

export const MAX_BATCH_EVENTS = 200;
export const MAX_TIMELINE = 100;
export const MAX_TEXT = 80;
export const MAX_SELECTOR = 160;
export const TYPE_LIMITS: Record<PageSignalType, number> = {
  dom_mutation: 120,
  layout_shift: 40,
  long_task: 40,
  click: 40,
  input: 40,
  performance: 40,
};

export interface PageSignalEvent {
  type: PageSignalType;
  ts: number;
  target?: string;
  tag?: string;
  text?: string;
  added?: number;
  removed?: number;
  attributes?: string[];
  value?: number;
  sources?: string[];
  hadRecentInput?: boolean;
  durationMs?: number;
  name?: string;
  attribution?: string;
  inputType?: string;
  field?: string;
  valueLength?: number;
  redacted?: boolean;
  metric?: string;
}

export interface PageSignalSummary {
  total: number;
  counts: Record<PageSignalType, number>;
  layoutShiftTotal: number;
  layoutShiftMax: number;
  longTaskCount: number;
  longTaskTotalMs: number;
  longTaskMaxMs: number;
  mutations: number;
  attributeMutations: number;
  addedNodes: number;
  removedNodes: number;
  clicks: number;
  inputs: number;
  performance: Record<string, number>;
  window: { firstTs: number; lastTs: number; durationMs: number };
  redactedInputs: boolean;
}

export interface SignalBatch {
  sessionId: string;
  events: PageSignalEvent[];
  dropped: number;
}

const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g;
const URL_QUERY_RE = /(^|[\s?&])((?:token|key|secret|password|passwd|auth|session|sig|code|state)=)[^&#\s]+/gi;
const BEARER_RE = /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi;
const JWT_RE = /\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}/g;
const LONG_DIGITS_RE = /(?:\+?\d[\d\s().-]{5,}\d|\d{6,})/g;
const CONTROL_RE = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g;
const QUOTED_ATTR_RE = /(\[[^\]=\s]+)\s*=\s*(?:"[^"]*"|'[^']*'|[^\]\s]+)(\])/g;
const FIELD_RE = /^[A-Za-z0-9_\-[\].:]{0,64}$/;
const SECRET_FIELD_RE = /(pass(word|wd)?|token|secret|api[-_]?key|auth|session|cookie|credit|card|cvv|ssn)/i;
const METRIC_RE = /^[a-z][a-z0-9_-]{0,31}$/;

function asString(value: unknown, limit: number): string {
  return String(value ?? '').replace(CONTROL_RE, ' ').replace(/\s+/g, ' ').trim().slice(0, limit);
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function boundedInt(value: unknown, minimum = 0, maximum = 10_000_000): number {
  const number = Number(value);
  if (!Number.isFinite(number)) return minimum;
  return Math.max(minimum, Math.min(maximum, Math.trunc(number)));
}

function boundedFloat(value: unknown, maximum = 1e12): number {
  const number = Number(value);
  if (!Number.isFinite(number)) return 0;
  return Math.max(0, Math.min(maximum, Math.round(number * 1000) / 1000));
}

export function redactSignalText(value: unknown, limit = MAX_TEXT): string {
  let text = String(value ?? '').replace(CONTROL_RE, ' ');
  text = text.split(/\s+/).filter(Boolean).join(' ');
  text = text.replace(EMAIL_RE, '[email]');
  text = text.replace(JWT_RE, '[token]');
  text = text.replace(BEARER_RE, 'Bearer [redacted]');
  text = text.replace(URL_QUERY_RE, '$1$2[redacted]');
  text = text.replace(LONG_DIGITS_RE, '[number]');
  return text.slice(0, limit);
}

export function sanitizeSignalSelector(value: unknown, limit = MAX_SELECTOR): string {
  let text = String(value ?? '').replace(CONTROL_RE, ' ').split(/\s+/).filter(Boolean).join(' ');
  text = text.replace(QUOTED_ATTR_RE, '$1$2');
  text = redactSignalText(text, limit * 2);
  return text.slice(0, limit);
}

function signalField(value: unknown): string {
  const text = String(value ?? '').replace(CONTROL_RE, '').slice(0, 64);
  if (!FIELD_RE.test(text)) return '';
  if (SECRET_FIELD_RE.test(text)) return '[redacted]';
  return text;
}

function signalTimestamp(value: unknown, fallback: number): number {
  const number = Number(value);
  if (!Number.isFinite(number) || number <= 0) return fallback;
  return Math.max(1_000_000_000_000, Math.min(9_999_999_999_999, Math.trunc(number)));
}

/** Normalize one guest event; malformed or unknown events return null. */
export function sanitizeSignalEvent(raw: unknown, now = Date.now()): PageSignalEvent | null {
  const source = asRecord(raw);
  const rawType = asString(source.event_type ?? source.type, 40).toLowerCase();
  const type = PAGE_SIGNAL_TYPES.includes(rawType as PageSignalType)
    ? rawType as PageSignalType
    : null;
  if (!type) return null;
  const ts = signalTimestamp(source.ts ?? source.timestamp, now);

  switch (type) {
    case 'dom_mutation': {
      const attributes = asArray(source.attributes)
        .map(signalField)
        .filter(Boolean)
        .slice(0, 8);
      const single = signalField(source.attribute);
      if (single && !attributes.includes(single)) attributes.push(single);
      return {
        type,
        ts,
        target: sanitizeSignalSelector(source.target),
        added: boundedInt(source.added),
        removed: boundedInt(source.removed),
        attributes: attributes.slice(0, 8),
      };
    }
    case 'layout_shift':
      return {
        type,
        ts,
        value: boundedFloat(source.value, 1000),
        sources: asArray(source.sources)
          .map((item) => sanitizeSignalSelector(item, 80))
          .filter(Boolean)
          .slice(0, 4),
        hadRecentInput: source.had_recent_input === true || source.hadRecentInput === true,
      };
    case 'long_task':
      return {
        type,
        ts,
        durationMs: boundedFloat(source.duration, 600_000),
        name: redactSignalText(source.name, 64),
        attribution: sanitizeSignalSelector(source.attribution, 80),
      };
    case 'click':
      return {
        type,
        ts,
        target: sanitizeSignalSelector(source.target),
        tag: redactSignalText(source.tag, 32).toLowerCase(),
        text: redactSignalText(source.text, MAX_TEXT),
        redacted: true,
      };
    case 'input':
      return {
        type,
        ts,
        target: sanitizeSignalSelector(source.target),
        tag: redactSignalText(source.tag, 32).toLowerCase(),
        inputType: redactSignalText(source.input_type ?? source.type, 32).toLowerCase(),
        field: signalField(source.field),
        valueLength: boundedInt(source.value_length ?? source.valueLength),
        redacted: true,
      };
    case 'performance': {
      const rawMetric = asString(source.metric, 32).toLowerCase();
      if (!METRIC_RE.test(rawMetric)) return null;
      const metric = ['ttfb', 'fcp', 'lcp', 'cls', 'tbt', 'dom_content_loaded', 'load', 'inp'].includes(rawMetric)
        ? rawMetric
        : 'custom';
      return {
        type,
        ts,
        metric,
        value: boundedFloat(source.value),
        name: metric === 'custom' ? redactSignalText(source.name, 64) : '',
      };
    }
    default:
      return null;
  }
}

/** Bound, de-duplicate-free normalization of one drained guest buffer. */
export function normalizeSignalBatch(raw: unknown, sessionId: string, now = Date.now()): SignalBatch {
  const rows = asArray(raw);
  const counts = new Map<PageSignalType, number>();
  const events: PageSignalEvent[] = [];
  let dropped = Math.max(0, rows.length - MAX_BATCH_EVENTS);
  for (const row of rows.slice(0, MAX_BATCH_EVENTS)) {
    const event = sanitizeSignalEvent(row, now);
    if (!event) { dropped += 1; continue; }
    if ((counts.get(event.type) ?? 0) >= TYPE_LIMITS[event.type]) { dropped += 1; continue; }
    counts.set(event.type, (counts.get(event.type) ?? 0) + 1);
    events.push(event);
  }
  return { sessionId: sessionId.slice(0, 64), events, dropped };
}

/** Exact snake_case body accepted by POST /api/forge/design/signals. */
export function createSignalsRequestBody(batch: SignalBatch): {
  session_id: string;
  events: Array<Record<string, unknown>>;
} {
  return {
    session_id: batch.sessionId,
    events: batch.events.slice(0, MAX_BATCH_EVENTS).map((event) => ({
      type: event.type,
      ts: event.ts,
      target: event.target ?? '',
      tag: event.tag ?? '',
      text: event.text ?? '',
      added: event.added ?? 0,
      removed: event.removed ?? 0,
      attributes: event.attributes ?? [],
      value: event.value ?? 0,
      sources: event.sources ?? [],
      had_recent_input: event.hadRecentInput === true,
      duration: event.durationMs ?? 0,
      name: event.name ?? '',
      attribution: event.attribution ?? '',
      input_type: event.inputType ?? '',
      field: event.field ?? '',
      value_length: event.valueLength ?? 0,
      metric: event.metric ?? '',
    })),
  };
}

export function summarizeSignals(events: PageSignalEvent[]): PageSignalSummary {
  const counts = Object.fromEntries(PAGE_SIGNAL_TYPES.map((type) => [type, 0])) as Record<PageSignalType, number>;
  const layoutValues: number[] = [];
  const longTasks: number[] = [];
  const performance: Record<string, number> = {};
  const timestamps: number[] = [];
  let mutations = 0;
  let attributeMutations = 0;
  let addedNodes = 0;
  let removedNodes = 0;
  for (const event of events) {
    counts[event.type] += 1;
    if (event.ts > 0) timestamps.push(event.ts);
    if (event.type === 'layout_shift') layoutValues.push(event.value ?? 0);
    if (event.type === 'long_task') longTasks.push(event.durationMs ?? 0);
    if (event.type === 'dom_mutation') {
      mutations += 1;
      if (event.attributes?.length) attributeMutations += 1;
      addedNodes += event.added ?? 0;
      removedNodes += event.removed ?? 0;
    }
    if (event.type === 'performance' && event.metric && event.metric !== 'custom') {
      performance[event.metric] = event.value ?? 0;
    }
  }
  const firstTs = timestamps.length ? Math.min(...timestamps) : 0;
  const lastTs = timestamps.length ? Math.max(...timestamps) : 0;
  return {
    total: events.length,
    counts,
    layoutShiftTotal: round(layoutValues.reduce((sum, value) => sum + value, 0), 3),
    layoutShiftMax: round(Math.max(0, ...layoutValues), 3),
    longTaskCount: longTasks.length,
    longTaskTotalMs: round(longTasks.reduce((sum, value) => sum + value, 0), 1),
    longTaskMaxMs: round(Math.max(0, ...longTasks), 1),
    mutations,
    attributeMutations,
    addedNodes,
    removedNodes,
    clicks: counts.click,
    inputs: counts.input,
    performance,
    window: { firstTs, lastTs, durationMs: Math.max(0, lastTs - firstTs) },
    redactedInputs: true,
  };
}

function round(value: number, digits: number): number {
  const factor = 10 ** digits;
  return Math.round(value * factor) / factor;
}

/** Map the backend summary (snake_case) onto UI state. */
export function toPageSignalSummary(raw: unknown): PageSignalSummary | null {
  const source = asRecord(raw);
  if (!Object.keys(source).length) return null;
  const counts = asRecord(source.counts);
  const mappedCounts = Object.fromEntries(PAGE_SIGNAL_TYPES.map((type) => [
    type, boundedInt(counts[type]),
  ])) as Record<PageSignalType, number>;
  const performanceRaw = asRecord(source.performance);
  const performance: Record<string, number> = {};
  for (const [key, value] of Object.entries(performanceRaw).slice(0, 16)) {
    if (METRIC_RE.test(key)) performance[key] = boundedFloat(value);
  }
  const windowRaw = asRecord(source.window);
  return {
    total: boundedInt(source.total),
    counts: mappedCounts,
    layoutShiftTotal: boundedFloat(source.layout_shift_total, 1000),
    layoutShiftMax: boundedFloat(source.layout_shift_max, 1000),
    longTaskCount: boundedInt(source.long_task_count),
    longTaskTotalMs: boundedFloat(source.long_task_total_ms, 1e9),
    longTaskMaxMs: boundedFloat(source.long_task_max_ms, 600_000),
    mutations: boundedInt(source.mutations),
    attributeMutations: boundedInt(source.attribute_mutations),
    addedNodes: boundedInt(source.added_nodes),
    removedNodes: boundedInt(source.removed_nodes),
    clicks: boundedInt(source.clicks),
    inputs: boundedInt(source.inputs),
    performance,
    window: {
      firstTs: boundedInt(windowRaw.first_ts, 0, 9_999_999_999_999),
      lastTs: boundedInt(windowRaw.last_ts, 0, 9_999_999_999_999),
      durationMs: boundedInt(windowRaw.duration_ms, 0, 86_400_000),
    },
    redactedInputs: source.redacted_inputs !== false,
  };
}

export const SIGNAL_TYPE_LABELS: Record<PageSignalType, string> = localizeTable({
  dom_mutation: 'DOM 变更',
  layout_shift: '布局偏移',
  long_task: '长任务',
  click: '点击',
  input: '输入',
  performance: '性能',
});

export function formatSignalSummary(summary: PageSignalSummary | null): string {
  if (!summary || !summary.total) return t("尚无页面信号");
  const parts = [
    `DOM 变更 ${summary.mutations}`,
    `布局偏移 ${summary.layoutShiftTotal.toFixed(2)}`,
    `长任务 ${summary.longTaskCount}${summary.longTaskCount ? `（最长 ${Math.round(summary.longTaskMaxMs)}ms）` : ''}`,
    `点击 ${summary.clicks}`,
    `输入 ${summary.inputs}`,
  ];
  const metrics = Object.entries(summary.performance)
    .filter(([, value]) => Number.isFinite(value))
    .slice(0, 3)
    .map(([metric, value]) => `${metric.toUpperCase()} ${Math.round(value)}`);
  return [...parts, ...metrics].join(' · ');
}

export function signalEventLabel(event: PageSignalEvent): string {
  const type = SIGNAL_TYPE_LABELS[event.type] ?? event.type;
  switch (event.type) {
    case 'dom_mutation':
      return `${type} · ${event.target || 'document'} +${event.added ?? 0}/-${event.removed ?? 0}`;
    case 'layout_shift':
      return `${type} · ${(event.value ?? 0).toFixed(3)}${event.target ? ` · ${event.target}` : ''}`;
    case 'long_task':
      return `${type} · ${Math.round(event.durationMs ?? 0)}ms`;
    case 'click':
      return `${type} · ${event.text || event.target || 'element'}`;
    case 'input':
      return t(`${type} · ${event.field || event.target || 'field'}（${event.valueLength ?? 0} 字符，已脱敏）`);
    case 'performance':
      return `${type} · ${(event.metric ?? '').toUpperCase()} ${Math.round(event.value ?? 0)}`;
    default:
      return type;
  }
}

/** `+1.2s` since the first retained event; stable across renders. */
export function signalRelativeTime(ts: number, firstTs: number): string {
  if (!ts || !firstTs) return '';
  const seconds = Math.max(0, (ts - firstTs) / 1000);
  return `+${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)}s`;
}

export function createSignalSessionId(): string {
  return `sig-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

/**
 * Guest collector. Buffers bounded events only; it has no network access, does
 * not read input values and removes itself on stop.
 */
export const PAGE_SIGNALS_SCRIPT = String.raw`(() => {
  const KEY = '__atlasPageSignals';
  const previous = window[KEY];
  if (previous && typeof previous.stop === 'function') { try { previous.stop(); } catch (error) {} }
  const MAX_EVENTS = 400;
  const TYPE_LIMITS = { dom_mutation: 120, layout_shift: 40, long_task: 40, click: 40, input: 40, performance: 40 };
  let events = [];
  let counts = Object.create(null);
  let stopped = false;

  const clip = (value, limit) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim().slice(0, limit);
  const selector = (node) => {
    let el = node && node.nodeType === 3 ? node.parentElement : node;
    if (!el || el.nodeType !== 1) return '';
    const parts = [];
    for (let depth = 0; el && el.nodeType === 1 && depth < 4; depth += 1, el = el.parentElement) {
      if (el.id) { parts.unshift('#' + el.id); break; }
      let part = el.tagName.toLowerCase();
      if (el.classList && el.classList.length) part += '.' + Array.from(el.classList).slice(0, 2).join('.');
      if (el.parentElement) {
        const siblings = Array.from(el.parentElement.children).filter((item) => item.tagName === el.tagName);
        if (siblings.length > 1) part += ':nth-of-type(' + (siblings.indexOf(el) + 1) + ')';
      }
      parts.unshift(part);
    }
    return parts.join(' > ').slice(0, 160);
  };
  const sensitive = /pass|token|secret|api|auth|session|cookie|card|cvv|ssn/i;
  const push = (event) => {
    if (stopped) return;
    const type = event.type;
    const limit = TYPE_LIMITS[type] || 40;
    if ((counts[type] || 0) >= limit) return;
    counts[type] = (counts[type] || 0) + 1;
    event.ts = Date.now();
    events.push(event);
    if (events.length > MAX_EVENTS) events.splice(0, events.length - MAX_EVENTS);
  };

  const mutationObserver = new MutationObserver((records) => {
    for (const record of records) {
      if (record.type === 'attributes') {
        push({ type: 'dom_mutation', target: selector(record.target), attributes: [record.attributeName || ''], added: 0, removed: 0 });
      } else {
        push({ type: 'dom_mutation', target: selector(record.target), added: record.addedNodes ? record.addedNodes.length : 0, removed: record.removedNodes ? record.removedNodes.length : 0, attributes: [] });
      }
    }
  });
  mutationObserver.observe(document.documentElement, {
    subtree: true, childList: true, attributes: true,
    attributeFilter: ['class', 'style', 'hidden', 'aria-hidden', 'data-state']
  });

  const layoutObserver = new PerformanceObserver((list) => {
    for (const entry of list.getEntries()) {
      if (entry.hadRecentInput) continue;
      push({
        type: 'layout_shift', value: entry.value,
        sources: Array.from(entry.sources || []).slice(0, 4).map((source) => selector(source.node)),
        hadRecentInput: false
      });
    }
  });
  try { layoutObserver.observe({ type: 'layout-shift', buffered: true }); } catch (error) {}
  const taskObserver = new PerformanceObserver((list) => {
    for (const entry of list.getEntries()) {
      push({
        type: 'long_task', duration: entry.duration, name: clip(entry.name, 64),
        attribution: selector(entry.attribution && entry.attribution[0] ? entry.attribution[0].container : null)
      });
    }
  });
  try { taskObserver.observe({ type: 'longtask', buffered: true }); } catch (error) {}

  try {
    const navigation = performance.getEntriesByType('navigation')[0];
    if (navigation) {
      push({ type: 'performance', metric: 'ttfb', value: navigation.responseStart });
      push({ type: 'performance', metric: 'dom_content_loaded', value: navigation.domContentLoadedEventEnd });
      push({ type: 'performance', metric: 'load', value: navigation.loadEventEnd });
    }
    for (const paint of performance.getEntriesByType('paint')) {
      if (paint.name === 'first-contentful-paint') push({ type: 'performance', metric: 'fcp', value: paint.startTime });
    }
  } catch (error) {}

  const click = (event) => {
    const target = event.target instanceof Element
      ? (event.target.closest('button,a,[role=button],input,select,textarea,label') || event.target)
      : null;
    if (!target) return;
    push({
      type: 'click', target: selector(target), tag: target.tagName.toLowerCase(),
      text: clip(target.getAttribute('aria-label') || target.innerText || target.textContent || '', 80)
    });
  };
  const input = (event) => {
    const target = event.target;
    if (!(target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || target instanceof HTMLSelectElement)) return;
    const field = clip(target.getAttribute('name') || target.id || '', 64);
    push({
      type: 'input', target: selector(target), tag: target.tagName.toLowerCase(),
      input_type: clip(target.getAttribute('type') || target.tagName, 32).toLowerCase(),
      field: sensitive.test(field) ? '[redacted]' : field,
      value_length: String(target.value == null ? '' : target.value).length
    });
  };
  addEventListener('click', click, true);
  addEventListener('input', input, true);

  const api = {
    drain: () => { const rows = events; events = []; counts = Object.create(null); return rows; },
    stop: () => {
      if (stopped) return;
      stopped = true;
      mutationObserver.disconnect();
      layoutObserver.disconnect();
      taskObserver.disconnect();
      removeEventListener('click', click, true);
      removeEventListener('input', input, true);
      if (window[KEY] === api) delete window[KEY];
    },
    stats: () => ({ buffered: events.length, stopped })
  };
  window[KEY] = api;
  return true;
})()`;

/** Drain everything buffered since the last drain. */
export const PAGE_SIGNALS_DRAIN = String.raw`(() => {
  const api = window.__atlasPageSignals;
  if (!api || typeof api.drain !== 'function') return [];
  try { return api.drain(); } catch (error) { return []; }
})()`;

/** Drain the tail, stop observers/listeners and remove the page hook. */
export const PAGE_SIGNALS_STOP = String.raw`(() => {
  const api = window.__atlasPageSignals;
  if (!api) return [];
  let rows = [];
  try { rows = typeof api.drain === 'function' ? api.drain() : []; } catch (error) { rows = []; }
  try { if (typeof api.stop === 'function') api.stop(); } catch (error) {}
  delete window.__atlasPageSignals;
  return Array.isArray(rows) ? rows : [];
})()`;
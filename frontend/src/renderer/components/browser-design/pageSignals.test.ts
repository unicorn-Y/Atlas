import { describe, expect, it } from 'vitest';
import {
  MAX_BATCH_EVENTS,
  PAGE_SIGNALS_DRAIN,
  PAGE_SIGNALS_SCRIPT,
  PAGE_SIGNALS_STOP,
  TYPE_LIMITS,
  createSignalsRequestBody,
  createSignalSessionId,
  formatSignalSummary,
  normalizeSignalBatch,
  redactSignalText,
  sanitizeSignalEvent,
  sanitizeSignalSelector,
  signalEventLabel,
  signalRelativeTime,
  summarizeSignals,
  toPageSignalSummary,
  type PageSignalEvent,
} from './pageSignals';

const NOW = 1_700_000_000_000;

describe('page signal normalization and redaction', () => {
  it('redacts identifiers in free text and caps length', () => {
    const text = redactSignalText(
      'mail a@b.com token=supersecret Bearer abcdefghijklmnop 123456789 ' + 'x'.repeat(200),
    );
    expect(text).toContain('[email]');
    expect(text).toContain('[number]');
    expect(text).toContain('Bearer [redacted]');
    expect(text).toContain('token=[redacted]');
    expect(text).not.toContain('a@b.com');
    expect(text).not.toContain('supersecret');
    expect(text.length).toBeLessThanOrEqual(80);
    expect(redactSignalText('eyJhbGciOi.eyJzdWIiOi.SflKxwRJSM')).toContain('[token]');
  });

  it('drops attribute values from selectors', () => {
    expect(sanitizeSignalSelector('button[data-email="a@b.com"] > span')).toBe('button[data-email] > span');
    expect(sanitizeSignalSelector('a[href=\'https://x.test/?token=1\']')).toBe('a[href]');
  });

  it('never keeps input values, only shape and length', () => {
    const event = sanitizeSignalEvent({
      type: 'input',
      target: '#password',
      input_type: 'password',
      field: 'password',
      value: 'hunter2',
      value_length: 7,
      ts: NOW,
    }, NOW);
    expect(event).not.toBeNull();
    expect(event).not.toHaveProperty('value');
    expect(event!.value).toBeUndefined();
    expect(event).toMatchObject({
      type: 'input', field: '[redacted]', inputType: 'password', valueLength: 7, redacted: true,
    });
  });

  it('normalizes every supported type and rejects unknown/malformed events', () => {
    expect(sanitizeSignalEvent({ type: 'dom_mutation', target: 'div', added: 3, removed: '1', attribute: 'class' }, NOW))
      .toMatchObject({ type: 'dom_mutation', added: 3, removed: 1, attributes: ['class'] });
    expect(sanitizeSignalEvent({ type: 'layout_shift', value: 0.25, sources: ['div'], hadRecentInput: true }, NOW))
      .toMatchObject({ type: 'layout_shift', value: 0.25, hadRecentInput: true });
    expect(sanitizeSignalEvent({ type: 'long_task', duration: 120, name: 'task-123456' }, NOW))
      .toMatchObject({ type: 'long_task', durationMs: 120 });
    expect(sanitizeSignalEvent({ type: 'click', target: 'button', tag: 'BUTTON', text: 'Pay 123456' }, NOW))
      .toMatchObject({ type: 'click', tag: 'button', text: 'Pay [number]' });
    expect(sanitizeSignalEvent({ type: 'performance', metric: 'fcp', value: 320 }, NOW))
      .toMatchObject({ type: 'performance', metric: 'fcp', value: 320 });
    expect(sanitizeSignalEvent({ type: 'performance', metric: 'not a metric!', value: 1 }, NOW)).toBeNull();
    expect(sanitizeSignalEvent({ type: 'screen_recording' }, NOW)).toBeNull();
    expect(sanitizeSignalEvent('nope', NOW)).toBeNull();
  });

  it('bounds a drained batch by total and per-type quotas', () => {
    const rows: unknown[] = [];
    for (let index = 0; index < 120; index += 1) rows.push({ type: 'dom_mutation', added: 1, ts: NOW + index });
    for (let index = 0; index < 40; index += 1) rows.push({ type: 'layout_shift', value: 0.01, ts: NOW + index });
    for (let index = 0; index < 40; index += 1) rows.push({ type: 'long_task', duration: 60, ts: NOW + index });
    for (let index = 0; index < 30; index += 1) rows.push({ type: 'click', text: `button ${index}`, ts: NOW + index });
    const batch = normalizeSignalBatch(rows, 'sig-1', NOW);
    expect(batch.events.length).toBe(MAX_BATCH_EVENTS);
    expect(batch.dropped).toBe(rows.length - MAX_BATCH_EVENTS);
    const clicks = normalizeSignalBatch(Array.from({ length: 80 }, () => ({ type: 'click', text: 'x' })), 'sig-1', NOW);
    expect(clicks.events.length).toBe(TYPE_LIMITS.click);
    expect(clicks.dropped).toBe(80 - TYPE_LIMITS.click);
    expect(normalizeSignalBatch([{ type: 'bogus' }], 'sig-1', NOW).dropped).toBe(1);
  });

  it('serializes the snake_case batch contract without values', () => {
    const batch = normalizeSignalBatch([
      { type: 'input', target: '#email', field: 'email', value: 'secret', value_length: 6 },
      { type: 'layout_shift', value: 0.1, hadRecentInput: false },
    ], 'sig-2', NOW);
    const body = createSignalsRequestBody(batch);
    expect(body.session_id).toBe('sig-2');
    expect(body.events[0]).toMatchObject({
      type: 'input', target: '#email', field: 'email', value_length: 6,
    });
    expect(JSON.stringify(body)).not.toContain('secret');
    expect(body.events[1]).toMatchObject({ type: 'layout_shift', value: 0.1 });
  });

  it('summarizes counts, layout shift, long tasks and metrics', () => {
    const events: PageSignalEvent[] = [
      { type: 'dom_mutation', ts: 1, added: 2, removed: 1, attributes: ['class'] },
      { type: 'layout_shift', ts: 2, value: 0.1 },
      { type: 'layout_shift', ts: 3, value: 0.25 },
      { type: 'long_task', ts: 4, durationMs: 120 },
      { type: 'click', ts: 5 },
      { type: 'input', ts: 6, valueLength: 3 },
      { type: 'performance', ts: 7, metric: 'fcp', value: 320 },
    ];
    const summary = summarizeSignals(events);
    expect(summary).toMatchObject({
      total: 7, mutations: 1, attributeMutations: 1, addedNodes: 2, removedNodes: 1,
      layoutShiftTotal: 0.35, layoutShiftMax: 0.25,
      longTaskCount: 1, longTaskMaxMs: 120, clicks: 1, inputs: 1,
      redactedInputs: true,
    });
    expect(summary.performance).toEqual({ fcp: 320 });
    expect(summary.window).toEqual({ firstTs: 1, lastTs: 7, durationMs: 6 });
    expect(formatSignalSummary(summary)).toContain('DOM 变更 1');
    expect(formatSignalSummary(null)).toBe('尚无页面信号');
  });

  it('maps the backend summary and formats timeline rows', () => {
    const mapped = toPageSignalSummary({
      total: 4,
      counts: { click: 2, input: 1, layout_shift: 1 },
      layout_shift_total: 0.3,
      layout_shift_max: 0.3,
      long_task_count: 0,
      mutations: 2,
      clicks: 2,
      inputs: 1,
      performance: { fcp: 300 },
      window: { first_ts: 10, last_ts: 20, duration_ms: 10 },
      redacted_inputs: true,
    });
    expect(mapped).toMatchObject({
      total: 4, clicks: 2, inputs: 1, layoutShiftTotal: 0.3, redactedInputs: true,
      performance: { fcp: 300 },
    });
    expect(mapped!.counts.dom_mutation).toBe(0);
    expect(toPageSignalSummary({})).toBeNull();

    expect(signalEventLabel({ type: 'input', ts: 1, field: 'email', valueLength: 4 }))
      .toContain('已脱敏');
    expect(signalEventLabel({ type: 'long_task', ts: 1, durationMs: 120 })).toContain('120ms');
    expect(signalEventLabel({ type: 'performance', ts: 1, metric: 'lcp', value: 2500 })).toContain('LCP');
    expect(signalRelativeTime(1200, 1000)).toBe('+0.2s');
    expect(signalRelativeTime(0, 1000)).toBe('');
  });

  it('creates a valid, bounded session id', () => {
    const id = createSignalSessionId();
    expect(id).toMatch(/^sig-[a-z0-9]+-[a-z0-9]{2,8}$/);
    expect(id.length).toBeLessThanOrEqual(64);
  });
});

describe('page signal guest scripts', () => {
  it('observes DOM mutations, layout shifts, long tasks, clicks and inputs', () => {
    expect(PAGE_SIGNALS_SCRIPT).toContain('MutationObserver');
    expect(PAGE_SIGNALS_SCRIPT).toContain('PerformanceObserver');
    expect(PAGE_SIGNALS_SCRIPT).toContain('layout-shift');
    expect(PAGE_SIGNALS_SCRIPT).toContain('longtask');
    expect(PAGE_SIGNALS_SCRIPT).toContain('value_length');
    expect(PAGE_SIGNALS_SCRIPT).toContain('__atlasPageSignals');
    expect(PAGE_SIGNALS_SCRIPT).toContain('TYPE_LIMITS');
    expect(PAGE_SIGNALS_DRAIN).toContain('drain');
    expect(PAGE_SIGNALS_STOP).toContain('stop');
    for (const script of [PAGE_SIGNALS_SCRIPT, PAGE_SIGNALS_DRAIN, PAGE_SIGNALS_STOP]) {
      expect(script).not.toMatch(/fetch\(|XMLHttpRequest|sendBeacon|localStorage|writeFile/);
    }
  });
});
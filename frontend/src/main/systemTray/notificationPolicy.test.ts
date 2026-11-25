import { describe, expect, it } from 'vitest';
import {
  NotificationPolicy,
  isQuietTimeAt,
  notificationDedupeKey,
  type NotificationInput,
  type NotificationPreferences,
} from './notificationPolicy.js';

const PREFERENCES: NotificationPreferences = {
  enabled: true,
  level: 'all',
  categories: { completion: true, failure: true, approval: true, question: true, background: true },
  completionMode: 'always',
  sound: true,
  focusMode: false,
  quietHours: { enabled: false, start: '22:00', end: '08:00' },
};

function preferences(patch: Partial<NotificationPreferences> = {}): NotificationPreferences {
  return {
    ...PREFERENCES,
    ...patch,
    categories: { ...PREFERENCES.categories, ...patch.categories },
    quietHours: { ...PREFERENCES.quietHours, ...patch.quietHours },
  };
}

function input(patch: Partial<NotificationInput> = {}): NotificationInput {
  return { kind: 'failure', title: '任务失败', body: '发生了错误', ...patch };
}

function makePolicy(options: {
  prefs?: NotificationPreferences;
  now?: () => number;
  focused?: () => boolean;
  minIntervalMs?: number;
  dedupeWindowMs?: number;
  maxPerWindow?: number;
  budgetWindowMs?: number;
  focusedExemptKinds?: NotificationInput['kind'][];
} = {}) {
  let prefs = options.prefs ?? preferences();
  const policy = new NotificationPolicy({
    preferences: () => prefs,
    now: options.now ?? (() => 1_000_000),
    isFocused: options.focused ?? (() => false),
    minIntervalMs: options.minIntervalMs,
    dedupeWindowMs: options.dedupeWindowMs,
    maxPerWindow: options.maxPerWindow,
    budgetWindowMs: options.budgetWindowMs,
    focusedExemptKinds: options.focusedExemptKinds,
  });
  return { policy, setPreferences: (next: NotificationPreferences) => { prefs = next; } };
}

describe('isQuietTimeAt', () => {
  it('handles same-day and cross-midnight ranges', () => {
    const noon = new Date(2026, 0, 1, 12, 0).getTime();
    expect(isQuietTimeAt(noon, '09:00', '13:00')).toBe(true);
    expect(isQuietTimeAt(noon, '13:00', '18:00')).toBe(false);
    const late = new Date(2026, 0, 1, 23, 30).getTime();
    expect(isQuietTimeAt(late, '22:00', '08:00')).toBe(true);
    const early = new Date(2026, 0, 1, 7, 0).getTime();
    expect(isQuietTimeAt(early, '22:00', '08:00')).toBe(true);
    const afternoon = new Date(2026, 0, 1, 15, 0).getTime();
    expect(isQuietTimeAt(afternoon, '22:00', '08:00')).toBe(false);
    expect(isQuietTimeAt(noon, '10:00', '10:00')).toBe(true);
    expect(isQuietTimeAt(noon, 'bad', '08:00')).toBe(false);
  });
});

describe('NotificationPolicy preference gating', () => {
  it('refuses everything when notifications are disabled', () => {
    const { policy, setPreferences } = makePolicy({ prefs: preferences({ enabled: false }) });
    expect(policy.decide(input())).toEqual({ deliver: false, reason: 'disabled' });
    setPreferences(preferences({ enabled: true }));
    expect(policy.decide(input())).toEqual({ deliver: true, silent: false });
  });

  it('applies level, category and focus mode', () => {
    const level = makePolicy({ prefs: preferences({ level: 'attention' }) });
    expect(level.policy.decide(input({ kind: 'background' }))).toEqual({ deliver: false, reason: 'level' });

    const off = makePolicy({ prefs: preferences({ level: 'off' }) });
    expect(off.policy.decide(input())).toEqual({ deliver: false, reason: 'level' });

    const category = makePolicy({
      prefs: preferences({ categories: { ...PREFERENCES.categories, failure: false } }),
    });
    expect(category.policy.decide(input())).toEqual({ deliver: false, reason: 'category' });

    const focusMode = makePolicy({ prefs: preferences({ focusMode: true }) });
    expect(focusMode.policy.decide(input())).toEqual({ deliver: false, reason: 'focus' });
  });

  it('suppresses during quiet hours on the injected clock', () => {
    const at23h = new Date(2026, 0, 1, 23, 0).getTime();
    const { policy, setPreferences } = makePolicy({
      prefs: preferences({ quietHours: { enabled: true, start: '22:00', end: '08:00' } }),
      now: () => at23h,
    });
    expect(policy.decide(input())).toEqual({ deliver: false, reason: 'quiet-hours' });
    setPreferences(preferences({ quietHours: { enabled: false, start: '22:00', end: '08:00' } }));
    expect(policy.decide(input())).toEqual({ deliver: true, silent: false });
  });

  it('marks the banner silent when sound is off', () => {
    const { policy } = makePolicy({ prefs: preferences({ sound: false }) });
    expect(policy.decide(input())).toEqual({ deliver: true, silent: true });
  });
});

describe('NotificationPolicy focus suppression', () => {
  it('suppresses non-completion banners while an Atlas window is focused', () => {
    const { policy } = makePolicy({ focused: () => true, focusedExemptKinds: [] });
    expect(policy.decide(input({ kind: 'failure' }))).toEqual({ deliver: false, reason: 'focus' });
    expect(policy.decide(input({ kind: 'approval' }))).toEqual({ deliver: false, reason: 'focus' });
    expect(policy.decide(input({ kind: 'question' }))).toEqual({ deliver: false, reason: 'focus' });
  });

  it('honours completionMode while focused', () => {
    const background = makePolicy({ prefs: preferences({ completionMode: 'background' }), focused: () => true });
    expect(background.policy.decide(input({ kind: 'completion' }))).toEqual({ deliver: false, reason: 'focus' });

    const always = makePolicy({ prefs: preferences({ completionMode: 'always' }), focused: () => true });
    expect(always.policy.decide(input({ kind: 'completion' }))).toEqual({ deliver: true, silent: false });

    const never = makePolicy({ prefs: preferences({ completionMode: 'never' }), focused: () => false });
    expect(never.policy.decide(input({ kind: 'completion' }))).toEqual({ deliver: false, reason: 'completion-mode' });
  });

  it('delivers while unfocused and treats background events as unfocused', () => {
    const { policy } = makePolicy({ focused: () => true, minIntervalMs: 0 });
    expect(policy.decide(input({ kind: 'completion', background: true }))).toEqual({ deliver: true, silent: false });
    expect(policy.decide(input({ kind: 'failure', background: true }))).toEqual({ deliver: true, silent: false });
  });

  it('allows configured focused-exempt kinds', () => {
    const { policy } = makePolicy({ focused: () => true, focusedExemptKinds: ['failure'] });
    expect(policy.decide(input({ kind: 'failure' }))).toEqual({ deliver: true, silent: false });
    expect(policy.decide(input({ kind: 'question' }))).toEqual({ deliver: false, reason: 'focus' });
  });
});

describe('NotificationPolicy throttle and dedupe', () => {
  it('de-duplicates identical text within the window, scoped by conversation', () => {
    let now = 1_000;
    const { policy } = makePolicy({ now: () => now, dedupeWindowMs: 60_000, minIntervalMs: 0 });
    expect(policy.decide(input({ conversationId: 'c1' }))).toEqual({ deliver: true, silent: false });
    now += 5_000;
    expect(policy.decide(input({ conversationId: 'c1' }))).toEqual({ deliver: false, reason: 'duplicate' });
    expect(policy.decide(input({ conversationId: 'c2' }))).toEqual({ deliver: true, silent: false });
    now += 60_000;
    expect(policy.decide(input({ conversationId: 'c1' }))).toEqual({ deliver: true, silent: false });
  });

  it('treats different kinds with the same text as distinct banners', () => {
    const { policy } = makePolicy({ minIntervalMs: 0 });
    expect(policy.decide(input({ kind: 'failure' }))).toEqual({ deliver: true, silent: false });
    expect(policy.decide(input({ kind: 'question' }))).toEqual({ deliver: true, silent: false });
    expect(notificationDedupeKey(input({ kind: 'failure' }))).not.toBe(notificationDedupeKey(input({ kind: 'question' })));
  });

  it('throttles bursts with a minimum interval', () => {
    let now = 1_000;
    const { policy } = makePolicy({ now: () => now, minIntervalMs: 5_000 });
    expect(policy.decide(input({ title: 'a', body: 'a' }))).toEqual({ deliver: true, silent: false });
    now += 1_000;
    expect(policy.decide(input({ title: 'b', body: 'b' }))).toEqual({ deliver: false, reason: 'throttled' });
    now += 4_000;
    expect(policy.decide(input({ title: 'b', body: 'b' }))).toEqual({ deliver: true, silent: false });
  });

  it('enforces a sliding per-window budget', () => {
    let now = 1_000;
    const { policy } = makePolicy({ now: () => now, minIntervalMs: 0, maxPerWindow: 2, budgetWindowMs: 60_000 });
    expect(policy.decide(input({ title: 'one', body: '' }))).toEqual({ deliver: true, silent: false });
    expect(policy.decide(input({ title: 'two', body: '' }))).toEqual({ deliver: true, silent: false });
    expect(policy.decide(input({ title: 'three', body: '' }))).toEqual({ deliver: false, reason: 'throttled' });
    now += 61_000;
    expect(policy.decide(input({ title: 'three', body: '' }))).toEqual({ deliver: true, silent: false });
  });

  it('reset clears throttle/dedupe history', () => {
    const { policy } = makePolicy({ minIntervalMs: 60_000 });
    expect(policy.decide(input())).toEqual({ deliver: true, silent: false });
    expect(policy.decide(input())).toEqual({ deliver: false, reason: 'duplicate' });
    policy.reset();
    expect(policy.decide(input())).toEqual({ deliver: true, silent: false });
  });
});
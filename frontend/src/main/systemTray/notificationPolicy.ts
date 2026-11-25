/**
 * Desktop notification policy: preference gating, focused-window suppression,
 * quiet hours, throttling and de-duplication in one pure decision function.
 *
 * The renderer's existing `shouldNotify` (services/notificationsSettings.ts)
 * can only see the focused window of *its own* document and has no memory of
 * what it already showed, so a reconnecting run or a replayed event can ring
 * the OS banner repeatedly. This main-process policy is the single authority
 * the notification dispatch should consult:
 *
 *  - refuses when notifications are off, the level filters the kind, the
 *    category is disabled or Focus Mode is on;
 *  - suppresses while the user is looking at Atlas (completion mode controls
 *    the one exception, matching the existing renderer semantics);
 *  - suppresses during quiet hours (including ranges crossing midnight);
 *  - de-duplicates identical notifications inside a window;
 *  - throttles bursts with a minimum interval and a per-minute budget.
 *
 * Time and window focus are injected, so the whole matrix is unit-testable.
 */

export type NotificationKind = 'completion' | 'failure' | 'approval' | 'question' | 'background';
export type NotificationLevel = 'attention' | 'all' | 'off';
export type CompletionNotificationMode = 'never' | 'background' | 'always';

export type NotificationPreferences = {
  readonly enabled: boolean;
  readonly level: NotificationLevel;
  readonly categories: Readonly<Record<NotificationKind, boolean>>;
  readonly completionMode: CompletionNotificationMode;
  readonly sound: boolean;
  readonly focusMode: boolean;
  readonly quietHours: { readonly enabled: boolean; readonly start: string; readonly end: string };
};

export type NotificationSuppressionReason =
  | 'disabled'
  | 'level'
  | 'category'
  | 'focus'
  | 'quiet-hours'
  | 'completion-mode'
  | 'throttled'
  | 'duplicate';

export type NotificationDecision =
  | { readonly deliver: true; readonly silent: boolean }
  | { readonly deliver: false; readonly reason: NotificationSuppressionReason };

export type NotificationInput = {
  readonly kind: NotificationKind;
  readonly title: string;
  readonly body: string;
  /** Scopes de-duplication to one conversation. */
  readonly conversationId?: string;
  /** True when the event belongs to a background run, not the focused window. */
  readonly background?: boolean;
};

export type NotificationPolicyOptions = {
  readonly preferences: () => NotificationPreferences;
  /** Injectable clock (epoch ms). */
  readonly now?: () => number;
  /** Whether an Atlas window currently has OS focus. */
  readonly isFocused?: () => boolean;
  /** Minimum gap between two delivered banners; default 5s. */
  readonly minIntervalMs?: number;
  /** Identical notification de-dupe window; default 60s. */
  readonly dedupeWindowMs?: number;
  /** Deliveries allowed per sliding window; default 6. */
  readonly maxPerWindow?: number;
  /** Sliding window length for the budget; default 60s. */
  readonly budgetWindowMs?: number;
  /** Kinds that may still notify while Atlas is focused; default none. */
  readonly focusedExemptKinds?: readonly NotificationKind[];
};

const DEFAULT_MIN_INTERVAL_MS = 5_000;
const DEFAULT_DEDUPE_WINDOW_MS = 60_000;
const DEFAULT_MAX_PER_WINDOW = 6;
const DEFAULT_BUDGET_WINDOW_MS = 60_000;

function minutesOf(time: string): number | null {
  if (!/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(time)) return null;
  const [hour, minute] = time.split(':').map(Number);
  return hour * 60 + minute;
}

/**
 * Quiet-hours test on the injected clock's local time. A range with equal
 * endpoints means "all day", a range crossing midnight wraps.
 */
export function isQuietTimeAt(at: number, start: string, end: string): boolean {
  const from = minutesOf(start);
  const to = minutesOf(end);
  if (from === null || to === null) return false;
  if (from === to) return true;
  const date = new Date(at);
  const current = date.getHours() * 60 + date.getMinutes();
  return from < to ? current >= from && current < to : current >= from || current < to;
}

/** Dedupe key: the same text for the same conversation is the same banner. */
export function notificationDedupeKey(input: NotificationInput): string {
  return JSON.stringify([input.kind, input.conversationId ?? '', input.title, input.body]);
}

/**
 * One policy instance per app run. `decide()` is the only entry point: it
 * records a delivery when it returns `{ deliver: true }`, so callers must not
 * show the banner on a suppressed decision.
 */
export class NotificationPolicy {
  private readonly preferences: () => NotificationPreferences;
  private readonly now: () => number;
  private readonly isFocused: () => boolean;
  private readonly minIntervalMs: number;
  private readonly dedupeWindowMs: number;
  private readonly maxPerWindow: number;
  private readonly budgetWindowMs: number;
  private readonly focusedExempt: ReadonlySet<NotificationKind>;
  private readonly deliveries: number[] = [];
  private readonly lastDeliveredAt = new Map<string, number>();
  private lastBannerAt = Number.NEGATIVE_INFINITY;

  constructor(options: NotificationPolicyOptions) {
    this.preferences = options.preferences;
    this.now = options.now ?? Date.now;
    this.isFocused = options.isFocused ?? (() => false);
    this.minIntervalMs = Math.max(0, options.minIntervalMs ?? DEFAULT_MIN_INTERVAL_MS);
    this.dedupeWindowMs = Math.max(0, options.dedupeWindowMs ?? DEFAULT_DEDUPE_WINDOW_MS);
    this.maxPerWindow = Math.max(0, options.maxPerWindow ?? DEFAULT_MAX_PER_WINDOW);
    this.budgetWindowMs = Math.max(1, options.budgetWindowMs ?? DEFAULT_BUDGET_WINDOW_MS);
    this.focusedExempt = new Set(options.focusedExemptKinds ?? []);
  }

  decide(input: NotificationInput): NotificationDecision {
    const preferences = this.preferences();
    const at = this.now();
    const focused = input.background === true ? false : this.isFocused();

    if (!preferences.enabled) return { deliver: false, reason: 'disabled' };
    if (preferences.level === 'off') return { deliver: false, reason: 'level' };
    if (preferences.level === 'attention' && input.kind === 'background') return { deliver: false, reason: 'level' };
    if (!preferences.categories[input.kind]) return { deliver: false, reason: 'category' };
    if (preferences.focusMode) return { deliver: false, reason: 'focus' };
    if (preferences.quietHours.enabled && isQuietTimeAt(at, preferences.quietHours.start, preferences.quietHours.end)) {
      return { deliver: false, reason: 'quiet-hours' };
    }
    if (input.kind === 'completion') {
      if (preferences.completionMode === 'never') return { deliver: false, reason: 'completion-mode' };
      if (preferences.completionMode === 'background' && focused) return { deliver: false, reason: 'focus' };
    } else if (focused && !this.focusedExempt.has(input.kind)) {
      return { deliver: false, reason: 'focus' };
    }

    const key = notificationDedupeKey(input);
    const previous = this.lastDeliveredAt.get(key);
    if (previous !== undefined && at - previous < this.dedupeWindowMs) {
      return { deliver: false, reason: 'duplicate' };
    }

    this.pruneBudget(at);
    if (at - this.lastBannerAt < this.minIntervalMs) return { deliver: false, reason: 'throttled' };
    if (this.deliveries.length >= this.maxPerWindow) return { deliver: false, reason: 'throttled' };

    this.lastBannerAt = at;
    this.deliveries.push(at);
    this.lastDeliveredAt.set(key, at);
    return { deliver: true, silent: !preferences.sound };
  }

  /** Clear throttle/dedupe history (window focus change, new session, tests). */
  reset(): void {
    this.deliveries.length = 0;
    this.lastDeliveredAt.clear();
    this.lastBannerAt = Number.NEGATIVE_INFINITY;
  }

  private pruneBudget(at: number): void {
    const cutoff = at - this.budgetWindowMs;
    while (this.deliveries.length > 0 && this.deliveries[0] <= cutoff) this.deliveries.shift();
    const dedupeCutoff = at - this.dedupeWindowMs;
    for (const [key, deliveredAt] of this.lastDeliveredAt) {
      if (deliveredAt <= dedupeCutoff) this.lastDeliveredAt.delete(key);
    }
  }
}
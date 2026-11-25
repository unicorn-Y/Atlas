export interface ThoughtTranslationSelection {
  provider: string;
  targetLanguage: string;
}

export type TranslateSelectedThought = (request: ThoughtTranslationSelection & { text: string }, signal: AbortSignal) => Promise<string>;

/** One ordered incremental piece from a streaming translator. */
export interface TranslationChunk {
  /** Monotonic index supplied by the provider; duplicate or stale indexes are dropped. */
  seq: number;
  /** Text appended after every lower-index chunk. */
  delta: string;
}

/** A streaming provider; strings are accepted as append-only deltas for simple callers. */
export type StreamSelectedThought = (
  request: ThoughtTranslationSelection & { text: string },
  signal: AbortSignal,
) => AsyncIterable<TranslationChunk | string>;

export interface ThoughtTranslationState {
  status: 'idle' | 'waiting' | 'translating' | 'ready' | 'failed' | 'cancelled';
  translated?: string;
  error?: string;
  /** True only while a streaming response can still grow. */
  streaming?: boolean;
}

export interface ThoughtTranslationControllerOptions {
  /** Incremental provider; without it the controller keeps the one-shot path. */
  stream?: StreamSelectedThought;
  /** Minimum gap between streaming publications; the final result always flushes. */
  throttleMs?: number;
}

const CACHE_LIMIT = 128;
const MIN_REQUEST_INTERVAL_MS = 700;
const MAX_SELECTED_TEXT_CHARS = 20_000;
const DEFAULT_STREAM_THROTTLE_MS = 90;
const cache = new Map<string, string>();

/**
 * A manually-triggered translation controller. It never discovers or reads reasoning itself.
 *
 * The state machine guards every asynchronous continuation with a serial plus the
 * active AbortController (`isCurrent`), so a cancelled request, a rapid
 * streaming toggle, or duplicate/out-of-order chunks can never overwrite a newer
 * state or append text twice.
 */
export class ThoughtTranslationController {
  private state: ThoughtTranslationState = { status: 'idle' };
  private active: AbortController | undefined;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private flushTimer: ReturnType<typeof setTimeout> | undefined;
  private serial = 0;
  private disposed = false;
  private live: boolean;
  private lastRequestAt = 0;

  constructor(
    private readonly publish: (state: ThoughtTranslationState) => void,
    private readonly translateSelected: TranslateSelectedThought,
    private readonly options: ThoughtTranslationControllerOptions = {},
  ) {
    this.live = options.stream !== undefined;
  }

  getSnapshot = (): ThoughtTranslationState => ({ ...this.state });

  /** Whether the next explicit request uses the streaming provider. */
  get streamingEnabled(): boolean {
    return this.live && this.options.stream !== undefined;
  }

  /**
   * Switch real-time streaming on or off. A change aborts in-flight work instead of
   * letting chunks from the previous mode arrive after the switch (rapid toggles).
   */
  setStreaming(enabled: boolean): void {
    const next = enabled && this.options.stream !== undefined;
    if (next === this.live) return;
    this.live = next;
    if (this.state.status === 'waiting' || this.state.status === 'translating') {
      this.cancel(false);
      this.set({ status: 'idle' });
    }
  }

  /** Explicit user invocation with text already selected from visible UI. */
  request(text: string, selection: ThoughtTranslationSelection): void {
    this.cancel(false);
    const input = text.trim();
    if (!input) {
      this.set({ status: 'failed', error: '没有可翻译的已选文本。' });
      return;
    }
    if (input.length > MAX_SELECTED_TEXT_CHARS) {
      this.set({ status: 'failed', error: '已选摘要过长，请缩小选择范围后重试。' });
      return;
    }
    const key = cacheKey(input, selection);
    const cached = cache.get(key);
    if (cached !== undefined) {
      this.set({ status: 'ready', translated: cached });
      return;
    }
    const serial = ++this.serial;
    const controller = new AbortController();
    this.active = controller;
    const wait = Math.max(0, MIN_REQUEST_INTERVAL_MS - (Date.now() - this.lastRequestAt));
    this.set({ status: wait ? 'waiting' : 'translating', ...(this.streamingEnabled ? { streaming: true } : {}) });
    this.timer = setTimeout(() => {
      this.timer = undefined;
      if (controller.signal.aborted || this.disposed || serial !== this.serial) return;
      this.lastRequestAt = Date.now();
      this.set({ status: 'translating', ...(this.streamingEnabled ? { streaming: true } : {}) });
      if (this.streamingEnabled) {
        void this.consumeStream(serial, controller, { ...selection, text: input }, key);
        return;
      }
      void this.translateSelected({ ...selection, text: input }, controller.signal).then(translated => {
        if (!this.isCurrent(serial, controller)) return;
        if (typeof translated !== 'string' || !translated.trim()) {
          this.set({ status: 'failed', error: '翻译服务未返回内容。' });
          return;
        }
        this.remember(key, translated);
        this.set({ status: 'ready', translated });
      }).catch(error => {
        if (!this.isCurrent(serial, controller)) return;
        this.set({ status: 'failed', error: error instanceof Error ? error.message : '翻译失败。' });
      }).finally(() => {
        if (this.active === controller) this.active = undefined;
      });
    }, wait);
  }

  /** Abort the current request; pending publications are suppressed by the serial guard. */
  cancel(publish = true): void {
    this.serial += 1;
    if (this.timer !== undefined) clearTimeout(this.timer);
    this.timer = undefined;
    this.clearFlushTimer();
    this.active?.abort();
    this.active = undefined;
    if (publish && !this.disposed) this.set({ status: 'cancelled' });
  }

  /** Release timers, the active request, and every later publication. */
  dispose(): void {
    this.cancel(false);
    this.disposed = true;
  }

  private async consumeStream(
    serial: number,
    controller: AbortController,
    request: ThoughtTranslationSelection & { text: string },
    key: string,
  ): Promise<void> {
    const stream = this.options.stream;
    if (!stream) return;
    const throttleMs = Math.max(0, this.options.throttleMs ?? DEFAULT_STREAM_THROTTLE_MS);
    let lastSeq = -1;
    let committed = '';
    let pending = '';
    let lastFlushAt = Date.now();

    const flush = (): void => {
      if (pending === committed || !pending.trim() || !this.isCurrent(serial, controller)) return;
      committed = pending;
      lastFlushAt = Date.now();
      this.set({ status: 'translating', translated: committed, streaming: true });
    };
    const scheduleFlush = (): void => {
      if (this.flushTimer !== undefined) return;
      const delay = Math.max(0, throttleMs - (Date.now() - lastFlushAt));
      this.flushTimer = setTimeout(() => {
        this.flushTimer = undefined;
        flush();
      }, delay);
    };

    try {
      for await (const chunk of stream(request, controller.signal)) {
        if (!this.isCurrent(serial, controller)) return;
        let delta = '';
        if (typeof chunk === 'string') {
          delta = chunk;
        } else if (chunk && Number.isInteger(chunk.seq) && chunk.seq > lastSeq) {
          lastSeq = chunk.seq;
          delta = typeof chunk.delta === 'string' ? chunk.delta : '';
        }
        if (!delta) continue;
        pending += delta;
        if (committed === '') flush();
        else scheduleFlush();
      }
      if (!this.isCurrent(serial, controller)) return;
      this.clearFlushTimer();
      if (!pending.trim()) {
        this.set({ status: 'failed', error: '翻译服务未返回内容。' });
        return;
      }
      this.remember(key, pending);
      this.set({ status: 'ready', translated: pending, streaming: false });
    } catch (error) {
      if (!this.isCurrent(serial, controller)) return;
      this.set({ status: 'failed', error: error instanceof Error ? error.message : '翻译失败。' });
    } finally {
      this.clearFlushTimer();
      if (this.active === controller) this.active = undefined;
    }
  }

  private isCurrent(serial: number, controller: AbortController): boolean {
    return !this.disposed && serial === this.serial && this.active === controller && !controller.signal.aborted;
  }

  private remember(key: string, text: string): void {
    cache.set(key, text);
    while (cache.size > CACHE_LIMIT) cache.delete(cache.keys().next().value as string);
  }

  private clearFlushTimer(): void {
    if (this.flushTimer !== undefined) clearTimeout(this.flushTimer);
    this.flushTimer = undefined;
  }

  private set(state: ThoughtTranslationState): void {
    if (!this.disposed) {
      this.state = state;
      this.publish({ ...state });
    }
  }
}

function cacheKey(text: string, selection: ThoughtTranslationSelection): string {
  return `${selection.provider}\u0000${selection.targetLanguage}\u0000${text}`;
}
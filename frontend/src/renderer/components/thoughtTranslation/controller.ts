export interface ThoughtTranslationSelection {
  provider: string;
  targetLanguage: string;
}

export type TranslateSelectedThought = (request: ThoughtTranslationSelection & { text: string }, signal: AbortSignal) => Promise<string>;
export interface ThoughtTranslationState { status: 'idle' | 'waiting' | 'translating' | 'ready' | 'failed' | 'cancelled'; translated?: string; error?: string }

const CACHE_LIMIT = 128;
const MIN_REQUEST_INTERVAL_MS = 700;
const MAX_SELECTED_TEXT_CHARS = 20_000;
const cache = new Map<string, string>();
let lastRequestAt = 0;

/** A manually-triggered translation controller. It never discovers or reads reasoning itself. */
export class ThoughtTranslationController {
  private state: ThoughtTranslationState = { status: 'idle' };
  private active: AbortController | undefined;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private serial = 0;
  private disposed = false;

  constructor(private readonly publish: (state: ThoughtTranslationState) => void, private readonly translateSelected: TranslateSelectedThought) {}

  getSnapshot = (): ThoughtTranslationState => ({ ...this.state });

  /** Explicit user invocation with text already selected from visible UI. */
  request(text: string, selection: ThoughtTranslationSelection): void {
    this.cancel(false);
    const input = text.trim();
    if (!input) { this.set({ status: 'failed', error: '没有可翻译的已选文本。' }); return; }
    if (input.length > MAX_SELECTED_TEXT_CHARS) { this.set({ status: 'failed', error: '已选摘要过长，请缩小选择范围后重试。' }); return; }
    const key = cacheKey(input, selection);
    const cached = cache.get(key);
    if (cached !== undefined) { this.set({ status: 'ready', translated: cached }); return; }
    const serial = ++this.serial;
    const controller = new AbortController();
    this.active = controller;
    const wait = Math.max(0, MIN_REQUEST_INTERVAL_MS - (Date.now() - lastRequestAt));
    this.set({ status: wait ? 'waiting' : 'translating' });
    this.timer = setTimeout(() => {
      this.timer = undefined;
      if (controller.signal.aborted || this.disposed || serial !== this.serial) return;
      lastRequestAt = Date.now();
      this.set({ status: 'translating' });
      void this.translateSelected({ ...selection, text: input }, controller.signal).then(translated => {
        if (!this.isCurrent(serial, controller) || typeof translated !== 'string' || !translated.trim()) return;
        cache.set(key, translated);
        while (cache.size > CACHE_LIMIT) cache.delete(cache.keys().next().value as string);
        this.set({ status: 'ready', translated });
      }).catch(error => {
        if (!this.isCurrent(serial, controller)) return;
        this.set({ status: 'failed', error: error instanceof Error ? error.message : '翻译失败。' });
      }).finally(() => { if (this.active === controller) this.active = undefined; });
    }, wait);
  }

  cancel(publish = true): void {
    this.serial += 1;
    if (this.timer !== undefined) clearTimeout(this.timer);
    this.timer = undefined;
    this.active?.abort();
    this.active = undefined;
    if (publish && !this.disposed) this.set({ status: 'cancelled' });
  }

  dispose(): void { this.cancel(false); this.disposed = true; }

  private isCurrent(serial: number, controller: AbortController): boolean {
    return !this.disposed && serial === this.serial && this.active === controller && !controller.signal.aborted;
  }
  private set(state: ThoughtTranslationState): void { if (!this.disposed) { this.state = state; this.publish({ ...state }); } }
}

function cacheKey(text: string, selection: ThoughtTranslationSelection): string {
  return `${selection.provider}\u0000${selection.targetLanguage}\u0000${text}`;
}

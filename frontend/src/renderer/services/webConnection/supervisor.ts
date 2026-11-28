import { t } from '../i18n';
import type { BackendHealth } from './health.js';

export type WebConnectionPhase = 'stopped' | 'checking' | 'connected' | 'degraded' | 'offline';
export interface WebConnectionState {
  readonly phase: WebConnectionPhase;
  readonly consecutiveFailures: number;
  readonly lastCheckedAt?: number;
  readonly nextRetryAt?: number;
  readonly detail?: string;
  readonly components: readonly { name: string; status: string }[];
}

export type BackendHealthProbe = (signal: AbortSignal) => Promise<BackendHealth>;
export type BackendReconnect = () => void | Promise<void>;

export interface WebConnectionOptions {
  intervalMs?: number;
  maxBackoffMs?: number;
  requestTimeoutMs?: number;
  now?: () => number;
}

const INITIAL: WebConnectionState = { phase: 'stopped', consecutiveFailures: 0, components: [] };

/** Single-flight health/reconnect loop with capped exponential backoff and full cancellation on stop. */
export class WebConnectionSupervisor {
  private state: WebConnectionState = INITIAL;
  private listeners = new Set<(state: WebConnectionState) => void>();
  private running = false;
  private visible = true;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private requestTimer: ReturnType<typeof setTimeout> | undefined;
  private request: AbortController | undefined;
  private inFlight: Promise<void> | undefined;
  private generation = 0;
  private recovery: Promise<void> | undefined;
  private readonly intervalMs: number;
  private readonly maxBackoffMs: number;
  private readonly requestTimeoutMs: number;
  private readonly now: () => number;

  constructor(
    private readonly probe: BackendHealthProbe,
    private readonly reconnect: BackendReconnect = () => {},
    options: WebConnectionOptions = {},
  ) {
    this.intervalMs = positive(options.intervalMs, 5000);
    this.maxBackoffMs = Math.max(this.intervalMs, positive(options.maxBackoffMs, 30_000));
    this.requestTimeoutMs = positive(options.requestTimeoutMs, 2500);
    this.now = options.now ?? Date.now;
  }

  getSnapshot = (): WebConnectionState => this.state;

  subscribe(listener: (state: WebConnectionState) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  start(): void {
    if (this.running) return;
    this.running = true;
    this.generation += 1;
    this.publish({ ...this.state, phase: 'checking', detail: undefined, nextRetryAt: undefined });
    if (this.visible) void this.check(this.generation);
  }

  stop(): void {
    if (!this.running && this.state.phase === 'stopped') return;
    this.running = false;
    this.generation += 1;
    this.clearTimers();
    this.request?.abort(new Error(t("连接监控已停止。")));
    this.publish({ ...this.state, phase: 'stopped', nextRetryAt: undefined });
  }

  /** Pause network probes while hidden; returning to visibility triggers an immediate check. */
  setVisible(visible: boolean): void {
    if (this.visible === visible) return;
    this.visible = visible;
    if (!visible) {
      this.clearTimers();
      this.request?.abort(new Error(t("页面已隐藏。")));
    } else if (this.running) {
      this.generation += 1;
      this.publish({ ...this.state, phase: 'checking', nextRetryAt: undefined });
      void this.check(this.generation);
    }
  }

  /** Manual retry bypasses the scheduled delay but still joins the active probe. */
  retryNow(): Promise<void> {
    if (!this.running) this.start();
    if (!this.visible) return Promise.resolve();
    if (this.inFlight && !this.request?.signal.aborted) return this.inFlight;
    this.clearTimers();
    this.generation += 1;
    this.publish({ ...this.state, phase: 'checking', nextRetryAt: undefined });
    return this.check(this.generation);
  }

  private check(generation: number): Promise<void> {
    if (this.inFlight) {
      const active = this.inFlight;
      if (!this.request?.signal.aborted) return active;
      return active.then(() => this.running && this.visible && generation === this.generation ? this.check(generation) : undefined);
    }
    const controller = new AbortController();
    this.request = controller;
    this.requestTimer = setTimeout(() => controller.abort(new Error(t("后端健康检查超时。"))), this.requestTimeoutMs);
    const operation = (async () => {
      try {
        const health = await this.probe(controller.signal);
        controller.signal.throwIfAborted();
        if (!this.isCurrent(generation, controller)) return;
        if (this.requestTimer !== undefined) clearTimeout(this.requestTimer);
        this.requestTimer = undefined;
        const recovery = this.recovery ??= Promise.resolve().then(() => this.reconnect());
        try { await recovery; } finally { if (this.recovery === recovery) this.recovery = undefined; }
        if (!this.isCurrent(generation, controller)) return;
        if (!health.healthy) {
          const failed = this.state.consecutiveFailures + 1;
          const delay = this.backoff(failed);
          this.publish({ phase: 'degraded', consecutiveFailures: failed, lastCheckedAt: this.now(), nextRetryAt: this.now() + delay,
            detail: t("后端已响应，但部分组件尚未就绪。"), components: health.components });
          this.schedule(generation, delay);
          return;
        }
        this.publish({ phase: 'connected', consecutiveFailures: 0, lastCheckedAt: this.now(), components: health.components });
        this.schedule(generation, this.intervalMs);
      } catch (error) {
        if (!this.isCurrent(generation, controller)) return;
        const failures = this.state.consecutiveFailures + 1;
        const delay = this.backoff(failures);
        const detail = error instanceof Error ? error.message : String(error);
        this.publish({ phase: 'offline', consecutiveFailures: failures, lastCheckedAt: this.now(), nextRetryAt: this.now() + delay,
          detail: detail || t("无法连接到 Atlas 后端。"), components: this.state.components });
        this.schedule(generation, delay);
      } finally {
        if (this.requestTimer !== undefined) clearTimeout(this.requestTimer);
        this.requestTimer = undefined;
        if (this.request === controller) this.request = undefined;
      }
    })();
    this.inFlight = operation.finally(() => { this.inFlight = undefined; });
    return this.inFlight;
  }

  private schedule(generation: number, delay: number): void {
    if (!this.running || !this.visible || generation !== this.generation) return;
    if (this.timer !== undefined) clearTimeout(this.timer);
    this.timer = setTimeout(() => { this.timer = undefined; void this.check(generation); }, delay);
  }

  private backoff(failures: number): number {
    return Math.min(this.maxBackoffMs, this.intervalMs * (2 ** Math.min(8, Math.max(0, failures - 1))));
  }

  private isCurrent(generation: number, controller: AbortController): boolean {
    return this.running && this.visible && generation === this.generation && this.request === controller;
  }

  private clearTimers(): void {
    if (this.timer !== undefined) clearTimeout(this.timer);
    if (this.requestTimer !== undefined) clearTimeout(this.requestTimer);
    this.timer = undefined;
    this.requestTimer = undefined;
  }

  private publish(state: WebConnectionState): void {
    this.state = state;
    for (const listener of [...this.listeners]) listener(state);
  }
}

function positive(value: number | undefined, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : fallback;
}

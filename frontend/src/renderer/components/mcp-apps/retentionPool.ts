export type RetainedApp = {
  id: string;
  visible: boolean;
  busy: boolean;
  lastActiveAt: number;
  release: () => void;
};

export type RetentionOptions = { maxRetained?: number; idleMs?: number; now?: () => number };

/** Tracks mounted MCP Apps; hidden idle apps and over-budget hidden apps are released. */
export class RetentionPool {
  private readonly apps = new Map<string, RetainedApp>();
  private readonly maxRetained: number;
  private readonly idleMs: number;
  private readonly now: () => number;
  private timer: number | undefined;

  constructor(options: RetentionOptions = {}) {
    this.maxRetained = Math.max(0, options.maxRetained ?? 4);
    this.idleMs = Math.max(0, options.idleMs ?? 30 * 60 * 1000);
    this.now = options.now ?? Date.now;
  }

  register(app: RetainedApp): void {
    this.apps.set(app.id, app);
    this.collect();
    this.schedule();
  }

  touch(id: string, visible?: boolean, busy?: boolean): void {
    const app = this.apps.get(id);
    if (!app) return;
    if (visible != null) app.visible = visible;
    if (busy != null) app.busy = busy;
    app.lastActiveAt = this.now();
    this.collect();
    this.schedule();
  }

  unregister(id: string): void { this.apps.delete(id); this.schedule(); }

  collect(): string[] {
    const now = this.now();
    const hidden = [...this.apps.values()].filter((app) => !app.visible && !app.busy)
      .sort((a, b) => a.lastActiveAt - b.lastActiveAt);
    const remove = new Set(hidden.filter((app) => now - app.lastActiveAt >= this.idleMs).map((app) => app.id));
    const remaining = hidden.filter((app) => !remove.has(app.id));
    while (remaining.length > this.maxRetained) remove.add(remaining.shift()!.id);
    for (const id of remove) {
      const app = this.apps.get(id);
      this.apps.delete(id);
      try { app?.release(); } catch { /* release must not block other app cleanup */ }
    }
    this.schedule();
    return [...remove];
  }

  dispose(): void {
    if (this.timer != null) window.clearTimeout(this.timer);
    this.timer = undefined;
    this.apps.clear();
  }

  get size(): number { return this.apps.size; }

  private schedule(): void {
    if (this.timer != null) window.clearTimeout(this.timer);
    this.timer = undefined;
    const next = [...this.apps.values()].filter((app) => !app.visible && !app.busy)
      .reduce((soonest, app) => Math.min(soonest, app.lastActiveAt + this.idleMs), Number.POSITIVE_INFINITY);
    if (!Number.isFinite(next)) return;
    this.timer = window.setTimeout(() => { this.timer = undefined; this.collect(); }, Math.max(0, next - this.now()));
  }
}

export const mcpAppRetentionPool = new RetentionPool();

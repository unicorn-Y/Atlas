/**
 * Office 预览的 LRU 缓存：并发共享同一次解析，retain/release 管生命周期。
 *
 * - 同一个 key 的并发 retain 只跑一次 loader；
 * - 每个调用方独立 release；引用计数归零后条目仍留在缓存里等待 LRU 淘汰；
 * - 超预算时按最近最少使用淘汰“无人 retain”的条目；
 * - `dispose()` 中止在途 loader、清空缓存，之后的 retain 一律失败。
 */

/** 缓存上限。 */
export interface OfficeCacheLimits {
  readonly maxEntries: number;
  readonly maxBytes: number;
}

/** 默认上限：8 份 / 32 MB。 */
export const DEFAULT_OFFICE_CACHE_LIMITS: OfficeCacheLimits = { maxEntries: 8, maxBytes: 32 * 1024 * 1024 };

/** 一次 retain 的结果；必须成对调用 release。 */
export interface OfficeCacheLease<T> {
  readonly value: T;
  release(): void;
}

/**
 * 生成内容缓存键：路径 + 长度 + 首尾各 4 KB 的 FNV-1a。
 * @param path - 文件路径。
 * @param bytes - 文件字节。
 * @returns 缓存键；内容变化（长度或首尾）会得到新键。
 */
export function contentCacheKey(path: string, bytes: Uint8Array): string {
  let hash = 0x811c9dc5;
  const sample = (start: number, end: number): void => {
    for (let index = start; index < end; index += 1) {
      hash ^= bytes[index] ?? 0;
      hash = Math.imul(hash, 0x01000193) >>> 0;
    }
  };
  sample(0, Math.min(bytes.byteLength, 4_096));
  sample(Math.max(0, bytes.byteLength - 4_096), bytes.byteLength);
  return `${path}:${bytes.byteLength}:${hash.toString(16)}`;
}

interface ReadyEntry<T> {
  readonly value: T;
  readonly size: number;
  readonly order: number;
  retained: number;
}

interface PendingEntry<T> {
  readonly controller: AbortController;
  readonly promise: Promise<T>;
  users: number;
}

/** 预览缓存。 */
export class OfficePreviewCache<T> {
  private readonly ready = new Map<string, ReadyEntry<T>>();
  private readonly pending = new Map<string, PendingEntry<T>>();
  private bytes = 0;
  private order = 0;
  private disposed = false;
  private readonly lifetime = new AbortController();

  /**
   * @param limits - 条目数与字节上限。
   * @param sizeOf - 单份结果的字节估算；缺省按 1 计。
   */
  constructor(
    private readonly limits: OfficeCacheLimits = DEFAULT_OFFICE_CACHE_LIMITS,
    private readonly sizeOf: (value: T) => number = () => 1,
  ) {}

  /** @returns 当前缓存的条目数。 */
  get size(): number {
    return this.ready.size;
  }

  /** @returns 当前缓存的字节估算。 */
  get byteSize(): number {
    return this.bytes;
  }

  /**
   * 当前是否有该 key 的缓存（不触发加载）。
   * @param key - 缓存键。
   */
  peek(key: string): T | undefined {
    const entry = this.ready.get(key);
    if (entry === undefined) return undefined;
    this.touch(entry);
    return entry.value;
  }

  /**
   * 获取一份结果并 retain。
   * @param key - 缓存键（应包含文件路径与内容版本）。
   * @param load - 缓存缺失时执行的解析；接收共享的中止信号。
   * @param signal - 本次调用方的生命周期；中止只拒绝本次调用，不取消其他调用方。
   * @returns 带 release 的租约。
   */
  async retain(key: string, load: (signal: AbortSignal) => Promise<T>, signal?: AbortSignal): Promise<OfficeCacheLease<T>> {
    if (this.disposed) throw new DOMException('Office preview cache disposed', 'AbortError');
    signal?.throwIfAborted();
    const cached = this.ready.get(key);
    if (cached !== undefined) {
      cached.retained += 1;
      this.touch(cached);
      return this.lease(cached);
    }
    let pending = this.pending.get(key);
    if (pending === undefined) {
      const controller = new AbortController();
      const combined = AbortSignal.any([controller.signal, this.lifetime.signal]);
      // loader 可能不检查已中止的信号；race 保证 dispose/最后一个调用方取消时缓存一定 settle。
      const aborted = new Promise<never>((_, reject) => {
        combined.addEventListener('abort', () => reject(new DOMException('Office preview cancelled', 'AbortError')), { once: true });
      });
      const promise = Promise.race([Promise.resolve().then(() => load(combined)), aborted]).then((value) => {
        this.store(key, value);
        return value;
      }).finally(() => {
        if (this.pending.get(key)?.controller === controller) this.pending.delete(key);
      });
      pending = { controller, promise, users: 0 };
      this.pending.set(key, pending);
    }
    const shared = pending;
    shared.users += 1;
    return new Promise<OfficeCacheLease<T>>((resolve, reject) => {
      let settled = false;
      const finish = (): boolean => {
        if (settled) return false;
        settled = true;
        signal?.removeEventListener('abort', abort);
        shared.users -= 1;
        if (shared.users === 0 && this.pending.get(key) === shared) {
          this.pending.delete(key);
          shared.controller.abort();
        }
        return true;
      };
      const abort = (): void => {
        finish();
        reject(signal?.reason instanceof Error ? signal.reason : new DOMException('Office preview cancelled', 'AbortError'));
      };
      signal?.addEventListener('abort', abort, { once: true });
      shared.promise.then(
        (value) => {
          if (!finish()) return;
          const entry = this.ready.get(key);
          if (entry !== undefined && entry.value === value) entry.retained += 1;
          resolve(this.lease(entry ?? { value, size: 0, order: 0, retained: 0 }));
        },
        (error: unknown) => {
          if (!finish()) return;
          reject(error instanceof Error ? error : new Error(String(error)));
        },
      );
    });
  }

  /**
   * 清空缓存并中止所有在途解析。
   * @returns 所有在途 promise settle 后完成。
   */
  async dispose(): Promise<void> {
    this.disposed = true;
    const tasks = [...this.pending.values()].map((pending) => pending.promise.catch(() => undefined));
    this.lifetime.abort();
    for (const pending of this.pending.values()) pending.controller.abort();
    this.pending.clear();
    this.ready.clear();
    this.bytes = 0;
    await Promise.allSettled(tasks);
  }

  private lease(entry: ReadyEntry<T> | undefined): OfficeCacheLease<T> {
    if (entry === undefined) throw new Error('Office preview cache entry vanished');
    let released = false;
    return {
      value: entry.value,
      release: () => {
        if (released) return;
        released = true;
        if (entry.retained > 0) entry.retained -= 1;
      },
    };
  }

  private touch(entry: ReadyEntry<T>): void {
    this.order += 1;
    (entry as { order: number }).order = this.order;
  }

  private store(key: string, value: T): void {
    if (this.disposed) return;
    const previous = this.ready.get(key);
    if (previous !== undefined) {
      this.ready.delete(key);
      this.bytes -= previous.size;
    }
    const size = Math.max(0, this.sizeOf(value));
    if (size > this.limits.maxBytes) return;
    this.order += 1;
    this.ready.set(key, { value, size, order: this.order, retained: 0 });
    this.bytes += size;
    this.evict();
  }

  private evict(): void {
    while (this.ready.size > this.limits.maxEntries || this.bytes > this.limits.maxBytes) {
      let victimKey: string | undefined;
      let victim: ReadyEntry<T> | undefined;
      for (const [key, entry] of this.ready) {
        if (entry.retained > 0) continue;
        if (victim === undefined || entry.order < victim.order) { victimKey = key; victim = entry; }
      }
      if (victimKey === undefined || victim === undefined) return;
      this.ready.delete(victimKey);
      this.bytes -= victim.size;
    }
  }
}
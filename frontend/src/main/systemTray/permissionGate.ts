/**
 * OS permission gate for microphone (and camera/screen status) access.
 *
 * Problems this module solves (pre-audit 4.3 / desktop permission review):
 *
 *  - Electron's `session.setPermissionRequestHandler` is the only place a
 *    renderer can silently obtain the microphone. Before this gate there was
 *    no handler at all, so Electron's default apply; the OS prompt (macOS
 *    TCC) could appear from a background window and steal focus.
 *  - Permission state must be cached: querying `systemPreferences` on every
 *    `getUserMedia` call is slow, and a "not determined" answer must not turn
 *    into repeated popups.
 *  - Access is fail-closed: a background (non user-initiated) request is
 *    denied without any prompt; the app-level grant only exists after an
 *    explicit, foreground request (the mic button / voice shortcut), and the
 *    OS denial is cached with a cooldown so a stuck loop cannot re-prompt.
 *
 * The gate is pure: `electron` is never imported. The caller injects a
 * platform adapter (`systemPreferences.getMediaAccessStatus` /
 * `askForMediaAccess`) and a trusted-page predicate (`isTrustedAtlasPageUrl`).
 */

export type MediaKind = 'microphone' | 'camera' | 'screen';

export type PermissionStatus =
  | 'granted'
  | 'denied'
  | 'restricted'
  | 'not-determined'
  | 'unknown'
  | 'not-required';

export type MediaDenyReason =
  | 'not-granted'
  | 'denied-cached'
  | 'in-flight'
  | 'background'
  | 'cooldown'
  | 'os-denied'
  | 'untrusted-page'
  | 'non-primary-window'
  | 'non-main-frame'
  | 'unsupported-media'
  | 'unsupported-kind'
  | 'disposed';

export type MediaAccessSuccess = {
  readonly granted: true;
  readonly status: PermissionStatus;
};

export type MediaAccessFailure = {
  readonly granted: false;
  readonly reason: MediaDenyReason;
  readonly status: PermissionStatus;
  readonly message: string;
};

export type MediaAccessResult = MediaAccessSuccess | MediaAccessFailure;

export type MediaRequestDecision = 'allow' | 'deny' | 'delegate';

export type PermissionPlatformAdapter = {
  /** `process.platform` of the host. */
  readonly platform: string;
  /** `systemPreferences.getMediaAccessStatus`; may throw on old Electron. */
  getMediaAccessStatus(kind: MediaKind): PermissionStatus;
  /** macOS `systemPreferences.askForMediaAccess`; absent on Windows/Linux. */
  requestMediaAccess?(kind: MediaKind): Promise<boolean>;
};

export type MediaAccessRequest = {
  readonly kind: MediaKind;
  /** True only for a real user gesture (mic button, voice hotkey UI). */
  readonly explicit: boolean;
  /** False for background windows: never prompt, deny immediately. */
  readonly foreground: boolean;
};

export type MediaPermissionRequest = {
  /** Electron permission name; only `media` is handled by the media gate. */
  readonly permission: string;
  readonly mediaTypes: readonly string[];
  readonly requestingUrl: string;
  readonly isMainFrame: boolean;
  /** True when the requester is the primary Atlas window. */
  readonly isPrimaryWindow: boolean;
};

export type PermissionAuditEvent = {
  readonly at: number;
  readonly kind: MediaKind;
  readonly action: 'query' | 'request' | 'grant' | 'deny' | 'invalidate' | 'revoke';
  readonly status?: PermissionStatus;
  readonly reason?: MediaDenyReason;
};

export type PermissionGateOptions = {
  readonly adapter: PermissionPlatformAdapter;
  /** Must be the same origin check the rest of the main process uses. */
  readonly isTrustedPage: (url: string) => boolean;
  readonly now?: () => number;
  /** Status cache lifetime; default 30s. */
  readonly cacheTtlMs?: number;
  /** After a denial, ignore repeated explicit prompts for this long; default 60s. */
  readonly denyCooldownMs?: number;
  readonly onAudit?: (event: PermissionAuditEvent) => void;
};

const DEFAULT_CACHE_TTL_MS = 30_000;
const DEFAULT_DENY_COOLDOWN_MS = 60_000;

const MESSAGES: Record<MediaDenyReason, string> = {
  'not-granted': '尚未获得麦克风授权：需要你在 Atlas 里显式点击麦克风按钮后才能采集。',
  'denied-cached': '麦克风权限已被拒绝，已缓存拒绝状态；请在系统设置中允许后重试。',
  'in-flight': '正在等待系统权限确认，请先完成当前弹窗。',
  background: '后台窗口不能申请麦克风权限，请在 Atlas 窗口中使用麦克风按钮。',
  cooldown: '刚刚拒绝了麦克风权限，请稍后再试或在系统设置中开启。',
  'os-denied': '操作系统拒绝了麦克风权限，请在系统设置 → 隐私与安全性中允许 Atlas。',
  'untrusted-page': '只有 Atlas 应用页面可以申请麦克风权限。',
  'non-primary-window': '只有主窗口可以申请麦克风权限。',
  'non-main-frame': '只有主框架可以申请麦克风权限。',
  'unsupported-media': '只允许音频采集，视频或组合媒体请求被拒绝。',
  'unsupported-kind': '当前平台不支持这个媒体类型的请求。',
  disposed: '权限门控已释放。',
};

function isBlocked(status: PermissionStatus): boolean {
  return status === 'denied' || status === 'restricted';
}

function failure(reason: MediaDenyReason, status: PermissionStatus): MediaAccessFailure {
  return { granted: false, reason, status, message: MESSAGES[reason] };
}

function normalizeMediaTypes(types: readonly string[]): string[] {
  return types.map((type) => type.trim().toLowerCase()).filter(Boolean).sort();
}

/**
 * Central permission authority for media capture.
 *
 * Lifecycle: one instance per app run (owned by electron.ts); `dispose()` on
 * quit. The cached app-level grant is intentionally not persisted: after a
 * relaunch the user must press the mic button again, which is the fail-closed
 * default for a capture device.
 */
export class PermissionGate {
  private readonly adapter: PermissionPlatformAdapter;
  private readonly isTrustedPage: (url: string) => boolean;
  private readonly now: () => number;
  private readonly cacheTtlMs: number;
  private readonly denyCooldownMs: number;
  private readonly onAudit: ((event: PermissionAuditEvent) => void) | undefined;
  private readonly statusCache = new Map<MediaKind, { status: PermissionStatus; checkedAt: number }>();
  private readonly appGranted = new Set<MediaKind>();
  private readonly inFlight = new Map<MediaKind, Promise<MediaAccessResult>>();
  private readonly deniedAt = new Map<MediaKind, number>();
  private disposed = false;

  constructor(options: PermissionGateOptions) {
    this.adapter = options.adapter;
    this.isTrustedPage = options.isTrustedPage;
    this.now = options.now ?? Date.now;
    this.cacheTtlMs = Math.max(0, options.cacheTtlMs ?? DEFAULT_CACHE_TTL_MS);
    this.denyCooldownMs = Math.max(0, options.denyCooldownMs ?? DEFAULT_DENY_COOLDOWN_MS);
    this.onAudit = options.onAudit;
  }

  get platform(): string {
    return this.adapter.platform;
  }

  /** Cached OS status; pass `{ refresh: true }` to bypass the TTL. */
  status(kind: MediaKind, options: { refresh?: boolean } = {}): PermissionStatus {
    if (this.disposed) return 'unknown';
    const cached = this.statusCache.get(kind);
    const at = this.now();
    if (!options.refresh && cached && at - cached.checkedAt < this.cacheTtlMs) return cached.status;
    let status: PermissionStatus = 'unknown';
    try {
      status = this.adapter.getMediaAccessStatus(kind);
    } catch {
      status = 'unknown';
    }
    this.statusCache.set(kind, { status, checkedAt: at });
    this.audit(kind, 'query', { status });
    return status;
  }

  /** True when the app holds an explicit grant for this capture kind. */
  hasGrant(kind: MediaKind): boolean {
    return !this.disposed && this.appGranted.has(kind);
  }

  /** Drop cached OS status (e.g. user just changed it in system settings). */
  invalidate(kind?: MediaKind): void {
    if (kind === undefined) this.statusCache.clear();
    else this.statusCache.delete(kind);
    this.audit(kind ?? 'microphone', 'invalidate');
  }

  /** Revoke the app-level grant and forget cached state for this kind. */
  revoke(kind: MediaKind): void {
    this.appGranted.delete(kind);
    this.statusCache.delete(kind);
    this.deniedAt.delete(kind);
    this.audit(kind, 'revoke');
  }

  /**
   * Request capture access. Never prompts unless the request is explicit and
   * foreground; concurrent explicit requests share one in-flight OS prompt;
   * an OS denial is cached so a renderer loop cannot re-prompt.
   */
  async requestAccess(request: MediaAccessRequest): Promise<MediaAccessResult> {
    const { kind, explicit, foreground } = request;
    if (this.disposed) return failure('disposed', 'unknown');
    if (!explicit) {
      const status = this.status(kind);
      this.audit(kind, 'deny', { status, reason: 'not-granted' });
      return failure('not-granted', status);
    }
    if (!foreground) {
      const status = this.status(kind);
      this.audit(kind, 'deny', { status, reason: 'background' });
      return failure('background', status);
    }
    if (kind === 'screen') {
      // There is no prompt API for screen capture; only the OS setting exists.
      const screenStatus = this.status(kind, { refresh: true });
      if (screenStatus === 'granted') {
        this.appGranted.add(kind);
        this.audit(kind, 'grant', { status: screenStatus });
        return { granted: true, status: screenStatus };
      }
      this.deniedAt.set(kind, this.now());
      this.audit(kind, 'deny', { status: screenStatus, reason: 'os-denied' });
      return failure('os-denied', screenStatus);
    }

    const existing = this.inFlight.get(kind);
    if (existing) {
      this.audit(kind, 'request', { status: this.status(kind), reason: 'in-flight' });
      return existing;
    }
    const deniedAt = this.deniedAt.get(kind);
    if (deniedAt !== undefined && this.now() - deniedAt < this.denyCooldownMs) {
      this.audit(kind, 'deny', { status: this.status(kind), reason: 'cooldown' });
      return failure('cooldown', this.status(kind));
    }

    const status = this.status(kind, { refresh: true });
    if (isBlocked(status)) {
      this.deniedAt.set(kind, this.now());
      this.audit(kind, 'deny', { status, reason: 'os-denied' });
      return failure('os-denied', status);
    }
    if (this.appGranted.has(kind)) {
      this.audit(kind, 'grant', { status });
      return { granted: true, status };
    }

    this.audit(kind, 'request', { status });
    const pending = this.prompt(kind, status);
    this.inFlight.set(kind, pending);
    try {
      return await pending;
    } finally {
      this.inFlight.delete(kind);
    }
  }

  /**
   * Synchronous decision for `session.setPermissionCheckHandler` (Electron
   * checks before every getUserMedia; it must never prompt). Non-media
   * permissions are delegated back to Electron's default policy.
   */
  checkMediaRequest(request: MediaPermissionRequest): MediaRequestDecision {
    const eligibility = this.eligibility(request);
    if (eligibility === 'delegate') return 'delegate';
    if (eligibility !== null) {
      this.audit('microphone', 'deny', { reason: eligibility });
      return 'deny';
    }
    const status = this.status('microphone');
    if (isBlocked(status) || !this.appGranted.has('microphone')) {
      this.audit('microphone', 'deny', {
        status,
        reason: isBlocked(status) ? 'os-denied' : 'not-granted',
      });
      return 'deny';
    }
    this.audit('microphone', 'grant', { status });
    return 'allow';
  }

  /**
   * Async sibling for `session.setPermissionRequestHandler`. It never calls
   * the OS prompt: an explicit grant must already exist (created by
   * {@link requestAccess} from the mic button), so the OS dialog can only
   * appear from a foreground user action.
   */
  decideMediaRequest(request: MediaPermissionRequest): MediaRequestDecision {
    return this.checkMediaRequest(request);
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.statusCache.clear();
    this.appGranted.clear();
    this.inFlight.clear();
    this.deniedAt.clear();
  }

  /** Returns null when the request is eligible, a deny reason, or 'delegate'. */
  private eligibility(request: MediaPermissionRequest): MediaDenyReason | 'delegate' | null {
    if (this.disposed) return 'disposed';
    if (request.permission !== 'media') return 'delegate';
    if (normalizeMediaTypes(request.mediaTypes).join(',') !== 'audio') return 'unsupported-media';
    if (!request.isMainFrame) return 'non-main-frame';
    if (!request.isPrimaryWindow) return 'non-primary-window';
    if (!this.isTrustedPage(request.requestingUrl)) return 'untrusted-page';
    return null;
  }

  private async prompt(kind: MediaKind, status: PermissionStatus): Promise<MediaAccessResult> {
    const ask = this.adapter.requestMediaAccess;
    if (!ask) {
      // Windows/Linux expose the privacy switch but no prompt API: the explicit
      // foreground gesture is the app-level consent. The status was already
      // checked for an OS denial above.
      this.appGranted.add(kind);
      this.audit(kind, 'grant', { status });
      return { granted: true, status };
    }
    try {
      const allowed = await ask.call(this.adapter, kind);
      if (!allowed) {
        this.deniedAt.set(kind, this.now());
        this.audit(kind, 'deny', { status: 'denied', reason: 'os-denied' });
        return failure('os-denied', 'denied');
      }
      this.appGranted.add(kind);
      this.statusCache.set(kind, { status: 'granted', checkedAt: this.now() });
      this.audit(kind, 'grant', { status: 'granted' });
      return { granted: true, status: 'granted' };
    } catch {
      this.deniedAt.set(kind, this.now());
      this.audit(kind, 'deny', { status: 'unknown', reason: 'os-denied' });
      return failure('os-denied', 'unknown');
    }
  }

  private audit(
    kind: MediaKind,
    action: PermissionAuditEvent['action'],
    detail: { status?: PermissionStatus; reason?: MediaDenyReason } = {},
  ): void {
    if (!this.onAudit) return;
    this.onAudit({ at: this.now(), kind, action, ...detail });
  }
}
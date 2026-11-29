/**
 * One version-bound Desktop release, from check to install handoff.
 *
 * Atlas' `releaseUpdate.ts` owns the transport, signature verification and the
 * installer launch; this coordinator owns the state machine around them so a
 * stale confirmation, a channel switch, or a quit during download can never
 * install the wrong thing. Semantics follow the Desktop update coordinator
 * contract: checks never download, downloads never install without a separate
 * confirmation, and a failed installation keeps the prepared target usable.
 */

import type { ReleaseStatus } from './releaseUpdate.js';

export type UpdatePhase =
  | 'idle'
  | 'checking'
  | 'available'
  | 'downloading'
  | 'verifying'
  | 'ready'
  | 'installing'
  | 'rolling-back'
  | 'error';

export type UpdateFailedOperation =
  | 'configuration' | 'check' | 'download' | 'install' | 'rollback';

export interface DesktopUpdateState {
  phase: UpdatePhase;
  version?: string;
  percent?: number;
  failedOperation?: UpdateFailedOperation;
  message?: string;
}

export interface UpdateCoordinatorDeps {
  /** Whether this process has a configured, packaged update source. */
  enabled(): boolean;
  currentVersion(): string;
  /** Existing release check; returns `error` instead of throwing for policy failures. */
  check(source: string, signal: AbortSignal): Promise<ReleaseStatus>;
  /** Existing verified download; resolves with the local installer path. */
  download(
    source: string,
    version: string,
    onProgress: (percent: number) => void,
    signal: AbortSignal,
  ): Promise<string>;
  /** Existing verified installer launch. Only called after `beforeRestart` approves. */
  install(installerPath: string, silent: boolean, forceRunAfter: boolean): void | Promise<void>;
  /** Restart services stopped by beforeRestart when handoff fails synchronously. */
  restoreAfterInstallFailure?(error: unknown): Promise<void> | void;
  /** The last known-good release this installation can return to, if any. */
  previousRelease?(): { version: string; installerPath: string } | undefined;
  /** Restore the previous release. Only called after the guards in `rollback`. */
  rollback?(previous: { version: string; installerPath: string }): void | Promise<void>;
  /** Task authorization/admission/shutdown work that must finish before handoff. */
  beforeRestart?(): boolean | Promise<boolean>;
  /** A quit already started; an automatic handoff must not begin. */
  isQuitting?(): boolean;
  /** A channel selection is being persisted/switched. */
  isSwitching?(): boolean;
  journal?(action: string): void;
  track?(event: string): void;
  /** Cross-process single-flight lease. Must be atomic; false means another owner is live. */
  acquireOwner?(): boolean;
  releaseOwner?(): void;
  /** Recover an interrupted stage before starting new transport. */
  recoverInterrupted?(): Promise<void> | void;
  /** Durable phase marker; implementation should replace atomically. */
  persistStage?(stage: { phase: UpdatePhase; version?: string; installerPath?: string }): void;
  /** Stop a spawned updater and its descendants during teardown/cancel. */
  stopProcessTree?(): Promise<void> | void;
}

export interface SelectedUpdateVersion {
  available: boolean;
  reason?: 'invalid' | 'same' | 'downgrade' | 'prerelease';
}

/**
 * Version policy for a checked feed: prereleases are allowed, downgrades are not.
 * Throws `TypeError` for a feed version that is not semantic.
 */
export function selectUpdateVersion(
  current: string,
  latest: string,
  options: { allowDowngrade?: boolean; allowPrerelease?: boolean } = {},
): SelectedUpdateVersion {
  const { allowDowngrade = false, allowPrerelease = true } = options;
  if (!/\d+\.\d+\.\d+/.test(current) || !/\d+\.\d+\.\d+/.test(latest)) {
    return { available: false, reason: 'invalid' };
  }
  const prerelease = latest.trim().replace(/^v/, '').split('-').length > 1;
  if (prerelease && !allowPrerelease) return { available: false, reason: 'prerelease' };
  let comparison: number;
  try {
    comparison = compareSemverLoose(latest, current);
  } catch {
    return { available: false, reason: 'invalid' };
  }
  if (comparison === 0) return { available: false, reason: 'same' };
  if (comparison < 0) return { available: allowDowngrade, reason: allowDowngrade ? undefined : 'downgrade' };
  return { available: true };
}

/** Local copy of the numeric comparison so this module does not import a stateful singleton. */
function compareSemverLoose(a: string, b: string): number {
  const parse = (raw: string) => {
    const match = raw.trim().match(/^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/);
    if (!match) throw new TypeError(`invalid semver: ${raw}`);
    return {
      core: [Number(match[1]), Number(match[2]), Number(match[3])] as const,
      prerelease: (match[4] ?? '').split('.').filter(Boolean),
    };
  };
  const left = parse(a);
  const right = parse(b);
  for (let index = 0; index < 3; index += 1) {
    const diff = left.core[index] - right.core[index];
    if (diff) return diff > 0 ? 1 : -1;
  }
  if (!left.prerelease.length || !right.prerelease.length) {
    return left.prerelease.length === right.prerelease.length ? 0 : left.prerelease.length ? -1 : 1;
  }
  for (let index = 0; index < Math.min(left.prerelease.length, right.prerelease.length); index += 1) {
    const l = left.prerelease[index];
    const r = right.prerelease[index];
    if (l === r) continue;
    const lNumeric = /^\d+$/.test(l);
    const rNumeric = /^\d+$/.test(r);
    if (lNumeric && !rNumeric) return -1;
    if (!lNumeric && rNumeric) return 1;
    return l < r ? -1 : 1;
  }
  return left.prerelease.length - right.prerelease.length === 0
    ? 0
    : left.prerelease.length < right.prerelease.length ? -1 : 1;
}

type ReleaseRecord =
  | { kind: 'none' }
  | { kind: 'checked'; version: string }
  | { kind: 'downloaded'; version: string }
  | { kind: 'handed-off'; version: string };

export class DesktopUpdateCoordinator {
  private current: DesktopUpdateState = { phase: 'idle' };
  private release: ReleaseRecord = { kind: 'none' };
  private disposed = false;
  private generation = 0;
  private downloadGeneration = 0;
  private cancellation: AbortController | undefined;
  private checkController: AbortController | undefined;
  private checkOperation: Promise<DesktopUpdateState> | undefined;
  private downloadOperation: Promise<DesktopUpdateState> | undefined;
  private installOperation: Promise<DesktopUpdateState> | undefined;
  private rollbackOperation: Promise<DesktopUpdateState> | undefined;
  private installer = '';
  private status: ReleaseStatus | undefined;
  private ownerHeld = false;
  private recovery: Promise<void> | undefined;
  private persistedStageKey: string | undefined;

  constructor(
    private readonly publish: (state: DesktopUpdateState) => void,
    private readonly deps: UpdateCoordinatorDeps,
    private readonly source: () => string,
  ) {}

  get state(): DesktopUpdateState {
    return { ...this.current };
  }

  /** Revision captured by confirmations; a channel switch or invalidation bumps it. */
  get revision(): number {
    return this.generation;
  }

  /** Verified installer for the last completed download. Main-process owned. */
  get installerPath(): string {
    return this.installer;
  }

  /** Last release metadata returned by the check dependency. */
  get lastStatus(): ReleaseStatus | undefined {
    return this.status;
  }

  /**
   * Check metadata without downloading. Automatic checks join a running check;
   * a manual failure stays visible, an automatic one does not replace a download
   * failure the user is already looking at.
   */
  async check(manual = false): Promise<DesktopUpdateState> {
    this.assertLive();
    if (
      this.deps.isSwitching?.()
      || this.downloadOperation !== undefined
      || this.installOperation !== undefined
      || this.downloaded
    ) return this.state;
    if (!manual && this.current.phase === 'error' && this.current.failedOperation === 'download') {
      return this.state;
    }
    const generation = this.generation;
    if (!this.checkOperation) {
      if (!this.ownerHeld && this.deps.acquireOwner) {
        this.ownerHeld = this.deps.acquireOwner();
        if (!this.ownerHeld) return this.state;
      }
      if (this.deps.recoverInterrupted && !this.recovery) {
        this.recovery = Promise.resolve(this.deps.recoverInterrupted()).then(() => undefined);
      }
      const controller = new AbortController();
      this.checkController = controller;
      const source = this.source();
      this.checkOperation = Promise.resolve()
        .then(() => this.recovery
          ? this.recovery.then(() => this.doCheck(generation, source, controller.signal))
          : this.doCheck(generation, source, controller.signal))
        .then((result) => {
          if (!this.disposed && generation === this.generation && result.phase === 'error') this.persistStage(result);
          return result;
        })
        .finally(() => {
          if (this.checkController !== controller) return;
          this.checkController = undefined;
          this.checkOperation = undefined;
          if (!this.downloaded && this.current.phase !== 'ready') this.releaseOwner();
        });
    }
    const result = await this.checkOperation;
    if (manual && generation === this.generation && result.phase === 'error') this.setState(result);
    return result;
  }

  /**
   * Download the checked candidate. `revision` binds the user's confirmation to
   * the currently selected target; a channel switch in between rejects it.
   */
  async download(version: string, revision = this.generation): Promise<DesktopUpdateState> {
    this.assertLive();
    if (
      revision !== this.generation
      || this.deps.isSwitching?.()
      || this.downloaded
      || this.installOperation !== undefined
    ) return this.state;
    if (this.downloadOperation) return this.downloadOperation;
    if (!this.ownerHeld && this.deps.acquireOwner) {
      this.ownerHeld = this.deps.acquireOwner();
      if (!this.ownerHeld) return this.state;
    }
    const generation = this.generation;
    this.downloadGeneration = generation;
    const cancellation = new AbortController();
    this.cancellation = cancellation;
    this.downloadOperation ??= Promise.resolve().then(async () => {
      await this.checkOperation;
      if (generation !== this.generation) return this.state;
      if (cancellation.signal.aborted) {
        return this.setState(this.failure(cancellation.signal.reason, 'download'));
      }
      this.assertLive();
      const candidate = this.candidate;
      if (candidate === undefined) throw new Error('没有已检查的更新可用。');
      if (version !== candidate) throw new Error('下载确认已过期，请重新检查。');
      this.deps.track?.('desktop_upgrade_click');
      this.deps.journal?.('download-requested');
      this.setState({ phase: 'downloading', version, percent: 0 });
      try {
        const installer = await this.deps.download(this.source(), version, (percent) => {
          if (this.downloadGeneration !== this.generation || this.downloadOperation === undefined) return;
          const clamped = Math.min(100, Math.max(0, percent));
          this.setState({
            phase: clamped >= 100 ? 'verifying' : 'downloading',
            version,
            percent: clamped,
          });
        }, cancellation.signal);
        if (generation !== this.generation || this.disposed) return this.state;
        cancellation.signal.throwIfAborted();
        this.installer = installer;
        this.release = { kind: 'downloaded', version };
        this.deps.journal?.('download-ready');
        return this.setState({ phase: 'ready', version });
      } catch (error) {
        if (generation !== this.generation || this.disposed) return this.state;
        this.release = { kind: 'checked', version };
        this.deps.journal?.('download-failed');
        return this.setState(this.failure(error, 'download'));
      }
    }).finally(() => {
      this.downloadOperation = undefined;
      if (this.cancellation === cancellation) this.cancellation = undefined;
      if (!this.downloaded) this.releaseOwner();
    });
    return this.downloadOperation;
  }

  /**
   * Install the prepared target after a separate user confirmation. Refuses a
   * stale revision, a target that is not prepared, or a pending channel switch.
   */
  async install(version: string | undefined = this.candidate, revision = this.generation): Promise<DesktopUpdateState> {
    this.assertLive();
    if (revision !== this.generation) return this.state;
    if (this.deps.isSwitching?.()) throw new Error('更新渠道切换尚未完成。');
    if (!this.downloaded || this.downloadOperation !== undefined || version === undefined
        || version !== this.candidate || !this.installer) {
      throw new Error('确认的更新目标尚未就绪。');
    }
    if (!this.ownerHeld && this.deps.acquireOwner) {
      this.ownerHeld = this.deps.acquireOwner();
      if (!this.ownerHeld) throw new Error('另一个进程正在处理桌面更新。');
    }
    const generation = this.generation;
    const installer = this.installer;
    this.installOperation ??= Promise.resolve().then(async () => {
      this.setState({ phase: 'installing', version });
      try {
        if (this.deps.isQuitting?.() || this.deps.isSwitching?.()) {
          if (generation === this.generation && !this.disposed) this.setState({ phase: 'ready', version });
          this.releaseOwner();
          return this.state;
        }
        const approved = await (this.deps.beforeRestart?.() ?? true);
        if (!approved) {
          await this.deps.restoreAfterInstallFailure?.(new Error('更新安装交接未获准。'));
          if (generation === this.generation && !this.disposed) this.setState({ phase: 'ready', version });
          this.releaseOwner();
          return this.state;
        }
        if (generation !== this.generation || this.disposed
            || this.deps.isSwitching?.() || this.deps.isQuitting?.()
            || !this.downloaded || this.installer !== installer || this.candidate !== version) {
          await this.deps.restoreAfterInstallFailure?.(new Error('更新目标在交接期间已失效。'));
          this.releaseOwner();
          return this.state;
        }
        this.assertLive();
        await this.deps.install(installer, true, true);
        this.release = { kind: 'handed-off', version };
        this.releaseOwner();
        return this.setState({ phase: 'installing', version });
      } catch (error) {
        try { await this.deps.restoreAfterInstallFailure?.(error); } catch { /* preserve installer handoff error */ }
        if (this.current.phase === 'error' && this.current.failedOperation === 'install') return this.state;
        return this.setState(this.failure(error, 'install'));
      }
    }).finally(() => { this.installOperation = undefined; });
    return this.installOperation;
  }

  /**
   * Return to the last known-good release after a failed or unhealthy install.
   * Only a prepared target or an install failure can roll back: a running
   * download/install and a pending channel switch refuse instead of racing.
   */
  async rollback(revision = this.generation): Promise<DesktopUpdateState> {
    this.assertLive();
    if (revision !== this.generation) return this.state;
    if (this.deps.isSwitching?.()) throw new Error('更新渠道切换尚未完成。');
    if (this.downloadOperation || this.installOperation || this.rollbackOperation) {
      throw new Error('更新仍在进行中，暂时无法回滚。');
    }
    const previous = this.deps.previousRelease?.();
    if (!previous || !this.deps.rollback) throw new Error('没有可回滚的上一版本。');
    if (this.current.phase !== 'ready'
        && !(this.current.phase === 'error' && this.current.failedOperation === 'install')) {
      throw new Error('当前没有可以回滚的安装。');
    }
    if (!this.ownerHeld && this.deps.acquireOwner) {
      this.ownerHeld = this.deps.acquireOwner();
      if (!this.ownerHeld) throw new Error('另一个进程正在处理桌面更新。');
    }
    const generation = this.generation;
    this.rollbackOperation ??= Promise.resolve().then(async () => {
      this.deps.journal?.('rollback-requested');
      this.setState({ phase: 'rolling-back', version: previous.version });
      try {
        await this.deps.rollback!(previous);
        if (generation !== this.generation || this.disposed) return this.state;
        this.release = { kind: 'none' };
        this.installer = '';
        this.status = undefined;
        this.generation += 1;
        this.deps.journal?.('rollback-complete');
        return this.setState({ phase: 'idle' });
      } catch (error) {
        if (generation !== this.generation || this.disposed) return this.state;
        this.deps.journal?.('rollback-failed');
        return this.setState(this.failure(error, 'rollback'));
      } finally {
        this.releaseOwner();
      }
    }).finally(() => { this.rollbackOperation = undefined; });
    return this.rollbackOperation;
  }

  /** Cancel an in-flight download; the download promise settles with an error state. */
  cancelDownload(): boolean {
    if (!this.cancellation || this.cancellation.signal.aborted || this.downloaded) return false;
    this.cancellation.abort(new Error('下载已取消。'));
    void this.deps.stopProcessTree?.();
    return true;
  }

  /**
   * The selected feed changed (or the prepared target is no longer valid):
   * bump the revision, cancel in-flight work, and drop the candidate.
   */
  invalidate(): void {
    if (this.disposed) return;
    this.generation += 1;
    this.checkController?.abort();
    this.checkController = undefined;
    this.checkOperation = undefined;
    this.cancellation?.abort(new Error('更新目标已失效。'));
    this.cancellation = undefined;
    this.release = { kind: 'none' };
    this.installer = '';
    this.recovery = undefined;
    this.status = undefined;
    this.setState({ phase: 'idle' });
    if (!this.installOperation) this.releaseOwner();
  }

  dispose(): void {
    this.disposed = true;
    this.checkController?.abort();
    this.cancellation?.abort(new Error('更新协调器已关闭。'));
    void this.deps.stopProcessTree?.();
    this.releaseOwner();
    void Promise.allSettled([
      this.checkOperation, this.downloadOperation, this.installOperation,
    ]);
  }

  private get candidate(): string | undefined {
    return this.release.kind === 'none' ? undefined : this.release.version;
  }

  private get downloaded(): boolean {
    return this.release.kind === 'downloaded' || this.release.kind === 'handed-off';
  }

  private assertLive(): void {
    if (this.disposed) throw new Error('更新协调器已关闭。');
  }

  private setState(state: DesktopUpdateState): DesktopUpdateState {
    if (!this.disposed) {
      this.current = { ...state };
      this.publish({ ...state });
      this.persistStage(state);
    }
    return this.state;
  }

  private persistStage(state: DesktopUpdateState): void {
    if (!this.deps.persistStage) return;
    const stage = { phase: state.phase, ...(state.version ? { version: state.version } : {}), ...(this.installer ? { installerPath: this.installer } : {}) };
    const key = JSON.stringify(stage);
    if (key === this.persistedStageKey) return;
    try { this.deps.persistStage(stage); this.persistedStageKey = key; }
    catch { /* reporting must not turn a verified update into an unsafe handoff */ }
  }

  private releaseOwner(): void {
    if (!this.ownerHeld) return;
    this.ownerHeld = false;
    try { this.deps.releaseOwner?.(); } catch { /* stale owner markers are reclaimed by the next startup */ }
  }

  private failure(error: unknown, failedOperation: UpdateFailedOperation): DesktopUpdateState {
    return {
      phase: 'error',
      ...(this.candidate === undefined ? {} : { version: this.candidate }),
      failedOperation,
      message: error instanceof Error ? error.message : String(error),
    };
  }

  private async doCheck(generation: number, source: string, signal: AbortSignal): Promise<DesktopUpdateState> {
    try {
      this.assertLive();
      if (!this.deps.enabled()) throw new Error('desktop update: this application has no packaged update source');
      signal.throwIfAborted();
      const status = await this.deps.check(source, signal);
      if (generation !== this.generation || this.disposed) return this.state;
      this.status = status;
      if (status.error) throw new Error(status.error);
      const latest = String(status.latest ?? '').trim();
      const selected: SelectedUpdateVersion = latest
        ? selectUpdateVersion(this.deps.currentVersion(), latest)
        : { available: false };
      if (selected.reason === 'invalid') throw new Error('更新源返回的版本号无效。');
      this.release = status.available && selected.available && latest
        ? { kind: 'checked', version: latest }
        : { kind: 'none' };
      return this.setState(
        this.candidate === undefined ? { phase: 'idle' } : { phase: 'available', version: this.candidate },
      );
    } catch (error) {
      if (generation !== this.generation || this.disposed) return this.state;
      return this.failure(error, 'check');
    }
  }
}

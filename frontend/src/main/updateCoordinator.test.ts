import { describe, expect, it, vi } from 'vitest';
import { DesktopUpdateCoordinator, selectUpdateVersion, type DesktopUpdateState, type UpdateCoordinatorDeps } from './updateCoordinator.js';
import type { ReleaseStatus } from './releaseUpdate.js';

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const AVAILABLE = {
  supported: true, available: true, current: '1.0.0', latest: 'v2.0.0',
} as ReleaseStatus;

function harness(overrides: Partial<UpdateCoordinatorDeps> = {}) {
  const published: DesktopUpdateState[] = [];
  const deps: UpdateCoordinatorDeps = {
    enabled: () => true,
    currentVersion: vi.fn(() => '1.0.0'),
    check: vi.fn(async () => AVAILABLE),
    download: vi.fn(async (_source, _version, onProgress) => {
      onProgress(40);
      onProgress(100);
      return 'C:/updates/Atlas-2.0.0-Setup.exe';
    }),
    install: vi.fn(),
    beforeRestart: vi.fn(async () => true),
    ...overrides,
  };
  const coordinator = new DesktopUpdateCoordinator(
    (state) => published.push(state), deps, () => 'https://updates.example/release',
  );
  return { coordinator, deps, published };
}

describe('selectUpdateVersion', () => {
  it('offers a newer release, allows prereleases, and refuses downgrades by default', () => {
    expect(selectUpdateVersion('1.0.0', '2.0.0')).toEqual({ available: true });
    expect(selectUpdateVersion('1.0.0', '2.0.0-beta.1')).toEqual({ available: true });
    expect(selectUpdateVersion('1.0.0', '2.0.0-beta.1', { allowPrerelease: false }))
      .toEqual({ available: false, reason: 'prerelease' });
    expect(selectUpdateVersion('2.0.0', '1.9.9')).toEqual({ available: false, reason: 'downgrade' });
    expect(selectUpdateVersion('2.0.0', '1.9.9', { allowDowngrade: true })).toEqual({ available: true });
    expect(selectUpdateVersion('1.0.0', '1.0.0')).toEqual({ available: false, reason: 'same' });
    expect(selectUpdateVersion('1.0.0', 'not-a-version')).toEqual({ available: false, reason: 'invalid' });
  });
});

describe('DesktopUpdateCoordinator check', () => {
  it('publishes available for a newer feed version without downloading', async () => {
    const { coordinator, deps, published } = harness();
    await expect(coordinator.check(true)).resolves.toEqual({ phase: 'available', version: 'v2.0.0' });
    expect(published.at(-1)).toEqual({ phase: 'available', version: 'v2.0.0' });
    expect(deps.download).not.toHaveBeenCalled();
    expect(deps.check).toHaveBeenCalledWith('https://updates.example/release', expect.any(AbortSignal));
  });

  it('reports idle when the feed has no newer version', async () => {
    const { coordinator } = harness({
      check: vi.fn(async () => ({ ...AVAILABLE, available: false })),
    });
    await expect(coordinator.check(true)).resolves.toEqual({ phase: 'idle' });
  });

  it('refuses to check without a packaged update source and keeps a manual failure visible', async () => {
    const { coordinator, deps, published } = harness({ enabled: () => false });
    await expect(coordinator.check(true)).resolves.toMatchObject({ phase: 'error', failedOperation: 'check' });
    expect(published.at(-1)).toMatchObject({ phase: 'error', failedOperation: 'check' });
    expect(deps.currentVersion).not.toHaveBeenCalled();
  });

  it('does not publish an automatic check failure but returns it to the caller', async () => {
    const { coordinator, published } = harness({
      check: vi.fn(async () => ({ ...AVAILABLE, available: false, error: 'offline' })),
    });
    await expect(coordinator.check(false)).resolves.toMatchObject({ phase: 'error', message: 'offline' });
    expect(published).toEqual([]);
  });

  it('skips an automatic re-check while the last failure was a download', async () => {
    const download = vi.fn(async () => { throw new Error('connection reset'); });
    const check = vi.fn(async () => AVAILABLE);
    const { coordinator } = harness({ download, check });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    expect(coordinator.state).toMatchObject({ phase: 'error', failedOperation: 'download' });
    const calls = check.mock.calls.length;
    await expect(coordinator.check(false)).resolves.toMatchObject({ phase: 'error', failedOperation: 'download' });
    expect(check.mock.calls.length).toBe(calls);
  });

  it('joins a running check and returns the same state', async () => {
    const gate = deferred<ReleaseStatus>();
    const check = vi.fn(() => gate.promise);
    const { coordinator } = harness({ check });
    const first = coordinator.check(true);
    const second = coordinator.check(true);
    gate.resolve(AVAILABLE);
    await expect(first).resolves.toEqual({ phase: 'available', version: 'v2.0.0' });
    await expect(second).resolves.toEqual({ phase: 'available', version: 'v2.0.0' });
    expect(check).toHaveBeenCalledTimes(1);
  });

  it('checks a newly selected feed without waiting for or storing the old response', async () => {
    const gate = deferred<ReleaseStatus>();
    const check = vi.fn<UpdateCoordinatorDeps['check']>()
      .mockImplementationOnce(() => gate.promise)
      .mockResolvedValueOnce({ ...AVAILABLE, latest: 'v3.0.0' });
    const { coordinator } = harness({ check });
    const previous = coordinator.check(true);
    await Promise.resolve();
    coordinator.invalidate();
    expect(check.mock.calls[0][1].aborted).toBe(true);
    await expect(coordinator.check(true)).resolves.toMatchObject({ version: 'v3.0.0' });
    gate.resolve(AVAILABLE);
    await previous;
    expect(coordinator.lastStatus?.latest).toBe('v3.0.0');
  });

  it('treats an invalid feed version as a failure instead of offering it', async () => {
    const { coordinator } = harness({
      check: vi.fn(async () => ({ ...AVAILABLE, latest: 'qqq' })),
    });
    await expect(coordinator.check(true)).resolves.toMatchObject({
      phase: 'error', failedOperation: 'check', message: expect.stringContaining('版本号无效') as string,
    });
  });
});

describe('DesktopUpdateCoordinator download', () => {
  it('publishes downloading/verifying progress and ready, then exposes the installer path', async () => {
    const journal = vi.fn();
    const track = vi.fn();
    const { coordinator, deps } = harness({ journal, track });
    await coordinator.check(true);
    const state = await coordinator.download('v2.0.0');
    expect(state).toEqual({ phase: 'ready', version: 'v2.0.0' });
    expect(deps.install).not.toHaveBeenCalled();
    expect(track).toHaveBeenCalledWith('desktop_upgrade_click');
    expect(journal).toHaveBeenCalledWith('download-requested');
    expect(journal).toHaveBeenCalledWith('download-ready');
    expect(coordinator.installerPath).toBe('C:/updates/Atlas-2.0.0-Setup.exe');
    expect((deps.download as ReturnType<typeof vi.fn>).mock.calls[0].slice(0, 2))
      .toEqual(['https://updates.example/release', 'v2.0.0']);
  });

  it('refuses a stale confirmation revision and an unknown candidate', async () => {
    const { coordinator } = harness();
    await coordinator.check(true);
    await expect(coordinator.download('v2.0.0', coordinator.revision + 1))
      .resolves.toEqual({ phase: 'available', version: 'v2.0.0' });
    await coordinator.invalidate();
    await expect(coordinator.download('v2.0.0')).rejects.toThrow('没有已检查的更新可用。');
  });

  it('refuses a version that is not the checked candidate', async () => {
    const { coordinator } = harness();
    await coordinator.check(true);
    await expect(coordinator.download('9.9.9')).rejects.toThrow('下载确认已过期');
  });

  it('returns to the checked target and publishes a download failure for a retry', async () => {
    const download = vi.fn()
      .mockRejectedValueOnce(new Error('连接被重置'))
      .mockImplementationOnce(async (_source, _version, onProgress) => {
        onProgress(100);
        return 'C:/updates/Atlas-2.0.0-Setup.exe';
      });
    const { coordinator, published } = harness({ download });
    await coordinator.check(true);
    await expect(coordinator.download('v2.0.0')).resolves.toMatchObject({
      phase: 'error', failedOperation: 'download', message: '连接被重置',
    });
    expect(published.at(-1)).toMatchObject({ phase: 'error', failedOperation: 'download' });
    await expect(coordinator.download('v2.0.0')).resolves.toEqual({ phase: 'ready', version: 'v2.0.0' });
    expect(download).toHaveBeenCalledTimes(2);
  });

  it('invalidates an in-flight download when the target changes', async () => {
    const gate = deferred<string>();
    const download = vi.fn(async (_source, _version, onProgress) => {
      onProgress(10);
      return gate.promise;
    });
    const { coordinator, published } = harness({ download });
    await coordinator.check(true);
    const operation = coordinator.download('v2.0.0');
    await vi.waitFor(() => expect(coordinator.state.phase).toBe('downloading'));
    const before = published.length;
    coordinator.invalidate();
    gate.resolve('C:/updates/old.exe');
    await expect(operation).resolves.toEqual({ phase: 'idle' });
    expect(coordinator.revision).toBe(1);
    expect(published.slice(before).every((state) => state.phase === 'idle')).toBe(true);
    expect(coordinator.installerPath).toBe('');
  });

  it('honors cancellation while waiting for an existing check and never starts transport', async () => {
    const gate = deferred<ReleaseStatus>();
    const download = vi.fn(async () => 'unused.exe');
    const { coordinator } = harness({ check: vi.fn(() => gate.promise), download });
    const checking = coordinator.check(true);
    await vi.waitFor(() => expect(coordinator.state.phase).toBe('idle'));
    const operation = coordinator.download('v2.0.0');
    coordinator.cancelDownload();
    gate.resolve(AVAILABLE);
    await checking;
    await expect(operation).resolves.toMatchObject({ phase: 'error', message: '下载已取消。' });
    expect(download).not.toHaveBeenCalled();
  });

  it('blocks a new check while a download is in flight', async () => {
    const gate = deferred<string>();
    const download = vi.fn(() => gate.promise);
    const check = vi.fn(async () => AVAILABLE);
    const { coordinator } = harness({ download, check });
    await coordinator.check(true);
    const operation = coordinator.download('v2.0.0');
    await vi.waitFor(() => expect(coordinator.state.phase).toBe('downloading'));
    await expect(coordinator.check(true)).resolves.toMatchObject({ phase: 'downloading' });
    expect(check).toHaveBeenCalledTimes(1);
    gate.resolve('C:/updates/Atlas-Setup.exe');
    await operation;
  });
});

describe('DesktopUpdateCoordinator install handoff', () => {
  it('refuses installation before a verified download', async () => {
    const { coordinator } = harness();
    await coordinator.check(true);
    await expect(coordinator.install('v2.0.0')).rejects.toThrow('确认的更新目标尚未就绪。');
  });

  it('runs the pre-restart guard and hands the verified installer off when approved', async () => {
    const beforeRestart = vi.fn(async () => true);
    const { coordinator, deps, published } = harness({ beforeRestart });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    const state = await coordinator.install('v2.0.0');
    expect(beforeRestart).toHaveBeenCalledTimes(1);
    expect(deps.install).toHaveBeenCalledWith('C:/updates/Atlas-2.0.0-Setup.exe', true, true);
    expect(state).toEqual({ phase: 'installing', version: 'v2.0.0' });
    expect(published.at(-1)).toEqual({ phase: 'installing', version: 'v2.0.0' });
  });

  it('returns to ready when the pre-restart guard declines', async () => {
    const { coordinator, deps } = harness({ beforeRestart: async () => false });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    await expect(coordinator.install('v2.0.0')).resolves.toEqual({ phase: 'ready', version: 'v2.0.0' });
    expect(deps.install).not.toHaveBeenCalled();
  });

  it('keeps the prepared target usable and reports an install failure', async () => {
    const install = vi.fn(() => { throw new Error('installer spawn failed'); });
    const restoreAfterInstallFailure = vi.fn(async () => undefined);
    const { coordinator, deps } = harness({ install, restoreAfterInstallFailure });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    await expect(coordinator.install('v2.0.0')).resolves.toMatchObject({
      phase: 'error', failedOperation: 'install', message: 'installer spawn failed',
    });
    expect(coordinator.state.phase).toBe('error');
    // The verified target is still owned by the main process for a later retry.
    expect(coordinator.installerPath).toBe('C:/updates/Atlas-2.0.0-Setup.exe');
    expect(deps.install).toHaveBeenCalledTimes(1);
    expect(restoreAfterInstallFailure).toHaveBeenCalledWith(expect.objectContaining({ message: 'installer spawn failed' }));
  });

  it('refuses installation while a channel switch is pending', async () => {
    const { coordinator } = harness({ isSwitching: () => true });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    await expect(coordinator.install('v2.0.0')).rejects.toThrow('更新渠道切换尚未完成。');
  });

  it('does not hand off a prepared installer after a channel switch during the async guard', async () => {
    const guard = deferred<boolean>();
    let switching = false;
    const { coordinator, deps } = harness({ beforeRestart: () => guard.promise, isSwitching: () => switching });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    const operation = coordinator.install('v2.0.0');
    await vi.waitFor(() => expect(coordinator.state.phase).toBe('installing'));
    switching = true;
    coordinator.invalidate();
    guard.resolve(true);
    await expect(operation).resolves.toEqual({ phase: 'idle' });
    expect(deps.install).not.toHaveBeenCalled();
  });

  it('does not start handoff after shutdown begins during the async guard', async () => {
    const guard = deferred<boolean>();
    let quitting = false;
    const { coordinator, deps } = harness({ beforeRestart: () => guard.promise, isQuitting: () => quitting });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    const operation = coordinator.install('v2.0.0');
    await vi.waitFor(() => expect(coordinator.state.phase).toBe('installing'));
    quitting = true;
    guard.resolve(true);
    await expect(operation).resolves.toMatchObject({ phase: 'installing' });
    expect(deps.install).not.toHaveBeenCalled();
  });
});

describe('DesktopUpdateCoordinator lifecycle', () => {
  it('persists a failed check before releasing the journal owner', async () => {
    const releaseOwner = vi.fn();
    const persistStage = vi.fn();
    const { coordinator } = harness({
      acquireOwner: () => true, releaseOwner, persistStage,
      check: async () => { throw new Error('invalid release feed'); },
    });
    await expect(coordinator.check(true)).resolves.toMatchObject({ phase: 'error', failedOperation: 'check' });
    expect(persistStage).toHaveBeenCalledExactlyOnceWith({ phase: 'error' });
    expect(persistStage.mock.invocationCallOrder[0]).toBeLessThan(releaseOwner.mock.invocationCallOrder[0]);
  });

  it('uses a single cross-process owner and persists phase transitions', async () => {
    const acquireOwner = vi.fn(() => true);
    const releaseOwner = vi.fn();
    const persistStage = vi.fn();
    const { coordinator } = harness({ acquireOwner, releaseOwner, persistStage });
    await coordinator.check(true);
    expect(acquireOwner).toHaveBeenCalledTimes(1);
    expect(releaseOwner).toHaveBeenCalledTimes(1);
    expect(persistStage).toHaveBeenCalledWith({ phase: 'available', version: 'v2.0.0' });
  });

  it('does not start feed work when another process owns updates', async () => {
    const check = vi.fn(async () => AVAILABLE);
    const { coordinator } = harness({ acquireOwner: () => false, check });
    await expect(coordinator.check(true)).resolves.toEqual({ phase: 'idle' });
    expect(check).not.toHaveBeenCalled();
  });

  it('persists only phase or verified-installer transitions, not progress ticks', async () => {
    const persistStage = vi.fn();
    const download = vi.fn(async (_source, _version, progress) => {
      progress(10); progress(35); progress(70); progress(100);
      return 'C:/updates/Atlas-2.0.0-Setup.exe';
    });
    const { coordinator } = harness({ persistStage, download });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    expect(persistStage.mock.calls.map(([stage]) => stage.phase)).toEqual([
      'available', 'downloading', 'verifying', 'ready',
    ]);
    expect(persistStage.mock.calls.at(-1)?.[0]).toMatchObject({ installerPath: 'C:/updates/Atlas-2.0.0-Setup.exe' });
  });

  it('publishes nothing after dispose and refuses further operations', async () => {
    const { coordinator, published } = harness();
    await coordinator.check(true);
    const before = published.length;
    coordinator.dispose();
    await expect(coordinator.check(true)).rejects.toThrow('已关闭');
    expect(published.length).toBe(before);
  });
});

describe('DesktopUpdateCoordinator rollback', () => {
  const previous = {
    version: '1.0.0',
    installerPath: 'C:/updates/Atlas-1.0.0-Setup.exe',
  };

  it('returns to the last known-good release after a prepared install', async () => {
    const journal = vi.fn();
    const rollback = vi.fn(async () => undefined);
    const { coordinator, published } = harness({
      journal,
      previousRelease: () => previous,
      rollback,
    });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    const state = await coordinator.rollback();
    expect(state).toEqual({ phase: 'idle' });
    expect(rollback).toHaveBeenCalledWith(previous);
    expect(journal).toHaveBeenCalledWith('rollback-requested');
    expect(journal).toHaveBeenCalledWith('rollback-complete');
    expect(published.some((item) => item.phase === 'rolling-back' && item.version === '1.0.0'))
      .toBe(true);
    // The prepared target is gone so a stale confirmation cannot install it.
    expect(coordinator.installerPath).toBe('');
    await expect(coordinator.install('v2.0.0')).rejects.toThrow('确认的更新目标尚未就绪。');
  });

  it('publishes a rollback failure without pretending the install succeeded', async () => {
    const { coordinator } = harness({
      previousRelease: () => previous,
      rollback: async () => { throw new Error('previous installer missing'); },
    });
    await coordinator.check(true);
    await coordinator.download('v2.0.0');
    await expect(coordinator.rollback()).resolves.toMatchObject({
      phase: 'error', failedOperation: 'rollback', message: 'previous installer missing',
    });
  });

  it('refuses a rollback with no previous release or before a download is ready', async () => {
    const { coordinator } = harness();
    await coordinator.check(true);
    await expect(coordinator.rollback()).rejects.toThrow('没有可回滚的上一版本。');

    const ready = harness({
      previousRelease: () => previous,
      rollback: vi.fn(),
    });
    await ready.coordinator.check(true);
    await expect(ready.coordinator.rollback()).rejects.toThrow('当前没有可以回滚的安装。');
  });

  it('refuses a rollback while a download is still in flight', async () => {
    const pending = deferred<string>();
    const { coordinator } = harness({
      download: vi.fn(() => pending.promise),
      previousRelease: () => previous,
      rollback: vi.fn(async () => undefined),
    });
    await coordinator.check(true);
    const download = coordinator.download('v2.0.0');
    await expect(coordinator.rollback()).rejects.toThrow('更新仍在进行中');
    pending.resolve('C:/updates/Atlas-2.0.0-Setup.exe');
    await download;
  });
});

describe('DesktopUpdateCoordinator local release stub', () => {
  it('runs check, verified download and handoff without a real release server', async () => {
    const { mkdtempSync, writeFileSync, readFileSync } = await import('node:fs');
    const { createHash } = await import('node:crypto');
    const { tmpdir } = await import('node:os');
    const path = await import('node:path');
    const { compareSemver } = await import('./releaseUpdate.js');

    const dir = mkdtempSync(path.join(tmpdir(), 'atlas-release-stub-'));
    const installerName = 'Atlas-2.0.0-Setup.exe';
    const installerBytes = Buffer.from('MZ local installer stub');
    const sha256 = createHash('sha256').update(installerBytes).digest('hex');
    writeFileSync(path.join(dir, installerName), installerBytes);
    writeFileSync(path.join(dir, 'release-feed.json'), JSON.stringify({
      version: '2.0.0', installer: installerName, sha256, notes: 'Minimum-Atlas-Version: 1.0.0',
    }));
    let tampered = false;
    const stub = {
      async check(current: string): Promise<ReleaseStatus> {
        const feed = JSON.parse(readFileSync(path.join(dir, 'release-feed.json'), 'utf8')) as {
          version: string; installer: string; sha256: string; notes: string;
        };
        return {
          supported: true, current, latest: feed.version,
          available: compareSemver(feed.version, current) > 0,
          assetName: feed.installer, notes: feed.notes,
        };
      },
      async download(version: string, onProgress: (percent: number) => void): Promise<string> {
        if (version !== '2.0.0') throw new Error('unknown release');
        const feed = JSON.parse(readFileSync(path.join(dir, 'release-feed.json'), 'utf8')) as {
          installer: string; sha256: string;
        };
        const source = path.join(dir, feed.installer);
        const bytes = readFileSync(source);
        const actual = createHash('sha256').update(bytes).digest('hex');
        if (tampered || actual !== feed.sha256) throw new Error('SHA256 mismatch, refusing installer');
        onProgress(50);
        const target = path.join(dir, 'updates', feed.installer);
        const { mkdirSync, copyFileSync } = await import('node:fs');
        mkdirSync(path.dirname(target), { recursive: true });
        copyFileSync(source, target);
        onProgress(100);
        return target;
      },
    };

    const install = vi.fn();
    const coordinator = new DesktopUpdateCoordinator(
      () => undefined,
      {
        enabled: () => true,
        currentVersion: () => '1.0.0',
        check: (source, signal) => stub.check('1.0.0'),
        download: (source, version, onProgress) => stub.download(version, onProgress),
        install,
        beforeRestart: async () => true,
      },
      () => 'local://release-feed',
    );
    expect((await coordinator.check(true)).phase).toBe('available');
    expect((await coordinator.download('2.0.0')).phase).toBe('ready');
    const ready = coordinator.installerPath;
    expect(readFileSync(ready)).toEqual(installerBytes);
    expect((await coordinator.install('2.0.0')).phase).toBe('installing');
    expect(install).toHaveBeenCalledWith(ready, true, true);

    // A corrupted local feed is a failed download, never an install handoff.
    tampered = true;
    coordinator.invalidate();
    writeFileSync(path.join(dir, 'release-feed.json'), JSON.stringify({
      version: '2.0.0', installer: installerName, sha256, notes: '',
    }));
    // Pin the checked candidate back after invalidation via a fresh coordinator.
    const failing = new DesktopUpdateCoordinator(
      () => undefined,
      {
        enabled: () => true,
        currentVersion: () => '1.0.0',
        check: () => stub.check('1.0.0'),
        download: (source, version, onProgress) => stub.download(version, onProgress),
        install,
        beforeRestart: async () => true,
      },
      () => 'local://release-feed',
    );
    await failing.check(true);
    await expect(failing.download('2.0.0')).resolves.toMatchObject({
      phase: 'error', failedOperation: 'download', message: expect.stringContaining('SHA256'),
    });
    expect(install).toHaveBeenCalledTimes(1);
  });
});

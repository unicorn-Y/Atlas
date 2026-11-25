import { afterEach, describe, expect, it, vi } from 'vitest';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import {
  allowUnsignedInstallerOverride,
  createUpdateLifecycleStore,
  assertTrustedReleaseUrl,
  checkReleaseUpdate,
  downloadVerifiedInstaller,
  hasAuthenticodeSignature,
  isTrustedReleaseUrl,
  launchVerifiedInstaller,
  resolveInstallerTarget,
  unsignedInstallerAllowed,
} from './releaseUpdate.js';

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

const cleanup: string[] = [];
function userDataDir(): string {
  const dir = mkdtempSync(path.join(tmpdir(), 'atlas-release-update-'));
  cleanup.push(dir);
  return dir;
}
afterEach(() => { for (const dir of cleanup.splice(0)) rmSync(dir, { recursive: true, force: true }); });

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } });
}
function binaryResponse(bytes: Buffer, contentLength = true): Response {
  return new Response(new Uint8Array(bytes), {
    status: 200,
    ...(contentLength ? { headers: { 'content-length': String(bytes.length) } } : {}),
  });
}
function releaseBody(name: string, payload: Buffer, sha = createHash('sha256').update(payload).digest('hex')) {
  return {
    tag_name: 'v2.0.0',
    body: `${name} sha256 ${sha}`,
    assets: [{ name, browser_download_url: `https://updates.example/${name}` }],
  };
}
/** A structurally valid PE32 image with an empty certificate-table entry (i.e. unsigned). */
function unsignedPe(): Buffer {
  const bytes = Buffer.alloc(512);
  bytes.write('MZ', 0, 'ascii');
  bytes.writeUInt32LE(0x80, 0x3c);
  bytes.write('PE\0\0', 0x80, 'ascii');
  bytes.writeUInt16LE(0x10b, 0x80 + 24);
  // IMAGE_DIRECTORY_ENTRY_SECURITY = optionalHeader(0x98) + 96 + 4*8 = 0x118.
  bytes.writeUInt32LE(0, 0x118);
  bytes.writeUInt32LE(0, 0x11c);
  return bytes;
}
/** Same PE, but with a forged certificate-table entry (non-zero offset/length, no blob). */
function forgedSignedPe(): Buffer {
  const bytes = unsignedPe();
  bytes.writeUInt32LE(0x1f0, 0x118);
  bytes.writeUInt32LE(0x40, 0x11c);
  return bytes;
}

describe('release update policy', () => {
  it('limits the unsigned installer escape hatch to explicit unpackaged development', () => {
    expect(allowUnsignedInstallerOverride(true, '1')).toBe(true);
    expect(allowUnsignedInstallerOverride(false, '1')).toBe(false);
    expect(allowUnsignedInstallerOverride(undefined, '1')).toBe(false);
    expect(allowUnsignedInstallerOverride(true, 'true')).toBe(false);
  });

  it('forces a supported release when the current version is below its declared minimum', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      status: 200,
      ok: true,
      json: async () => ({ tag_name: 'v2.4.0', body: 'Notes\nMinimum-Atlas-Version: 2.3.0', assets: [] }),
    }));

    await expect(checkReleaseUpdate('https://api.github.com/repos/atlas/atlas/releases/latest', '2.1.0', 'unused-test-userdata'))
      .resolves.toEqual(expect.objectContaining({ supported: true, current: '2.1.0', latest: 'v2.4.0', minimumVersion: '2.3.0', mandatory: true, available: true }));
  });

  it('does not force a current version that meets the declared minimum', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      status: 200,
      ok: true,
      json: async () => ({ tag_name: 'v2.4.0', body: 'Minimum-Atlas-Version: 2.3.0', assets: [] }),
    }));

    await expect(checkReleaseUpdate('https://api.github.com/repos/atlas/atlas/releases/latest', '2.3.0', 'unused-test-userdata'))
      .resolves.toEqual(expect.objectContaining({ mandatory: false, available: true }));
  });

  it('does not let skipped versions or reminder delays suppress mandatory updates', async () => {
    const userData = mkdtempSync(path.join(tmpdir(), 'atlas-release-policy-'));
    try {
      writeFileSync(path.join(userData, 'release-update-prefs.json'), JSON.stringify({ skipped: '2.4.0', remindAfter: Date.now() + 86_400_000 }));
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
        status: 200, ok: true,
        json: async () => ({ tag_name: '2.4.0', body: 'Minimum-Atlas-Version: 2.3.0', assets: [{ name: 'Atlas-Setup.exe' }] }),
      }));
      await expect(checkReleaseUpdate('https://github.com/atlas/releases/latest', '2.1.0', userData))
        .resolves.toMatchObject({ mandatory: true, available: true, skipped: true, assetName: 'Atlas-Setup.exe' });
    } finally { rmSync(userData, { recursive: true, force: true }); }
  });

  it('rejects a minimum version that the published release cannot satisfy', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      status: 200, ok: true,
      json: async () => ({ tag_name: '2.4.0', body: 'Minimum-Atlas-Version: 3.0.0' }),
    }));
    await expect(checkReleaseUpdate('https://github.com/atlas/releases/latest', '2.1.0', 'unused-test-userdata'))
      .resolves.toMatchObject({ available: false, error: 'Release 的最低支持版本高于当前发布版本。' });
  });

  it('aborts a release check that stops sending inside the configured idle window', async () => {
    const previous = process.env.ATLAS_DESKTOP_UPDATE_HTTP_IDLE_TIMEOUT_MS;
    process.env.ATLAS_DESKTOP_UPDATE_HTTP_IDLE_TIMEOUT_MS = '30';
    try {
      vi.stubGlobal('fetch', vi.fn((_url: string, init?: { signal?: AbortSignal }) => new Promise((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => reject(init.signal?.reason), { once: true });
      })));
      await expect(checkReleaseUpdate('https://github.com/atlas/releases/latest', '2.1.0', 'unused-test-userdata'))
        .resolves.toMatchObject({ available: false, error: expect.stringContaining('空闲超时') as string });
    } finally {
      if (previous === undefined) delete process.env.ATLAS_DESKTOP_UPDATE_HTTP_IDLE_TIMEOUT_MS;
      else process.env.ATLAS_DESKTOP_UPDATE_HTTP_IDLE_TIMEOUT_MS = previous;
    }
  });

  it('applies the update host policy before making a request', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    await expect(checkReleaseUpdate('https://untrusted.example/release', '2.1.0', 'unused-test-userdata'))
      .resolves.toMatchObject({ available: false, error: expect.stringContaining('域名不受信任') });
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe('release URL trust boundary (P0-3)', () => {
  it.each([
    ['http://github.com/atlas/atlas/releases/latest', /必须使用 HTTPS/],
    ['https://github.com:8443/atlas/atlas/releases/latest', /非标准端口/],
    ['https://user:pass@github.com/atlas/atlas/releases/latest', /登录凭据/],
    ['https://github.com%2f@evil.example/atlas/releases', /登录凭据/],
    ['https://github.com.evil.example/atlas/releases/latest', /域名不受信任/],
    ['https://github.com./atlas/releases/latest', /域名写法不受信任/],
    ['https://127.0.0.1/atlas/releases/latest', /IP 地址/],
    ['https://[::1]/atlas/releases/latest', /IP 地址/],
    ['https://github.com\\@evil.example/atlas/releases', /非法字符/],
    ['not a url', /不是合法的 URL/],
  ])('rejects %s', (url, pattern) => {
    expect(() => assertTrustedReleaseUrl(url)).toThrow(pattern);
    expect(isTrustedReleaseUrl(url)).toBe(false);
  });

  it('allows only the official GitHub release hosts on the default HTTPS port', () => {
    expect(isTrustedReleaseUrl('https://api.github.com/repos/atlas/atlas/releases/latest')).toBe(true);
    expect(isTrustedReleaseUrl('https://github.com/atlas/atlas/releases/latest')).toBe(true);
    expect(isTrustedReleaseUrl('https://github.com:443/atlas/atlas/releases/latest')).toBe(true);
    expect(isTrustedReleaseUrl('https://objects.githubusercontent.com/asset')).toBe(true);
  });

  it('never widens the allowlist from malformed ATLAS_RELEASE_HOSTS entries', () => {
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'evil.example/path,*.evil.example,good.example:8443,mirror.example');
    expect(isTrustedReleaseUrl('https://mirror.example/release')).toBe(true);
    expect(isTrustedReleaseUrl('https://evil.example/release')).toBe(false);
    expect(isTrustedReleaseUrl('https://good.example/release')).toBe(false);
  });

  it('re-validates every redirect hop against the host allowlist', async () => {
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'updates.example');
    const fetchMock = vi.fn(async () => ({
      status: 302,
      ok: false,
      headers: new Headers({ location: 'https://evil.example/payload.exe' }),
      body: null,
    }));
    vi.stubGlobal('fetch', fetchMock);
    await expect(downloadVerifiedInstaller('https://updates.example/release', '2.0.0', userDataDir(), () => undefined))
      .rejects.toThrow(/更新源重定向地址域名不受信任/);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('installer download target containment (P0-3)', () => {
  const root = mkdtempSync(path.join(tmpdir(), 'atlas-installer-target-'));
  afterEach(() => rmSync(root, { recursive: true, force: true }));

  it.each([
    '../evil-setup.exe',
    '..\\evil-setup.exe',
    '/tmp/evil-setup.exe',
    'C:\\Windows\\evil-setup.exe',
    '..',
    '.hidden-setup.exe',
    'dotdot..setup.exe',
    'Atlas-Setup.exe:stream',
    'Atlas-Setup.exe ',
    '',
  ])('rejects %j', (name) => {
    expect(() => resolveInstallerTarget(root, name)).toThrow(/已拒绝安装/);
  });

  it('rejects a relative download directory', () => {
    expect(() => resolveInstallerTarget('relative-user-data', 'Atlas-Setup.exe')).toThrow(/绝对路径/);
  });

  it('resolves a plain installer name inside <userData>/updates', () => {
    const resolved = resolveInstallerTarget(root, 'Atlas-Setup.exe');
    expect(resolved.directory).toBe(path.join(root, 'updates'));
    expect(resolved.target).toBe(path.join(root, 'updates', 'Atlas-Setup.exe'));
    expect(path.basename(resolved.target)).toBe('Atlas-Setup.exe');
  });
});

describe('installer download verification (P0-3)', () => {
  it('refuses an installer whose bytes do not match the published SHA256', async () => {
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'updates.example');
    const payload = Buffer.from('an installer payload whose hash will not match');
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/release')) return jsonResponse(releaseBody('Atlas-Setup.exe', payload, 'a'.repeat(64)));
      return binaryResponse(payload);
    }));
    const userData = userDataDir();
    await expect(downloadVerifiedInstaller('https://updates.example/release', '2.0.0', userData, () => undefined))
      .rejects.toThrow(/SHA256 不匹配/);
    // The rejected bytes must never stay on disk as a launchable installer.
    expect(existsSync(path.join(userData, 'updates', 'Atlas-Setup.exe'))).toBe(false);
  });

  it('aborts an over-sized installer instead of filling the disk', async () => {
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'updates.example');
    vi.stubEnv('ATLAS_DESKTOP_UPDATE_MAX_INSTALLER_BYTES', '16');
    const payload = Buffer.alloc(64, 0x41);
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/release')) return jsonResponse(releaseBody('Atlas-Setup.exe', payload));
      // No content-length: the stream guard has to stop the transfer by itself.
      return binaryResponse(payload, false);
    }));
    const userData = userDataDir();
    await expect(downloadVerifiedInstaller('https://updates.example/release', '2.0.0', userData, () => undefined))
      .rejects.toThrow(/大小上限/);
    expect(existsSync(path.join(userData, 'updates', 'Atlas-Setup.exe'))).toBe(false);
  });

  it('rejects a non-HTTPS installer asset URL before making the request', async () => {
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'updates.example');
    const payload = Buffer.from('payload');
    const release = releaseBody('Atlas-Setup.exe', payload);
    release.assets[0].browser_download_url = 'http://updates.example/Atlas-Setup.exe';
    const fetchMock = vi.fn(async () => jsonResponse(release));
    vi.stubGlobal('fetch', fetchMock);
    await expect(downloadVerifiedInstaller('https://updates.example/release', '2.0.0', userDataDir(), () => undefined))
      .rejects.toThrow(/安装包下载地址必须使用 HTTPS/);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('unsigned Windows installer posture (P0-3)', () => {
  it('is fail-closed by default and only opens for the unpackaged dev escape hatch', () => {
    expect(unsignedInstallerAllowed('win32', undefined, undefined)).toBe(false);
    expect(unsignedInstallerAllowed('win32', undefined, '1')).toBe(false);
    expect(unsignedInstallerAllowed('win32', false, '1')).toBe(false);
    expect(unsignedInstallerAllowed('win32', true, undefined)).toBe(false);
    expect(unsignedInstallerAllowed('win32', true, 'true')).toBe(false);
    expect(unsignedInstallerAllowed('darwin', true, '1')).toBe(false);
    expect(unsignedInstallerAllowed('win32', true, '1')).toBe(true);
  });

  it('recognises a PE certificate-table claim but never a missing one', () => {
    expect(hasAuthenticodeSignature(unsignedPe())).toBe(false);
    expect(hasAuthenticodeSignature(forgedSignedPe())).toBe(true);
    expect(hasAuthenticodeSignature(Buffer.from('not a PE image at all'))).toBe(false);
  });

  it.runIf(process.platform === 'win32')('refuses an unsigned EXE end to end, even when the SHA256 matches', async () => {
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'updates.example');
    vi.stubEnv('ATLAS_ALLOW_UNSIGNED_UPDATE', '');
    const payload = unsignedPe();
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/release')) return jsonResponse(releaseBody('Atlas-Setup.exe', payload));
      return binaryResponse(payload);
    }));
    const userData = userDataDir();
    await expect(downloadVerifiedInstaller('https://updates.example/release', '2.0.0', userData, () => undefined))
      .rejects.toThrow(/没有 Windows Authenticode 签名/);
    expect(existsSync(path.join(userData, 'updates', 'Atlas-Setup.exe'))).toBe(false);
  });
});

describe('verified installer launch (P0-3)', () => {
  it('rejects a relative or non-installer path before spawning anything', () => {
    expect(() => launchVerifiedInstaller('Atlas-Setup.exe', process.execPath, () => undefined, () => undefined))
      .toThrow(/安装包路径无效/);
    expect(() => launchVerifiedInstaller(path.join(tmpdir(), 'Atlas-Setup.exe'), 'atlas.exe', () => undefined, () => undefined))
      .toThrow(/应用可执行文件路径无效/);
    expect(() => launchVerifiedInstaller(path.join(tmpdir(), 'not-an-installer.txt'), process.execPath, () => undefined, () => undefined))
      .toThrow(/安装包文件名不合法/);
  });

  it.runIf(process.platform === 'win32')('refuses a file that was not verified by this process (TOCTOU)', () => {
    const dir = userDataDir();
    const installer = path.join(dir, 'Atlas-Setup.exe');
    writeFileSync(installer, unsignedPe());
    expect(() => launchVerifiedInstaller(installer, process.execPath, () => undefined, () => undefined))
      .toThrow(/未经本次启动的完整性校验/);
  });
});

describe('durable update lifecycle store', () => {
  it('claims a single owner and atomically persists/reloads a stage', () => {
    const directory = userDataDir();
    const store = createUpdateLifecycleStore(directory, () => true);
    expect(store.acquireOwner()).toBe(true);
    const lock = JSON.parse(readFileSync(path.join(directory, 'update-lifecycle', 'owner.lock'), 'utf8'));
    expect(lock).toMatchObject({ pid: process.pid, token: expect.any(String) });
    expect(createUpdateLifecycleStore(directory, () => true).acquireOwner()).toBe(false);
    store.persistStage({ phase: 'ready', version: '2.0.0', installerPath: path.join(directory, 'Atlas-Setup.exe') });
    expect(store.recoverInterrupted()).toMatchObject({ phase: 'ready', version: '2.0.0', ownerPid: process.pid });
    store.releaseOwner();
    const nextOwner = createUpdateLifecycleStore(directory, () => true);
    expect(nextOwner.acquireOwner()).toBe(true);
    nextOwner.releaseOwner();
  });

  it('fails closed without the profile lock and atomically reclaims a stale lease under it', () => {
    const directory = userDataDir();
    const lifecycleDir = path.join(directory, 'update-lifecycle');
    const lockPath = path.join(lifecycleDir, 'owner.lock');
    mkdirSync(lifecycleDir, { recursive: true });
    const staleContents = JSON.stringify({ pid: process.pid + 100_000, token: 'dead-owner' });
    writeFileSync(lockPath, staleContents);
    expect(createUpdateLifecycleStore(directory).acquireOwner()).toBe(false);
    expect(readFileSync(lockPath, 'utf8')).toBe(staleContents);

    const contenders = [createUpdateLifecycleStore(directory, () => true), createUpdateLifecycleStore(directory, () => true)];
    const results = contenders.map((store) => store.acquireOwner());
    expect(results.filter(Boolean)).toHaveLength(1);
    const winner = contenders[results.indexOf(true)];
    expect(JSON.parse(readFileSync(lockPath, 'utf8'))).toMatchObject({ pid: process.pid, token: expect.any(String) });
    winner.releaseOwner();
  });
});

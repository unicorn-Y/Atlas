import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { downloadVerifiedInstaller } from './releaseUpdate.js';

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../../..');
const cleanup: string[] = [];

function userDataDir(): string {
  const dir = mkdtempSync(path.join(tmpdir(), 'atlas-r1-security-'));
  cleanup.push(dir);
  return dir;
}

function releaseJson(name: string, downloadUrl: string, payload: Buffer) {
  const sha = createHash('sha256').update(payload).digest('hex');
  return {
    tag_name: 'v2.0.0',
    body: `${name} sha256 ${sha}`,
    assets: [{ name, browser_download_url: downloadUrl }],
  };
}

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } });
}

function binaryResponse(bytes: Buffer): Response {
  return new Response(new Uint8Array(bytes), { status: 200, headers: { 'content-length': String(bytes.length) } });
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  for (const dir of cleanup.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe('release installer trust boundary', () => {
  it('rejects a source host outside the trusted release allowlist', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    await expect(downloadVerifiedInstaller('https://evil.example/release', '2.0.0', userDataDir(), () => undefined))
      .rejects.toThrow(/更新源域名不受信任/);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('rejects a non-HTTPS update source', async () => {
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'updates.example');
    vi.stubGlobal('fetch', vi.fn());
    await expect(downloadVerifiedInstaller('http://updates.example/release', '2.0.0', userDataDir(), () => undefined))
      .rejects.toThrow(/必须使用 HTTPS/);
  });

  it('rejects an installer name that escapes the download directory', async () => {
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'updates.example');
    const payload = Buffer.from('unsigned installer bytes');
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(releaseJson('../../evil_setup.exe', 'https://updates.example/evil_setup.exe', payload))));
    await expect(downloadVerifiedInstaller('https://updates.example/release', '2.0.0', userDataDir(), () => undefined))
      .rejects.toThrow(/安装包文件名不合法/);
  });

  it('rejects a download URL whose host is not trusted', async () => {
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'updates.example');
    const payload = Buffer.from('unsigned installer bytes');
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(releaseJson('Atlas-Setup.exe', 'https://evil.example/Atlas-Setup.exe', payload))));
    await expect(downloadVerifiedInstaller('https://updates.example/release', '2.0.0', userDataDir(), () => undefined))
      .rejects.toThrow(/安装包下载地址域名不受信任/);
  });

  it('refuses an unsigned installer on Windows', async () => {
    if (process.platform !== 'win32') return;
    vi.stubEnv('ATLAS_RELEASE_HOSTS', 'updates.example');
    vi.stubEnv('ATLAS_ALLOW_UNSIGNED_UPDATE', '');
    const payload = Buffer.from('an unsigned setup.exe payload, deliberately not a PE image');
    const release = releaseJson('Atlas-Setup.exe', 'https://updates.example/Atlas-Setup.exe', payload);
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith('/release')) return jsonResponse(release);
      return binaryResponse(payload);
    }));
    await expect(downloadVerifiedInstaller('https://updates.example/release', '2.0.0', userDataDir(), () => undefined))
      .rejects.toThrow(/Authenticode 签名/);
  });
});

describe('source updater launch posture', () => {
  const source = readFileSync(resolve(REPO_ROOT, 'scripts', 'atlas-update.mjs'), 'utf8');

  it('never passes a wildcard CDP origin allowlist', () => {
    expect(source).not.toMatch(/remote-allow-origins/i);
  });

  it('keeps remote debugging opt-in with a validated port', () => {
    expect(source).not.toMatch(/ATLAS_DEBUG_PORT\s*\|\|/);
    expect(source).not.toContain("'9335'");
    expect(source).toContain('function debugPortFromEnv()');
    expect(source).toContain('parsed >= 1024');
    // The only push of the debug flag must sit inside the explicit-port guard, so a
    // default launch (no ATLAS_DEBUG_PORT) carries no CDP endpoint at all.
    const launch = source.slice(source.indexOf('function launch()'), source.indexOf('// The desktop must become visible'));
    const guardAt = launch.indexOf('if (debugPort !== null)');
    const pushAt = launch.indexOf('electronArgs.push(`--remote-debugging-port=');
    expect(guardAt).toBeGreaterThan(-1);
    expect(pushAt).toBeGreaterThan(guardAt);
    expect(launch.slice(pushAt, launch.indexOf('}', pushAt))).not.toContain('allow-origins');
  });

  it('never hard-resets the worktree when auto-stash restore conflicts', () => {
    expect(source).not.toContain("'--hard'");
    expect(source).toContain('没有执行 git reset --hard');
  });
});
import { createHash } from 'node:crypto';
import {
  closeSync, createWriteStream, existsSync, lstatSync, mkdirSync, openSync, readFileSync, readSync,
  realpathSync, rmSync, statSync, writeFileSync, renameSync, linkSync, fsyncSync,
} from 'node:fs';
import { pipeline } from 'node:stream/promises';
import { Readable } from 'node:stream';
import { execFile, execFileSync, spawn } from 'node:child_process';
import { promisify } from 'node:util';
import path from 'node:path';
import { randomUUID } from 'node:crypto';

const execFileAsync = promisify(execFile);

export interface ReleaseStatus { supported: boolean; available: boolean; current: string; latest?: string; minimumVersion?: string; mandatory?: boolean; notes?: string; assetName?: string; error?: string; skipped?: boolean }

export interface DurableUpdateStage { phase: string; version?: string; installerPath?: string; ownerPid: number; updatedAt: string }

const lifecycleOwners = new Map<string, string>();

/**
 * Atomic update journal and PID lease. The caller must hold Electron's stable
 * per-profile single-instance lock for the full owner lease. That lock excludes
 * other app processes while stale PID markers are reclaimed; the in-process map
 * excludes reentrant coordinators. Calls without that guarantee fail closed.
 */
export function createUpdateLifecycleStore(userData: string, profileLockHeld: () => boolean = () => false) {
  const dir = path.join(userData, 'update-lifecycle');
  const key = path.resolve(dir);
  const marker = path.join(dir, 'stage.json');
  const lock = path.join(dir, 'owner.lock');
  let ownerToken: string | undefined;
  const assertProfileLock = () => {
    if (!profileLockHeld()) throw new Error('更新状态存储必须在 Electron profile single-instance lock 持有期间使用。');
  };
  return {
    acquireOwner(): boolean {
      if (!profileLockHeld() || lifecycleOwners.has(key)) return false;
      mkdirSync(dir, { recursive: true });
      const token = randomUUID();
      const temp = `${lock}.${process.pid}.${token}.tmp`;
      const contents = `${JSON.stringify({ pid: process.pid, token })}\n`;
      const writeFd = openSync(temp, 'wx', 0o600);
      try { writeFileSync(writeFd, contents, 'utf8'); fsyncSync(writeFd); } finally { closeSync(writeFd); }
      try {
        try { linkSync(temp, lock); }
        catch (error) {
          if ((error as NodeJS.ErrnoException).code !== 'EEXIST') return false;
          let current: { pid?: unknown; token?: unknown };
          try { current = JSON.parse(readFileSync(lock, 'utf8')); } catch { return false; }
          if (!Number.isSafeInteger(current.pid) || Number(current.pid) < 1 || typeof current.token !== 'string') return false;
          try { process.kill(Number(current.pid), 0); return false; } catch (probeError) {
            if ((probeError as NodeJS.ErrnoException).code !== 'ESRCH') return false;
          }
          // A stable Electron profile lock is required above. Re-read before unlink so
          // malformed/changed files fail closed; only a dead owner's token is removed.
          let recheck: { pid?: unknown; token?: unknown };
          try { recheck = JSON.parse(readFileSync(lock, 'utf8')); } catch { return false; }
          if (recheck.pid !== current.pid || recheck.token !== current.token) return false;
          rmSync(lock);
          try { linkSync(temp, lock); } catch { return false; }
        }
        ownerToken = token;
        lifecycleOwners.set(key, token);
        return true;
      } finally {
        try { rmSync(temp); } catch { /* temporary hard link source already removed */ }
      }
    },
    releaseOwner(): void {
      if (!ownerToken || lifecycleOwners.get(key) !== ownerToken) return;
      try {
        const current = JSON.parse(readFileSync(lock, 'utf8')) as { pid?: unknown; token?: unknown };
        if (current.pid === process.pid && current.token === ownerToken) rmSync(lock);
      } catch { /* already released */ }
      lifecycleOwners.delete(key);
      ownerToken = undefined;
    },
    persistStage(stage: Omit<DurableUpdateStage, 'ownerPid' | 'updatedAt'>): void {
      assertProfileLock();
      if (!ownerToken || lifecycleOwners.get(key) !== ownerToken) throw new Error('更新阶段 marker 只能由当前 owner 写入。');
      mkdirSync(dir, { recursive: true });
      const stageTemp = `${marker}.${process.pid}.${randomUUID()}.tmp`;
      writeFileSync(stageTemp, `${JSON.stringify({ ...stage, ownerPid: process.pid, updatedAt: new Date().toISOString() })}\n`, { mode: 0o600 });
      renameSync(stageTemp, marker);
    },
    recoverInterrupted(): DurableUpdateStage | undefined {
      assertProfileLock();
      if (!ownerToken || lifecycleOwners.get(key) !== ownerToken) throw new Error('恢复阶段前必须取得更新 owner。');
      try {
        const value = JSON.parse(readFileSync(marker, 'utf8')) as DurableUpdateStage;
        if (!value || typeof value.phase !== 'string' || typeof value.ownerPid !== 'number') return undefined;
        return value;
      } catch { return undefined; }
    },
  };
}
type Semver = { core: [number, number, number]; prerelease: Array<string | number> };
function semver(raw: string): Semver {
  const match = raw.trim().match(/^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/);
  if (!match) throw new TypeError(`无效的语义化版本号：${raw}`);
  const prerelease = match[4] ? match[4].split('.').map((part) => {
    if (!part || !/^[0-9A-Za-z-]+$/.test(part) || (/^\d+$/.test(part) && part.length > 1 && part.startsWith('0'))) {
      throw new TypeError(`无效的语义化版本预发布标识：${raw}`);
    }
    return /^\d+$/.test(part) ? Number(part) : part;
  }) : [];
  return { core: [Number(match[1]), Number(match[2]), Number(match[3])], prerelease };
}
export function compareSemver(a: string, b: string): number {
  const left = semver(a); const right = semver(b);
  for (let i = 0; i < 3; i += 1) { const diff = left.core[i] - right.core[i]; if (diff) return diff > 0 ? 1 : -1; }
  if (!left.prerelease.length || !right.prerelease.length) return left.prerelease.length === right.prerelease.length ? 0 : left.prerelease.length ? -1 : 1;
  for (let i = 0; i < Math.min(left.prerelease.length, right.prerelease.length); i += 1) {
    const l = left.prerelease[i]; const r = right.prerelease[i];
    if (l === r) continue;
    if (typeof l === 'number' && typeof r !== 'number') return -1;
    if (typeof l !== 'number' && typeof r === 'number') return 1;
    return l < r ? -1 : 1;
  }
  if (left.prerelease.length !== right.prerelease.length) return left.prerelease.length < right.prerelease.length ? -1 : 1;
  return 0;
}
/**
 * Non-authoritative pre-check: does this PE *claim* to carry an Authenticode
 * certificate table? This is only a screen that lets us refuse an obviously
 * unsigned installer without spawning PowerShell; a forged directory entry
 * still has to survive `Get-AuthenticodeSignature` below, so the cryptographic
 * verdict is never taken from these bytes.
 */
export function hasAuthenticodeSignature(pe: Buffer): boolean {
  if (pe.length < 256 || pe.toString('ascii', 0, 2) !== 'MZ') return false;
  const peOffset = pe.readUInt32LE(0x3c);
  if (peOffset < 0x40 || peOffset + 24 > pe.length || pe.toString('ascii', peOffset, peOffset + 4) !== 'PE\0\0') return false;
  const optional = peOffset + 24; const magic = pe.readUInt16LE(optional);
  const directoryOffset = magic === 0x10b ? 96 : magic === 0x20b ? 112 : 0;
  if (!directoryOffset) return false;
  // IMAGE_DIRECTORY_ENTRY_SECURITY (index 4) holds the certificate table offset/length.
  const certEntry = optional + directoryOffset + (4 * 8);
  return certEntry + 8 <= pe.length && pe.readUInt32LE(certEntry) > 0 && pe.readUInt32LE(certEntry + 4) > 0;
}
/** The unsigned build escape hatch is valid only for Electron's unpackaged default app. */
export function allowUnsignedInstallerOverride(defaultApp: boolean | undefined, envValue: string | undefined): boolean {
  return defaultApp === true && envValue === '1';
}
/**
 * Fail-closed signature policy for a downloaded Windows installer.
 *
 * A signed installer still has to pass `Get-AuthenticodeSignature`; an unsigned one is
 * refused on Windows unless the explicit unpackaged-development escape hatch is set.
 * Non-Windows installers are never executed by `launchVerifiedInstaller` at all.
 */
export function unsignedInstallerAllowed(
  platform: NodeJS.Platform,
  defaultApp: boolean | undefined,
  envValue: string | undefined,
): boolean {
  return platform === 'win32' && allowUnsignedInstallerOverride(defaultApp, envValue);
}
function releasePrefsPath(userData: string) { return path.join(userData, 'release-update-prefs.json'); }
function prefs(userData: string): { skipped?: string; remindAfter?: number } {
  try { return JSON.parse(readFileSync(releasePrefsPath(userData), 'utf8')) as { skipped?: string; remindAfter?: number }; } catch { return {}; }
}
export function setReleasePreference(userData: string, update: { skipped?: string; remindAfter?: number }) {
  const current = prefs(userData); writeFileSync(releasePrefsPath(userData), JSON.stringify({ ...current, ...update }, null, 2), 'utf8');
}
let cachedToken: string | null | undefined;
// Atlas 仓库可能是私有的：依次用 GITHUB_TOKEN / GH_TOKEN 环境变量、`gh auth token` 的登录令牌访问 GitHub API。
const githubToken = (): string | null => {
  if (cachedToken !== undefined) return cachedToken;
  cachedToken = process.env.GITHUB_TOKEN || process.env.GH_TOKEN || null;
  if (!cachedToken) {
    try { cachedToken = execFileSync('gh', ['auth', 'token'], { encoding: 'utf8', timeout: 5000, windowsHide: true }).trim() || null; }
    catch { cachedToken = null; }
  }
  return cachedToken;
};

async function fetchTrustedRelease(raw: string, label: string, init: RequestInit): Promise<Response> {
  let url = assertTrustedReleaseUrl(raw, label);
  const headers = new Headers(init.headers);
  for (let redirects = 0; redirects <= 5; redirects += 1) {
    const response = await fetch(url.toString(), { ...init, headers, redirect: 'manual' });
    if (![301, 302, 303, 307, 308].includes(response.status)) return response;
    const location = response.headers.get('location');
    if (!location) return response;
    await response.body?.cancel();
    const next = assertTrustedReleaseUrl(new URL(location, url).toString(), `${label}重定向地址`);
    if (next.origin !== url.origin) headers.delete('Authorization');
    url = next;
  }
  throw new Error(`${label}重定向次数过多。`);
}

/**
 * A release host that accepts the connection and then stops sending must not hold the
 * updater forever. The budget is an idle window (reset whenever bytes arrive), matching
 * the Desktop update transport contract; `ATLAS_DESKTOP_UPDATE_HTTP_IDLE_TIMEOUT_MS`
 * exists for tests and slow self-hosted mirrors.
 */
export function updateIdleTimeoutMs(): number {
  const configured = Number(process.env.ATLAS_DESKTOP_UPDATE_HTTP_IDLE_TIMEOUT_MS ?? 60_000);
  return Number.isFinite(configured) && configured > 0 ? configured : 60_000;
}

interface IdleWindow { signal: AbortSignal; arm(): void; dispose(): void }

function idleWindow(): IdleWindow {
  const controller = new AbortController();
  const timeout = updateIdleTimeoutMs();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const arm = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => controller.abort(new Error(`更新请求空闲超时（>${timeout}ms）`)), timeout);
    (timer as unknown as { unref?: () => void }).unref?.();
  };
  arm();
  return { signal: controller.signal, arm, dispose: () => { if (timer) clearTimeout(timer); } };
}

function combineSignals(signals: Array<AbortSignal | undefined>): { signal: AbortSignal; dispose: () => void } {
  const controller = new AbortController();
  const listeners: Array<() => void> = [];
  for (const signal of signals) {
    if (!signal) continue;
    if (signal.aborted) { controller.abort(signal.reason); break; }
    const onAbort = () => controller.abort(signal.reason);
    signal.addEventListener('abort', onAbort, { once: true });
    listeners.push(() => signal.removeEventListener('abort', onAbort));
  }
  return {
    signal: controller.signal,
    dispose: () => { for (const off of listeners) off(); },
  };
}

function abortedError(idle: IdleWindow, external: AbortSignal | undefined): Error | null {
  if (external?.aborted) {
    return external.reason instanceof Error ? external.reason : new Error('下载已取消。');
  }
  if (idle.signal.aborted) {
    return idle.signal.reason instanceof Error ? idle.signal.reason : new Error('更新请求空闲超时。');
  }
  return null;
}

const jsonFetch = async (url: string, signal?: AbortSignal) => {
  const trusted = assertTrustedReleaseUrl(url);
  const headers: Record<string, string> = { Accept: 'application/vnd.github+json', 'User-Agent': 'Atlas-Desktop-Updater' };
  // The token only ever goes to the GitHub API host, decided on the parsed URL rather
  // than on a string prefix that an evasive URL could satisfy.
  const token = trusted.protocol === 'https:' && trusted.hostname === 'api.github.com' ? githubToken() : null;
  if (token) headers.Authorization = `Bearer ${token}`;
  const idle = idleWindow();
  const linked = combineSignals([idle.signal, signal]);
  try {
    const response = await fetchTrustedRelease(url, '更新源', { headers, signal: linked.signal });
    if (response.status === 404) throw new Error('更新源没有找到发布版（仓库可能是私有的且未登录 gh，或还没有发布过 Release）');
    if (!response.ok) throw new Error(`更新服务返回 HTTP ${response.status}`);
    idle.arm();
    return await response.json() as Promise<Record<string, unknown>>;
  } catch (error) {
    throw abortedError(idle, signal) ?? error;
  } finally { idle.dispose(); linked.dispose(); }
};

/**
 * Release downloads execute a binary, so the transport must be HTTPS and the host must
 * be one of the official GitHub release hosts. `ATLAS_RELEASE_HOSTS` (comma separated)
 * is an explicit opt-in for tests/self-hosted mirrors; it is never set in production.
 * Allowlist entries themselves are validated so a malformed env value can never widen
 * the policy (e.g. `evil.example/path` or `evil.example:8443`).
 */
const DEFAULT_RELEASE_HOSTS = new Set([
  'api.github.com',
  'github.com',
  'objects.githubusercontent.com',
  'release-assets.githubusercontent.com',
  'codeload.github.com',
]);
const RELEASE_HOST_PATTERN = /^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$/;
function trustedReleaseHosts(): Set<string> {
  const extra = String(process.env.ATLAS_RELEASE_HOSTS ?? '')
    .split(',').map((host) => host.trim().toLowerCase()).filter((host) => RELEASE_HOST_PATTERN.test(host));
  return new Set([...DEFAULT_RELEASE_HOSTS, ...extra]);
}
export function assertTrustedReleaseUrl(raw: string, label = '更新源'): URL {
  if (typeof raw !== 'string' || !raw) throw new Error(`${label}不是合法的 URL。`);
  // Control characters and backslashes are re-interpreted by the URL parser (they can
  // turn an authority into a path or hide a second host). No legit release URL needs them.
  if (/[\u0000-\u001f\u007f\\]/.test(raw)) throw new Error(`${label}包含非法字符。`);
  let parsed: URL;
  try { parsed = new URL(raw); } catch { throw new Error(`${label}不是合法的 URL。`); }
  if (parsed.protocol !== 'https:') throw new Error(`${label}必须使用 HTTPS。`);
  if (parsed.username || parsed.password) throw new Error(`${label}不能包含登录凭据。`);
  // An explicit port bypasses the host-only allowlist (mirror/proxy squatting) and
  // HTTPS on 443 is the only shape the release contract allows.
  if (parsed.port) throw new Error(`${label}不能使用非标准端口：${parsed.port}`);
  const hostname = parsed.hostname.toLowerCase();
  // IP literals and trailing-dot hosts are never in the allowlist, but reject them with
  // an explicit message so a future allowlist edit cannot silently trust an address.
  if (!hostname || hostname.startsWith('[') || /^\d{1,3}(?:\.\d{1,3}){3}$/.test(hostname)) {
    throw new Error(`${label}必须使用受信的域名而不是 IP 地址：${hostname}`);
  }
  if (hostname.endsWith('.') || !RELEASE_HOST_PATTERN.test(hostname)) {
    throw new Error(`${label}域名写法不受信任：${hostname}`);
  }
  if (!trustedReleaseHosts().has(hostname)) {
    throw new Error(`${label}域名不受信任：${parsed.hostname}`);
  }
  return parsed;
}
export function isTrustedReleaseUrl(raw: string, label = '更新源'): boolean {
  try { assertTrustedReleaseUrl(raw, label); return true; } catch { return false; }
}
/** The installer name doubles as a file name on disk; reject separators and traversal. */
function safeInstallerName(raw: unknown): string {
  const name = typeof raw === 'string' ? raw : '';
  if (!name || name.length > 128 || name !== path.basename(name) || name.includes('..') || name.includes('/') || name.includes('\\')
      || name.startsWith('.') || /[\u0000-\u001f\u007f]/.test(name)
      || !/^[A-Za-z0-9._-]+setup\.exe$/i.test(name)) {
    throw new Error(`安装包文件名不合法，已拒绝安装：${name || '(空)'}`);
  }
  return name;
}
/**
 * Resolve the only location a verified installer may be written to. `path.basename`
 * plus the containment check make `../`, absolute and drive-qualified names impossible,
 * and the caller additionally pins the directory to the real `userData/updates` path.
 */
export function resolveInstallerTarget(
  userData: string,
  rawName: unknown,
): { readonly name: string; readonly directory: string; readonly target: string } {
  if (typeof userData !== 'string' || !userData || !path.isAbsolute(userData)) {
    throw new Error('更新下载目录必须是绝对路径，已拒绝安装。');
  }
  const name = safeInstallerName(rawName);
  const directory = path.resolve(userData, 'updates');
  const target = path.resolve(directory, name);
  const relative = path.relative(directory, target);
  if (!relative || relative === '..' || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)
      || path.basename(target) !== name || path.dirname(target) !== directory) {
    throw new Error(`安装包目标路径越出下载目录，已拒绝安装：${name}`);
  }
  return { name, directory, target };
}
/** A malicious (or compromised) mirror must not fill the disk before SHA256 is checked. */
export function installerSizeLimitBytes(): number {
  const configured = Number(process.env.ATLAS_DESKTOP_UPDATE_MAX_INSTALLER_BYTES ?? 1024 * 1024 * 1024);
  return Number.isFinite(configured) && configured > 0 ? configured : 1024 * 1024 * 1024;
}
/** Bound the bytes read for the PE header pre-check; never load a whole installer. */
const PE_HEADER_SCAN_BYTES = 1024 * 1024;

function readHeaderBytes(file: string, limit = PE_HEADER_SCAN_BYTES): Buffer {
  const size = statSync(file).size;
  const header = Buffer.alloc(Math.min(size, limit));
  const descriptor = openSync(file, 'r');
  try { readSync(descriptor, header, 0, header.length, 0); } finally { closeSync(descriptor); }
  return header;
}

function sha256FileSync(file: string, limit = installerSizeLimitBytes()): string {
  const hash = createHash('sha256');
  const descriptor = openSync(file, 'r');
  try {
    const chunk = Buffer.alloc(1024 * 1024);
    let total = 0;
    for (;;) {
      const read = readSync(descriptor, chunk, 0, chunk.length, null);
      if (!read) break;
      total += read;
      if (total > limit) throw new Error('安装包超出允许的大小上限，已拒绝安装。');
      hash.update(chunk.subarray(0, read));
    }
  } finally { closeSync(descriptor); }
  return hash.digest('hex');
}

/**
 * The `updates` directory must be a real directory inside `userData`; a pre-created
 * symlink there would otherwise redirect a verified write into an arbitrary folder.
 */
function assertRealDownloadDirectory(userData: string, targetDir: string): void {
  let realRoot: string;
  let realDir: string;
  try {
    realRoot = realpathSync(path.resolve(userData));
    realDir = realpathSync(targetDir);
  } catch {
    throw new Error('更新下载目录不可用，已拒绝安装。');
  }
  const expected = path.join(realRoot, 'updates');
  const normalize = (value: string) => process.platform === 'win32'
    ? path.resolve(value).toLowerCase()
    : path.resolve(value);
  if (normalize(realDir) !== normalize(expected)) {
    throw new Error('更新下载目录指向了其他位置，已拒绝安装。');
  }
}

/**
 * Installer paths verified in this process, keyed by resolved path with the SHA256 that
 * was verified. Re-hashing at launch closes the verify-then-execute (TOCTOU) window.
 */
const verifiedInstallers = new Map<string, string>();
export async function checkReleaseUpdate(source: string, current: string, userData: string, signal?: AbortSignal): Promise<ReleaseStatus> {
  if (!source.trim()) return { supported: false, available: false, current, error: '请在更新设置中配置 GitHub Releases 地址。' };
  try {
    const release = await jsonFetch(source.trim(), signal);
    const latest = String(release.tag_name ?? release.name ?? '').trim();
    semver(latest);
    const notes = String(release.body ?? '');
    const minimumVersion = notes.match(/^\s*Minimum-Atlas-Version:\s*(v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)\s*$/im)?.[1];
    if (minimumVersion) {
      semver(minimumVersion);
      if (compareSemver(latest, minimumVersion) < 0) throw new Error('Release 的最低支持版本高于当前发布版本。');
    }
    const mandatory = Boolean(minimumVersion && compareSemver(current, minimumVersion) < 0);
    const asset = (release.assets as Array<{ name: string; browser_download_url: string }> | undefined)?.find((item) => /setup\.exe$/i.test(item.name));
    const p = prefs(userData);
    const skipped = p.skipped === latest;
    return { supported: true, current, latest, minimumVersion, mandatory, notes, assetName: asset?.name,
      available: compareSemver(latest, current) > 0 && (mandatory || (!skipped && !(p.remindAfter && Date.now() < p.remindAfter))), skipped };
  } catch (error) { return { supported: true, available: false, current, error: error instanceof Error ? error.message : String(error) }; }
}
export async function downloadVerifiedInstaller(
  source: string,
  expectedVersion: string,
  userData: string,
  progress: (percent: number) => void,
  options: { signal?: AbortSignal } = {},
): Promise<string> {
  if (options.signal?.aborted) {
    throw options.signal.reason instanceof Error ? options.signal.reason : new Error('下载已取消。');
  }
  assertTrustedReleaseUrl(source.trim());
  const release = await jsonFetch(source.trim(), options.signal);
  const tag = String(release.tag_name ?? release.name ?? '');
  if (compareSemver(tag, expectedVersion) !== 0) throw new Error('Release 版本已变化，请重新检查后重试。');
  const assets = release.assets as Array<{ name: string; browser_download_url: string }> | undefined;
  const installer = assets?.find((item) => /setup\.exe$/i.test(item.name));
  if (!installer) throw new Error('Release 中没有 Windows Setup.exe 安装包。');
  const installerName = safeInstallerName(installer.name);
  let expected = '';
  const sidecar = assets?.find((item) => item.name.toLowerCase() === `${installerName.toLowerCase()}.sha256` || item.name.toLowerCase() === `${installerName.toLowerCase()}.sha256.txt`);
  if (sidecar) {
    assertTrustedReleaseUrl(sidecar.browser_download_url, 'SHA256 文件地址');
    const idle = idleWindow();
    const linked = combineSignals([idle.signal, options.signal]);
    try {
      const response = await fetchTrustedRelease(sidecar.browser_download_url, 'SHA256 文件地址', { signal: linked.signal });
      if (!response.ok) throw new Error(`SHA256 文件读取失败：HTTP ${response.status}`);
      idle.arm();
      expected = (await response.text()).match(/[a-f\d]{64}/i)?.[0] ?? '';
    } catch (error) {
      throw abortedError(idle, options.signal) ?? error;
    } finally {
      idle.dispose();
      linked.dispose();
    }
  }
  if (!expected) {
    const manifestAsset = assets?.find((item) => item.name === 'release-manifest.json');
    if (manifestAsset) {
      assertTrustedReleaseUrl(manifestAsset.browser_download_url, '发布清单地址');
      const manifest = await jsonFetch(manifestAsset.browser_download_url, options.signal);
      const record = manifest.installer as Record<string, unknown> | undefined;
      if (record?.file === installerName) expected = String(record.sha256 ?? '');
    }
  }
  if (!expected) expected = String(release.body ?? '').match(new RegExp(`${installerName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}[^\\n\\r]*?([a-f\\d]{64})`, 'i'))?.[1] ?? '';
  if (!/^[a-f\d]{64}$/i.test(expected)) throw new Error('Release 没有提供安装包 SHA256，已拒绝安装。');
  assertTrustedReleaseUrl(installer.browser_download_url, '安装包下载地址');
  const idle = idleWindow();
  const linked = combineSignals([idle.signal, options.signal]);
  let response: Response;
  try {
    response = await fetchTrustedRelease(installer.browser_download_url, '安装包下载地址', { signal: linked.signal });
  } catch (error) {
    idle.dispose();
    linked.dispose();
    throw abortedError(idle, options.signal) ?? error;
  }
  if (!response.ok || !response.body) {
    idle.dispose();
    linked.dispose();
    throw new Error(`安装包下载失败：HTTP ${response.status}`);
  }
  // Fail-closed download directory: absolute userData, basename-only file name, real
  // directory containment (a symlinked `updates` folder is refused), exclusive create.
  const { directory: targetDir, target } = resolveInstallerTarget(userData, installerName);
  mkdirSync(targetDir, { recursive: true });
  assertRealDownloadDirectory(userData, targetDir);
  if (existsSync(target) && lstatSync(target).isSymbolicLink()) {
    // Never write through a link planted in the download directory.
    try { rmSync(target, { force: true }); } catch { /* best effort */ }
    throw new Error(`安装包目标是一个符号链接，已拒绝安装：${installerName}`);
  }
  try { rmSync(target, { force: true }); } catch { /* best effort */ }
  const limit = installerSizeLimitBytes();
  const declared = Number(response.headers.get('content-length') ?? 0);
  if (Number.isFinite(declared) && declared > limit) {
    idle.dispose(); linked.dispose();
    throw new Error(`安装包超出允许的大小上限（${limit} 字节），已拒绝安装。`);
  }
  const total = Number(response.headers.get('content-length') ?? 0);
  let received = 0;
  const hash = createHash('sha256');
  const stream = Readable.fromWeb(response.body as import('node:stream/web').ReadableStream);
  stream.on('data', (chunk: Buffer) => {
    received += chunk.length;
    if (received > limit) {
      // Abort the transfer instead of filling the disk before SHA256 is ever checked.
      stream.destroy(new Error(`安装包超出允许的大小上限（${limit} 字节），已拒绝安装。`));
      return;
    }
    hash.update(chunk);
    idle.arm();
    if (total) progress(Math.min(99, Math.round(received * 100 / total)));
  });
  try {
    // `wx` refuses to open an existing path, so a link/file raced in after the unlink
    // above cannot be followed or overwritten.
    await pipeline(stream, createWriteStream(target, { flags: 'wx', mode: 0o600 }), { signal: linked.signal });
  } catch (error) {
    try { rmSync(target, { force: true }); } catch { /* best effort */ }
    throw abortedError(idle, options.signal) ?? error;
  } finally {
    idle.dispose();
    linked.dispose();
  }
  const actual = hash.digest('hex');
  if (actual.toLowerCase() !== expected.toLowerCase()) {
    try { rmSync(target, { force: true }); } catch { /* best effort */ }
    throw new Error(`SHA256 不匹配：期望 ${expected}，实际 ${actual}；安装已拒绝。`);
  }
  if (process.platform === 'win32') {
    // An unsigned installer is executable code from the network: refuse it. The env
    // override exists only for local development builds and is never set by the app.
    // Only the PE header is read here; the bytes that decide whether it is trusted
    // come from `Get-AuthenticodeSignature`, never from this pre-check.
    const allowUnsigned = unsignedInstallerAllowed(
      process.platform,
      (process as typeof process & { defaultApp?: boolean }).defaultApp,
      process.env.ATLAS_ALLOW_UNSIGNED_UPDATE,
    );
    const signed = hasAuthenticodeSignature(readHeaderBytes(target));
    if (!signed) {
      if (!allowUnsigned) {
        try { rmSync(target, { force: true }); } catch { /* best effort */ }
        throw new Error(`安装包没有 Windows Authenticode 签名，已拒绝执行：${installerName}`);
      }
    } else {
      const quote = target.replace(/'/g, "''");
      let status: string;
      try {
        const { stdout } = await execFileAsync('powershell.exe', [
          '-NoProfile', '-NonInteractive', '-Command', `(Get-AuthenticodeSignature -LiteralPath '${quote}').Status`,
        ], {
          windowsHide: true, timeout: 10_000, maxBuffer: 16 * 1024, encoding: 'utf8',
          signal: options.signal,
        });
        status = stdout.trim();
      } catch (verificationError) {
        // A verifier that cannot run is a failed verification, never a pass.
        try { rmSync(target, { force: true }); } catch { /* best effort */ }
        throw verificationError;
      }
      if (status !== 'Valid') {
        try { rmSync(target, { force: true }); } catch { /* best effort */ }
        throw new Error(`Windows Authenticode 签名无效：${status}`);
      }
    }
  }
  // Register only after every gate (SHA256, download-dir containment, Authenticode)
  // passed; `launchVerifiedInstaller` re-hashes this exact path before executing it.
  verifiedInstallers.set(path.resolve(target), actual.toLowerCase());
  progress(100); return target;
}
export function launchVerifiedInstaller(installerPath: string, appExecutable: string, onExit: () => void, onError: (error: Error) => void): Promise<void> {
  if (typeof installerPath !== 'string' || !path.isAbsolute(installerPath)) {
    throw new Error('安装包路径无效，已拒绝执行。');
  }
  if (typeof appExecutable !== 'string' || !path.isAbsolute(appExecutable)) {
    throw new Error('应用可执行文件路径无效，已拒绝执行安装包。');
  }
  const resolved = path.resolve(installerPath);
  safeInstallerName(path.basename(resolved));
  if (!existsSync(resolved)) throw new Error('已验证的安装包不存在，请重新下载。');
  if (process.platform !== 'win32') throw new Error('发布版重启安装目前只支持 Windows 安装包。');
  // Verify-then-execute must not trust a path alone: the file has to be the one this
  // process downloaded and verified, byte for byte, or it is not executed at all.
  const expected = verifiedInstallers.get(resolved);
  if (!expected) throw new Error('安装包未经本次启动的完整性校验，已拒绝执行。');
  const actual = sha256FileSync(resolved);
  if (actual !== expected) {
    verifiedInstallers.delete(resolved);
    throw new Error('安装包在下载后被修改，已拒绝执行。');
  }
  const quoted = resolved.replace(/'/g, "''"); const executable = appExecutable.replace(/'/g, "''");
  const child = spawn('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', `Start-Sleep -Seconds 2; $p=Start-Process -FilePath '${quoted}' -ArgumentList '/S' -PassThru -Wait; if($p.ExitCode -eq 0 -and (Test-Path '${executable}')){Start-Process -FilePath '${executable}'}; exit $p.ExitCode`], { windowsHide: true, stdio: 'ignore', detached: true });
  return new Promise<void>((resolve, reject) => {
    child.once('error', (error) => { onError(error); reject(error); });
    child.once('spawn', () => {
      try { child.unref(); onExit(); resolve(); }
      catch (error) { reject(error); }
    });
  });
}

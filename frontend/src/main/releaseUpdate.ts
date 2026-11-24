import { createHash } from 'node:crypto';
import { createWriteStream, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { pipeline } from 'node:stream/promises';
import { Readable } from 'node:stream';
import { execFileSync, spawn } from 'node:child_process';
import path from 'node:path';

export interface ReleaseStatus { supported: boolean; available: boolean; current: string; latest?: string; minimumVersion?: string; mandatory?: boolean; notes?: string; assetName?: string; error?: string; skipped?: boolean }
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
export function hasAuthenticodeSignature(pe: Buffer): boolean {
  if (pe.length < 256 || pe.toString('ascii', 0, 2) !== 'MZ') return false;
  const peOffset = pe.readUInt32LE(0x3c);
  if (peOffset + 24 > pe.length || pe.toString('ascii', peOffset, peOffset + 4) !== 'PE\0\0') return false;
  const optional = peOffset + 24; const magic = pe.readUInt16LE(optional);
  const directoryOffset = magic === 0x10b ? 96 : magic === 0x20b ? 112 : 0;
  if (!directoryOffset) return false;
  const certEntry = optional + directoryOffset + (4 * 8);
  return certEntry + 8 <= pe.length && pe.readUInt32LE(certEntry + 4) > 0;
}
/** The unsigned build escape hatch is valid only for Electron's unpackaged default app. */
export function allowUnsignedInstallerOverride(defaultApp: boolean | undefined, envValue: string | undefined): boolean {
  return defaultApp === true && envValue === '1';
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
  assertTrustedReleaseUrl(url);
  const headers: Record<string, string> = { Accept: 'application/vnd.github+json', 'User-Agent': 'Atlas-Desktop-Updater' };
  const token = /^https:\/\/api\.github\.com\//.test(url) ? githubToken() : null;
  if (token) headers.Authorization = `Bearer ${token}`;
  const idle = idleWindow();
  const linked = combineSignals([idle.signal, signal]);
  try {
    const response = await fetchTrustedRelease(url, '更新源', { headers, signal: linked.signal });
    if (response.status === 404) throw new Error('更新源没有找到发布版（仓库可能是私有的且未登录 gh，或还没有发布过 Release）');
    if (!response.ok) throw new Error(`更新服务返回 HTTP ${response.status}`);
    idle.arm();
    return await response.json() as Promise<Record<string, any>>;
  } catch (error) {
    throw abortedError(idle, signal) ?? error;
  } finally { idle.dispose(); linked.dispose(); }
};

/**
 * Release downloads execute a binary, so the transport must be HTTPS and the host must
 * be one of the official GitHub release hosts. `ATLAS_RELEASE_HOSTS` (comma separated)
 * is an explicit opt-in for tests/self-hosted mirrors; it is never set in production.
 */
const DEFAULT_RELEASE_HOSTS = new Set([
  'api.github.com',
  'github.com',
  'objects.githubusercontent.com',
  'release-assets.githubusercontent.com',
  'codeload.github.com',
]);
function trustedReleaseHosts(): Set<string> {
  const extra = String(process.env.ATLAS_RELEASE_HOSTS ?? '')
    .split(',').map((host) => host.trim().toLowerCase()).filter(Boolean);
  return new Set([...DEFAULT_RELEASE_HOSTS, ...extra]);
}
export function assertTrustedReleaseUrl(raw: string, label = '更新源'): URL {
  let parsed: URL;
  try { parsed = new URL(raw); } catch { throw new Error(`${label}不是合法的 URL。`); }
  if (parsed.protocol !== 'https:') throw new Error(`${label}必须使用 HTTPS。`);
  if (parsed.username || parsed.password) throw new Error(`${label}不能包含登录凭据。`);
  if (!trustedReleaseHosts().has(parsed.hostname.toLowerCase())) {
    throw new Error(`${label}域名不受信任：${parsed.hostname}`);
  }
  return parsed;
}
/** The installer name doubles as a file name on disk; reject separators and traversal. */
function safeInstallerName(raw: unknown): string {
  const name = typeof raw === 'string' ? raw : '';
  if (!name || name !== path.basename(name) || name.includes('..') || name.includes('/') || name.includes('\\')
      || !/^[A-Za-z0-9._-]+setup\.exe$/i.test(name)) {
    throw new Error(`安装包文件名不合法，已拒绝安装：${name || '(空)'}`);
  }
  return name;
}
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
  const targetDir = path.resolve(path.join(userData, 'updates'));
  mkdirSync(targetDir, { recursive: true });
  const target = path.resolve(targetDir, installerName);
  const relative = path.relative(targetDir, target);
  if (!relative || relative === '..' || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)
      || path.basename(target) !== installerName) {
    throw new Error(`安装包目标路径越出下载目录，已拒绝安装：${installerName}`);
  }
  const total = Number(response.headers.get('content-length') ?? 0); let received = 0;
  const stream = Readable.fromWeb(response.body as import('node:stream/web').ReadableStream);
  stream.on('data', (chunk: Buffer) => {
    received += chunk.length;
    idle.arm();
    if (total) progress(Math.min(99, Math.round(received * 100 / total)));
  });
  try {
    await pipeline(stream, createWriteStream(target), { signal: linked.signal });
  } catch (error) {
    try { rmSync(target, { force: true }); } catch { /* best effort */ }
    throw abortedError(idle, options.signal) ?? error;
  } finally {
    idle.dispose();
    linked.dispose();
  }
  const installerBytes = readFileSync(target);
  const actual = createHash('sha256').update(installerBytes).digest('hex');
  if (actual.toLowerCase() !== expected.toLowerCase()) {
    try { rmSync(target, { force: true }); } catch { /* best effort */ }
    throw new Error(`SHA256 不匹配：期望 ${expected}，实际 ${actual}；安装已拒绝。`);
  }
  if (process.platform === 'win32') {
    // An unsigned installer is executable code from the network: refuse it. The env
    // override exists only for local development builds and is never set by the app.
    const allowUnsigned = allowUnsignedInstallerOverride(
      (process as typeof process & { defaultApp?: boolean }).defaultApp,
      process.env.ATLAS_ALLOW_UNSIGNED_UPDATE,
    );
    const signed = hasAuthenticodeSignature(installerBytes);
    if (!signed) {
      if (!allowUnsigned) {
        try { rmSync(target, { force: true }); } catch { /* best effort */ }
        throw new Error(`安装包没有 Windows Authenticode 签名，已拒绝执行：${installerName}`);
      }
    } else {
      const quote = target.replace(/'/g, "''");
      const verifier = spawn('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', `(Get-AuthenticodeSignature -LiteralPath '${quote}').Status`], { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
      const output: Buffer[] = []; verifier.stdout.on('data', (chunk) => output.push(Buffer.from(chunk)));
      const error: Buffer[] = []; verifier.stderr.on('data', (chunk) => error.push(Buffer.from(chunk)));
      const status = await new Promise<string>((resolve, reject) => { verifier.once('error', reject); verifier.once('close', (code) => code === 0 ? resolve(Buffer.concat(output).toString('utf8').trim()) : reject(new Error(Buffer.concat(error).toString('utf8') || 'Authenticode 校验失败'))); });
      if (status !== 'Valid') {
        try { rmSync(target, { force: true }); } catch { /* best effort */ }
        throw new Error(`Windows Authenticode 签名无效：${status}`);
      }
    }
  }
  progress(100); return target;
}
export function launchVerifiedInstaller(installerPath: string, appExecutable: string, onExit: () => void, onError: (error: Error) => void): void {
  if (!existsSync(installerPath)) throw new Error('已验证的安装包不存在，请重新下载。');
  if (process.platform !== 'win32') throw new Error('发布版重启安装目前只支持 Windows 安装包。');
  const quoted = installerPath.replace(/'/g, "''"); const executable = appExecutable.replace(/'/g, "''");
  const child = spawn('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', `Start-Sleep -Seconds 2; $p=Start-Process -FilePath '${quoted}' -ArgumentList '/S' -PassThru -Wait; if($p.ExitCode -eq 0 -and (Test-Path '${executable}')){Start-Process -FilePath '${executable}'}; exit $p.ExitCode`], { windowsHide: true, stdio: 'ignore', detached: true });
  child.once('error', onError); child.once('spawn', () => { child.unref(); onExit(); });
}

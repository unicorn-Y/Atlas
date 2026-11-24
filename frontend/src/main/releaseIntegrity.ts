/**
 * Fail-closed integrity verification for an installed Atlas tree.
 *
 * Two manifests describe the same build:
 *
 * - the runtime manifest embedded in the install tree
 *   (`resources/atlas/release-manifest.json`, written by the electron-builder
 *   `afterPack` hook while the payload is complete but before the installer
 *   exists), and
 * - the release-side manifest written after packaging
 *   (`frontend/windows-release/release-manifest.json`, see
 *   `scripts/write-release-manifest.mjs`), which additionally records the NSIS
 *   installer's file name and SHA-256.
 *
 * This module re-reads the installed manifest at startup, hashes the installed
 * backend/executable/sqlite binaries, and refuses to continue when the manifest
 * is absent, malformed, escapes the install root, or disagrees with the bytes
 * on disk. `installer` is optional because an installer cannot embed its own
 * hash; when present it is still fully validated.
 *
 * Deliberately has no Electron imports: the caller passes the install root and
 * the expected identity, which keeps the whole check usable from unit tests and
 * from a temporary directory.
 */
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

export const RELEASE_MANIFEST_SCHEMA_VERSION = 1;

/** Candidate locations inside the installed tree, in priority order. */
export const RELEASE_MANIFEST_CANDIDATES = [
  'resources/atlas/release-manifest.json',
  'release-manifest.json',
  'resources/release-manifest.json',
] as const;

export type ReleaseIntegrityCode =
  | 'install_root_missing'
  | 'manifest_missing'
  | 'manifest_unreadable'
  | 'manifest_invalid_json'
  | 'manifest_invalid'
  | 'unsupported_schema'
  | 'invalid_path'
  | 'path_outside_root'
  | 'path_traversal'
  | 'symlink'
  | 'file_missing'
  | 'file_unreadable'
  | 'not_a_file'
  | 'hash_mismatch'
  | 'version_mismatch'
  | 'platform_mismatch'
  | 'metadata_invalid';

export interface ReleaseIntegrityIssue {
  code: ReleaseIntegrityCode;
  message: string;
  field?: string;
  path?: string;
  expected?: string;
  actual?: string;
}

export interface ReleaseManifest {
  schema_version: 1;
  app_version: string;
  git_commit: string;
  electron_version: string;
  sqlite_runtime: {
    version: string;
    source: string;
    archive_sha3_256: string;
    dll_sha256: string;
  };
  backend_build: {
    version: string;
    executable_sha256: string;
  };
  bundled_node: {
    version: string;
    platform: string;
    source: string;
    canonical_archive_sha256: string;
  };
  /**
   * Release-side only: the NSIS installer is created after the payload is
   * packed, so the embedded runtime manifest omits this object. When it is
   * present both fields are required and validated.
   */
  installer?: {
    file: string;
    sha256: string;
  };
  unpacked_executable_sha256: string;
  build: {
    time_utc: string;
    platform: string;
    architecture: string;
    node_version: string;
  };
}

/** Minimal synchronous fs surface, injectable so tests can simulate symlinks. */
export interface ReleaseIntegrityFileSystem {
  existsSync(filePath: string): boolean;
  lstatSync(filePath: string): { isSymbolicLink(): boolean; isDirectory(): boolean; isFile(): boolean };
  statSync(filePath: string): { isDirectory(): boolean; isFile(): boolean };
  realpathSync(filePath: string): string;
  readTextFile(filePath: string): string;
  readBinaryFile(filePath: string): Buffer;
}

const nodeFileSystem: ReleaseIntegrityFileSystem = {
  existsSync: (filePath) => fs.existsSync(filePath),
  lstatSync: (filePath) => fs.lstatSync(filePath),
  statSync: (filePath) => fs.statSync(filePath),
  realpathSync: (filePath) => fs.realpathSync(filePath),
  readTextFile: (filePath) => fs.readFileSync(filePath, 'utf8'),
  readBinaryFile: (filePath) => fs.readFileSync(filePath),
};

export interface ReleaseIntegrityExpectation {
  appVersion?: string;
  electronVersion?: string;
  backendVersion?: string;
  platform?: string;
  architecture?: string;
}

export interface ReleaseIntegrityOptions {
  /** Directory that contains Atlas.exe (the installed root, not resources/). */
  installRoot: string;
  /** Optional explicit manifest; defaults to RELEASE_MANIFEST_CANDIDATES. */
  manifestPath?: string;
  expected?: ReleaseIntegrityExpectation;
  fs?: ReleaseIntegrityFileSystem;
}

export interface VerifiedReleaseArtifact {
  field: string;
  path: string;
  sha256: string;
}

export interface ReleaseIntegrityReport {
  ok: boolean;
  manifestPath?: string;
  manifest?: ReleaseManifest;
  verifiedArtifacts: VerifiedReleaseArtifact[];
  issues: ReleaseIntegrityIssue[];
}

const HASH_PATTERN = /^[0-9a-f]{64}$/i;
const VERSION_PATTERN = /^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$/;
const GIT_COMMIT_PATTERN = /^[0-9a-f]{40}$/;
const URL_PATTERN = /^https:\/\/[^\s]+$/i;

const ARTIFACTS: ReadonlyArray<{ field: string; relative: string }> = [
  { field: 'unpacked_executable_sha256', relative: 'Atlas.exe' },
  { field: 'backend_build.executable_sha256', relative: 'resources/atlas/backend/atlas_backend.exe' },
  { field: 'sqlite_runtime.dll_sha256', relative: 'resources/atlas/backend/_internal/sqlite3.dll' },
];

const PACKAGED_BACKEND_INIT = 'resources/atlas/core/atlas/__init__.py';
const BUNDLED_NODE_EXECUTABLE = 'resources/atlas/runtime/node/node.exe';
const BUNDLED_NODE_MANIFEST = 'resources/atlas/runtime/node/node-runtime.json';

type UnknownRecord = Record<string, unknown>;

function asRecord(value: unknown): UnknownRecord | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as UnknownRecord
    : null;
}

function findField(record: UnknownRecord, dotted: string): unknown {
  let current: unknown = record;
  for (const part of dotted.split('.')) {
    const nested = asRecord(current);
    if (!nested) return undefined;
    current = nested[part];
  }
  return current;
}

function isHash(value: unknown): value is string {
  return typeof value === 'string' && HASH_PATTERN.test(value);
}

function isSafeInstallerFileName(name: string): boolean {
  return name.length > 0
    && name === path.basename(name)
    && !/[\\/]/.test(name)
    && name !== '.'
    && name !== '..'
    && !/^[A-Za-z]:/.test(name);
}

function parseReleaseManifest(value: unknown): { manifest: ReleaseManifest | null; issues: ReleaseIntegrityIssue[] } {
  const issues: ReleaseIntegrityIssue[] = [];
  const add = (
    code: ReleaseIntegrityCode,
    field: string,
    message: string,
    expected?: string,
    actual?: string,
  ): void => {
    issues.push({ code, field, message, ...(expected === undefined ? {} : { expected }), ...(actual === undefined ? {} : { actual }) });
  };
  const record = asRecord(value);
  if (!record) {
    add('manifest_invalid', '', '清单根节点必须是 JSON 对象');
    return { manifest: null, issues };
  }

  const schema = record.schema_version;
  if (schema === undefined) add('manifest_invalid', 'schema_version', '缺少 schema_version');
  else if (schema !== RELEASE_MANIFEST_SCHEMA_VERSION) {
    add('unsupported_schema', 'schema_version', `不支持的清单 schema_version：${String(schema)}`,
      String(RELEASE_MANIFEST_SCHEMA_VERSION), String(schema));
  }

  const readString = (field: string, pattern?: RegExp, formatHint?: string): string => {
    const raw = findField(record, field);
    if (typeof raw !== 'string' || raw.length === 0) {
      add('manifest_invalid', field, '字段缺失或不是非空字符串');
      return '';
    }
    if (pattern && !pattern.test(raw)) {
      add('manifest_invalid', field, formatHint ?? '字段格式不合法', pattern.source, raw);
      return '';
    }
    return raw;
  };
  const readHash = (field: string): string => readString(field, HASH_PATTERN, '必须是 64 位十六进制 SHA-256');
  const readVersion = (field: string): string => readString(field, VERSION_PATTERN, '版本必须形如 1.2.3');

  const appVersion = readVersion('app_version');
  const gitCommit = readString('git_commit', GIT_COMMIT_PATTERN, '必须是 40 位小写 Git 提交哈希');
  const electronVersion = readVersion('electron_version');
  const sqliteVersion = readVersion('sqlite_runtime.version');
  const sqliteSource = readString('sqlite_runtime.source', URL_PATTERN, '必须是 https 源地址');
  const sqliteArchiveHash = readHash('sqlite_runtime.archive_sha3_256');
  const sqliteDllHash = readHash('sqlite_runtime.dll_sha256');
  const backendVersion = readVersion('backend_build.version');
  const backendHash = readHash('backend_build.executable_sha256');
  const nodeVersion = readVersion('bundled_node.version');
  const nodePlatform = readString('bundled_node.platform');
  const nodeSource = readString('bundled_node.source', URL_PATTERN, '必须是 https 源地址');
  const nodeArchiveHash = readHash('bundled_node.canonical_archive_sha256');
  const installerValue = record.installer;
  const installer = installerValue === undefined ? null : asRecord(installerValue);
  if (installerValue !== undefined && !installer) {
    add('manifest_invalid', 'installer', 'installer 必须是 JSON 对象');
  }
  const installerFile = installer ? readString('installer.file') : '';
  const installerHash = installer ? readHash('installer.sha256') : '';
  const executableHash = readHash('unpacked_executable_sha256');
  const buildTime = readString('build.time_utc');
  const buildPlatform = readString('build.platform');
  const buildArchitecture = readString('build.architecture');
  const buildNodeVersion = readString('build.node_version', /^v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$/, '必须是 Node 版本号');

  if (buildTime && Number.isNaN(Date.parse(buildTime))) {
    add('manifest_invalid', 'build.time_utc', 'build.time_utc 不是有效的时间戳', 'ISO-8601', buildTime);
  }
  if (installerFile) {
    if (!isSafeInstallerFileName(installerFile)) {
      add('manifest_invalid', 'installer.file', 'installer.file 必须是安装根目录内的纯文件名', 'basename', installerFile);
    } else if (appVersion && installerFile !== `Atlas-${appVersion}-Setup.exe`) {
      add('manifest_invalid', 'installer.file', '安装包文件名与 app_version 不一致',
        `Atlas-${appVersion}-Setup.exe`, installerFile);
    }
  }

  if (issues.length > 0) return { manifest: null, issues };

  const manifest: ReleaseManifest = {
    schema_version: 1,
    app_version: appVersion,
    git_commit: gitCommit,
    electron_version: electronVersion,
    sqlite_runtime: {
      version: sqliteVersion,
      source: sqliteSource,
      archive_sha3_256: sqliteArchiveHash,
      dll_sha256: sqliteDllHash,
    },
    backend_build: {
      version: backendVersion,
      executable_sha256: backendHash,
    },
    bundled_node: {
      version: nodeVersion,
      platform: nodePlatform,
      source: nodeSource,
      canonical_archive_sha256: nodeArchiveHash,
    },
    ...(installer ? { installer: { file: installerFile, sha256: installerHash } } : {}),
    unpacked_executable_sha256: executableHash,
    build: {
      time_utc: buildTime,
      platform: buildPlatform,
      architecture: buildArchitecture,
      node_version: buildNodeVersion,
    },
  };
  return { manifest, issues };
}

function isContained(parent: string, child: string): boolean {
  const relative = path.relative(parent, child);
  return relative === ''
    || (relative !== '..' && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative));
}

function looksAbsolute(candidate: string): boolean {
  return path.isAbsolute(candidate) || /^[A-Za-z]:/.test(candidate) || /^[\\/]{2}/.test(candidate);
}

function hasTraversalSegment(candidate: string): boolean {
  return candidate.split(/[\\/]+/).some((segment) => segment === '..');
}

function hashFile(filePath: string, fileSystem: ReleaseIntegrityFileSystem): string {
  return createHash('sha256').update(fileSystem.readBinaryFile(filePath)).digest('hex');
}

function displayPath(relative: string): string {
  return relative.split(path.sep).join('/');
}

interface ResolveOptions {
  root: string;
  fs: ReleaseIntegrityFileSystem;
  candidate: string;
  label: string;
  issues: ReleaseIntegrityIssue[];
  /** Code used when the candidate does not exist (manifests report manifest_missing). */
  missingCode?: 'file_missing' | 'manifest_missing';
}

/**
 * Resolve a manifest/artifact path inside the install root.
 *
 * Rejects empty paths, absolute paths that leave the root, any `..` component,
 * symlinked path components (including directory junctions), non-files, and
 * realpath escapes. Every component is lstat'ed before it is read.
 */
function resolveInsideRoot(options: ResolveOptions): { filePath: string; relative: string } | null {
  const { root, fs: fileSystem, candidate, label, issues } = options;
  const missingCode = options.missingCode ?? 'file_missing';
  const add = (
    code: ReleaseIntegrityCode,
    filePath: string,
    message: string,
  ): void => {
    issues.push({ code, path: filePath, message: `${label}：${message}` });
  };

  if (typeof candidate !== 'string' || candidate.trim().length === 0) {
    add('invalid_path', '', '路径为空');
    return null;
  }

  let resolved: string;
  if (looksAbsolute(candidate)) {
    resolved = path.resolve(candidate);
    if (!isContained(root, resolved)) {
      add('path_outside_root', candidate, '绝对路径指向安装根目录之外');
      return null;
    }
  } else {
    if (hasTraversalSegment(candidate)) {
      add('path_traversal', candidate, '路径包含 .. 段');
      return null;
    }
    resolved = path.resolve(root, candidate);
    if (!isContained(root, resolved)) {
      add('path_outside_root', candidate, '路径解析后指向安装根目录之外');
      return null;
    }
  }

  const relative = path.relative(root, resolved);
  if (relative === '') {
    add('invalid_path', candidate, '路径指向安装根目录本身');
    return null;
  }

  let cursor = root;
  for (const segment of relative.split(path.sep).filter(Boolean)) {
    cursor = path.join(cursor, segment);
    let stats: { isSymbolicLink(): boolean };
    try {
      stats = fileSystem.lstatSync(cursor);
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code;
      if (code === 'ENOENT' || code === 'ENOTDIR') {
        add(missingCode, displayPath(path.relative(root, cursor)), '文件不存在');
      } else {
        add('file_unreadable', displayPath(path.relative(root, cursor)), `无法读取路径：${String(code ?? error)}`);
      }
      return null;
    }
    if (stats.isSymbolicLink()) {
      add('symlink', displayPath(path.relative(root, cursor)), '路径组件是符号链接/目录联接');
      return null;
    }
  }

  let stats: { isFile(): boolean };
  try {
    stats = fileSystem.statSync(resolved);
  } catch (error) {
    add('file_unreadable', displayPath(relative), `无法读取文件状态：${String((error as NodeJS.ErrnoException).code ?? error)}`);
    return null;
  }
  if (!stats.isFile()) {
    add('not_a_file', displayPath(relative), '路径不是普通文件');
    return null;
  }

  try {
    const realRoot = fileSystem.realpathSync(root);
    const realFile = fileSystem.realpathSync(resolved);
    if (!isContained(realRoot, realFile)) {
      add('path_outside_root', displayPath(relative), '真实路径指向安装根目录之外');
      return null;
    }
  } catch (error) {
    add('file_unreadable', displayPath(relative), `无法解析真实路径：${String((error as NodeJS.ErrnoException).code ?? error)}`);
    return null;
  }

  return { filePath: resolved, relative: displayPath(relative) };
}

function artifactHash(manifest: ReleaseManifest, field: string): string {
  switch (field) {
    case 'unpacked_executable_sha256': return manifest.unpacked_executable_sha256;
    case 'backend_build.executable_sha256': return manifest.backend_build.executable_sha256;
    case 'sqlite_runtime.dll_sha256': return manifest.sqlite_runtime.dll_sha256;
    default: throw new Error(`Unknown artifact field: ${field}`);
  }
}

function checkExpectedIdentity(
  manifest: ReleaseManifest,
  expected: ReleaseIntegrityExpectation,
  issues: ReleaseIntegrityIssue[],
): void {
  const compareVersion = (field: string, wanted: string | undefined, actual: string): void => {
    if (wanted === undefined) return;
    if (actual !== wanted) {
      issues.push({
        code: 'version_mismatch', field,
        message: `清单值与运行环境不一致（期望 ${wanted}，实际 ${actual}）`,
        expected: wanted, actual,
      });
    }
  };
  compareVersion('app_version', expected.appVersion, manifest.app_version);
  compareVersion('electron_version', expected.electronVersion, manifest.electron_version);
  compareVersion('backend_build.version', expected.backendVersion, manifest.backend_build.version);

  if (expected.platform !== undefined && manifest.build.platform !== expected.platform) {
    issues.push({
      code: 'platform_mismatch', field: 'build.platform',
      message: `清单构建平台与当前进程不一致（期望 ${expected.platform}，实际 ${manifest.build.platform}）`,
      expected: expected.platform, actual: manifest.build.platform,
    });
  }
  if (expected.architecture !== undefined && manifest.build.architecture !== expected.architecture) {
    issues.push({
      code: 'platform_mismatch', field: 'build.architecture',
      message: `清单构建架构与当前进程不一致（期望 ${expected.architecture}，实际 ${manifest.build.architecture}）`,
      expected: expected.architecture, actual: manifest.build.architecture,
    });
  }
  if (expected.platform !== undefined && expected.architecture !== undefined) {
    const wantedNodePlatform = `${expected.platform}-${expected.architecture}`;
    if (manifest.bundled_node.platform !== wantedNodePlatform) {
      issues.push({
        code: 'platform_mismatch', field: 'bundled_node.platform',
        message: `清单内置 Node 平台与当前进程不一致（期望 ${wantedNodePlatform}，实际 ${manifest.bundled_node.platform}）`,
        expected: wantedNodePlatform, actual: manifest.bundled_node.platform,
      });
    }
  }
}

function checkPackagedBackendVersion(
  root: string,
  manifest: ReleaseManifest,
  fileSystem: ReleaseIntegrityFileSystem,
  issues: ReleaseIntegrityIssue[],
): void {
  const source = resolveInsideRoot({
    root, fs: fileSystem, candidate: PACKAGED_BACKEND_INIT, label: '安装树后端版本源', issues,
  });
  if (!source) return;
  let text: string;
  try {
    text = fileSystem.readTextFile(source.filePath);
  } catch (error) {
    issues.push({ code: 'file_unreadable', path: source.relative, message: `无法读取后端版本源：${String(error)}` });
    return;
  }
  const version = text.match(/^__version__\s*=\s*["']([^"']+)["']/m)?.[1];
  if (!version) {
    issues.push({
      code: 'version_mismatch', field: 'backend_build.version', path: source.relative,
      message: '无法从安装树 core/atlas/__init__.py 解析 __version__',
    });
    return;
  }
  if (version !== manifest.backend_build.version) {
    issues.push({
      code: 'version_mismatch', field: 'backend_build.version', path: source.relative,
      message: `清单后端版本与安装树不一致（清单 ${manifest.backend_build.version}，安装树 ${version}）`,
      expected: manifest.backend_build.version, actual: version,
    });
  }
}

function checkBundledNode(
  root: string,
  manifest: ReleaseManifest,
  fileSystem: ReleaseIntegrityFileSystem,
  issues: ReleaseIntegrityIssue[],
): void {
  // node.exe has no hash field in the current manifest (only the canonical archive
  // hash), so startup can prove presence but not the executable bytes. Contract gap
  // recorded in evidence/par09-f01.md.
  resolveInsideRoot({
    root, fs: fileSystem, candidate: BUNDLED_NODE_EXECUTABLE, label: '内置 Node 可执行文件', issues,
  });

  const manifestSource = resolveInsideRoot({
    root, fs: fileSystem, candidate: BUNDLED_NODE_MANIFEST, label: '内置 Node 元数据', issues,
  });
  if (!manifestSource) return;
  let parsed: unknown;
  try {
    parsed = JSON.parse(fileSystem.readTextFile(manifestSource.filePath));
  } catch (error) {
    issues.push({
      code: 'metadata_invalid', field: 'bundled_node', path: manifestSource.relative,
      message: `node-runtime.json 无法解析：${String(error)}`,
    });
    return;
  }
  const runtime = asRecord(parsed);
  if (!runtime) {
    issues.push({
      code: 'metadata_invalid', field: 'bundled_node', path: manifestSource.relative,
      message: 'node-runtime.json 不是 JSON 对象',
    });
    return;
  }
  const compare = (field: string, manifestValue: string, runtimeValue: unknown, code: ReleaseIntegrityCode): void => {
    if (runtimeValue !== manifestValue) {
      issues.push({
        code, field, path: manifestSource.relative,
        message: `清单 bundled_node.${field.split('.').at(-1)} 与 node-runtime.json 不一致`,
        expected: manifestValue, actual: typeof runtimeValue === 'string' ? runtimeValue : String(runtimeValue),
      });
    }
  };
  compare('bundled_node.version', manifest.bundled_node.version, runtime.version, 'version_mismatch');
  compare('bundled_node.platform', manifest.bundled_node.platform, runtime.platform, 'platform_mismatch');
  compare('bundled_node.source', manifest.bundled_node.source, runtime.source, 'metadata_invalid');
  const runtimeHash = typeof runtime.sha256 === 'string' ? runtime.sha256.toLowerCase() : '';
  if (runtimeHash !== manifest.bundled_node.canonical_archive_sha256.toLowerCase()) {
    issues.push({
      code: 'hash_mismatch', field: 'bundled_node.canonical_archive_sha256', path: manifestSource.relative,
      message: '清单 canonical_archive_sha256 与 node-runtime.json 不一致',
      expected: manifest.bundled_node.canonical_archive_sha256, actual: runtimeHash,
    });
  }
}

/**
 * Verify the installed tree against its release manifest.
 *
 * This function never throws for a failed check; the caller decides between
 * reporting and `assertReleaseIntegrity`.
 */
export function verifyReleaseIntegrity(options: ReleaseIntegrityOptions): ReleaseIntegrityReport {
  const fileSystem = options.fs ?? nodeFileSystem;
  const issues: ReleaseIntegrityIssue[] = [];
  const verifiedArtifacts: VerifiedReleaseArtifact[] = [];
  const report = (extra: Partial<ReleaseIntegrityReport> = {}): ReleaseIntegrityReport => ({
    ok: issues.length === 0,
    verifiedArtifacts,
    issues,
    ...extra,
  });

  if (typeof options.installRoot !== 'string' || options.installRoot.trim().length === 0) {
    issues.push({ code: 'install_root_missing', message: '未提供安装根目录' });
    return report();
  }
  const root = path.resolve(options.installRoot);
  try {
    if (!fileSystem.statSync(root).isDirectory()) {
      issues.push({ code: 'install_root_missing', path: root, message: '安装根目录不是目录' });
      return report();
    }
  } catch (error) {
    issues.push({ code: 'install_root_missing', path: root, message: `安装根目录不可用：${String(error)}` });
    return report();
  }

  let manifestPath: string | undefined;
  if (options.manifestPath !== undefined) {
    const resolved = resolveInsideRoot({
      root, fs: fileSystem, candidate: options.manifestPath, label: 'release-manifest.json', issues,
      missingCode: 'manifest_missing',
    });
    if (!resolved) return report();
    manifestPath = resolved.filePath;
  } else {
    for (const candidate of RELEASE_MANIFEST_CANDIDATES) {
      const resolved = path.resolve(root, candidate);
      if (!isContained(root, resolved) || !fileSystem.existsSync(resolved)) continue;
      const checked = resolveInsideRoot({
        root, fs: fileSystem, candidate, label: 'release-manifest.json', issues,
        missingCode: 'manifest_missing',
      });
      if (checked) {
        manifestPath = checked.filePath;
        break;
      }
      // A candidate that exists but is unsafe is a hard failure, not a fallback.
      return report();
    }
    if (!manifestPath) {
      issues.push({
        code: 'manifest_missing', path: root,
        message: `安装目录中未找到 release-manifest.json（查找：${RELEASE_MANIFEST_CANDIDATES.join('、')}）`,
      });
      return report();
    }
  }

  let raw: string;
  try {
    raw = fileSystem.readTextFile(manifestPath);
  } catch (error) {
    issues.push({ code: 'manifest_unreadable', path: manifestPath, message: `无法读取清单：${String(error)}` });
    return report({ manifestPath });
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    issues.push({ code: 'manifest_invalid_json', path: manifestPath, message: `清单不是合法 JSON：${String(error)}` });
    return report({ manifestPath });
  }

  const { manifest, issues: structureIssues } = parseReleaseManifest(parsed);
  issues.push(...structureIssues);
  if (!manifest) return report({ manifestPath });

  checkExpectedIdentity(manifest, options.expected ?? {}, issues);

  for (const artifact of ARTIFACTS) {
    const resolved = resolveInsideRoot({
      root, fs: fileSystem, candidate: artifact.relative, label: artifact.field, issues,
    });
    if (!resolved) continue;
    let actual: string;
    try {
      actual = hashFile(resolved.filePath, fileSystem);
    } catch (error) {
      issues.push({
        code: 'file_unreadable', field: artifact.field, path: resolved.relative,
        message: `无法计算 SHA-256：${String(error)}`,
      });
      continue;
    }
    const expectedHash = artifactHash(manifest, artifact.field);
    if (actual.toLowerCase() !== expectedHash.toLowerCase()) {
      issues.push({
        code: 'hash_mismatch', field: artifact.field, path: resolved.relative,
        message: `SHA-256 不匹配（清单 ${expectedHash}，磁盘 ${actual}）`,
        expected: expectedHash, actual,
      });
      continue;
    }
    verifiedArtifacts.push({ field: artifact.field, path: resolved.relative, sha256: actual });
  }

  checkPackagedBackendVersion(root, manifest, fileSystem, issues);
  checkBundledNode(root, manifest, fileSystem, issues);

  return report({ manifestPath, manifest });
}

/** Throw a single fail-closed error carrying every issue, for startup wiring. */
export function assertReleaseIntegrity(options: ReleaseIntegrityOptions): ReleaseManifest {
  const report = verifyReleaseIntegrity(options);
  if (!report.ok || !report.manifest) {
    throw new Error(formatReleaseIntegrityFailure(report));
  }
  return report.manifest;
}

export function formatReleaseIntegrityFailure(report: ReleaseIntegrityReport): string {
  const location = report.manifestPath ?? '未找到清单';
  const details = report.issues.map((issue) => {
    const subject = [issue.field, issue.path].filter((item): item is string => Boolean(item)).join(' @ ');
    return `- ${issue.code}${subject ? ` [${subject}]` : ''}: ${issue.message}`;
  });
  return `Atlas 安装产物完整性检查失败（${location}），已拒绝启动。\n${details.join('\n')}`;
}
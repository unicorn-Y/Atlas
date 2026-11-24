import { afterEach, describe, expect, it } from 'vitest';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  assertReleaseIntegrity,
  formatReleaseIntegrityFailure,
  verifyReleaseIntegrity,
  type ReleaseIntegrityFileSystem,
  type ReleaseManifest,
} from './releaseIntegrity.js';

const require = createRequire(import.meta.url);
const hook = require(
  path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..', 'scripts', 'after-pack-release-manifest.cjs'),
) as {
  buildRuntimeManifest(options: Record<string, unknown>): Omit<ReleaseManifest, 'installer'>;
  RUNTIME_MANIFEST_FIELDS: readonly string[];
  SQLITE_RUNTIME: { version: string; source: string; archive_sha3_256: string };
};

const APP_VERSION = '0.1.1';
const ELECTRON_VERSION = '44.7.0';
const BACKEND_VERSION = '0.1.0';
const NODE_VERSION = '24.21.0';
const NODE_ARCHIVE_SHA256 = '158f7685b44de51f6c0df1d153526cbcd3e1bc739a8dfc607721cef75de9e541';
const SQLITE_ARCHIVE_SHA3 = 'f5fb500c73a3afd89976386bb8e4fdc8b5b65c052e187fb1ada1f5de034cd45b';

const ATLAS_EXE = 'Atlas.exe';
const BACKEND_EXE = 'resources/atlas/backend/atlas_backend.exe';
const SQLITE_DLL = 'resources/atlas/backend/_internal/sqlite3.dll';
const NODE_EXE = 'resources/atlas/runtime/node/node.exe';
const NODE_RUNTIME = 'resources/atlas/runtime/node/node-runtime.json';
const BACKEND_INIT = 'resources/atlas/core/atlas/__init__.py';
const MANIFEST = 'release-manifest.json';
const RUNTIME_MANIFEST = 'resources/atlas/release-manifest.json';
const ELECTRON_MAIN = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)), 'electron.ts',
);
const GENERATOR = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)), '..', '..', 'scripts', 'write-release-manifest.mjs',
);
const RELEASE_MANIFEST_HOOK = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)), '..', '..', 'scripts', 'after-pack-release-manifest.cjs',
);

const EXPECTED = {
  appVersion: APP_VERSION,
  electronVersion: ELECTRON_VERSION,
  platform: process.platform,
  architecture: process.arch,
};

const tempRoots: string[] = [];

function tempRoot(): string {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-release-integrity-'));
  tempRoots.push(root);
  return root;
}

afterEach(() => {
  while (tempRoots.length > 0) {
    fs.rmSync(tempRoots.pop() as string, { recursive: true, force: true });
  }
});

function writeFile(root: string, relative: string, contents: string): void {
  const target = path.join(root, relative);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, contents, 'utf8');
}

function writeJson(root: string, relative: string, value: unknown): void {
  writeFile(root, relative, `${JSON.stringify(value, null, 2)}\n`);
}

function sha256(root: string, relative: string): string {
  return createHash('sha256').update(fs.readFileSync(path.join(root, relative))).digest('hex');
}

function nodeRuntimeMetadata(): Record<string, string> {
  return {
    version: NODE_VERSION,
    platform: `${process.platform}-${process.arch}`,
    source: `https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-win-x64.zip`,
    archive: `node-v${NODE_VERSION}-win-x64.zip`,
    sha256: NODE_ARCHIVE_SHA256,
  };
}

/**
 * Mirror of the object built by frontend/scripts/write-release-manifest.mjs,
 * with the same field names, nesting, and hash sources.
 */
function generatedManifest(root: string, appVersion = APP_VERSION): ReleaseManifest {
  return {
    schema_version: 1,
    app_version: appVersion,
    git_commit: '0123456789abcdef0123456789abcdef01234567',
    electron_version: ELECTRON_VERSION,
    sqlite_runtime: {
      version: '3.54.0',
      source: 'https://www.sqlite.org/2026/sqlite-dll-win-x64-3540000.zip',
      archive_sha3_256: SQLITE_ARCHIVE_SHA3,
      dll_sha256: sha256(root, SQLITE_DLL),
    },
    backend_build: {
      version: BACKEND_VERSION,
      executable_sha256: sha256(root, BACKEND_EXE),
    },
    bundled_node: {
      version: NODE_VERSION,
      platform: `${process.platform}-${process.arch}`,
      source: `https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-win-x64.zip`,
      canonical_archive_sha256: NODE_ARCHIVE_SHA256,
    },
    installer: {
      file: `Atlas-${appVersion}-Setup.exe`,
      sha256: 'b'.repeat(64),
    },
    unpacked_executable_sha256: sha256(root, ATLAS_EXE),
    build: {
      time_utc: '2026-11-19T00:00:00.000Z',
      platform: process.platform,
      architecture: process.arch,
      node_version: `v${NODE_VERSION}`,
    },
  };
}

/**
 * The production runtime manifest is written by the electron-builder afterPack
 * hook; build it through that hook so the test exercises the real field source.
 */
function runtimeManifestFor(root: string, appVersion = APP_VERSION): Omit<ReleaseManifest, 'installer'> {
  return hook.buildRuntimeManifest({
    appOutDir: root,
    productFilename: 'Atlas',
    appVersion,
    electronVersion: ELECTRON_VERSION,
    nodeRuntime: nodeRuntimeMetadata(),
    backendVersion: BACKEND_VERSION,
    gitCommit: '0123456789abcdef0123456789abcdef01234567',
    timeUtc: '2026-11-19T00:00:00.000Z',
    platform: process.platform,
    architecture: process.arch,
    nodeVersion: `v${NODE_VERSION}`,
  });
}

function valueAt(record: unknown, dotted: string): unknown {
  return dotted.split('.').reduce<unknown>(
    (current, part) => (current !== null && typeof current === 'object'
      ? (current as Record<string, unknown>)[part]
      : undefined),
    record,
  );
}

interface InstallOptions {
  appVersion?: string;
  omitManifest?: boolean;
  mutateManifest?: (manifest: ReleaseManifest) => void;
}

interface InstallFixture {
  root: string;
  manifest: ReleaseManifest;
}

function makeInstall(options: InstallOptions = {}): InstallFixture {
  const root = tempRoot();
  writeFile(root, ATLAS_EXE, 'atlas-unpacked-executable');
  writeFile(root, BACKEND_EXE, 'atlas-backend-executable');
  writeFile(root, SQLITE_DLL, 'sqlite3-dll');
  writeFile(root, NODE_EXE, 'node-executable');
  writeJson(root, NODE_RUNTIME, nodeRuntimeMetadata());
  writeFile(root, BACKEND_INIT, `__version__ = "${BACKEND_VERSION}"\n`);

  const manifest = generatedManifest(root, options.appVersion);
  options.mutateManifest?.(manifest);
  if (!options.omitManifest) writeJson(root, MANIFEST, manifest);
  return { root, manifest };
}

function verify(root: string, extra: Record<string, unknown> = {}) {
  return verifyReleaseIntegrity({ installRoot: root, expected: EXPECTED, ...extra });
}

function codes(report: ReturnType<typeof verifyReleaseIntegrity>): string[] {
  return report.issues.map((issue) => issue.code);
}

function fakeSymlinkFileSystem(symlinkTarget: string): ReleaseIntegrityFileSystem {
  return {
    existsSync: (filePath) => fs.existsSync(filePath),
    lstatSync: (filePath) => filePath === symlinkTarget
      ? { isSymbolicLink: () => true, isDirectory: () => false, isFile: () => false }
      : fs.lstatSync(filePath),
    statSync: (filePath) => fs.statSync(filePath),
    realpathSync: (filePath) => fs.realpathSync(filePath),
    readTextFile: (filePath) => fs.readFileSync(filePath, 'utf8'),
    readBinaryFile: (filePath) => fs.readFileSync(filePath),
  };
}

describe('release integrity', () => {
  it('fixture mirrors the manifest structure emitted by write-release-manifest.mjs', () => {
    const source = fs.readFileSync(GENERATOR, 'utf8');
    const block = source.match(/const manifest = \{([\s\S]*?)\n\};/)?.[1] ?? '';
    expect(block).not.toBe('');

    const { manifest } = makeInstall();
    const generatorKeys = [...block.matchAll(/^ {2}([a-z0-9_]+):/gm)]
      .map((match) => match[1])
      .sort();
    expect(generatorKeys).toEqual(Object.keys(manifest).sort());

    for (const nestedKey of [
      'version', 'source', 'archive_sha3_256', 'dll_sha256', 'executable_sha256',
      'platform', 'canonical_archive_sha256', 'file', 'sha256', 'time_utc',
      'architecture', 'node_version',
    ]) {
      expect(block).toContain(`${nestedKey}:`);
    }
  });

  it('accepts a complete install whose manifest matches the generator structure', () => {
    const { root } = makeInstall();
    const report = verify(root);

    expect(report.ok).toBe(true);
    expect(report.issues).toEqual([]);
    expect(report.manifestPath).toBe(path.join(root, MANIFEST));
    expect(report.manifest?.app_version).toBe(APP_VERSION);
    expect(report.verifiedArtifacts.map((artifact) => artifact.field)).toEqual([
      'unpacked_executable_sha256',
      'backend_build.executable_sha256',
      'sqlite_runtime.dll_sha256',
    ]);
    expect(report.verifiedArtifacts.map((artifact) => artifact.sha256)).toEqual([
      sha256(root, ATLAS_EXE),
      sha256(root, BACKEND_EXE),
      sha256(root, SQLITE_DLL),
    ]);
  });

  it('accepts the manifest at resources/atlas/release-manifest.json as installed layout', () => {
    const { root, manifest } = makeInstall({ omitManifest: true });
    writeJson(root, 'resources/atlas/release-manifest.json', manifest);

    const report = verify(root);
    expect(report.ok).toBe(true);
    expect(report.manifestPath).toBe(path.join(root, 'resources/atlas/release-manifest.json'));
  });

  it('runtime manifest hook mirrors the generator fields, nesting and sqlite constants', () => {
    const source = fs.readFileSync(GENERATOR, 'utf8');
    const block = source.match(/const manifest = \{([\s\S]*?)\n\};/)?.[1] ?? '';
    expect(block).not.toBe('');
    const generatorKeys = [...block.matchAll(/^ {2}([a-z0-9_]+):/gm)]
      .map((match) => match[1])
      .filter((key) => key !== 'installer')
      .sort();

    const hookSource = fs.readFileSync(RELEASE_MANIFEST_HOOK, 'utf8');
    const { root } = makeInstall({ omitManifest: true });
    const runtime = runtimeManifestFor(root);

    expect(Object.keys(runtime).sort()).toEqual(generatorKeys);
    for (const field of hook.RUNTIME_MANIFEST_FIELDS) {
      expect(valueAt(runtime, field)).not.toBeUndefined();
    }
    expect(hook.SQLITE_RUNTIME.version).toBe('3.54.0');
    expect(block).toContain(`version: '${hook.SQLITE_RUNTIME.version}'`);
    expect(block).toContain(`source: '${hook.SQLITE_RUNTIME.source}'`);
    expect(block).toContain(`archive_sha3_256: '${hook.SQLITE_RUNTIME.archive_sha3_256}'`);
    // Post-build sidecar must consume the embedded manifest instead of silently
    // shipping a second, possibly divergent, description of the same payload.
    expect(hookSource).toContain('RUNTIME_MANIFEST_FIELDS');
    expect(source).toContain('RUNTIME_MANIFEST_RELATIVE');
    expect(source).toContain('Release manifest drift at');
  });

  it('accepts the afterPack runtime manifest without installer fields', () => {
    const { root } = makeInstall({ omitManifest: true });
    writeJson(root, RUNTIME_MANIFEST, runtimeManifestFor(root));

    const report = verify(root);

    expect(report.ok).toBe(true);
    expect(report.issues).toEqual([]);
    expect(report.manifestPath).toBe(path.join(root, RUNTIME_MANIFEST));
    expect(report.manifest?.installer).toBeUndefined();
  });

  it('rejects a partial installer object instead of ignoring it', () => {
    const { root } = makeInstall();
    const manifest = JSON.parse(fs.readFileSync(path.join(root, MANIFEST), 'utf8')) as Record<string, unknown>;
    manifest.installer = { file: `Atlas-${APP_VERSION}-Setup.exe` };
    writeJson(root, MANIFEST, manifest);

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'manifest_invalid', field: 'installer.sha256',
    }));
  });

  it('accepts the legacy resources/release-manifest.json lookup location', () => {
    const { root, manifest } = makeInstall({ omitManifest: true });
    writeJson(root, 'resources/release-manifest.json', manifest);

    const report = verify(root);

    expect(report.ok).toBe(true);
    expect(report.manifestPath).toBe(path.join(root, 'resources/release-manifest.json'));
  });

  it('prefers the embedded runtime manifest over a stale legacy root manifest', () => {
    const { root } = makeInstall({ omitManifest: true });
    const stale = makeInstall({ omitManifest: true, appVersion: '0.0.9' });
    writeJson(root, MANIFEST, stale.manifest);
    writeJson(root, RUNTIME_MANIFEST, runtimeManifestFor(root));

    const report = verify(root);

    expect(report.ok).toBe(true);
    expect(report.manifestPath).toBe(path.join(root, RUNTIME_MANIFEST));
    expect(report.manifest?.app_version).toBe(APP_VERSION);
  });

  it('rejects an upgrade whose embedded manifest still carries the old app version', () => {
    const { root } = makeInstall({ omitManifest: true });
    writeJson(root, RUNTIME_MANIFEST, runtimeManifestFor(root, '0.0.9'));

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'version_mismatch', field: 'app_version', expected: APP_VERSION, actual: '0.0.9',
    }));
    expect(report.verifiedArtifacts).toHaveLength(3);
  });

  it('rejects a pre-upgrade manifest that predates the sqlite_runtime fields', () => {
    const { root, manifest } = makeInstall({ omitManifest: true });
    const legacy = { ...manifest } as Record<string, unknown>;
    delete legacy.sqlite_runtime;
    writeJson(root, MANIFEST, legacy);

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'manifest_invalid', field: 'sqlite_runtime.version',
    }));
  });

  it('wires assertReleaseIntegrity inside the packaged startup before window and backend', () => {
    const source = fs.readFileSync(ELECTRON_MAIN, 'utf8');
    expect(source).toContain("import { assertReleaseIntegrity } from './releaseIntegrity.js';");
    const callIndex = source.indexOf('assertReleaseIntegrity({');
    expect(callIndex).toBeGreaterThan(0);
    const packagedIndex = source.lastIndexOf('if (app.isPackaged) {', callIndex);
    expect(packagedIndex).toBeGreaterThan(0);
    expect(source.lastIndexOf('app.whenReady().then(', packagedIndex)).toBeGreaterThan(0);
    const packagedBlock = source.slice(packagedIndex, source.indexOf('\n  }\n', packagedIndex));
    expect(packagedBlock).toContain('assertReleaseIntegrity({');
    expect(callIndex).toBeLessThan(source.indexOf('prepareSharedApiToken();', callIndex));
    expect(callIndex).toBeLessThan(source.indexOf('createWindow();', callIndex));
    expect(callIndex).toBeLessThan(source.indexOf('startBackend();', callIndex));
    // Nothing before the packaged branch may call it: development runs skip it.
    expect(source.slice(0, packagedIndex)).not.toContain('assertReleaseIntegrity(');
  });

  it('rejects a tampered backend executable and keeps the other hashes verified', () => {
    const { root } = makeInstall();
    fs.appendFileSync(path.join(root, BACKEND_EXE), 'tampered');

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'hash_mismatch', field: 'backend_build.executable_sha256', path: BACKEND_EXE,
    }));
    expect(report.verifiedArtifacts.map((artifact) => artifact.field)).toEqual([
      'unpacked_executable_sha256',
      'sqlite_runtime.dll_sha256',
    ]);
  });

  it.each([
    [ATLAS_EXE, 'unpacked_executable_sha256'],
    [SQLITE_DLL, 'sqlite_runtime.dll_sha256'],
  ])('rejects a tampered artifact: %s', (relative, field) => {
    const { root } = makeInstall();
    fs.appendFileSync(path.join(root, relative), 'tampered');

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'hash_mismatch', field, path: relative,
    }));
  });

  it('rejects an install with no release manifest', () => {
    const { root } = makeInstall({ omitManifest: true });

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(codes(report)).toContain('manifest_missing');
    expect(report.manifestPath).toBeUndefined();
  });

  it('rejects an explicit manifest path that does not exist as manifest_missing', () => {
    const { root } = makeInstall({ omitManifest: true });

    const report = verify(root, { manifestPath: MANIFEST });

    expect(report.ok).toBe(false);
    expect(codes(report)).toContain('manifest_missing');
  });

  it('rejects a manifest that is present but not valid JSON', () => {
    const { root } = makeInstall();
    fs.writeFileSync(path.join(root, MANIFEST), '{ not json');

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(codes(report)).toContain('manifest_invalid_json');
  });

  it('rejects an unsupported manifest schema', () => {
    const { root } = makeInstall({ mutateManifest: (manifest) => { Object.assign(manifest, { schema_version: 2 }); } });

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(codes(report)).toContain('unsupported_schema');
  });

  it.each([ATLAS_EXE, BACKEND_EXE, SQLITE_DLL])('rejects a missing artifact file: %s', (relative) => {
    const { root } = makeInstall();
    fs.rmSync(path.join(root, relative));

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'file_missing', path: relative,
    }));
    expect(report.verifiedArtifacts).toHaveLength(2);
  });

  it('rejects a missing bundled node executable', () => {
    const { root } = makeInstall();
    fs.rmSync(path.join(root, NODE_EXE));

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'file_missing', path: NODE_EXE,
    }));
  });

  it.each(['..\\Atlas-0.1.1-Setup.exe', 'C:\\Atlas-0.1.1-Setup.exe', 'nested/Atlas-0.1.1-Setup.exe'])(
    'rejects an installer.file that escapes the install root: %s',
    (unsafeFile) => {
      const { root } = makeInstall({ mutateManifest: (manifest) => { manifest.installer!.file = unsafeFile; } });

      const report = verify(root);

      expect(report.ok).toBe(false);
      expect(report.issues).toContainEqual(expect.objectContaining({
        code: 'manifest_invalid', field: 'installer.file',
      }));
    },
  );

  it('rejects an explicit manifest path outside the install root', () => {
    const { root } = makeInstall();
    const outsideRoot = tempRoot();
    writeJson(outsideRoot, 'release-manifest.json', generatedManifest(root));

    const report = verify(root, { manifestPath: path.join(outsideRoot, 'release-manifest.json') });

    expect(report.ok).toBe(false);
    expect(codes(report)).toContain('path_outside_root');
  });

  it('rejects a manifest path that traverses out of the install root with ..', () => {
    const { root } = makeInstall();
    const outsideRoot = tempRoot();
    writeJson(outsideRoot, 'release-manifest.json', generatedManifest(root));

    const report = verify(root, { manifestPath: '../release-manifest.json' });

    expect(report.ok).toBe(false);
    expect(codes(report)).toContain('path_traversal');
  });

  it('rejects a symlinked artifact path even when the bytes would hash correctly', () => {
    const { root } = makeInstall();
    const report = verify(root, { fs: fakeSymlinkFileSystem(path.join(root, BACKEND_EXE)) });

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({ code: 'symlink', path: BACKEND_EXE }));
    expect(report.verifiedArtifacts.map((artifact) => artifact.field)).not.toContain('backend_build.executable_sha256');
  });

  it('rejects a real directory junction used as an artifact parent when the OS allows creating one', () => {
    const { root } = makeInstall();
    const outsideRoot = tempRoot();
    const backendDir = path.join(root, 'resources', 'atlas', 'backend');
    fs.rmSync(backendDir, { recursive: true, force: true });
    fs.mkdirSync(path.join(outsideRoot, '_internal'), { recursive: true });
    fs.writeFileSync(path.join(outsideRoot, 'atlas_backend.exe'), 'atlas-backend-executable');
    fs.writeFileSync(path.join(outsideRoot, '_internal', 'sqlite3.dll'), 'sqlite3-dll');
    try {
      fs.symlinkSync(outsideRoot, backendDir, 'junction');
    } catch {
      return; // Windows without junction support; the injected-fs test covers the detector.
    }

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'symlink', path: 'resources/atlas/backend',
    }));
  });

  it('rejects app, Electron and architecture identity mismatches', () => {
    const { root } = makeInstall();

    const appMismatch = verify(root, { expected: { ...EXPECTED, appVersion: '9.9.9' } });
    expect(appMismatch.issues).toContainEqual(expect.objectContaining({
      code: 'version_mismatch', field: 'app_version', expected: '9.9.9', actual: APP_VERSION,
    }));

    const electronMismatch = verify(root, { expected: { ...EXPECTED, electronVersion: '0.0.0' } });
    expect(electronMismatch.issues).toContainEqual(expect.objectContaining({
      code: 'version_mismatch', field: 'electron_version',
    }));

    const wrongArch = process.arch === 'x64' ? 'ia32' : 'x64';
    const archMismatch = verify(root, { expected: { ...EXPECTED, architecture: wrongArch } });
    expect(archMismatch.issues).toContainEqual(expect.objectContaining({
      code: 'platform_mismatch', field: 'build.architecture', expected: wrongArch, actual: process.arch,
    }));
  });

  it('rejects when the packaged backend source version disagrees with the manifest', () => {
    const { root } = makeInstall();
    fs.writeFileSync(path.join(root, BACKEND_INIT), '__version__ = "9.9.9"\n');

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'version_mismatch', field: 'backend_build.version',
      expected: BACKEND_VERSION, actual: '9.9.9',
    }));
  });

  it('rejects bundled Node metadata drift against node-runtime.json', () => {
    const { root } = makeInstall();
    writeJson(root, NODE_RUNTIME, { ...nodeRuntimeMetadata(), version: '25.0.0', sha256: 'c'.repeat(64) });

    const report = verify(root);

    expect(report.ok).toBe(false);
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'version_mismatch', field: 'bundled_node.version', expected: NODE_VERSION, actual: '25.0.0',
    }));
    expect(report.issues).toContainEqual(expect.objectContaining({
      code: 'hash_mismatch', field: 'bundled_node.canonical_archive_sha256',
    }));
  });

  it('throws one formatted fail-closed error from assertReleaseIntegrity', () => {
    const { root } = makeInstall();
    fs.appendFileSync(path.join(root, BACKEND_EXE), 'tampered');

    let thrown: unknown;
    try {
      assertReleaseIntegrity({ installRoot: root, expected: EXPECTED });
    } catch (error) {
      thrown = error;
    }

    expect(thrown).toBeInstanceOf(Error);
    const message = (thrown as Error).message;
    expect(message).toContain('Atlas 安装产物完整性检查失败');
    expect(message).toContain('hash_mismatch');
    expect(message).toContain('backend_build.executable_sha256');

    const report = verify(root);
    expect(formatReleaseIntegrityFailure(report)).toBe(message);
  });

  it('returns the parsed manifest from assertReleaseIntegrity on success', () => {
    const { root, manifest } = makeInstall();

    expect(assertReleaseIntegrity({ installRoot: root, expected: EXPECTED })).toEqual(manifest);
  });
});
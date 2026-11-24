// electron-builder afterPack hook: write the runtime release manifest into the
// packaged payload, after every hashed artifact exists and before the NSIS
// installer is built from that payload.
//
// The post-build script (write-release-manifest.mjs) runs after electron-builder
// and writes the release-side manifest, which additionally records the installer
// file name and SHA-256. The runtime manifest deliberately omits `installer`:
// the installer does not exist yet, and an installer cannot embed a hash of
// itself. Every other field is computed here from the final payload bytes (the
// icon hook runs first), so the installed tree can verify itself at startup.
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const RUNTIME_MANIFEST_RELATIVE = path.join('resources', 'atlas', 'release-manifest.json');

// Must match the constants in write-release-manifest.mjs; the contract test in
// releaseIntegrity.test.ts compares both sources.
const SQLITE_RUNTIME = Object.freeze({
  version: '3.54.0',
  source: 'https://www.sqlite.org/2026/sqlite-dll-win-x64-3540000.zip',
  archive_sha3_256: 'f5fb500c73a3afd89976386bb8e4fdc8b5b65c052e187fb1ada1f5de034cd45b',
});

/** Fields shared with the release-side manifest (everything except installer and timing). */
const RUNTIME_MANIFEST_FIELDS = Object.freeze([
  'schema_version',
  'app_version',
  'git_commit',
  'electron_version',
  'sqlite_runtime.version',
  'sqlite_runtime.source',
  'sqlite_runtime.archive_sha3_256',
  'sqlite_runtime.dll_sha256',
  'backend_build.version',
  'backend_build.executable_sha256',
  'bundled_node.version',
  'bundled_node.platform',
  'bundled_node.source',
  'bundled_node.canonical_archive_sha256',
  'unpacked_executable_sha256',
  'build.platform',
  'build.architecture',
  'build.node_version',
]);

function sha256(filePath) {
  return crypto.createHash('sha256').update(fs.readFileSync(filePath)).digest('hex');
}

function requireFile(filePath, label) {
  if (!fs.statSync(filePath, { throwIfNoEntry: false })?.isFile()) {
    throw new Error(`${label} is missing: ${filePath}`);
  }
  return filePath;
}

function readBackendVersion(repoRoot) {
  const source = fs.readFileSync(path.join(repoRoot, 'core', 'atlas', '__init__.py'), 'utf8');
  const version = source.match(/^__version__\s*=\s*["']([^"']+)["']/m)?.[1];
  if (!version) throw new Error('Unable to determine the Atlas backend version.');
  return version;
}

function readGitCommit(repoRoot) {
  const result = spawnSync('git', ['rev-parse', 'HEAD'], {
    cwd: repoRoot,
    encoding: 'utf8',
    windowsHide: true,
  });
  if (result.status !== 0) throw new Error(`Unable to read Git commit: ${result.stderr}`);
  return result.stdout.trim();
}

/**
 * Build the runtime manifest from an already-packed payload directory.
 *
 * All bytes are read from the final appOutDir; time/platform/arch/node version
 * default to the builder host, matching write-release-manifest.mjs.
 */
function buildRuntimeManifest(options) {
  const {
    appOutDir,
    productFilename = 'Atlas',
    appVersion,
    electronVersion,
    nodeRuntime,
    backendVersion,
    gitCommit,
    timeUtc = new Date().toISOString(),
    platform = process.platform,
    architecture = process.arch,
    nodeVersion = process.version,
  } = options;

  const atlasExecutable = requireFile(
    path.join(appOutDir, `${productFilename}.exe`),
    'Packaged executable',
  );
  const backendExecutable = requireFile(
    path.join(appOutDir, 'resources', 'atlas', 'backend', 'atlas_backend.exe'),
    'Packaged backend executable',
  );
  const sqliteDll = requireFile(
    path.join(appOutDir, 'resources', 'atlas', 'backend', '_internal', 'sqlite3.dll'),
    'Packaged sqlite3.dll',
  );

  return {
    schema_version: 1,
    app_version: appVersion,
    git_commit: gitCommit,
    electron_version: electronVersion,
    sqlite_runtime: {
      version: SQLITE_RUNTIME.version,
      source: SQLITE_RUNTIME.source,
      archive_sha3_256: SQLITE_RUNTIME.archive_sha3_256,
      dll_sha256: sha256(sqliteDll),
    },
    backend_build: {
      version: backendVersion,
      executable_sha256: sha256(backendExecutable),
    },
    bundled_node: {
      version: nodeRuntime.version,
      platform: nodeRuntime.platform,
      source: nodeRuntime.source,
      canonical_archive_sha256: nodeRuntime.sha256,
    },
    unpacked_executable_sha256: sha256(atlasExecutable),
    build: {
      time_utc: timeUtc,
      platform,
      architecture,
      node_version: nodeVersion,
    },
  };
}

function valueAt(record, dotted) {
  return dotted.split('.').reduce((current, part) => (current === null || typeof current !== 'object' ? undefined : current[part]), record);
}

exports.default = async function afterPack(context) {
  if (context.electronPlatformName !== 'win32') return;
  const projectDir = context.packager.projectDir;
  const repoRoot = path.resolve(projectDir, '..');
  const appOutDir = context.appOutDir;
  const packageJson = JSON.parse(fs.readFileSync(path.join(projectDir, 'package.json'), 'utf8'));
  const nodeRuntime = JSON.parse(fs.readFileSync(path.join(projectDir, 'node-runtime.json'), 'utf8'));
  const electronVersion = fs.readFileSync(path.join(appOutDir, 'version'), 'utf8').trim().replace(/^v/, '');
  if (electronVersion !== packageJson.devDependencies.electron) {
    throw new Error('Packaged Electron version does not match package.json.');
  }

  const manifest = buildRuntimeManifest({
    appOutDir,
    productFilename: context.packager.appInfo.productFilename,
    appVersion: packageJson.version,
    electronVersion,
    nodeRuntime,
    backendVersion: readBackendVersion(repoRoot),
    gitCommit: readGitCommit(repoRoot),
  });

  const destination = path.join(appOutDir, RUNTIME_MANIFEST_RELATIVE);
  fs.mkdirSync(path.dirname(destination), { recursive: true });
  fs.writeFileSync(destination, `${JSON.stringify(manifest, null, 2)}\n`, 'utf8');
  console.log(`  • wrote runtime release manifest: ${destination}`);
};

exports.RUNTIME_MANIFEST_RELATIVE = RUNTIME_MANIFEST_RELATIVE;
exports.RUNTIME_MANIFEST_FIELDS = RUNTIME_MANIFEST_FIELDS;
exports.SQLITE_RUNTIME = SQLITE_RUNTIME;
exports.buildRuntimeManifest = buildRuntimeManifest;
exports.valueAt = valueAt;
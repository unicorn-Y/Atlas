// electron-builder afterSign hook: re-write the runtime release manifest after
// Authenticode signing.
//
// electron-builder signs the application executable after user `afterPack`
// hooks (which produce release-manifest.json), so a manifest written there
// would record the pre-signature bytes and fail the installed app's integrity
// check. This hook runs only when signing is configured and recomputes the
// manifest from the final signed payload, before NSIS packages it.
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const {
  buildRuntimeManifest,
  RUNTIME_MANIFEST_RELATIVE,
} = require('./after-pack-release-manifest.cjs');
const { resolveWindowsSigning } = require('./signing-config.cjs');

exports.default = async function afterSign(context) {
  if (context.electronPlatformName !== 'win32') return;
  if (!resolveWindowsSigning().enabled) return;

  const projectDir = context.packager.projectDir;
  const repoRoot = path.resolve(projectDir, '..');
  const appOutDir = context.appOutDir;
  const packageJson = JSON.parse(fs.readFileSync(path.join(projectDir, 'package.json'), 'utf8'));
  const nodeRuntime = JSON.parse(fs.readFileSync(path.join(projectDir, 'node-runtime.json'), 'utf8'));
  const electronVersion = fs
    .readFileSync(path.join(appOutDir, 'version'), 'utf8')
    .trim()
    .replace(/^v/, '');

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
  console.log(`  • rewrote runtime release manifest after Authenticode signing: ${destination}`);
};

function readBackendVersion(repoRoot) {
  const source = fs.readFileSync(path.join(repoRoot, 'core', 'atlas', '__init__.py'), 'utf8');
  const version = source.match(/^__version__\s*=\s*["']([^"']+)["']/m)?.[1];
  if (!version) throw new Error('Unable to determine the Atlas backend version.');
  return version;
}

function readGitCommit(repoRoot) {
  const { spawnSync } = require('node:child_process');
  const result = spawnSync('git', ['rev-parse', 'HEAD'], {
    cwd: repoRoot,
    encoding: 'utf8',
    windowsHide: true,
  });
  if (result.status !== 0) throw new Error(`Unable to read Git commit: ${result.stderr}`);
  return result.stdout.trim();
}

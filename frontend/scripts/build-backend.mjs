import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(scriptDir, '..');
const repoRoot = path.resolve(frontendDir, '..');
const venvPython = process.env.ATLAS_BUILD_PYTHON || path.join(repoRoot, 'core', '.venv', 'Scripts', 'python.exe');
const outputDir = path.join(frontendDir, 'backend-release');
const workDir = path.join(frontendDir, 'backend-build');
// CI/release runners can point at a Hermes checkout instead of relying on an
// editable install already present in the interpreter used below.
const hermesSourceOverride = process.env.ATLAS_HERMES_SOURCE_ROOT?.trim() || '';

function resolveHermesSourceRoot() {
  const result = spawnSync(venvPython, [
    '-c',
    'from pathlib import Path; import importlib.util; s = importlib.util.find_spec("hermes_cli"); print(Path(s.origin).parent.parent if s and s.origin else "")',
  ], { cwd: repoRoot, encoding: 'utf8', windowsHide: true });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`Unable to resolve Hermes source root: ${result.stderr}`);
  const resolved = result.stdout.trim();
  if (!resolved || !fs.existsSync(path.join(resolved, 'hermes_cli', '__init__.py'))) {
    throw new Error(`Unable to resolve Hermes source root from hermes_cli: ${resolved}`);
  }
  return resolved;
}

function run(command, args) {
  const result = spawnSync(command, args, { cwd: repoRoot, stdio: 'inherit', windowsHide: true });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exit(result.status ?? 1);
}

if (process.platform !== 'win32') {
  throw new Error('The Windows backend bundle must be built on Windows.');
}

process.env.LITELLM_LOCAL_MODEL_COST_MAP ??= 'true';

if (!fs.existsSync(venvPython)) run('py', ['-3', '-m', 'venv', path.join(repoRoot, 'core', '.venv')]);
if (process.env.ATLAS_BUILD_SKIP_INSTALL !== '1') {
  run(venvPython, ['-m', 'pip', 'install', '-e', 'core[release,channels]']);
  if (hermesSourceOverride) {
    run(venvPython, ['-m', 'pip', 'install', '-e', hermesSourceOverride]);
  }
}
const hermesSourceRoot = hermesSourceOverride ? path.resolve(hermesSourceOverride) : resolveHermesSourceRoot();
if (!fs.existsSync(path.join(hermesSourceRoot, 'hermes_cli', '__init__.py'))) {
  throw new Error(
    `ATLAS_HERMES_SOURCE_ROOT does not contain hermes_cli/__init__.py: ${hermesSourceRoot}`,
  );
}

for (const target of [outputDir, workDir]) {
  const resolved = path.resolve(target);
  if (!resolved.startsWith(`${frontendDir}${path.sep}`)) throw new Error(`Unsafe build path: ${resolved}`);
  fs.rmSync(resolved, { recursive: true, force: true });
}

run(venvPython, [
  '-m', 'PyInstaller', '--noconfirm', '--clean', '--onedir',
  '--name', 'atlas_backend',
  '--distpath', outputDir,
  '--workpath', workDir,
  '--specpath', workDir,
  '--paths', path.join(repoRoot, 'core'),
  '--paths', hermesSourceRoot,
  '--collect-all', 'atlas',
  // Hermes local-runtime imports its sibling `pm` package dynamically; collect-all
  // hermes_cli does not include top-level packages from the Hermes source root.
  '--collect-all', 'hermes_cli',
  '--collect-all', 'hermes_cli.local_runtime',
  '--collect-data', 'hermes_cli.local_runtime',
  '--copy-metadata', 'hermes-agent',
  '--collect-all', 'hermes_platform',
  '--collect-all', 'pm',
  // Atlas/Hermes runtime seams intentionally defer these imports until feature use.
  '--collect-all', 'agent',
  '--hidden-import', 'hermes_constants',
  '--hidden-import', 'utils',
  '--hidden-import', 'model_tools',
  '--hidden-import', 'toolsets',
  '--hidden-import', 'agent.inline_tool_executors',
  '--collect-all', 'litellm',
  '--collect-all', 'langchain_core',
  '--collect-all', 'uvicorn',
  '--collect-all', 'fastapi',
  '--collect-all', 'apscheduler',
  '--collect-all', 'cua_driver', '--copy-metadata', 'cua-driver',
  '--collect-all', 'pywinauto', '--copy-metadata', 'pywinauto',
  '--collect-all', 'browser_use', '--copy-metadata', 'browser-use',
  '--collect-all', 'dbos', '--copy-metadata', 'dbos',
  '--collect-all', 'claude_agent_sdk', '--copy-metadata', 'claude-agent-sdk',
  '--collect-all', 'acp', '--copy-metadata', 'agent-client-protocol',
  '--hidden-import', 'tiktoken_ext.openai_public',
  // winrt-runtime 3.2.1 (pulled in by hermes_cli's Windows Store helpers)
  // ships its own MSVCP140.dll (14.29.30157), older than the system runtime.
  // PyInstaller's dependency scan imports every collected package in one
  // process; importing any winrt module first loads that private runtime, and
  // onnxruntime 1.31's pybind module then dies with 0xC0000005. The Atlas
  // backend never imports winrt (Hermes' Store helpers run under the separate
  // bundled payload Python), so keep it out of the bundle.
  '--exclude-module', 'winrt',
  path.join(repoRoot, 'core', 'atlas', 'desktop_entry.py'),
]);

import { afterEach, describe, expect, it, vi } from 'vitest';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';

const scratch: string[] = [];
afterEach(() => { for (const dir of scratch.splice(0)) rmSync(dir, { recursive: true, force: true }); });

function recoveryHarness() {
  const root = mkdtempSync(path.join(tmpdir(), 'atlas-build-recovery-'));
  scratch.push(root);
  const buildBackup = path.join(root, 'frontend', '.atlas-update-build-backup');
  const stageFile = path.join(root, 'data', 'update-stage.json');
  const scriptFile = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../scripts/atlas-update.mjs');
  const source = fs.readFileSync(scriptFile, 'utf8');
  const start = source.indexOf('function recoverBuildArtifacts() {');
  const end = source.indexOf('\nfunction debugPortFromEnv()', start);
  if (start < 0 || end < 0) throw new Error('recoverBuildArtifacts source boundary not found');
  const load = new Function('fs', 'path', 'root', 'buildBackup', 'buildBackupRenderer', 'buildBackupElectron', 'stageFile', 'stage', 'log',
    `${source.slice(start, end)}\nreturn recoverBuildArtifacts;`);
  const stage = vi.fn((phase: string, detail = {}) => {
    fs.mkdirSync(path.dirname(stageFile), { recursive: true });
    writeFileSync(stageFile, JSON.stringify({ phase, ...detail }));
  });
  return {
    root, buildBackup, stageFile, stage,
    recover: load(fs, path, root, buildBackup, path.join(buildBackup, 'dist'), path.join(buildBackup, 'dist-electron'), stageFile, stage, vi.fn()) as () => void,
  };
}

describe('atlas source updater build recovery', () => {
  it('restores the previous runnable renderer and Electron outputs after interruption', () => {
    const h = recoveryHarness();
    const frontend = path.join(h.root, 'frontend');
    const backup = h.buildBackup;
    fs.mkdirSync(path.join(frontend, 'dist'), { recursive: true });
    fs.mkdirSync(path.join(frontend, 'dist-electron', 'main'), { recursive: true });
    fs.mkdirSync(path.join(backup, 'dist'), { recursive: true });
    fs.mkdirSync(path.join(backup, 'dist-electron', 'main'), { recursive: true });
    writeFileSync(path.join(frontend, 'dist', 'index.html'), 'partial-new-renderer');
    writeFileSync(path.join(frontend, 'dist-electron', 'main', 'electron.js'), 'partial-new-main');
    writeFileSync(path.join(backup, 'dist', 'index.html'), 'old-renderer');
    writeFileSync(path.join(backup, 'dist-electron', 'main', 'electron.js'), 'old-main');
    fs.mkdirSync(path.dirname(h.stageFile), { recursive: true });
    writeFileSync(h.stageFile, JSON.stringify({ phase: 'building-frontend', priorRenderer: true, priorElectron: true }));

    h.recover();
    expect(fs.readFileSync(path.join(frontend, 'dist', 'index.html'), 'utf8')).toBe('old-renderer');
    expect(fs.readFileSync(path.join(frontend, 'dist-electron', 'main', 'electron.js'), 'utf8')).toBe('old-main');
    expect(fs.existsSync(backup)).toBe(false);
    expect(h.stage).toHaveBeenCalledWith('build-recovered', { previousPhase: 'building-frontend' });
    h.recover(); // repeated startup recovery is a no-op and never removes the runnable output
    expect(fs.readFileSync(path.join(frontend, 'dist', 'index.html'), 'utf8')).toBe('old-renderer');
  });

  it('keeps committed new outputs if cleanup was interrupted', () => {
    const h = recoveryHarness();
    const renderer = path.join(h.root, 'frontend', 'dist');
    fs.mkdirSync(renderer, { recursive: true });
    writeFileSync(path.join(renderer, 'index.html'), 'committed-new');
    fs.mkdirSync(path.join(h.buildBackup, 'dist'), { recursive: true });
    writeFileSync(path.join(h.buildBackup, 'dist', 'index.html'), 'old');
    fs.mkdirSync(path.dirname(h.stageFile), { recursive: true });
    writeFileSync(h.stageFile, JSON.stringify({ phase: 'build-committed' }));

    h.recover();
    expect(fs.readFileSync(path.join(renderer, 'index.html'), 'utf8')).toBe('committed-new');
    expect(fs.existsSync(h.buildBackup)).toBe(false);
  });

  it('preserves an old Electron output that had not moved when renderer staging failed', () => {
    const h = recoveryHarness();
    const frontend = path.join(h.root, 'frontend');
    const renderer = path.join(frontend, 'dist');
    const electronOutput = path.join(frontend, 'dist-electron');
    fs.mkdirSync(renderer, { recursive: true });
    fs.mkdirSync(path.join(electronOutput, 'main'), { recursive: true });
    fs.mkdirSync(path.join(h.buildBackup, 'dist'), { recursive: true });
    writeFileSync(path.join(renderer, 'index.html'), 'partial-new-renderer');
    writeFileSync(path.join(h.buildBackup, 'dist', 'index.html'), 'old-renderer');
    writeFileSync(path.join(electronOutput, 'main', 'electron.js'), 'old-main-never-moved');
    fs.mkdirSync(path.dirname(h.stageFile), { recursive: true });
    writeFileSync(h.stageFile, JSON.stringify({ phase: 'building-frontend', priorRenderer: true, priorElectron: true }));

    h.recover();
    expect(fs.readFileSync(path.join(renderer, 'index.html'), 'utf8')).toBe('old-renderer');
    expect(fs.readFileSync(path.join(electronOutput, 'main', 'electron.js'), 'utf8')).toBe('old-main-never-moved');
  });
});

function updaterLockHarness(root: string, pid: number, options: { live?: Set<number>; eprem?: boolean } = {}) {
  const scriptFile = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../scripts/atlas-update.mjs');
  const source = fs.readFileSync(scriptFile, 'utf8');
  const start = source.indexOf("const lockFile = path.join(root, 'data', 'update.lock');");
  const end = source.indexOf('\nif (!acquireLock())', start);
  if (start < 0 || end < 0) throw new Error('CLI lock source boundary not found');
  const load = new Function('root', 'fs', 'path', 'process', 'randomUUID', 'createHash',
    `${source.slice(start, end)}\nreturn { acquireLock, releaseLock, lockFile };`);
  const fakeProcess = {
    pid,
    kill(target: number) {
      if (options.eprem) throw Object.assign(new Error('access denied'), { code: 'EPERM' });
      if (target === pid) return;
      if (options.live?.has(target)) return;
      throw Object.assign(new Error('no such process'), { code: 'ESRCH' });
    },
  };
  return load(root, fs, path, fakeProcess, () => `token-${pid}-${Math.random()}`, createHash) as {
    acquireLock: () => boolean; releaseLock: () => void; lockFile: string;
  };
}

describe('atlas CLI updater owner lock', () => {
  it('publishes a complete token atomically, excludes a live owner, and releases only its token', () => {
    const root = mkdtempSync(path.join(tmpdir(), 'atlas-cli-lock-'));
    scratch.push(root);
    const live = new Set<number>();
    const first = updaterLockHarness(root, 4101, { live });
    const second = updaterLockHarness(root, 4102, { live });
    expect(first.acquireLock()).toBe(true);
    live.add(4101);
    const published = JSON.parse(fs.readFileSync(first.lockFile, 'utf8'));
    expect(published).toMatchObject({ pid: 4101, token: expect.any(String) });
    expect(second.acquireLock()).toBe(false);
    first.releaseLock();
    live.delete(4101);
    expect(second.acquireLock()).toBe(true);
    second.releaseLock();
  });

  it('reclaims legacy PID locks and orphaned stale claims, while EPERM remains busy', () => {
    const root = mkdtempSync(path.join(tmpdir(), 'atlas-cli-stale-'));
    scratch.push(root);
    const live = new Set<number>();
    const owner = updaterLockHarness(root, 4201, { live });
    const other = updaterLockHarness(root, 4202, { live });
    fs.mkdirSync(path.dirname(owner.lockFile), { recursive: true });
    writeFileSync(owner.lockFile, '4200'); // legacy plain-PID owner is dead
    const firstWon = owner.acquireLock();
    if (firstWon) live.add(4201);
    const secondWon = other.acquireLock();
    expect([firstWon, secondWon].filter(Boolean)).toHaveLength(1);
    const winner = firstWon ? owner : other;
    const winnerPid = firstWon ? 4201 : 4202;
    live.add(winnerPid);
    winner.releaseLock();
    live.delete(winnerPid);

    writeFileSync(owner.lockFile, '4199');
    const firstClaim = `${owner.lockFile}.recover.${createHash('sha256').update('legacy:4199').digest('hex').slice(0, 24)}`;
    const orphanClaim = JSON.stringify({ pid: 4198, token: 'abandoned-claim', recoveryFor: 'legacy:4199' });
    writeFileSync(firstClaim, orphanClaim); // prior reclaimer crashed; takeover appends a child claim
    expect(owner.acquireLock()).toBe(true);
    live.add(4201);
    expect(JSON.parse(fs.readFileSync(owner.lockFile, 'utf8'))).toMatchObject({ pid: 4201, token: expect.any(String) });
    expect(readFileSync(firstClaim, 'utf8')).toBe(orphanClaim); // claims are immutable
    expect(other.acquireLock()).toBe(false);
    owner.releaseLock();
    live.delete(4201);
    owner.releaseLock();

    writeFileSync(owner.lockFile, '4188');
    const permissionDenied = updaterLockHarness(root, 4202, { eprem: true });
    expect(permissionDenied.acquireLock()).toBe(false);
    expect(fs.readFileSync(owner.lockFile, 'utf8')).toBe('4188');
  });

  it('detects real junctions/symlinks before dependency writes', () => {
    const root = mkdtempSync(path.join(tmpdir(), 'atlas-node-modules-link-'));
    scratch.push(root);
    const shared = path.join(root, 'shared-deps');
    fs.mkdirSync(shared);
    fs.mkdirSync(path.join(root, 'frontend'), { recursive: true });
    fs.symlinkSync(shared, path.join(root, 'node_modules'), process.platform === 'win32' ? 'junction' : 'dir');
    const scriptFile = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../scripts/atlas-update.mjs');
    const source = fs.readFileSync(scriptFile, 'utf8');
    const start = source.indexOf('function findLinkedNodeModules(workspaceRoot) {');
    const end = source.indexOf('\nfunction assertDependenciesWritable', start);
    if (start < 0 || end < 0) throw new Error('node_modules link helper source not found');
    const assertStart = source.indexOf('function assertDependenciesWritable(workspaceRoot, dependencyFilesChanged, electronBinaryExists) {', end);
    const assertEnd = source.indexOf('\n// Pop an auto-stash', assertStart);
    const helpers = source.slice(start, assertEnd);
    const load = new Function('fs', 'path', `${helpers}\nreturn assertDependenciesWritable;`);
    const assertWritable = load(fs, path) as (workspaceRoot: string, changed: boolean, electronExists: boolean) => string[];
    expect(assertWritable(root, false, true)).toContain('node_modules');
    expect(() => assertWritable(root, true, true)).toThrow(/共享 node_modules/);
    expect(() => assertWritable(root, false, false)).toThrow(/共享 node_modules/);
  });
});

describe('atlas updater wait and dependency-write safety', () => {
  it('aborts on wait timeout and treats only ESRCH as a confirmed exit', async () => {
    const scriptFile = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../scripts/atlas-update.mjs');
    const source = fs.readFileSync(scriptFile, 'utf8');
    const start = source.indexOf('async function waitForExit(pid, timeoutMs = 60_000) {');
    const end = source.indexOf('\nfunction changedFiles', start);
    if (start < 0 || end < 0) throw new Error('waitForExit source boundary not found');
    const load = new Function('process', `${source.slice(start, end)}\nreturn waitForExit;`);
    const waitForExit = load({ kill: () => undefined }) as (pid: number, timeout: number) => Promise<void>;
    await expect(waitForExit(123, 1)).rejects.toThrow(/等待进程 123 超时/);
    const gone = load({ kill: () => { throw Object.assign(new Error('gone'), { code: 'ESRCH' }); } }) as (pid: number, timeout: number) => Promise<void>;
    await expect(gone(123, 10)).resolves.toBeUndefined();
    const denied = load({ kill: () => { throw Object.assign(new Error('denied'), { code: 'EPERM' }); } }) as (pid: number, timeout: number) => Promise<void>;
    await expect(denied(123, 10)).rejects.toThrow(/无法确认进程 123 已退出/);
  });

  it('uses Vite runner for dependency-stable rebuilds and routes failures through artifact recovery', () => {
    const scriptFile = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../scripts/atlas-update.mjs');
    const source = fs.readFileSync(scriptFile, 'utf8');
    expect(source).toContain("buildArgs.push('--', '--configLoader', 'runner')");
    expect(source).toContain('if (!dependencyFilesChanged) buildArgs.push');
    const catchAt = source.indexOf("stage('building-frontend'");
    const nextCatch = source.indexOf('} catch (error) {', catchAt);
    expect(source.slice(nextCatch, nextCatch + 120)).toContain('recoverBuildArtifacts();');
    const waitAt = source.indexOf('if (waitPid) { await waitForExit(waitPid); safeToRelaunch = true; }');
    const recoveryAt = source.indexOf('recoverBuildArtifacts();', waitAt);
    expect(waitAt).toBeGreaterThan(-1);
    expect(recoveryAt).toBeGreaterThan(waitAt);
    expect(source).toContain('let safeToRelaunch = !waitPid;');
  });
});

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  DataRootSwitchError,
  createNodeDataRootDeps,
  dataRootPreferenceDocument,
  migrationMarkerPath,
  runtimeDirFor,
  switchDataRoot,
  verifyMigrationMarkers,
  type DataRootSwitchDeps,
} from './dataRootSwitch.js';

const SCRATCH = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../.tmp');
const APP_ROOT = path.resolve('/atlas-data-root-test');
const OLD_ROOT = path.join(APP_ROOT, 'old');
const TARGET_ROOT = path.join(APP_ROOT, 'new');
const PREFERENCE = path.join(OLD_ROOT, 'userData', 'atlas-data-root.json');

interface Harness {
  calls: string[];
  deps: DataRootSwitchDeps;
  writes: Array<{ preferencePath: string; contents: string }>;
}

/**
 * 默认：旧根与目标都带「已验证」标记；旧后端 PID 为 777 且能被停掉。
 * 每个副作用都记录进 `calls`，用来断言切换顺序（先停后端，后改 env）。
 */
function harness(overrides: {
  markers?: Map<string, Record<string, unknown>>;
  pid?: number | null;
  terminateResult?: boolean;
} = {}): Harness {
  const calls: string[] = [];
  const writes: Harness['writes'] = [];
  const markers = overrides.markers ?? new Map([
    [migrationMarkerPath(TARGET_ROOT), { verified: true, target_root: TARGET_ROOT }],
    [migrationMarkerPath(OLD_ROOT), { verified: true, source_root: TARGET_ROOT }],
  ]);
  const deps: DataRootSwitchDeps = {
    isAbsolute: (target) => path.isAbsolute(target),
    resolve: (target) => path.resolve(target),
    exists: (target) => target === TARGET_ROOT || target === OLD_ROOT,
    currentRoot: () => OLD_ROOT,
    readMarker: (markerPath) => markers.get(markerPath) ?? null,
    preferencePath: () => PREFERENCE,
    writePreference: (preferencePath, contents) => {
      calls.push(`write-preference:${preferencePath}`);
      writes.push({ preferencePath, contents });
    },
    readRunningPid: async (runtimeDir) => {
      calls.push(`read-pid:${runtimeDir}`);
      return overrides.pid === undefined ? 777 : overrides.pid;
    },
    stopManaged: async (reason) => { calls.push(`stop-managed:${reason}`); },
    terminatePid: async (pid, reason) => {
      calls.push(`terminate:${pid}:${reason}`);
      return overrides.terminateResult ?? true;
    },
    setDataRoot: (target) => { calls.push(`set-data-root:${target}`); },
    relaunch: () => { calls.push('relaunch'); },
    now: () => new Date('2026-11-24T08:00:00.000Z'),
  };
  return { calls, deps, writes };
}

describe('data-root switch ordering (audit 4.3)', () => {
  it('reads the OLD pid, stops both backends, then switches env and relaunches', async () => {
    const { calls, deps, writes } = harness();
    const result = await switchDataRoot(TARGET_ROOT, deps);

    expect(result).toEqual({ restarting: true, target: TARGET_ROOT, previousRoot: OLD_ROOT, stoppedPid: 777 });
    expect(calls).toEqual([
      `read-pid:${runtimeDirFor(OLD_ROOT)}`,
      'stop-managed:data_root_switch',
      'terminate:777:data_root_switch',
      `write-preference:${PREFERENCE}`,
      `set-data-root:${TARGET_ROOT}`,
      'relaunch',
    ]);
    // 关键不变量：PID 必须按旧根读，且读取早于 ATLAS_DATA_DIR 变更。
    expect(calls.indexOf(`read-pid:${runtimeDirFor(OLD_ROOT)}`)).toBeLessThan(calls.indexOf(`set-data-root:${TARGET_ROOT}`));
    expect(JSON.parse(writes[0].contents)).toEqual({
      current_root: TARGET_ROOT, previous_root: OLD_ROOT, updated_at: '2026-11-24T08:00:00.000Z',
    });
  });

  it('aborts the switch when the old backend cannot be stopped', async () => {
    const { calls, deps, writes } = harness({ terminateResult: false });
    const error = await switchDataRoot(TARGET_ROOT, deps).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(DataRootSwitchError);
    expect(error).toMatchObject({ code: 'backend_stop_failed' });
    // 不写偏好、不改 env、不重启：旧后端还占着端口时重启只会撞车。
    expect(calls).toEqual([
      `read-pid:${runtimeDirFor(OLD_ROOT)}`,
      'stop-managed:data_root_switch',
      'terminate:777:data_root_switch',
    ]);
    expect(writes).toHaveLength(0);
  });

  it('skips the external kill when the old root has no running backend', async () => {
    const { calls, deps } = harness({ pid: null });
    await switchDataRoot(TARGET_ROOT, deps);
    expect(calls).not.toContainEqual(expect.stringContaining('terminate:'));
    expect(calls).toContain(`set-data-root:${TARGET_ROOT}`);
  });
});

describe('data-root switch validation', () => {
  it('rejects relative, missing and already-current targets before any side effect', async () => {
    const relative = harness();
    await expect(switchDataRoot('relative/path', relative.deps)).rejects.toMatchObject({ code: 'invalid_target' });
    const missing = harness();
    await expect(switchDataRoot(path.join(APP_ROOT, 'absent'), missing.deps)).rejects.toMatchObject({ code: 'missing_target' });
    const same = harness();
    await expect(switchDataRoot(OLD_ROOT, same.deps)).rejects.toMatchObject({ code: 'same_root' });
    for (const run of [relative, missing, same]) expect(run.calls).toHaveLength(0);
  });

  it('accepts a verified migration target and a valid rollback, rejecting everything else', () => {
    const readMarker = (markers: Array<[string, Record<string, unknown>]>) => {
      const map = new Map(markers);
      return (markerPath: string) => map.get(markerPath) ?? null;
    };
    expect(verifyMigrationMarkers({
      target: TARGET_ROOT, oldRoot: OLD_ROOT,
      readMarker: readMarker([[migrationMarkerPath(TARGET_ROOT), { verified: true, target_root: TARGET_ROOT }]]),
    })).toEqual({ verifiedTarget: true, validRollback: false, ok: true });
    expect(verifyMigrationMarkers({
      target: TARGET_ROOT, oldRoot: OLD_ROOT,
      readMarker: readMarker([[migrationMarkerPath(OLD_ROOT), { verified: true, source_root: TARGET_ROOT }]]),
    })).toEqual({ verifiedTarget: false, validRollback: true, ok: true });
    expect(verifyMigrationMarkers({
      target: TARGET_ROOT, oldRoot: OLD_ROOT,
      readMarker: readMarker([[migrationMarkerPath(TARGET_ROOT), { verified: true, target_root: OLD_ROOT }]]),
    }).ok).toBe(false);
    expect(verifyMigrationMarkers({
      target: TARGET_ROOT, oldRoot: OLD_ROOT,
      readMarker: readMarker([[migrationMarkerPath(TARGET_ROOT), { verified: false, target_root: TARGET_ROOT }]]),
    }).ok).toBe(false);
  });

  it('refuses a target without a verified migration marker', async () => {
    const { calls, deps } = harness({ markers: new Map() });
    await expect(switchDataRoot(TARGET_ROOT, deps)).rejects.toMatchObject({ code: 'unverified_target' });
    expect(calls).toHaveLength(0);
  });
});

describe('node data-root deps', () => {
  let scratch: string | null = null;

  afterEach(() => {
    if (scratch !== null) fs.rmSync(scratch, { recursive: true, force: true });
    scratch = null;
    vi.restoreAllMocks();
  });

  it('writes the preference atomically and only then applies the new root', async () => {
    fs.mkdirSync(SCRATCH, { recursive: true });
    scratch = fs.mkdtempSync(path.join(SCRATCH, 'data-root-'));
    const oldRoot = path.join(scratch, 'old');
    const target = path.join(scratch, 'new');
    fs.mkdirSync(path.join(target, 'data'), { recursive: true });
    fs.writeFileSync(migrationMarkerPath(target), JSON.stringify({ verified: true, target_root: target }), 'utf8');
    const preferencePath = path.join(oldRoot, 'userData', 'atlas-data-root.json');
    const calls: string[] = [];
    let appliedRoot = oldRoot;
    const deps = createNodeDataRootDeps({
      currentRoot: () => oldRoot,
      preferencePath: () => preferencePath,
      setDataRoot: (next) => { appliedRoot = next; calls.push(`set:${next}`); },
      relaunch: () => { calls.push('relaunch'); },
      backend: {
        readRunningPid: async (runtimeDir) => { calls.push(`pid:${runtimeDir}`); return null; },
        stopManaged: async (reason) => { calls.push(`stop:${reason}`); },
        terminatePid: async (pid) => { calls.push(`kill:${pid}`); return true; },
      },
      now: () => new Date('2026-11-24T08:00:00.000Z'),
    });

    await expect(switchDataRoot(target, deps)).resolves.toMatchObject({ target, stoppedPid: null });
    const saved = JSON.parse(fs.readFileSync(preferencePath, 'utf8')) as Record<string, unknown>;
    expect(saved).toEqual({
      current_root: target, previous_root: oldRoot, updated_at: '2026-11-24T08:00:00.000Z',
    });
    expect(fs.existsSync(`${preferencePath}.tmp`)).toBe(false);
    expect(appliedRoot).toBe(target);
    expect(calls).toEqual([
      `pid:${runtimeDirFor(oldRoot)}`, 'stop:data_root_switch', `set:${target}`, 'relaunch',
    ]);
  });

  it('keeps the previous root and reports a stop failure instead of relaunching', async () => {
    fs.mkdirSync(SCRATCH, { recursive: true });
    scratch = fs.mkdtempSync(path.join(SCRATCH, 'data-root-'));
    const oldRoot = path.join(scratch, 'old');
    const target = path.join(scratch, 'new');
    fs.mkdirSync(path.join(target, 'data'), { recursive: true });
    fs.writeFileSync(migrationMarkerPath(target), JSON.stringify({ verified: true, target_root: target }), 'utf8');
    const preferencePath = path.join(oldRoot, 'userData', 'atlas-data-root.json');
    const relaunch = vi.fn();
    const deps = createNodeDataRootDeps({
      currentRoot: () => oldRoot,
      preferencePath: () => preferencePath,
      setDataRoot: vi.fn(),
      relaunch,
      backend: {
        readRunningPid: async () => 4242,
        stopManaged: async () => undefined,
        terminatePid: async () => false,
      },
    });

    await expect(switchDataRoot(target, deps)).rejects.toMatchObject({ code: 'backend_stop_failed' });
    expect(relaunch).not.toHaveBeenCalled();
    expect(fs.existsSync(preferencePath)).toBe(false);
  });

  it('formats the preference document exactly as the boot reader expects', () => {
    expect(dataRootPreferenceDocument({
      target: TARGET_ROOT, previousRoot: OLD_ROOT, now: new Date('2026-11-24T08:00:00.000Z'),
    })).toBe(`{\n  "current_root": ${JSON.stringify(TARGET_ROOT)},\n  "previous_root": ${JSON.stringify(OLD_ROOT)},\n  "updated_at": "2026-11-24T08:00:00.000Z"\n}\n`);
  });
});
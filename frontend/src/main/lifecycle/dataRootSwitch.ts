import fs from 'node:fs';
import path from 'node:path';
import {
  readRunningBackendPidAsync,
  stopManagedBackend,
  terminateBackendPid,
} from '../backendProcess.js';

/**
 * 数据目录切换编排（`data-root:switch`）。
 *
 * 两个根因在这里收敛：
 * 1. **漏杀旧后端**：旧实现先写偏好、后读 `backend.pid`。`runtimeDir()` 由
 *    `ATLAS_DATA_DIR` 推导，环境变量一旦改了，读到的就是新根，旧 Python 进程成了
 *    占着端口的孤儿。现在先按「旧根」查 PID、停掉自管进程与外部 PID，确认真的停了，
 *    才写偏好、改环境变量、重启。
 * 2. **主进程被同步 PowerShell 冻结**：PID 校验一律走异步 `execFile`
 *    （backendProcess `readRunningBackendPidAsync` / `terminateBackendPid`），
 *    切换期间窗口不再卡死。
 *
 * 本模块不 import electron：所有副作用（写偏好、改 env、relaunch）通过
 * {@link DataRootSwitchDeps} 注入，故可直接单测调用顺序与失败语义。
 */

/** 迁移标记文件相对数据根的固定位置（与迁移脚本一致）。 */
export const MIGRATION_MARKER_RELATIVE = path.join('data', '.atlas-data-migration.json');

export type DataRootSwitchCode =
  | 'invalid_target'
  | 'missing_target'
  | 'same_root'
  | 'unverified_target'
  | 'backend_stop_failed';

export class DataRootSwitchError extends Error {
  readonly code: DataRootSwitchCode;

  constructor(code: DataRootSwitchCode, message: string) {
    super(message);
    this.name = 'DataRootSwitchError';
    this.code = code;
  }
}

export function migrationMarkerPath(root: string): string {
  return path.join(root, MIGRATION_MARKER_RELATIVE);
}

/** 旧根下的运行时目录（`backend.pid` 在这里）；切换前必须按它读 PID。 */
export function runtimeDirFor(root: string): string {
  return path.join(root, 'data', 'runtime');
}

export interface MigrationMarker {
  verified?: unknown;
  target_root?: unknown;
  source_root?: unknown;
}

export interface MigrationVerification {
  /** 目标根自带「已验证迁移」标记，且标记的 target_root 指向它自己。 */
  verifiedTarget: boolean;
  /** 目标根是当前根这次迁移的原始目录（回滚场景）。 */
  validRollback: boolean;
  ok: boolean;
}

/**
 * 校验迁移标记：只接受「目标自带 verified 且 target_root 指向自己」或
 * 「当前根的 verified 标记 source_root 指向目标」两种情形，其余一律拒绝。
 */
export function verifyMigrationMarkers(options: {
  target: string;
  oldRoot: string;
  readMarker: (markerPath: string) => Record<string, unknown> | null;
}): MigrationVerification {
  const targetMarker = options.readMarker(migrationMarkerPath(options.target)) as MigrationMarker | null;
  const verifiedTarget = targetMarker?.verified === true
    && typeof targetMarker.target_root === 'string'
    && path.resolve(targetMarker.target_root) === options.target;

  const oldMarker = options.readMarker(migrationMarkerPath(options.oldRoot)) as MigrationMarker | null;
  const validRollback = oldMarker?.verified === true
    && typeof oldMarker.source_root === 'string'
    && path.resolve(oldMarker.source_root) === options.target;

  return { verifiedTarget, validRollback, ok: verifiedTarget || validRollback };
}

/** 写入 userData 的偏好内容（保持既有字段名，重启后 `applySavedDataRoot` 直接读）。 */
export function dataRootPreferenceDocument(options: {
  target: string;
  previousRoot: string;
  now: Date;
}): string {
  return `${JSON.stringify(
    { current_root: options.target, previous_root: options.previousRoot, updated_at: options.now.toISOString() },
    null,
    2,
  )}\n`;
}

export interface DataRootSwitchDeps {
  isAbsolute(target: string): boolean;
  resolve(target: string): string;
  exists(target: string): boolean;
  /** 当前生效的数据根（`process.env.ATLAS_DATA_DIR ?? ...`）。 */
  currentRoot(): string;
  /** 读取 JSON 标记；不存在/不可解析返回 null（回滚场景允许缺失）。 */
  readMarker(markerPath: string): Record<string, unknown> | null;
  preferencePath(): string;
  /** 原子写入偏好（临时文件 + rename 由实现方保证）。 */
  writePreference(preferencePath: string, contents: string): void;
  /** 异步读取「指定运行时目录」里 backend.pid 指向的、确认为 Atlas 后端的进程。 */
  readRunningPid(runtimeDir: string): Promise<number | null>;
  /** 停掉本进程 spawn 的自管后端。 */
  stopManaged(reason: string): Promise<void>;
  /** 停掉外部/上个实例留下的后端；返回是否确认已退出。 */
  terminatePid(pid: number, reason: string): Promise<boolean>;
  /** 切换环境变量（`process.env.ATLAS_DATA_DIR = target`）。 */
  setDataRoot(target: string): void;
  /** 重启应用（`app.relaunch()` + `app.exit(0)`）。 */
  relaunch(): void;
  now?(): Date;
}

export interface DataRootSwitchResult {
  restarting: true;
  target: string;
  previousRoot: string;
  /** 切换前被要求停止的旧后端 PID（没有则为 null）。 */
  stoppedPid: number | null;
}

/**
 * 执行一次数据目录切换。顺序即安全契约：
 * 校验 → 读旧 PID（仍在旧根）→ 停自管后端 → 停外部 PID → 写偏好 → 改 env → 重启。
 * 任一步失败都抛 {@link DataRootSwitchError}，且绝不进入后续副作用。
 */
export async function switchDataRoot(rawTarget: unknown, deps: DataRootSwitchDeps): Promise<DataRootSwitchResult> {
  if (typeof rawTarget !== 'string' || !deps.isAbsolute(rawTarget)) {
    throw new DataRootSwitchError('invalid_target', '数据目录必须是绝对路径。');
  }
  const target = deps.resolve(rawTarget);
  if (!deps.exists(target)) throw new DataRootSwitchError('missing_target', '目标数据目录不存在。');

  const previousRoot = deps.currentRoot();
  if (target === previousRoot) throw new DataRootSwitchError('same_root', '目标目录已经是当前数据目录。');

  if (!verifyMigrationMarkers({ target, oldRoot: previousRoot, readMarker: deps.readMarker }).ok) {
    throw new DataRootSwitchError('unverified_target', '目标目录没有已验证的迁移副本，也不是当前迁移的原始目录。');
  }

  // 读 PID 必须发生在 `setDataRoot` 之前：runtimeDir() 由 ATLAS_DATA_DIR 推导，
  // 先改环境变量就会去新根找一个不存在的 pid 文件，把旧后端留在端口上。
  const oldPid = await deps.readRunningPid(runtimeDirFor(previousRoot));
  await deps.stopManaged('data_root_switch');
  if (oldPid !== null) {
    const stopped = await deps.terminatePid(oldPid, 'data_root_switch');
    // 旧后端还活着就重启，等于在新目录上撞旧端口：宁可不切，也不能装作成功。
    if (!stopped) {
      throw new DataRootSwitchError('backend_stop_failed', `旧后端 (PID ${oldPid}) 未能停止，已取消切换数据目录。`);
    }
  }

  const now = deps.now?.() ?? new Date();
  deps.writePreference(deps.preferencePath(), dataRootPreferenceDocument({ target, previousRoot, now }));
  deps.setDataRoot(target);
  deps.relaunch();
  return { restarting: true, target, previousRoot, stoppedPid: oldPid };
}

export interface NodeDataRootDepsBackend {
  readRunningPid(runtimeDir: string): Promise<number | null>;
  stopManaged(reason: string): Promise<void>;
  terminatePid(pid: number, reason: string): Promise<boolean>;
}

export interface NodeDataRootDepsOptions {
  currentRoot(): string;
  preferencePath(): string;
  setDataRoot(target: string): void;
  relaunch(): void;
  /** 默认使用 backendProcess 的异步 PID 实现（注入以便单测替换）。 */
  backend?: NodeDataRootDepsBackend;
  now?(): Date;
}

/** 生产实现：真实文件系统 + backendProcess 异步 PID；electron.ts 接入只需 4 个回调。 */
export function createNodeDataRootDeps(options: NodeDataRootDepsOptions): DataRootSwitchDeps {
  const backend: NodeDataRootDepsBackend = options.backend ?? {
    readRunningPid: (runtimeDir) => readRunningBackendPidAsync(runtimeDir),
    stopManaged: (reason) => stopManagedBackend(reason),
    terminatePid: (pid, reason) => terminateBackendPid(pid, reason),
  };
  return {
    isAbsolute: (target) => path.isAbsolute(target),
    resolve: (target) => path.resolve(target),
    exists: (target) => fs.existsSync(target),
    currentRoot: options.currentRoot,
    readMarker: (markerPath) => {
      try {
        const parsed: unknown = JSON.parse(fs.readFileSync(markerPath, 'utf8'));
        return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed as Record<string, unknown> : null;
      } catch {
        return null;
      }
    },
    preferencePath: options.preferencePath,
    writePreference: (preferencePath, contents) => {
      fs.mkdirSync(path.dirname(preferencePath), { recursive: true });
      const temporary = `${preferencePath}.tmp`;
      fs.writeFileSync(temporary, contents, 'utf8');
      fs.renameSync(temporary, preferencePath);
    },
    readRunningPid: backend.readRunningPid,
    stopManaged: backend.stopManaged,
    terminatePid: backend.terminatePid,
    setDataRoot: options.setDataRoot,
    relaunch: options.relaunch,
    ...(options.now ? { now: options.now } : {}),
  };
}
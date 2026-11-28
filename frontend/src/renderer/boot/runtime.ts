import { t } from '../services/i18n';
/**
 * Renderer boot runtime.
 *
 * Consumes a parsed boot manifest, verifies that every referenced resource is
 * a local build asset, resolves entries against a statically bundled module
 * table and assembles them in phase order (bootstrap → application, then
 * dependency order inside each phase). No manifest URL is fetched or imported:
 * the table is the only executable surface, so a hostile or corrupt manifest
 * can at worst produce a recoverable diagnostic.
 */

import {
  BootManifestError,
  parseBootManifest,
  planBootPhases,
  type BootErrorCode,
  type BootManifest,
  type BootModule,
  type BootPhase,
} from './manifest';

export interface BootErrorInfo {
  code: BootErrorCode;
  message: string;
  path: string;
  hint?: string;
  recoverable: true;
}

export class BootRuntimeError extends Error {
  readonly name = 'BootRuntimeError';
  readonly recoverable = true;

  constructor(
    readonly code: BootErrorCode,
    readonly path: string,
    message: string,
    readonly hint?: string,
    readonly cause?: unknown,
  ) {
    super(message);
  }

  toJSON(): BootErrorInfo {
    return { code: this.code, path: this.path, message: this.message, hint: this.hint, recoverable: true };
  }
}

export interface BootModuleContext {
  manifest: BootManifest;
  phase: BootPhase;
  entry: BootModule;
  window: Window;
  document: Document;
  /** Idempotent mount callback; the product root module calls this once. */
  mount: () => void;
}

export interface LocalBootModule {
  id: string;
  description: string;
  init: (context: BootModuleContext) => void | Promise<void>;
}

export type LocalBootModuleTable = Readonly<Record<string, LocalBootModule>>;

export interface BootModuleRecord {
  id: string;
  status: 'ok' | 'error';
  durationMs: number;
  error?: BootErrorInfo;
}

export interface BootPhaseRecord {
  phase: BootPhase;
  modules: BootModuleRecord[];
}

export interface BootRunSummary {
  mode: 'manifest';
  rev: string | null;
  release: BootManifest['release'] | null;
  startedAt: string;
  endedAt: string;
  durationMs: number;
  phases: BootPhaseRecord[];
  mounted: boolean;
  error: BootErrorInfo | null;
}

export interface BootRunOptions {
  modules: LocalBootModuleTable;
  mount: () => void;
  window: Window;
  document: Document;
  /** Product entry requires the root module; unit tests may opt out. */
  requireMount?: boolean;
  mountModuleId?: string;
  now?: () => number;
}

export interface BootRunResult {
  ok: boolean;
  mounted: boolean;
  summary: BootRunSummary;
  error?: BootErrorInfo;
}

export const BOOT_SUMMARY_GLOBAL = '__atlasBootSummary';
export const BOOT_BUILD_INFO_GLOBAL = '__atlasBuildInfo';
export const DEFAULT_MOUNT_MODULE_ID = 'atlas.app.root';

function toErrorInfo(error: unknown, path = '$'): BootErrorInfo {
  if (error instanceof BootManifestError || error instanceof BootRuntimeError) return error.toJSON();
  const message = error instanceof Error ? error.message : String(error);
  return { code: 'MODULE_INIT_FAILED', path, message, recoverable: true };
}

function isDocumentLike(value: unknown): value is Document {
  return typeof value === 'object' && value !== null && 'documentElement' in value;
}

function setRootState(document: Document, state: string, rev?: string | null): void {
  const root = document.documentElement;
  if (!root) return;
  root.dataset.atlasBoot = state;
  if (rev !== undefined) {
    if (rev === null) delete root.dataset.atlasBootRev;
    else root.dataset.atlasBootRev = rev;
  }
}

function publishSummary(window: Window, summary: BootRunSummary): void {
  (window as unknown as Record<string, unknown>)[BOOT_SUMMARY_GLOBAL] = summary;
}

function validateLocalAssets(manifest: BootManifest): void {
  if (!manifest.assets) return;
  const assets = new Set(manifest.assets);
  for (const [batchIndex, batch] of manifest.batches.entries()) {
    if (!assets.has(batch.url)) {
      throw new BootRuntimeError(
        'MISSING_LOCAL_ASSET',
        `$.batches[${batchIndex}].url`,
        t(`批次 ${batch.phase} 引用的本地资源不在构建清单中：${batch.url}`),
        t("重新构建渲染层，或回退到无清单的兼容启动。"),
      );
    }
  }
  for (const [moduleIndex, module] of manifest.modules.entries()) {
    if (!assets.has(module.url)) {
      throw new BootRuntimeError(
        'MISSING_LOCAL_ASSET',
        `$.entries[${moduleIndex}].url`,
        t(`条目 ${module.id} 引用的本地资源不在构建清单中：${module.url}`),
        t("重新构建渲染层，或回退到无清单的兼容启动。"),
      );
    }
  }
}

/**
 * Executes the trusted manifest. Errors never escape: they are normalized to
 * `BootErrorInfo` and published with the boot summary so the entry can show a
 * recoverable diagnostic without affecting the legacy startup path.
 */
export async function runBootManifest(raw: unknown, options: BootRunOptions): Promise<BootRunResult> {
  const now = options.now ?? (() => (typeof performance === 'undefined' ? Date.now() : performance.now()));
  const document = options.document;
  const window = options.window;
  const startedAtMs = now();
  let mounted = false;
  const mount = (): void => {
    if (mounted) return;
    mounted = true;
    options.mount();
  };

  const summary: BootRunSummary = {
    mode: 'manifest',
    rev: null,
    release: null,
    startedAt: new Date().toISOString(),
    endedAt: '',
    durationMs: 0,
    phases: [],
    mounted: false,
    error: null,
  };
  setRootState(document, 'starting');

  const finish = (error?: BootErrorInfo): BootRunResult => {
    const endedAtMs = now();
    summary.endedAt = new Date().toISOString();
    summary.durationMs = Math.max(0, endedAtMs - startedAtMs);
    summary.mounted = mounted;
    summary.error = error ?? null;
    setRootState(document, error ? 'failed' : 'ready', summary.rev);
    const rootElement = document.documentElement;
    if (error) {
      if (rootElement) rootElement.dataset.atlasBootError = error.code;
    } else if (rootElement) {
      delete rootElement.dataset.atlasBootError;
    }
    publishSummary(window, summary);
    return { ok: !error, mounted, summary, ...(error ? { error } : {}) };
  };

  try {
    const manifest = parseBootManifest(raw);
    summary.rev = manifest.rev;
    summary.release = manifest.release ?? null;
    setRootState(document, 'starting', manifest.rev);
    validateLocalAssets(manifest);
    const plans = planBootPhases(manifest);

    const mountModuleId = options.mountModuleId ?? DEFAULT_MOUNT_MODULE_ID;
    const requireMount = options.requireMount !== false;
    if (requireMount) {
      const planned = plans.some((plan) => plan.modules.some((module) => module.id === mountModuleId));
      if (!planned) {
        throw new BootRuntimeError(
          'MISSING_ROOT_MODULE',
          '$.batches',
          t(`启动清单没有安排根装配模块 ${mountModuleId}，无法挂载应用。`),
          t("清单必须包含 atlas.app.root 且位于 application 批次。"),
        );
      }
    }

    for (const plan of plans) {
      const phaseRecord: BootPhaseRecord = { phase: plan.phase, modules: [] };
      summary.phases.push(phaseRecord);
      for (const entry of plan.modules) {
        const moduleStarted = now();
        const module = options.modules[entry.id];
        if (!module) {
          const failure = new BootRuntimeError(
            'MISSING_LOCAL_MODULE',
            `$.entries[id=${entry.id}]`,
            `启动清单引用了未随 Atlas 构建打包的模块：${entry.id}`,
            '只装配本地已打包模块；请重新构建或回退到兼容启动。',
          );
          const record: BootModuleRecord = {
            id: entry.id,
            status: 'error',
            durationMs: Math.max(0, now() - moduleStarted),
            error: failure.toJSON(),
          };
          phaseRecord.modules.push(record);
          throw failure;
        }
        try {
          await module.init({ manifest, phase: plan.phase, entry, window, document, mount });
          phaseRecord.modules.push({
            id: entry.id,
            status: 'ok',
            durationMs: Math.max(0, now() - moduleStarted),
          });
        } catch (error) {
          const failure = error instanceof BootRuntimeError
            ? error
            : new BootRuntimeError(
              'MODULE_INIT_FAILED',
              `$.entries[id=${entry.id}]`,
              `模块 ${entry.id} 初始化失败：${error instanceof Error ? error.message : String(error)}`,
              '可以重新加载，或以兼容模式跳过清单阶段。',
              error,
            );
          phaseRecord.modules.push({
            id: entry.id,
            status: 'error',
            durationMs: Math.max(0, now() - moduleStarted),
            error: failure.toJSON(),
          });
          throw failure;
        }
      }
    }

    if (requireMount && !mounted) {
      throw new BootRuntimeError(
        'MOUNT_NOT_REACHED',
        '$.batches',
        t("启动清单执行完毕但根装配模块没有挂载应用。"),
        t("检查 atlas.app.root 是否持有挂载回调。"),
      );
    }
    return finish();
  } catch (error) {
    return finish(toErrorInfo(error));
  }
}

export function isBootDocument(value: unknown): value is Document {
  return isDocumentLike(value);
}
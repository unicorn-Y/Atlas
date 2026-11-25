/**
 * Public barrel and the packer -> guard -> runtime orchestration for the
 * renderer's WebWorker preview service.
 *
 * {@link createWebWorkerRunner} is the only entry point most callers need:
 * it packs a base snapshot and overlays, generates the trusted worker source,
 * creates and validates its object URL, verifies the packed manifest (including
 * every file body), and only then constructs the runtime. Disposing the runner
 * tears down the worker and releases the URL exactly once.
 */
import type {
  PackLimits,
  PackResult,
  PackWarning,
  PackedFile,
  PackedManifest,
  PreviewSourcePolicy,
  VfsBaseSnapshot,
  VfsOverlayLayer,
  WorkerFactory,
  WorkerProgressMessage,
  WorkerRunOptions,
  WorkerRunResult,
  WorkerRuntime,
  WorkerRuntimeState,
} from './types';
import { PreviewGuardError } from './errors';
import { packVfsSnapshot } from './vfsPacker';
import { validatePreviewSource } from './previewGuard';
import { buildPackedWorkerSource, createWorkerObjectUrl } from './workerSource';
import { createWorkerRuntime } from './workerRuntime';

export { describeError, PreviewGuardError, VfsPackError, WorkerRuntimeError } from './errors';
export {
  DEFAULT_PACK_LIMITS,
  MAX_VFS_PATH_LENGTH,
  PACK_ALGORITHM,
  PACK_FORMAT,
  PACK_VERSION,
  canonicalManifestBody,
  compareVfsPaths,
  inspectVfsPath,
  packVfsSnapshot,
  resolvePackLimits,
} from './vfsPacker';
export {
  DEFAULT_PREVIEW_POLICY,
  assertPreviewSource,
  resolvePreviewPolicy,
  validatePackedManifest,
  validatePreviewSource,
  validatePreviewUrl,
} from './previewGuard';
export type { PreviewUrlInput } from './previewGuard';
export {
  DEFAULT_RUN_TIMEOUT_MS,
  DEFAULT_WORKER_FACTORY,
  createBrowserWorkerFactory,
  createWorkerRuntime,
  parseWorkerOutboundMessage,
} from './workerRuntime';
export type { BrowserWorkerFactoryOptions } from './workerRuntime';
export { buildPackedWorkerSource, createWorkerObjectUrl } from './workerSource';
export { bytesToBase64, bytesToHex, isHexDigest, sha256Hex, stringifyJson } from './codec';
export type * from './types';

/** Construction inputs for {@link createWebWorkerRunner}. */
export interface WebWorkerRunnerOptions {
  /** Read-only base snapshot to pack. */
  readonly base: VfsBaseSnapshot;
  /** Ordered overlays applied after the base. */
  readonly overlays?: readonly VfsOverlayLayer[];
  /** Packer limits; defaults to {@link DEFAULT_PACK_LIMITS}. */
  readonly limits?: PackLimits;
  /** Source policy used by both the manifest guard and the runtime. */
  readonly policy?: PreviewSourcePolicy;
  /** Default per-run timeout. */
  readonly timeoutMs?: number;
  /** Injectable worker factory; defaults to the browser `Worker` adapter. */
  readonly factory?: WorkerFactory;
  /** Called for every accepted progress frame. */
  readonly onProgress?: (progress: WorkerProgressMessage) => void;
  /** Object-URL creation injection point (tests, non-DOM hosts). */
  readonly createObjectUrl?: (blob: Blob) => string;
  /** Object-URL revocation injection point. */
  readonly revokeObjectUrl?: (url: string) => void;
}

/** Fully prepared runner; the pack is immutable and already verified. */
export interface WebWorkerRunner {
  readonly manifest: PackedManifest;
  readonly files: readonly PackedFile[];
  readonly digest: string;
  readonly bytes: number;
  readonly warnings: readonly PackWarning[];
  readonly sourceUrl: string;
  readonly state: WorkerRuntimeState;
  run(payload: unknown, options?: WorkerRunOptions): Promise<WorkerRunResult>;
  cancel(): boolean;
  dispose(): void;
}

/**
 * Pack, guard, and start a preview worker.
 * @param options - Snapshot, overlays, limits, policy, and injection points.
 * @returns A runner whose worker is already created and validated.
 * @throws {@link VfsPackError} when packing fails, and
 * {@link PreviewGuardError} when the source or manifest fails verification.
 */
export async function createWebWorkerRunner(options: WebWorkerRunnerOptions): Promise<WebWorkerRunner> {
  const pack: PackResult = await packVfsSnapshot(options.base, options.overlays ?? [], {
    ...options.limits === undefined ? {} : { limits: options.limits },
  });
  const source = buildPackedWorkerSource(pack);
  const objectUrl = createWorkerObjectUrl(source, {
    ...options.createObjectUrl === undefined ? {} : { createObjectUrl: options.createObjectUrl },
    ...options.revokeObjectUrl === undefined ? {} : { revokeObjectUrl: options.revokeObjectUrl },
  });

  // Verify the URL against the policy and re-hash every packed body against the
  // manifest. A URL is only reachable by a worker after both checks pass.
  const guard = await validatePreviewSource({
    url: objectUrl.url,
    manifest: pack.manifest,
    files: new Map(pack.files.map((file) => [file.path, file.bytes] as const)),
    ...options.policy === undefined ? {} : { policy: options.policy },
    ...options.limits === undefined ? {} : { limits: options.limits },
  });
  if (!guard.ok) {
    objectUrl.revoke();
    throw new PreviewGuardError(guard.code, guard.message);
  }

  let runtime: WorkerRuntime;
  try {
    runtime = createWorkerRuntime({
      sourceUrl: objectUrl.url,
      ...options.policy === undefined ? {} : { policy: options.policy },
      ...options.timeoutMs === undefined ? {} : { timeoutMs: options.timeoutMs },
      ...options.factory === undefined ? {} : { factory: options.factory },
      ...options.onProgress === undefined ? {} : { onProgress: options.onProgress },
    });
  } catch (error) {
    objectUrl.revoke();
    throw error;
  }

  let released = false;
  return {
    manifest: pack.manifest,
    files: pack.files,
    digest: pack.digest,
    bytes: pack.bytes,
    warnings: pack.warnings,
    sourceUrl: objectUrl.url,
    get state(): WorkerRuntimeState { return runtime.state; },
    run: (payload, runOptions) => runtime.run(payload, runOptions),
    cancel: () => runtime.cancel(),
    dispose: () => {
      if (released) return;
      released = true;
      runtime.dispose();
      objectUrl.revoke();
    },
  };
}
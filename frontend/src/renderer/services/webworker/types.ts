/**
 * Shared types for the renderer's WebWorker packing service.
 *
 * The packer, the preview guard, and the runtime all speak the same manifest
 * and message vocabulary, so the types live in one module instead of being
 * restated per implementation file.
 */

/** One `[path, bytes]` pair; a `null` body is an explicit overlay deletion. */
export type VfsEntryPair = readonly [path: string, bytes: Uint8Array | null];

/**
 * Entries accepted by the packer: an iterable of pairs (a `Map` works) or a
 * plain path-to-bytes record. Both forms are normalized before use, so the
 * packer's result cannot depend on the caller's insertion order.
 */
export type VfsEntryCollection =
  | Iterable<VfsEntryPair>
  | Readonly<Record<string, Uint8Array | null>>;

/** Read-only base snapshot; deletions are not allowed here. */
export interface VfsBaseSnapshot {
  readonly entries: VfsEntryCollection;
}

/** One ordered overlay layer applied on top of the base snapshot. */
export interface VfsOverlayLayer {
  /** Optional human label; only reported in the result, never part of the digest. */
  readonly label?: string;
  readonly entries: VfsEntryCollection;
}

/** Limits enforced strictly (a value equal to a limit is accepted). */
export interface PackLimits {
  /** Maximum number of files in the packed result. */
  readonly maxFiles?: number;
  /** Maximum byte length of one packed file. */
  readonly maxFileBytes?: number;
  /** Maximum sum of all packed file byte lengths. */
  readonly maxTotalBytes?: number;
}

/** Optional packer inputs. */
export interface PackOptions {
  readonly limits?: PackLimits;
}

/** Fully resolved limits, every field present. */
export interface ResolvedPackLimits {
  readonly maxFiles: number;
  readonly maxFileBytes: number;
  readonly maxTotalBytes: number;
}

/** Why a path cannot enter a VFS manifest. */
export type VfsPathProblemCode =
  | 'not-a-string'
  | 'empty'
  | 'too-long'
  | 'nul-byte'
  | 'control-character'
  | 'backslash'
  | 'absolute'
  | 'drive-letter'
  | 'empty-segment'
  | 'traversal'
  | 'colon-segment'
  | 'reserved-name'
  | 'trailing-dot-or-space';

/** A rejected path together with the segment that caused the rejection. */
export interface VfsPathProblem {
  readonly code: VfsPathProblemCode;
  readonly segment?: string;
}

/** One file recorded in the packed manifest. */
export interface PackedManifestEntry {
  readonly path: string;
  readonly size: number;
  /** Lower-case hex SHA-256 of the file bytes. */
  readonly digest: string;
  /** Whether the packer validated the body as UTF-8 text. */
  readonly text: boolean;
}

/** Manifest fields the digest covers (the digest itself is not part of them). */
export interface PackedManifestBody {
  readonly format: 'atlas-webworker-vfs';
  readonly version: 1;
  readonly algorithm: 'sha256';
  readonly bytes: number;
  readonly fileCount: number;
  readonly entries: readonly PackedManifestEntry[];
  readonly deletions: readonly string[];
}

/** Canonical manifest produced by the packer. */
export interface PackedManifest extends PackedManifestBody {
  /** Lower-case hex SHA-256 over {@link canonicalManifestBody}. */
  readonly digest: string;
}

/** One packed file, exposed for callers that need the bytes. */
export interface PackedFile {
  readonly path: string;
  readonly bytes: Uint8Array;
  readonly size: number;
  readonly digest: string;
  readonly text: boolean;
}

/** Non-fatal pack observations, sorted by path and code in the result. */
export type PackWarningCode =
  | 'duplicate-entry'
  | 'duplicate-deletion'
  | 'delete-missing'
  | 'utf8-bom';

/** One non-fatal pack observation. */
export interface PackWarning {
  readonly code: PackWarningCode;
  readonly message: string;
  readonly path?: string;
}

/** What one successful pack produced. */
export interface PackResult {
  readonly manifest: PackedManifest;
  /** Packed files in the manifest's canonical path order. */
  readonly files: readonly PackedFile[];
  /** Convenience alias for `manifest.digest`. */
  readonly digest: string;
  /** Total byte length of all packed files. */
  readonly bytes: number;
  readonly warnings: readonly PackWarning[];
  /** Explicit deletions that are absent from the final file set, sorted. */
  readonly deletions: readonly string[];
  /** Labels of the applied overlays, in application order. */
  readonly layers: readonly string[];
}

/** Packer error codes. */
export type VfsPackErrorCode =
  | 'invalid-entry'
  | 'invalid-path'
  | 'invalid-bytes'
  | 'invalid-limit'
  | 'invalid-utf8'
  | 'file-count-limit'
  | 'file-size-limit'
  | 'total-size-limit'
  | 'hash-unavailable';

/** File bodies accepted when re-checking a manifest (no deletions). */
export type ManifestFileCollection =
  | Iterable<readonly [path: string, bytes: Uint8Array]>
  | Readonly<Record<string, Uint8Array>>;

/** Inputs for an independent manifest integrity check. */
export interface ManifestValidationOptions {
  /** When present, every file's size and digest is recomputed and compared. */
  readonly files?: ManifestFileCollection;
  /** Limits the manifest must satisfy; defaults to {@link PackLimits} defaults. */
  readonly limits?: PackLimits;
}

/** Result of an independent manifest integrity check. */
export type ManifestValidationResult =
  | {
    readonly ok: true;
    readonly manifest: PackedManifest;
    readonly warnings: readonly string[];
  }
  | {
    readonly ok: false;
    readonly code: PreviewRejectionCode;
    readonly message: string;
  };

/** Injected policy for preview and worker source URLs. */
export interface PreviewSourcePolicy {
  /**
   * Schemes that may be used at all, with or without the trailing colon.
   * Defaults to `['blob:']`; `file:` and `app:` must be listed explicitly.
   */
  readonly allowedSchemes?: readonly string[];
  /**
   * Origins allowed for `http(s)` sources (required there), and the optional
   * allow-list for origins embedded in `blob:` URLs and custom schemes.
   * An empty list for `blob:` means "any embedded origin".
   */
  readonly allowedOrigins?: readonly string[];
  /**
   * Whether a `blob:null/...` source (opaque origin) may be used. Defaults to
   * true because a blob URL can only be minted by the page itself, and
   * Electron's `file://` renderer origin is opaque; an explicit origin
   * allow-list still rejects opaque sources.
   */
  readonly allowOpaqueBlobOrigins?: boolean;
  /** Maximum accepted URL length; defaults to 4096 characters. */
  readonly maxUrlLength?: number;
}

/** Policy after defaults and normalization have been applied. */
export interface ResolvedPreviewPolicy {
  readonly allowedSchemes: readonly string[];
  readonly allowedOrigins: readonly string[];
  readonly allowOpaqueBlobOrigins: boolean;
  readonly maxUrlLength: number;
}

/** Why a preview or worker source was rejected. */
export type PreviewRejectionCode =
  | 'invalid-policy'
  | 'url-not-string'
  | 'url-empty'
  | 'url-too-long'
  | 'url-whitespace'
  | 'url-control-character'
  | 'url-backslash'
  | 'url-invalid'
  | 'url-credentials'
  | 'dangerous-scheme'
  | 'scheme-not-allowed'
  | 'origin-required'
  | 'origin-not-allowed'
  | 'blob-origin-missing'
  | 'file-remote-host'
  | 'path-traversal'
  | 'forbidden-token'
  | 'manifest-invalid'
  | 'manifest-digest-mismatch'
  | 'manifest-entry-count'
  | 'manifest-size-mismatch'
  | 'manifest-path-invalid'
  | 'manifest-forbidden-path'
  | 'manifest-limit-exceeded'
  | 'manifest-file-mismatch';

/** Result of a URL-only source check. */
export type PreviewUrlResult =
  | {
    readonly ok: true;
    readonly url: string;
    readonly scheme: string;
    readonly origin?: string;
    readonly warnings: readonly string[];
  }
  | {
    readonly ok: false;
    readonly code: PreviewRejectionCode;
    readonly message: string;
  };

/** Result of a full source + manifest check. */
export type PreviewGuardResult =
  | {
    readonly ok: true;
    readonly url: string;
    readonly scheme: string;
    readonly origin?: string;
    readonly manifest?: PackedManifest;
    readonly warnings: readonly string[];
  }
  | {
    readonly ok: false;
    readonly code: PreviewRejectionCode;
    readonly message: string;
  };

/** Inputs for {@link validatePreviewSource}. */
export interface PreviewSourceInput {
  readonly url: unknown;
  readonly policy?: PreviewSourcePolicy;
  /** When present, the manifest is validated and its digest recomputed. */
  readonly manifest?: unknown;
  /** When present, the manifest digest must equal this value. */
  readonly expectedDigest?: string;
  /** When present, file bodies are hashed and compared with the manifest. */
  readonly files?: ManifestFileCollection;
  readonly limits?: PackLimits;
}

/** Worker lifecycle states. */
export type WorkerRuntimeState = 'idle' | 'running' | 'terminated' | 'disposed';

/** Runtime error codes. */
export type WorkerRuntimeErrorCode =
  | 'source-rejected'
  | 'invalid-policy'
  | 'invalid-timeout'
  | 'factory-failed'
  | 'busy'
  | 'disposed'
  | 'run-after-terminate'
  | 'timeout'
  | 'cancelled'
  | 'worker-error'
  | 'object-url-unavailable';

/** Page-to-worker `run` frame. */
export interface WorkerRunMessage {
  readonly type: 'run';
  readonly id: string;
  readonly payload: unknown;
}

/** Page-to-worker `cancel` frame. */
export interface WorkerCancelMessage {
  readonly type: 'cancel';
  readonly id: string;
}

/** Every frame the runtime sends into the worker. */
export type WorkerInboundMessage = WorkerRunMessage | WorkerCancelMessage;

/** Worker-to-page progress frame. */
export interface WorkerProgressMessage {
  readonly type: 'progress';
  readonly id: string;
  readonly completed: number;
  readonly total?: number;
  readonly message?: string;
}

/** Worker-to-page successful result frame. */
export interface WorkerResultMessage {
  readonly type: 'result';
  readonly id: string;
  readonly value: unknown;
}

/** Worker-to-page failure frame. */
export interface WorkerErrorMessage {
  readonly type: 'error';
  readonly id: string;
  readonly code: string;
  readonly message: string;
}

/** Every frame the runtime accepts from the worker. */
export type WorkerOutboundMessage =
  | WorkerProgressMessage
  | WorkerResultMessage
  | WorkerErrorMessage;

/** One `run()` invocation's options. */
export interface WorkerRunOptions {
  /** Per-run timeout override; must be a positive safe integer. */
  readonly timeoutMs?: number;
  /** Aborting cancels the in-flight run and terminates the worker. */
  readonly signal?: AbortSignal;
  /** Transferables forwarded to the worker with the `run` frame. */
  readonly transfer?: readonly Transferable[];
}

/** One completed run. */
export interface WorkerRunResult {
  readonly id: string;
  readonly value: unknown;
  /** Every progress frame observed before the result, in arrival order. */
  readonly progress: readonly WorkerProgressMessage[];
}

/**
 * The minimum a worker implementation must offer. Tests inject a fake; the
 * browser factory adapts a real `Worker`. Keeping this shape minimal avoids
 * the DOM `Worker` overloads leaking into the runtime.
 */
export interface WorkerPort {
  postMessage(message: unknown, transfer?: readonly Transferable[]): void;
  onMessage(handler: (data: unknown) => void): void;
  onError(handler: (error: Error) => void): void;
  terminate(): void;
}

/** Creates the worker for an already-validated source URL. */
export type WorkerFactory = (url: string) => WorkerPort;

/** Construction inputs for a runtime instance. */
export interface WorkerRuntimeOptions {
  /** Source URL; validated against {@link PreviewSourcePolicy} before construction. */
  readonly sourceUrl: string;
  /** Policy applied to the source URL; defaults to {@link DEFAULT_PREVIEW_POLICY}. */
  readonly policy?: PreviewSourcePolicy;
  /** Injectable worker factory; defaults to the browser `Worker` adapter. */
  readonly factory?: WorkerFactory;
  /** Default per-run timeout; defaults to 30000 ms. */
  readonly timeoutMs?: number;
  /** Called for every accepted progress frame. */
  readonly onProgress?: (progress: WorkerProgressMessage) => void;
  /** Called when a malformed or unexpected frame is ignored. */
  readonly onProtocolError?: (message: string) => void;
  /** Request-id prefix; defaults to `run-`. */
  readonly idPrefix?: string;
}

/** Public runtime handle. */
export interface WorkerRuntime {
  readonly sourceUrl: string;
  readonly state: WorkerRuntimeState;
  readonly disposed: boolean;
  run(payload: unknown, options?: WorkerRunOptions): Promise<WorkerRunResult>;
  cancel(): boolean;
  dispose(): void;
}

/** Trusted worker bootstrap generated from one packed VFS. */
export interface PackedWorkerSource {
  readonly code: string;
  readonly digest: string;
  readonly bytes: number;
  readonly fileCount: number;
}

/** Injection points for object-URL creation, needed outside a browser. */
export interface WorkerObjectUrlOptions {
  readonly mimeType?: string;
  readonly createObjectUrl?: (blob: Blob) => string;
  readonly revokeObjectUrl?: (url: string) => void;
}

/** A created object URL plus its one-shot revocation. */
export interface WorkerObjectUrl {
  readonly url: string;
  readonly source: PackedWorkerSource;
  revoke(): void;
}
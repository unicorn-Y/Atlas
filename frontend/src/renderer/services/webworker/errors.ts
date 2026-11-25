/**
 * Typed errors for the WebWorker packing service.
 *
 * Every failure carries a stable `code` so callers and tests can branch on the
 * reason without parsing messages. The classes stay plain `Error` subclasses:
 * the renderer never serializes them across a boundary.
 */
import type {
  PreviewRejectionCode,
  VfsPackErrorCode,
  WorkerRuntimeErrorCode,
} from './types';

/** Renders an unknown thrown value as a single line. */
export function describeError(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** The packer rejected its input or could not produce a valid manifest. */
export class VfsPackError extends Error {
  readonly code: VfsPackErrorCode;

  constructor(code: VfsPackErrorCode, message: string, options: { readonly cause?: unknown } = {}) {
    super(message, options.cause === undefined ? undefined : { cause: options.cause });
    this.name = 'VfsPackError';
    this.code = code;
  }
}

/** A preview or worker source (and optionally its manifest) failed validation. */
export class PreviewGuardError extends Error {
  readonly code: PreviewRejectionCode;

  constructor(code: PreviewRejectionCode, message: string, options: { readonly cause?: unknown } = {}) {
    super(message, options.cause === undefined ? undefined : { cause: options.cause });
    this.name = 'PreviewGuardError';
    this.code = code;
  }
}

/** A worker lifecycle operation failed or was refused. */
export class WorkerRuntimeError extends Error {
  readonly code: WorkerRuntimeErrorCode;
  /** The worker's own error code, when the failure came from an `error` frame. */
  readonly workerCode: string | undefined;

  constructor(
    code: WorkerRuntimeErrorCode,
    message: string,
    options: { readonly cause?: unknown; readonly workerCode?: string } = {},
  ) {
    super(message, options.cause === undefined ? undefined : { cause: options.cause });
    this.name = 'WorkerRuntimeError';
    this.code = code;
    this.workerCode = options.workerCode;
  }
}
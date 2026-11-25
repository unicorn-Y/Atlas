/**
 * Trusted worker bootstrap generation.
 *
 * The packed bundle never becomes executable code: it becomes JSON embedded in
 * a source string this module writes itself. The generated worker answers the
 * same `run`/`progress`/`result`/`cancel`/`error` protocol as the runtime, so
 * the runtime needs no special case for packed versus custom sources. No
 * `eval`, no dynamic import, no strings from outside the pack.
 */
import type {
  PackResult,
  PackedWorkerSource,
  WorkerObjectUrl,
  WorkerObjectUrlOptions,
} from './types';
import { WorkerRuntimeError, describeError } from './errors';
import { bytesToBase64, stringifyJson } from './codec';

const DEFAULT_MIME_TYPE = 'text/javascript';

/**
 * Build the trusted bootstrap for one packed VFS.
 * @param pack - Result of {@link packVfsSnapshot}.
 * @returns The source code and the digest/file count it reports.
 */
export function buildPackedWorkerSource(pack: PackResult): PackedWorkerSource {
  const files: Record<string, string> = {};
  for (const file of pack.files) {
    files[file.path] = bytesToBase64(file.bytes);
  }
  const manifestJson = escapeEmbeddedJson(stringifyJson(pack.manifest));
  const filesJson = escapeEmbeddedJson(stringifyJson(files));
  const code = [
    "'use strict';",
    `const MANIFEST = ${manifestJson};`,
    `const FILES = ${filesJson};`,
    'const decode = (encoded) => {',
    '  const binary = atob(encoded);',
    '  const output = new Uint8Array(binary.length);',
    '  for (let index = 0; index < binary.length; index += 1) output[index] = binary.charCodeAt(index);',
    '  return output;',
    '};',
    'let activeId = null;',
    'self.addEventListener("message", (event) => {',
    '  const message = event && event.data;',
    '  if (!message || typeof message !== "object") return;',
    '  if (message.type === "cancel") {',
    '    if (activeId === message.id) activeId = null;',
    '    return;',
    '  }',
    '  if (message.type !== "run" || typeof message.id !== "string") return;',
    '  activeId = message.id;',
    '  const requested = message.payload && typeof message.payload === "object" && typeof message.payload.path === "string"',
    '    ? [message.payload.path]',
    '    : MANIFEST.entries.map((entry) => entry.path);',
    '  const listed = [];',
    '  for (let index = 0; index < requested.length; index += 1) {',
    '    if (activeId !== message.id) return;',
    '    const path = requested[index];',
    '    if (!Object.prototype.hasOwnProperty.call(FILES, path)) {',
    '      self.postMessage({ type: "error", id: message.id, code: "missing-entry", message: "no packed entry: " + path });',
    '      return;',
    '    }',
    '    const bytes = decode(FILES[path]);',
    '    listed.push({ path: path, size: bytes.length });',
    '    self.postMessage({ type: "progress", id: message.id, completed: index + 1, total: requested.length });',
    '  }',
    '  self.postMessage({ type: "result", id: message.id, value: { digest: MANIFEST.digest, bytes: MANIFEST.bytes, fileCount: MANIFEST.fileCount, files: listed } });',
    '});',
  ].join('\n');

  return {
    code,
    digest: pack.digest,
    bytes: pack.bytes,
    fileCount: pack.manifest.fileCount,
  };
}

/**
 * Create the `blob:` URL the runtime will guard and hand to a worker.
 *
 * Object-URL creation is injectable because jsdom and plain Node cannot be
 * assumed to implement it; the default uses the platform implementation.
 * @param source - Generated bootstrap.
 * @param options - MIME type and object-URL injection points.
 * @returns The URL and a one-shot `revoke()`.
 */
export function createWorkerObjectUrl(
  source: PackedWorkerSource,
  options: WorkerObjectUrlOptions = {},
): WorkerObjectUrl {
  const create = options.createObjectUrl ?? defaultCreateObjectUrl;
  const revoke = options.revokeObjectUrl ?? defaultRevokeObjectUrl;
  let url: string;
  try {
    url = create(new Blob([source.code], { type: options.mimeType ?? DEFAULT_MIME_TYPE }));
  } catch (error) {
    throw new WorkerRuntimeError(
      'object-url-unavailable',
      `cannot create the worker object URL: ${describeError(error)}`,
      { cause: error },
    );
  }
  if (typeof url !== 'string' || url.length === 0) {
    throw new WorkerRuntimeError('object-url-unavailable', 'worker object URL factory returned an empty URL');
  }
  let revoked = false;
  return {
    url,
    source,
    revoke: () => {
      if (revoked) return;
      revoked = true;
      try {
        revoke(url);
      } catch {
        // Revoking an already-released URL must stay idempotent.
      }
    },
  };
}

function defaultCreateObjectUrl(blob: Blob): string {
  if (typeof URL.createObjectURL !== 'function') {
    throw new Error('URL.createObjectURL is unavailable in this context');
  }
  return URL.createObjectURL(blob);
}

function defaultRevokeObjectUrl(url: string): void {
  if (typeof URL.revokeObjectURL === 'function') URL.revokeObjectURL(url);
}

function escapeEmbeddedJson(json: string): string {
  return json
    .replace(/</gu, '\\u003c')
    .replace(/\u2028/gu, '\\u2028')
    .replace(/\u2029/gu, '\\u2029');
}
/**
 * Deterministic VFS packer for the renderer's WebWorker preview bundle.
 *
 * One read-only base snapshot plus ordered overlays merge into a flat path map.
 * Overlay writes win, overlay `null` bodies are explicit deletions, and the
 * manifest is a canonical JSON body named by its SHA-256 digest. Paths are
 * validated instead of normalized: a path that is not already canonical is
 * rejected, because silently rewriting it would make two callers disagree
 * about what the manifest names.
 */
import type {
  PackLimits,
  PackOptions,
  PackResult,
  PackWarning,
  PackedFile,
  PackedManifest,
  PackedManifestBody,
  PackedManifestEntry,
  ResolvedPackLimits,
  VfsBaseSnapshot,
  VfsOverlayLayer,
  VfsPathProblem,
} from './types';
import { VfsPackError, describeError } from './errors';
import { sha256Hex, stringifyJson } from './codec';

/** Manifest format tag. */
export const PACK_FORMAT = 'atlas-webworker-vfs';
/** Manifest schema version. */
export const PACK_VERSION = 1;
/** Digest algorithm used for the manifest and every file entry. */
export const PACK_ALGORITHM = 'sha256';

/** Longest path accepted; keeps generated source and diagnostics sane. */
export const MAX_VFS_PATH_LENGTH = 1024;

/** Defaults chosen for a browser preview bundle, not for the full DSH image. */
export const DEFAULT_PACK_LIMITS: ResolvedPackLimits = {
  maxFiles: 4096,
  maxFileBytes: 8 * 1024 * 1024,
  maxTotalBytes: 32 * 1024 * 1024,
};

/**
 * Extensions the packer treats as UTF-8 text. An entry with one of these
 * extensions must decode as UTF-8; everything else is shipped as opaque bytes.
 */
const TEXT_EXTENSIONS: ReadonlySet<string> = new Set([
  'cjs', 'css', 'csv', 'htm', 'html', 'ipynb', 'js', 'json', 'jsonc', 'jsx',
  'map', 'markdown', 'md', 'mjs', 'mts', 'py', 'sh', 'svg', 'toml', 'ts',
  'tsx', 'txt', 'xml', 'yaml', 'yml',
]);

/** Device names Windows resolves despite an extension (`CON`, `CON.txt`, ...). */
const RESERVED_NAMES: ReadonlySet<string> = new Set([
  'aux', 'com1', 'com2', 'com3', 'com4', 'com5', 'com6', 'com7', 'com8', 'com9',
  'con', 'lpt1', 'lpt2', 'lpt3', 'lpt4', 'lpt5', 'lpt6', 'lpt7', 'lpt8', 'lpt9',
  'nul', 'prn',
]);

const CONTROL_PATTERN = /[\u0000-\u001f\u007f]/u;
const DRIVE_PREFIX = /^[a-z]:/iu;

/**
 * Compare two canonical manifest paths in UTF-16 code-unit order.
 *
 * `localeCompare` is deliberately not used: its result depends on the host's
 * ICU data, and the manifest digest must not.
 */
export function compareVfsPaths(left: string, right: string): number {
  if (left < right) return -1;
  if (left > right) return 1;
  return 0;
}

/**
 * Inspect a path for manifest eligibility without rewriting it.
 * @param value - Candidate path, validated as unknown so callers can pass raw input.
 * @returns The first problem found, or `null` for a canonical relative path.
 */
export function inspectVfsPath(value: unknown): VfsPathProblem | null {
  if (typeof value !== 'string') return { code: 'not-a-string' };
  if (value.length === 0) return { code: 'empty' };
  if (value.length > MAX_VFS_PATH_LENGTH) return { code: 'too-long' };
  if (value.includes('\u0000')) return { code: 'nul-byte' };
  if (CONTROL_PATTERN.test(value)) return { code: 'control-character' };
  if (value.includes('\\')) return { code: 'backslash' };
  if (value.startsWith('/')) return { code: 'absolute' };
  if (DRIVE_PREFIX.test(value)) return { code: 'drive-letter' };
  for (const segment of value.split('/')) {
    if (segment === '') return { code: 'empty-segment' };
    if (segment === '.' || segment === '..') return { code: 'traversal', segment };
    if (segment.includes(':')) return { code: 'colon-segment', segment };
    if (segment.endsWith('.') || segment.endsWith(' ')) return { code: 'trailing-dot-or-space', segment };
    const stem = segment.replace(/^\.+/u, '').split('.')[0]?.toLowerCase() ?? '';
    if (RESERVED_NAMES.has(stem)) return { code: 'reserved-name', segment };
  }
  return null;
}

/**
 * Resolve the pack limits, rejecting values that are not positive safe integers.
 * @param limits - Partial limits from the caller.
 * @returns Every limit present.
 * @throws {@link VfsPackError} with code `invalid-limit`.
 */
export function resolvePackLimits(limits: PackLimits = {}): ResolvedPackLimits {
  const resolved: ResolvedPackLimits = {
    maxFiles: limits.maxFiles ?? DEFAULT_PACK_LIMITS.maxFiles,
    maxFileBytes: limits.maxFileBytes ?? DEFAULT_PACK_LIMITS.maxFileBytes,
    maxTotalBytes: limits.maxTotalBytes ?? DEFAULT_PACK_LIMITS.maxTotalBytes,
  };
  for (const [name, value] of Object.entries(resolved)) {
    if (!Number.isSafeInteger(value) || value <= 0) {
      throw new VfsPackError('invalid-limit', `pack limit ${name} must be a positive safe integer, received ${String(value)}`);
    }
  }
  return resolved;
}

/**
 * Serialize the digest-covered manifest body in a fixed field order.
 *
 * Both the packer and the guard build the digest from this function, so a
 * manifest cannot claim one body and pass a different one to a verifier.
 * @param body - Manifest fields without the digest.
 * @returns UTF-8 bytes of the canonical JSON.
 */
export function canonicalManifestBody(body: PackedManifestBody): Uint8Array {
  const source = {
    format: body.format,
    version: body.version,
    algorithm: body.algorithm,
    bytes: body.bytes,
    fileCount: body.fileCount,
    entries: body.entries.map((entry) => ({
      path: entry.path,
      size: entry.size,
      digest: entry.digest,
      text: entry.text,
    })),
    deletions: [...body.deletions],
  };
  return new TextEncoder().encode(stringifyJson(source));
}

/** Pack a read-only base snapshot and ordered overlays into one bundle. */
export async function packVfsSnapshot(
  base: VfsBaseSnapshot,
  overlays: readonly VfsOverlayLayer[] = [],
  options: PackOptions = {},
): Promise<PackResult> {
  if (typeof base !== 'object' || base === null) {
    throw new VfsPackError('invalid-entry', 'base snapshot must be an object with an entries collection');
  }
  if (!Array.isArray(overlays)) {
    throw new VfsPackError('invalid-entry', 'overlays must be an array of overlay layers');
  }
  const limits = resolvePackLimits(options.limits);

  const baseEntries = normalizeCollection((base as { readonly entries?: unknown }).entries, 'base');
  const layerEntries = overlays.map((overlay, index) => {
    if (typeof overlay !== 'object' || overlay === null) {
      throw new VfsPackError('invalid-entry', `overlay ${index + 1} must be an object with an entries collection`);
    }
    const label = typeof overlay.label === 'string' && overlay.label.trim() !== ''
      ? overlay.label.trim()
      : `layer-${index + 1}`;
    return { label, entries: normalizeCollection((overlay as { readonly entries?: unknown }).entries, label) };
  });

  const files = new Map<string, Uint8Array>();
  const deletions = new Set<string>();
  const warnings: PackWarning[] = [];

  applyEntries(baseEntries, false, 'base snapshot', files, deletions, warnings);
  for (const layer of layerEntries) {
    applyEntries(layer.entries, true, layer.label, files, deletions, warnings);
  }

  const paths = [...files.keys()].sort(compareVfsPaths);
  const removalPaths = [...deletions].filter((path) => !files.has(path)).sort(compareVfsPaths);
  const totalBytes = enforceLimits(paths, files, limits);

  const manifestEntries: PackedManifestEntry[] = [];
  const packedFiles: PackedFile[] = [];
  for (const path of paths) {
    const bytes = files.get(path);
    if (bytes === undefined) continue;
    const text = isTextPath(path);
    if (text && !isValidUtf8(bytes)) {
      throw new VfsPackError('invalid-utf8', `${path} is a text extension but its bytes are not valid UTF-8`);
    }
    if (text && hasUtf8Bom(bytes)) {
      warnings.push({ code: 'utf8-bom', path, message: `${path} starts with a UTF-8 BOM` });
    }
    const digest = await hashEntry(path, bytes);
    manifestEntries.push({ path, size: bytes.byteLength, digest, text });
    packedFiles.push({ path, bytes, size: bytes.byteLength, digest, text });
  }

  const body: PackedManifestBody = {
    format: PACK_FORMAT,
    version: PACK_VERSION,
    algorithm: PACK_ALGORITHM,
    bytes: totalBytes,
    fileCount: manifestEntries.length,
    entries: manifestEntries,
    deletions: removalPaths,
  };
  let manifestDigest: string;
  try {
    manifestDigest = await sha256Hex(canonicalManifestBody(body));
  } catch (error) {
    throw new VfsPackError('hash-unavailable', `cannot hash the packed manifest: ${describeError(error)}`, { cause: error });
  }
  const manifest: PackedManifest = { ...body, digest: manifestDigest };
  warnings.sort(compareWarnings);

  return {
    manifest,
    files: packedFiles,
    digest: manifest.digest,
    bytes: totalBytes,
    warnings,
    deletions: removalPaths,
    layers: layerEntries.map((layer) => layer.label),
  };
}

/**
 * Enforce count, per-file, and total limits in canonical path order.
 * @returns The accepted total byte length.
 */
function enforceLimits(
  paths: readonly string[],
  files: ReadonlyMap<string, Uint8Array>,
  limits: ResolvedPackLimits,
): number {
  if (paths.length > limits.maxFiles) {
    throw new VfsPackError('file-count-limit', `packed ${paths.length} files, limit is ${limits.maxFiles}`);
  }
  let total = 0;
  for (const path of paths) {
    const bytes = files.get(path);
    if (bytes === undefined) continue;
    if (bytes.byteLength > limits.maxFileBytes) {
      throw new VfsPackError('file-size-limit', `${path} is ${bytes.byteLength} bytes, per-file limit is ${limits.maxFileBytes}`);
    }
    total += bytes.byteLength;
    if (total > limits.maxTotalBytes) {
      throw new VfsPackError('total-size-limit', `packed bytes exceed the total limit of ${limits.maxTotalBytes}`);
    }
  }
  return total;
}

/**
 * Normalize a caller collection into raw pairs.
 *
 * The returned values stay `unknown` so the merge step performs all path and
 * byte validation in one place, with the source label in the message.
 */
function normalizeCollection(
  collection: unknown,
  label: string,
): ReadonlyArray<readonly [unknown, unknown]> {
  if (isIterable(collection)) {
    const pairs: Array<readonly [unknown, unknown]> = [];
    for (const pair of collection) {
      if (!Array.isArray(pair) || pair.length !== 2) {
        throw new VfsPackError('invalid-entry', `${label} contains a pair that is not [path, bytes]`);
      }
      const [path, bytes] = pair as unknown as readonly [unknown, unknown];
      pairs.push([path, bytes]);
    }
    return pairs;
  }
  if (typeof collection === 'object' && collection !== null && !Array.isArray(collection)) {
    return Object.entries(collection as Record<string, unknown>).map(([path, bytes]) => [path, bytes] as const);
  }
  throw new VfsPackError('invalid-entry', `${label} must be a map of path to bytes or an iterable of [path, bytes]`);
}

function isIterable(value: unknown): value is Iterable<unknown> {
  return typeof value === 'object'
    && value !== null
    && typeof (value as { readonly [Symbol.iterator]?: unknown })[Symbol.iterator] === 'function';
}

/**
 * Apply one collection to the merged map.
 * @param allowDeletion - Whether `null` bodies record deletions (overlays only).
 */
function applyEntries(
  rawEntries: ReadonlyArray<readonly [unknown, unknown]>,
  allowDeletion: boolean,
  label: string,
  files: Map<string, Uint8Array>,
  deletions: Set<string>,
  warnings: PackWarning[],
): void {
  const seenPaths = new Set<string>();
  const seenDeletions = new Set<string>();
  for (const [rawPath, rawBytes] of rawEntries) {
    const problem = inspectVfsPath(rawPath);
    if (problem !== null) {
      const at = problem.segment === undefined ? '' : ` at segment ${JSON.stringify(problem.segment)}`;
      throw new VfsPackError(
        'invalid-path',
        `${label} contains a non-canonical path ${JSON.stringify(rawPath)}: ${problem.code}${at}`,
      );
    }
    const path = rawPath as string;
    if (seenPaths.has(path)) {
      warnings.push({ code: 'duplicate-entry', path, message: `${label} repeats ${path}; the last write wins` });
    }
    seenPaths.add(path);

    if (rawBytes === null) {
      if (!allowDeletion) {
        throw new VfsPackError('invalid-entry', `${label} cannot delete ${path}: base snapshots are read-only`);
      }
      if (seenDeletions.has(path)) {
        warnings.push({ code: 'duplicate-deletion', path, message: `${label} deletes ${path} more than once` });
      }
      seenDeletions.add(path);
      const existed = files.has(path);
      if (!existed && !deletions.has(path)) {
        warnings.push({ code: 'delete-missing', path, message: `${label} deletes ${path}, which is not present` });
      }
      files.delete(path);
      // Only an effective removal belongs in the manifest: a no-op deletion
      // must not make the manifest claim a change the base never had.
      if (existed) deletions.add(path);
      continue;
    }
    if (!(rawBytes instanceof Uint8Array)) {
      throw new VfsPackError('invalid-bytes', `${label} entry ${path} must carry a Uint8Array or an explicit null deletion`);
    }
    files.set(path, new Uint8Array(rawBytes));
    deletions.delete(path);
  }
}

async function hashEntry(path: string, bytes: Uint8Array): Promise<string> {
  try {
    return await sha256Hex(bytes);
  } catch (error) {
    throw new VfsPackError('hash-unavailable', `cannot hash ${path}: ${describeError(error)}`, { cause: error });
  }
}

function isTextPath(path: string): boolean {
  const last = path.slice(path.lastIndexOf('/') + 1);
  const dot = last.lastIndexOf('.');
  if (dot < 0) return false;
  return TEXT_EXTENSIONS.has(last.slice(dot + 1).toLowerCase());
}

function isValidUtf8(bytes: Uint8Array): boolean {
  try {
    new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    return true;
  } catch {
    return false;
  }
}

function hasUtf8Bom(bytes: Uint8Array): boolean {
  return bytes.byteLength >= 3 && bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf;
}

function compareWarnings(left: PackWarning, right: PackWarning): number {
  const pathOrder = compareVfsPaths(left.path ?? '', right.path ?? '');
  if (pathOrder !== 0) return pathOrder;
  if (left.code < right.code) return -1;
  if (left.code > right.code) return 1;
  return 0;
}
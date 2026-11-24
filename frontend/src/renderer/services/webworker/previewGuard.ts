/**
 * Guard for preview and worker sources.
 *
 * A source URL is checked before any worker exists: the scheme must be
 * explicitly whitelisted, `http(s)` needs an origin allow-list, credentials and
 * dangerous schemes are refused outright, and the URL (decoded repeatedly)
 * may not name anything that could reach an Electron preload bridge. When a
 * packed manifest is supplied it is re-verified independently: canonical
 * paths, sorted entries, counts, limits, and the SHA-256 digest.
 */
import type {
  ManifestFileCollection,
  ManifestValidationOptions,
  ManifestValidationResult,
  PackedManifest,
  PackedManifestEntry,
  PreviewGuardResult,
  PreviewRejectionCode,
  PreviewSourceInput,
  PreviewSourcePolicy,
  PreviewUrlResult,
  ResolvedPackLimits,
  ResolvedPreviewPolicy,
} from './types';
import { PreviewGuardError, describeError } from './errors';
import {
  PACK_ALGORITHM,
  PACK_FORMAT,
  PACK_VERSION,
  canonicalManifestBody,
  compareVfsPaths,
  inspectVfsPath,
  resolvePackLimits,
} from './vfsPacker';
import { isHexDigest, sha256Hex } from './codec';

/** Blob sources only, unless the injected policy says otherwise. */
export const DEFAULT_PREVIEW_POLICY: ResolvedPreviewPolicy = {
  allowedSchemes: ['blob:'],
  allowedOrigins: [],
  allowOpaqueBlobOrigins: true,
  maxUrlLength: 4096,
};

/** Schemes no policy can enable: they execute or embed executable content. */
const ALWAYS_FORBIDDEN_SCHEMES: ReadonlySet<string> = new Set([
  'data:',
  'javascript:',
  'vbscript:',
]);

const CONTROL_PATTERN = /[\u0000-\u001f\u007f]/u;
const SCHEME_PATTERN = /^[a-z][a-z0-9+.-]*$/u;
const SCHEME_PREFIX = /^[a-z][a-z0-9+.-]*:/iu;
const TRAILING_SLASHES = /\/+$/u;

/**
 * Tokens a worker source must never name. The `require` pattern is
 * boundary-anchored so `requires` in a normal word does not trip it, while
 * `require(`, `/require.js`, and `?require=x` do.
 */
const FORBIDDEN_TOKEN_PATTERNS: readonly RegExp[] = [
  /preload/iu,
  /nodeintegration/iu,
  /process\.binding/iu,
  /webpreferences/iu,
  /(?:^|[^a-z0-9_$])require(?:[^a-z0-9_$]|$)/iu,
];

/** Inputs for the URL-only check. */
export interface PreviewUrlInput {
  readonly url: unknown;
  readonly policy?: PreviewSourcePolicy;
}

/**
 * Resolve a partial policy into its normalized form.
 * @param policy - Injected policy; omitted fields take {@link DEFAULT_PREVIEW_POLICY}.
 * @returns A detached, normalized policy.
 * @throws {@link PreviewGuardError} with code `invalid-policy`.
 */
export function resolvePreviewPolicy(policy: PreviewSourcePolicy = {}): ResolvedPreviewPolicy {
  const schemesSource = policy.allowedSchemes ?? DEFAULT_PREVIEW_POLICY.allowedSchemes;
  if (!Array.isArray(schemesSource)) {
    throw new PreviewGuardError('invalid-policy', 'allowedSchemes must be an array of scheme names');
  }
  const schemes: string[] = [];
  for (const candidate of schemesSource) {
    if (typeof candidate !== 'string') {
      throw new PreviewGuardError('invalid-policy', 'allowedSchemes must contain strings only');
    }
    const trimmed = candidate.trim().toLowerCase();
    const bare = trimmed.endsWith(':') ? trimmed.slice(0, -1) : trimmed;
    if (!SCHEME_PATTERN.test(bare)) {
      throw new PreviewGuardError('invalid-policy', `allowedSchemes contains an invalid scheme: ${JSON.stringify(candidate)}`);
    }
    const normalized = `${bare}:`;
    if (!schemes.includes(normalized)) schemes.push(normalized);
  }

  const originsSource = policy.allowedOrigins ?? DEFAULT_PREVIEW_POLICY.allowedOrigins;
  if (!Array.isArray(originsSource)) {
    throw new PreviewGuardError('invalid-policy', 'allowedOrigins must be an array of origin strings');
  }
  const origins: string[] = [];
  for (const candidate of originsSource) {
    if (typeof candidate !== 'string' || candidate.trim() === '') {
      throw new PreviewGuardError('invalid-policy', 'allowedOrigins must contain non-empty strings only');
    }
    const normalized = normalizeOrigin(candidate);
    if (!origins.includes(normalized)) origins.push(normalized);
  }

  const maxUrlLength = policy.maxUrlLength ?? DEFAULT_PREVIEW_POLICY.maxUrlLength;
  if (!Number.isSafeInteger(maxUrlLength) || maxUrlLength <= 0) {
    throw new PreviewGuardError('invalid-policy', 'maxUrlLength must be a positive safe integer');
  }
  if (policy.allowOpaqueBlobOrigins !== undefined && typeof policy.allowOpaqueBlobOrigins !== 'boolean') {
    throw new PreviewGuardError('invalid-policy', 'allowOpaqueBlobOrigins must be a boolean');
  }

  return {
    allowedSchemes: schemes,
    allowedOrigins: origins,
    allowOpaqueBlobOrigins: policy.allowOpaqueBlobOrigins ?? DEFAULT_PREVIEW_POLICY.allowOpaqueBlobOrigins,
    maxUrlLength,
  };
}

/**
 * Check one source URL without touching a manifest.
 *
 * This is the synchronous half of the guard; the runtime calls it immediately
 * before constructing a worker, so a rejected URL never reaches `new Worker`.
 * @param input - Raw URL and optional policy.
 * @returns An accepted result with the parsed scheme/origin, or a rejection.
 */
export function validatePreviewUrl(input: PreviewUrlInput): PreviewUrlResult {
  let policy: ResolvedPreviewPolicy;
  try {
    policy = resolvePreviewPolicy(input.policy);
  } catch (error) {
    return rejection('invalid-policy', describeError(error));
  }

  const raw = input.url;
  if (typeof raw !== 'string') return rejection('url-not-string', 'source URL must be a string');
  if (raw.length === 0) return rejection('url-empty', 'source URL is empty');
  if (raw.length > policy.maxUrlLength) {
    return rejection('url-too-long', `source URL exceeds ${policy.maxUrlLength} characters`);
  }
  if (raw.trim() !== raw) return rejection('url-whitespace', 'source URL must not carry surrounding whitespace');
  if (CONTROL_PATTERN.test(raw)) return rejection('url-control-character', 'source URL contains control characters');
  if (raw.includes('\\')) return rejection('url-backslash', 'source URL contains a backslash');

  let decoded = raw;
  for (let round = 0; round < 3; round += 1) {
    let next: string;
    try {
      next = decodeURIComponent(decoded);
    } catch {
      return rejection('url-invalid', 'source URL contains malformed percent encoding');
    }
    if (next === decoded) break;
    decoded = next;
  }
  if (decoded.includes('\\')) return rejection('url-backslash', 'decoded source URL contains a backslash');
  if (CONTROL_PATTERN.test(decoded)) {
    return rejection('url-control-character', 'decoded source URL contains control characters');
  }

  const forbidden = findForbiddenToken(raw, decoded);
  if (forbidden !== null) {
    return rejection('forbidden-token', `source URL names ${forbidden}, which could reach a preload bridge`);
  }
  if (hasTraversalSegment(decoded)) {
    return rejection('path-traversal', 'source URL contains a parent-directory segment');
  }

  let parsed: URL;
  try {
    parsed = new URL(raw);
  } catch {
    return rejection('url-invalid', 'source URL is not a parseable URL');
  }
  const scheme = parsed.protocol.toLowerCase();
  if (ALWAYS_FORBIDDEN_SCHEMES.has(scheme)) {
    return rejection('dangerous-scheme', `${scheme} sources are never allowed`);
  }
  if (!policy.allowedSchemes.includes(scheme)) {
    return rejection('scheme-not-allowed', `scheme ${scheme} is not in the allowed source schemes`);
  }
  if (parsed.username !== '' || parsed.password !== '') {
    return rejection('url-credentials', 'source URL must not embed credentials');
  }

  const origin = originOf(parsed);
  const warnings: string[] = [];

  if (scheme === 'http:' || scheme === 'https:') {
    if (policy.allowedOrigins.length === 0) {
      return rejection('origin-required', `${scheme} sources require an explicit origin allow-list`);
    }
    if (origin === undefined || !policy.allowedOrigins.includes(origin)) {
      return rejection('origin-not-allowed', `origin ${origin ?? '(none)'} is not in the allowed origins`);
    }
  } else if (scheme === 'blob:') {
    if (origin === undefined) {
      if (!policy.allowOpaqueBlobOrigins) {
        return rejection('blob-origin-missing', 'blob source has an opaque origin; set allowOpaqueBlobOrigins to permit it');
      }
      if (policy.allowedOrigins.length > 0) {
        return rejection('origin-not-allowed', 'an opaque blob origin cannot match the allowed origins');
      }
      warnings.push('blob-opaque-origin');
    } else if (policy.allowedOrigins.length > 0 && !policy.allowedOrigins.includes(origin)) {
      return rejection('origin-not-allowed', `origin ${origin} embedded in the blob URL is not allowed`);
    }
  } else if (scheme === 'file:') {
    if (parsed.hostname !== '' && parsed.hostname.toLowerCase() !== 'localhost') {
      return rejection('file-remote-host', `file source points at remote host ${parsed.hostname}`);
    }
    if (policy.allowedOrigins.length > 0 && (origin === undefined || !policy.allowedOrigins.includes(origin))) {
      return rejection('origin-not-allowed', `origin ${origin ?? '(none)'} is not in the allowed origins`);
    }
  } else if (policy.allowedOrigins.length > 0 && (origin === undefined || !policy.allowedOrigins.includes(origin))) {
    return rejection('origin-not-allowed', `origin ${origin ?? '(none)'} is not in the allowed origins`);
  }

  return { ok: true, url: raw, scheme, ...origin === undefined ? {} : { origin }, warnings };
}

/**
 * Re-verify a packed manifest without trusting the packer.
 *
 * Every field is rechecked, the canonical digest is recomputed from the
 * embedded body, and optional file bodies are hashed and compared. A manifest
 * that fails here is never allowed near a preview worker.
 * @param manifest - Parsed manifest JSON, typed as unknown on purpose.
 * @param options - Optional file bodies and limits.
 * @returns The detached manifest, or the first rejection.
 */
export async function validatePackedManifest(
  manifest: unknown,
  options: ManifestValidationOptions = {},
): Promise<ManifestValidationResult> {
  if (!isRecord(manifest)) return rejection('manifest-invalid', 'manifest is not an object');
  const { format, version, algorithm, bytes, fileCount, entries, deletions, digest } = manifest;
  if (format !== PACK_FORMAT || version !== PACK_VERSION || algorithm !== PACK_ALGORITHM) {
    return rejection('manifest-invalid', 'manifest format, version, or algorithm is not supported');
  }
  if (!isCount(bytes) || !isCount(fileCount)) {
    return rejection('manifest-invalid', 'manifest byte total and file count must be non-negative safe integers');
  }
  if (!Array.isArray(entries)) return rejection('manifest-invalid', 'manifest entries must be an array');
  if (!Array.isArray(deletions)) return rejection('manifest-invalid', 'manifest deletions must be an array');
  if (!isHexDigest(digest)) {
    return rejection('manifest-invalid', 'manifest digest must be a lower-case hex SHA-256 value');
  }

  const parsedEntries: PackedManifestEntry[] = [];
  for (const candidate of entries) {
    if (!isRecord(candidate)) return rejection('manifest-invalid', 'manifest entry is not an object');
    const { path, size, digest: entryDigest, text } = candidate;
    if (typeof path !== 'string') return rejection('manifest-path-invalid', 'manifest entry path must be a string');
    const problem = inspectVfsPath(path);
    if (problem !== null) {
      return rejection('manifest-path-invalid', `${path} is not a canonical manifest path: ${problem.code}`);
    }
    if (isForbiddenManifestPath(path)) {
      return rejection('manifest-forbidden-path', `${path} is a preload/process path and cannot be previewed`);
    }
    if (!isCount(size) || !isHexDigest(entryDigest) || typeof text !== 'boolean') {
      return rejection('manifest-invalid', `manifest entry ${path} has invalid size, digest, or text flag`);
    }
    parsedEntries.push({ path, size, digest: entryDigest, text });
  }
  for (let index = 1; index < parsedEntries.length; index += 1) {
    const previous = parsedEntries[index - 1];
    const current = parsedEntries[index];
    if (previous === undefined || current === undefined) continue;
    if (compareVfsPaths(previous.path, current.path) >= 0) {
      return rejection('manifest-invalid', 'manifest entries must be sorted and unique by path');
    }
  }

  const parsedDeletions: string[] = [];
  for (const candidate of deletions) {
    if (typeof candidate !== 'string') return rejection('manifest-invalid', 'manifest deletion must be a string');
    const problem = inspectVfsPath(candidate);
    if (problem !== null) {
      return rejection('manifest-path-invalid', `${candidate} is not a canonical deletion path: ${problem.code}`);
    }
    parsedDeletions.push(candidate);
  }
  for (let index = 0; index < parsedDeletions.length; index += 1) {
    const current = parsedDeletions[index];
    if (current === undefined) continue;
    const previous = index === 0 ? undefined : parsedDeletions[index - 1];
    if (previous !== undefined && compareVfsPaths(previous, current) >= 0) {
      return rejection('manifest-invalid', 'manifest deletions must be sorted and unique by path');
    }
    if (parsedEntries.some((entry) => entry.path === current)) {
      return rejection('manifest-invalid', `${current} is both a packed file and a deletion`);
    }
  }

  if (fileCount !== parsedEntries.length) {
    return rejection('manifest-entry-count', `manifest counts ${fileCount} files but lists ${parsedEntries.length}`);
  }
  const total = parsedEntries.reduce((sum, entry) => sum + entry.size, 0);
  if (total !== bytes) {
    return rejection('manifest-size-mismatch', `manifest claims ${bytes} bytes but entries sum to ${total}`);
  }

  let limits: ResolvedPackLimits;
  try {
    limits = resolvePackLimits(options.limits);
  } catch (error) {
    return rejection('manifest-invalid', describeError(error));
  }
  if (parsedEntries.length > limits.maxFiles
    || parsedEntries.some((entry) => entry.size > limits.maxFileBytes)
    || bytes > limits.maxTotalBytes) {
    return rejection('manifest-limit-exceeded', 'manifest exceeds the configured pack limits');
  }

  let recomputed: string;
  try {
    recomputed = await sha256Hex(canonicalManifestBody({
      format: PACK_FORMAT,
      version: PACK_VERSION,
      algorithm: PACK_ALGORITHM,
      bytes,
      fileCount,
      entries: parsedEntries,
      deletions: parsedDeletions,
    }));
  } catch (error) {
    return rejection('manifest-invalid', `cannot recompute the manifest digest: ${describeError(error)}`);
  }
  if (recomputed !== digest) {
    return rejection('manifest-digest-mismatch', `manifest digest ${digest} does not match the recomputed ${recomputed}`);
  }

  const verified: PackedManifest = {
    format: PACK_FORMAT,
    version: PACK_VERSION,
    algorithm: PACK_ALGORITHM,
    bytes,
    fileCount,
    entries: parsedEntries,
    deletions: parsedDeletions,
    digest,
  };

  if (options.files !== undefined) {
    const provided = normalizeFileCollection(options.files);
    if (provided === null) return rejection('manifest-invalid', 'file bodies are not a path-to-bytes collection');
    if (provided.size !== parsedEntries.length) {
      return rejection('manifest-file-mismatch', `manifest lists ${parsedEntries.length} files but ${provided.size} were supplied`);
    }
    for (const entry of parsedEntries) {
      const body = provided.get(entry.path);
      if (body === undefined) return rejection('manifest-file-mismatch', `supplied files lack ${entry.path}`);
      if (body.byteLength !== entry.size) {
        return rejection('manifest-file-mismatch', `${entry.path} is ${body.byteLength} bytes, manifest says ${entry.size}`);
      }
      let fileDigest: string;
      try {
        fileDigest = await sha256Hex(body);
      } catch (error) {
        return rejection('manifest-invalid', `cannot hash ${entry.path}: ${describeError(error)}`);
      }
      if (fileDigest !== entry.digest) {
        return rejection('manifest-file-mismatch', `${entry.path} digest does not match the manifest`);
      }
    }
  }

  return { ok: true, manifest: verified, warnings: [] };
}

/**
 * Validate a source URL and, when supplied, its packed manifest.
 * @param input - URL, policy, optional manifest/digest/files/limits.
 * @returns An accepted result carrying the verified manifest, or a rejection.
 */
export async function validatePreviewSource(input: PreviewSourceInput): Promise<PreviewGuardResult> {
  const urlResult = validatePreviewUrl({ url: input.url, policy: input.policy });
  if (!urlResult.ok) return urlResult;

  if (input.manifest === undefined) {
    if (input.expectedDigest !== undefined) {
      return rejection('manifest-invalid', 'expectedDigest requires a manifest to verify');
    }
    return {
      ok: true,
      url: urlResult.url,
      scheme: urlResult.scheme,
      ...urlResult.origin === undefined ? {} : { origin: urlResult.origin },
      warnings: urlResult.warnings,
    };
  }

  const manifestResult = await validatePackedManifest(input.manifest, {
    limits: input.limits,
    ...input.files === undefined ? {} : { files: input.files },
  });
  if (!manifestResult.ok) return manifestResult;
  if (input.expectedDigest !== undefined && manifestResult.manifest.digest !== input.expectedDigest) {
    return rejection(
      'manifest-digest-mismatch',
      `manifest digest ${manifestResult.manifest.digest} does not match expected ${input.expectedDigest}`,
    );
  }
  return {
    ok: true,
    url: urlResult.url,
    scheme: urlResult.scheme,
    ...urlResult.origin === undefined ? {} : { origin: urlResult.origin },
    manifest: manifestResult.manifest,
    warnings: [...urlResult.warnings, ...manifestResult.warnings],
  };
}

/**
 * Validate and throw on rejection.
 * @throws {@link PreviewGuardError} carrying the rejection code.
 */
export async function assertPreviewSource(
  input: PreviewSourceInput,
): Promise<Extract<PreviewGuardResult, { readonly ok: true }>> {
  const result = await validatePreviewSource(input);
  if (!result.ok) throw new PreviewGuardError(result.code, result.message);
  return result;
}

interface Rejection {
  readonly ok: false;
  readonly code: PreviewRejectionCode;
  readonly message: string;
}

function rejection(code: PreviewRejectionCode, message: string): Rejection {
  return { ok: false, code, message };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

function normalizeOrigin(value: string): string {
  return value.trim().toLowerCase().replace(TRAILING_SLASHES, '');
}

/** Best-effort origin for standard, blob, and custom schemes. */
function originOf(parsed: URL): string | undefined {
  if (parsed.origin !== '' && parsed.origin !== 'null') return parsed.origin.toLowerCase();
  if (parsed.host !== '') return `${parsed.protocol}//${parsed.host}`.toLowerCase();
  return undefined;
}

function findForbiddenToken(raw: string, decoded: string): string | null {
  const haystacks = raw === decoded ? [decoded] : [decoded, raw];
  for (const pattern of FORBIDDEN_TOKEN_PATTERNS) {
    for (const haystack of haystacks) {
      const match = pattern.exec(haystack);
      if (match !== null) return match[0].trim() || pattern.source;
    }
  }
  return null;
}

function hasTraversalSegment(decoded: string): boolean {
  const withoutScheme = decoded.replace(SCHEME_PREFIX, '');
  const pathPart = withoutScheme.split('?')[0]?.split('#')[0] ?? '';
  return pathPart.split('/').some((segment) => segment === '..');
}

/**
 * Manifest paths that look like Electron internals. Preview content has no
 * legitimate reason to ship a `preload.js`, a CommonJS `require` shim, a
 * native addon, or a `nodeIntegration` bridge.
 */
function isForbiddenManifestPath(path: string): boolean {
  return path.toLowerCase().split('/').some((segment) =>
    segment.includes('preload')
    || segment.includes('nodeintegration')
    || segment === 'require'
    || segment.startsWith('require.')
    || segment.endsWith('.node')
    || segment === 'process.binding'
    || segment.startsWith('process.binding.'));
}

function normalizeFileCollection(files: ManifestFileCollection): Map<string, Uint8Array> | null {
  const map = new Map<string, Uint8Array>();
  if (typeof files === 'object' && files !== null && typeof (files as { readonly [Symbol.iterator]?: unknown })[Symbol.iterator] === 'function') {
    for (const pair of files as Iterable<readonly [unknown, unknown]>) {
      if (!Array.isArray(pair) || pair.length !== 2) return null;
      const [path, bytes] = pair as readonly [unknown, unknown];
      if (typeof path !== 'string' || !(bytes instanceof Uint8Array)) return null;
      map.set(path, new Uint8Array(bytes));
    }
    return map;
  }
  if (typeof files === 'object' && files !== null && !Array.isArray(files)) {
    for (const [path, bytes] of Object.entries(files as Record<string, unknown>)) {
      if (!(bytes instanceof Uint8Array)) return null;
      map.set(path, new Uint8Array(bytes));
    }
    return map;
  }
  return null;
}
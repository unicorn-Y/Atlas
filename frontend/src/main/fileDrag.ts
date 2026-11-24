import { realpathSync, statSync } from 'node:fs';
import path from 'node:path';
import type { DroppedPathAccepted, DroppedPathRejected, FileDragValidationResult } from '../shared/ipc.js';

export const MAX_DROPPED_PATHS = 32;
const MAX_PATH_LENGTH = 4096;

const grantedRoots = new Set<string>();

/**
 * Explicitly authorize a directory for future drops. Only user-driven choices (the
 * native folder picker) and tests call this; dragging itself can never grant a root.
 * Returns the canonical root, or null when the argument is not an existing directory.
 */
export function grantDropRoot(root: unknown): string | null {
  if (typeof root !== 'string' || !path.isAbsolute(root) || root.includes('\0')) return null;
  try {
    const canonical = realpathSync(root);
    if (!statSync(canonical).isDirectory()) return null;
    grantedRoots.add(normalizeForCompare(canonical));
    return canonical;
  } catch {
    return null;
  }
}

/** Canonical roots explicitly authorized by the user for this session. */
export function grantedDropRoots(): string[] {
  return [...grantedRoots];
}

/** Tests and data-root switches can drop session grants without touching the filesystem. */
export function clearGrantedDropRoots(): void {
  grantedRoots.clear();
}

function normalizeForCompare(value: string): string {
  return process.platform === 'win32' ? value.toLowerCase() : value;
}

function canonicalRoot(value: string): string {
  const root = realpathSync(value);
  if (!statSync(root).isDirectory()) throw new Error('工作区路径不是目录。');
  return root;
}

function isInside(root: string, candidate: string): boolean {
  const relative = path.relative(root, candidate);
  if (relative === '') return true;
  return relative !== '..' && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative);
}

function rejection(raw: unknown, reason: string): DroppedPathRejected {
  return { path: typeof raw === 'string' ? raw.slice(0, MAX_PATH_LENGTH) : String(raw).slice(0, 64), reason };
}

/**
 * Validate a multi-path drop against a trusted workspace root and/or roots the user
 * explicitly authorized. Paths are canonicalized (so `..` and symlink escapes are
 * resolved before the containment check), must exist, and are never opened or read.
 * Invalid paths are reported per item instead of silently entering the draft.
 */
export function validateDroppedPaths(
  request: unknown,
  authorizedRoots: readonly string[] = [],
): FileDragValidationResult {
  if (!request || typeof request !== 'object') throw new Error('拖入路径请求无效。');
  const payload = request as Record<string, unknown>;
  if (!Array.isArray(payload.paths)) throw new Error('拖入路径请求无效。');
  if (payload.paths.length === 0) throw new Error('没有可校验的拖入路径。');
  if (payload.paths.length > MAX_DROPPED_PATHS) throw new Error(`一次最多校验 ${MAX_DROPPED_PATHS} 个拖入路径。`);
  if (payload.workspaceRoot !== undefined && typeof payload.workspaceRoot !== 'string') throw new Error('工作区路径必须是字符串。');

  const roots: string[] = [];
  const seenRoots = new Set<string>();
  const addRoot = (root: string) => {
    if (!path.isAbsolute(root) || root.includes('\0')) throw new Error('工作区路径必须是绝对路径。');
    const canonical = canonicalRoot(root);
    const normalized = normalizeForCompare(canonical);
    if (seenRoots.has(normalized)) return;
    seenRoots.add(normalized);
    roots.push(canonical);
  };
  for (const root of authorizedRoots) {
    try {
      addRoot(root);
    } catch {
      // A stale session grant is ignored; the other roots still apply.
    }
  }
  if (payload.workspaceRoot !== undefined && payload.workspaceRoot !== '') addRoot(payload.workspaceRoot);

  const accepted: DroppedPathAccepted[] = [];
  const rejected: DroppedPathRejected[] = [];
  const seenPaths = new Set<string>();
  for (const item of payload.paths) {
    if (typeof item !== 'string') { rejected.push(rejection(item, '路径必须是字符串。')); continue; }
    if (item.length === 0 || item.length > MAX_PATH_LENGTH) { rejected.push(rejection(item, '路径长度无效。')); continue; }
    if (item.includes('\0')) { rejected.push(rejection(item, '路径包含非法字符。')); continue; }
    if (!path.isAbsolute(item)) { rejected.push(rejection(item, '必须是绝对路径。')); continue; }
    let canonical: string;
    let kind: 'file' | 'directory';
    let size = 0;
    try {
      canonical = realpathSync(item);
      const info = statSync(canonical);
      if (info.isFile()) { kind = 'file'; size = info.size; }
      else if (info.isDirectory()) kind = 'directory';
      else { rejected.push(rejection(item, '只支持文件或文件夹。')); continue; }
      if (roots.length === 0 || !roots.some((root) => isInside(root, canonical))) {
        rejected.push(rejection(item, '路径不在授权工作区内。'));
        continue;
      }
      const normalized = normalizeForCompare(canonical);
      if (seenPaths.has(normalized)) { rejected.push(rejection(item, '重复的路径。')); continue; }
      seenPaths.add(normalized);
      accepted.push({
        path: canonical,
        name: path.basename(canonical),
        kind,
        size,
      });
    } catch {
      rejected.push(rejection(item, '路径不存在或无法访问。'));
    }
  }
  return { accepted, rejected };
}
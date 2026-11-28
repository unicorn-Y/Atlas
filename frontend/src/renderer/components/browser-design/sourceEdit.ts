/**
 * Source-edit client for the design inspector.
 *
 * The backend owns the write path: it resolves paths inside the authorized
 * project, builds the replacement text (``<property>: var(--token)``), returns
 * ``original_text``/``sha256``/``patch`` on a dry run and only applies after a
 * confirmation token derived from that exact preview. Nothing here builds
 * arbitrary CSS or JavaScript; these helpers only shape the suggestion payload
 * and map responses onto camelCase UI state.
 */

import type { DesignSuggestion, SourceCandidate } from './elementInspector';

export const DESIGN_STYLESHEET_EXTENSIONS = ['.css', '.scss', '.sass', '.less'] as const;

export interface DesignEdit {
  path: string;
  line: number | null;
  property: string;
  token: string;
  current: string;
}

export interface DesignEditResult {
  line: number;
  property: string;
  before: string;
  after: string;
}

export interface DesignFilePlan {
  path: string;
  line: number;
  originalSha256: string;
  newSha256: string;
  originalText: string;
  patch: string;
  changed: boolean;
  edits: DesignEditResult[];
}

export interface DesignApplyPlan {
  dryRun: boolean;
  changed: boolean;
  confirmToken: string;
  planDigest: string;
  editCount: number;
  files: DesignFilePlan[];
  filesWritten: string[];
  projectPath: string;
}

export interface DesignTransaction {
  changed: boolean;
  confirmed: boolean;
  transactionId: string;
  filesWritten: string[];
  backupDir: string;
  patch: string;
}

export interface DesignRollbackResult {
  transactionId: string;
  restored: string[];
  skipped: string[];
  projectPath: string;
}

export interface DesignApplyRequestBody {
  project_path: string;
  dry_run: boolean;
  confirm: string;
  expected_sha256: Record<string, string>;
  edits: Array<Omit<DesignEdit, 'line'> & { line: number | null }>;
}

const PROPERTY_RE = /^-?[a-z][a-z0-9-]{0,40}$/;
const TOKEN_RE = /^--[A-Za-z0-9_-]{1,80}$/;
const MAX_APPLIED_FILES = 20;
const MAX_APPLIED_EDITS = 50;

function asString(value: unknown, limit: number): string {
  return String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, limit);
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function finiteNumber(value: unknown, fallback = 0): number {
  const number = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(number) ? number : fallback;
}

function positiveInteger(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 1) return null;
  return value;
}

/** Stylesheet paths are the only files the backend will rewrite. */
export function isStylesheetPath(path: string): boolean {
  const clean = path.trim().toLowerCase().split(/[?#]/)[0];
  return DESIGN_STYLESHEET_EXTENSIONS.some((extension) => clean.endsWith(extension));
}

export function isValidDesignProperty(value: string): boolean {
  return PROPERTY_RE.test(value.trim().toLowerCase());
}

export function isValidDesignToken(value: string): boolean {
  return TOKEN_RE.test(value.trim());
}

/** Candidate kinds that can plausibly host the declaration a suggestion targets. */
export function candidateKindsForSuggestion(kind: string): string[] {
  switch (kind) {
    case 'replace-hardcoded-color':
      return ['color'];
    case 'replace-hardcoded-spacing':
    case 'replace-hardcoded-radius':
      return ['spacing'];
    case 'replace-hardcoded-font':
      return ['class', 'color', 'spacing'];
    default:
      return ['class', 'color', 'spacing'];
  }
}

/** Pick the nearest source location that can carry this suggestion. */
export function pickSuggestionCandidate(
  suggestion: DesignSuggestion,
  candidates: SourceCandidate[],
): SourceCandidate | null {
  const kinds = candidateKindsForSuggestion(suggestion.kind);
  return candidates.find((candidate) => (
    candidate.line > 0
    && isStylesheetPath(candidate.path)
    && kinds.includes(candidate.kind)
  )) ?? null;
}

/** Build one backend edit; null when the suggestion cannot form a safe edit. */
export function createDesignEdit(
  suggestion: DesignSuggestion,
  candidate: SourceCandidate,
  line: number | null = candidate.line,
): DesignEdit | null {
  if (!isStylesheetPath(candidate.path)) return null;
  const property = suggestion.property.trim().toLowerCase();
  const token = suggestion.token.trim();
  if (!isValidDesignProperty(property) || !isValidDesignToken(token)) return null;
  return {
    path: candidate.path,
    line: positiveInteger(line),
    property,
    token,
    current: asString(suggestion.current, 200),
  };
}

/** Build de-duplicated edits for every suggestion that has a usable target. */
export function buildDesignEdits(
  suggestions: DesignSuggestion[],
  candidates: SourceCandidate[],
): DesignEdit[] {
  const edits: DesignEdit[] = [];
  const seen = new Set<string>();
  for (const suggestion of suggestions) {
    const candidate = pickSuggestionCandidate(suggestion, candidates);
    if (!candidate) continue;
    const edit = createDesignEdit(suggestion, candidate);
    if (!edit) continue;
    const key = `${edit.path}:${edit.line ?? ''}:${edit.property}:${edit.token}`;
    if (seen.has(key)) continue;
    seen.add(key);
    edits.push(edit);
    if (edits.length >= MAX_APPLIED_EDITS) break;
  }
  return edits;
}

export function createApplyRequestBody(
  projectPath: string,
  edits: DesignEdit[],
  options: {
    dryRun?: boolean;
    confirm?: string;
    expectedSha256?: Record<string, string>;
  } = {},
): DesignApplyRequestBody {
  const bounded = edits.slice(0, MAX_APPLIED_EDITS).map((edit) => ({
    path: edit.path,
    line: edit.line,
    property: edit.property,
    token: edit.token,
    current: edit.current.slice(0, 200),
  }));
  return {
    project_path: projectPath,
    dry_run: options.dryRun !== false,
    confirm: options.confirm ?? '',
    expected_sha256: options.expectedSha256 ?? {},
    edits: bounded,
  };
}

/** Apply request for a previewed plan: token + hashes travel back together. */
export function createConfirmRequestBody(
  projectPath: string,
  edits: DesignEdit[],
  plan: DesignApplyPlan,
): DesignApplyRequestBody {
  return createApplyRequestBody(projectPath, edits, {
    dryRun: false,
    confirm: plan.confirmToken,
    expectedSha256: expectedSha256FromPlan(plan),
  });
}

export function expectedSha256FromPlan(plan: DesignApplyPlan): Record<string, string> {
  const hashes: Record<string, string> = {};
  for (const file of plan.files.slice(0, MAX_APPLIED_FILES)) {
    if (file.path && file.originalSha256) hashes[file.path] = file.originalSha256;
  }
  return hashes;
}

export function toDesignApplyPlan(raw: unknown, projectPath: string): DesignApplyPlan {
  const source = asRecord(raw);
  const files = asArray(source.files).map((item): DesignFilePlan => {
    const row = asRecord(item);
    return {
      path: asString(row.path, 4096),
      line: Math.max(0, Math.floor(finiteNumber(row.line))),
      originalSha256: asString(row.original_sha256 ?? row.originalSha256, 128),
      newSha256: asString(row.new_sha256 ?? row.newSha256, 128),
      originalText: String(row.original_text ?? row.originalText ?? ''),
      patch: String(row.patch ?? ''),
      changed: row.changed === true,
      edits: asArray(row.edits).map((entry): DesignEditResult => {
        const edit = asRecord(entry);
        return {
          line: Math.max(0, Math.floor(finiteNumber(edit.line))),
          property: asString(edit.property, 64),
          before: asString(edit.before, 200),
          after: asString(edit.after, 200),
        };
      }),
    };
  }).filter((file) => file.path);
  return {
    dryRun: source.dry_run === true || source.dryRun === true,
    changed: source.changed === true,
    confirmToken: asString(source.confirm_token ?? source.confirmToken, 256),
    planDigest: asString(source.plan_digest ?? source.planDigest, 64),
    editCount: Math.max(0, Math.floor(finiteNumber(source.edit_count ?? source.editCount, files.reduce((sum, file) => sum + file.edits.length, 0)))),
    files,
    filesWritten: asArray(source.files_written ?? source.filesWritten).map((value) => asString(value, 4096)).filter(Boolean),
    projectPath,
  };
}

export function toDesignTransaction(raw: unknown): DesignTransaction {
  const source = asRecord(raw);
  const files = asArray(source.files);
  return {
    changed: source.changed === true,
    confirmed: source.confirmed === true,
    transactionId: asString(source.transaction_id ?? source.transactionId, 128),
    filesWritten: asArray(source.files_written ?? source.filesWritten).map((value) => asString(value, 4096)).filter(Boolean),
    backupDir: asString(source.backup_dir ?? source.backupDir, 4096),
    patch: files.map((item) => String(asRecord(item).patch ?? '')).filter(Boolean).join('\n'),
  };
}

export function createRollbackRequestBody(
  projectPath: string,
  transactionId: string,
  options: { force?: boolean } = {},
): { project_path: string; transaction_id: string; confirm: boolean; force: boolean } {
  return {
    project_path: projectPath,
    transaction_id: transactionId,
    confirm: true,
    force: options.force === true,
  };
}

export function toDesignRollbackResult(raw: unknown, fallbackId = ''): DesignRollbackResult {
  const source = asRecord(raw);
  return {
    transactionId: asString(source.transaction_id ?? source.transactionId, 128) || fallbackId,
    restored: asArray(source.restored).map((value) => asString(value, 4096)).filter(Boolean),
    skipped: asArray(source.skipped).map((value) => asString(value, 4096)).filter(Boolean),
    projectPath: asString(source.project_path ?? source.projectPath, 4096),
  };
}

/** Full patch preview for the confirmation card; bounded for the panel. */
export function formatApplyPreview(plan: DesignApplyPlan): string {
  if (!plan.files.length) return '';
  return plan.files
    .map((file) => file.patch || `--- a/${file.path}\n+++ b/${file.path}\n（无差异）`)
    .join('\n')
    .slice(0, 12_000);
}
/** Legacy history scan candidates: workspace/device columns and bounded filtering. */

export interface MigrationSessionLike {
  readonly key: string;
  readonly title: string;
  readonly modified_at?: string;
  readonly message_count?: number;
  readonly preview?: string;
  readonly imported?: boolean;
  /** Optional workspace label once the scanner reports one. */
  readonly workspace?: string;
  readonly device?: string;
  readonly source?: string;
}

export interface MigrationCandidate extends MigrationSessionLike {
  readonly messageCount: number;
  readonly workspaceLabel: string;
  readonly deviceLabel: string;
}

export interface MigrationFilter {
  readonly workspace?: string;
  readonly query?: string;
  readonly limit?: number;
}

export const DEFAULT_MIGRATION_LIMIT = 50;
export const MAX_MIGRATION_LIMIT = 500;

/** Last path segment of a workspace, keeping the full path as title text. */
export function workspaceLabel(workspace: string | undefined): string {
  const value = String(workspace ?? '').trim();
  if (!value) return '未知工作区';
  const parts = value.split(/[\\/]+/).filter(Boolean);
  return parts[parts.length - 1] || value;
}

export function normalizeMigrationSession(session: MigrationSessionLike): MigrationCandidate {
  return {
    ...session,
    messageCount: Number.isFinite(session.message_count) ? Math.max(0, Number(session.message_count)) : 0,
    workspaceLabel: workspaceLabel(session.workspace),
    deviceLabel: String(session.device ?? '').trim() || '本机',
  };
}

/**
 * Filter by workspace label (case-insensitive contains) and free text over
 * title/preview, then apply the visible-row limit.
 */
export function filterMigrationCandidates(
  sessions: readonly MigrationSessionLike[],
  filter: MigrationFilter = {},
): MigrationCandidate[] {
  const workspace = filter.workspace?.trim().toLocaleLowerCase() ?? '';
  const query = filter.query?.trim().toLocaleLowerCase() ?? '';
  const limit = Math.min(MAX_MIGRATION_LIMIT, Math.max(1, Math.floor(filter.limit ?? DEFAULT_MIGRATION_LIMIT)));
  return sessions
    .map(normalizeMigrationSession)
    .filter((session) => {
      if (workspace && !session.workspaceLabel.toLocaleLowerCase().includes(workspace)) return false;
      if (!query) return true;
      return `${session.title} ${session.preview ?? ''} ${session.workspaceLabel} ${session.deviceLabel}`
        .toLocaleLowerCase()
        .includes(query);
    })
    .slice(0, limit);
}

/** Distinct workspace labels for the filter dropdown, sorted for scanning. */
export function migrationWorkspaces(sessions: readonly MigrationSessionLike[]): string[] {
  return [...new Set(sessions.map((session) => workspaceLabel(session.workspace)))]
    .sort((left, right) => left.localeCompare(right));
}

/** Candidate summary for the card header. */
export function migrationSummary(sessions: readonly MigrationSessionLike[], checked: ReadonlySet<string>): string {
  const imported = sessions.filter((session) => session.imported).length;
  const messages = sessions.reduce((sum, session) => sum + Math.max(0, Number(session.message_count ?? 0)), 0);
  return `${sessions.length} 段会话 · ${messages} 条文本消息 · 已选 ${checked.size} 段${imported ? ` · ${imported} 段已导入` : ''}`;
}

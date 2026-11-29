import { describe, expect, it } from 'vitest';
import {
  DEFAULT_MIGRATION_LIMIT, filterMigrationCandidates, migrationSummary, migrationWorkspaces,
  normalizeMigrationSession, workspaceLabel,
} from './migrationCandidates';

const sessions = [
  { key: 'a', title: 'Alpha 会话', workspace: 'C:/work/atlas', device: '本机', message_count: 10, preview: '导出失败' },
  { key: 'b', title: 'Beta 会话', workspace: 'C:/work/other', device: 'home-pc', message_count: 3, preview: 'slow export' },
  { key: 'c', title: 'Claude 会话', message_count: 1 },
];

describe('migration candidates', () => {
  it('derives workspace and device labels', () => {
    expect(workspaceLabel('C:/work/atlas')).toBe('atlas');
    expect(workspaceLabel('')).toBe('未知工作区');
    expect(normalizeMigrationSession(sessions[2])).toMatchObject({ workspaceLabel: '未知工作区', deviceLabel: '本机', messageCount: 1 });
  });

  it('filters by workspace and free text with a limit', () => {
    expect(filterMigrationCandidates(sessions, { workspace: 'atlas' }).map((item) => item.key)).toEqual(['a']);
    expect(filterMigrationCandidates(sessions, { query: '导出' }).map((item) => item.key)).toEqual(['a']);
    expect(filterMigrationCandidates(sessions, { query: 'slow' }).map((item) => item.key)).toEqual(['b']);
    expect(filterMigrationCandidates(sessions, { limit: 1 })).toHaveLength(1);
    expect(filterMigrationCandidates(sessions)).toHaveLength(Math.min(DEFAULT_MIGRATION_LIMIT, 3));
  });

  it('lists distinct workspace labels and a checked summary', () => {
    expect(migrationWorkspaces(sessions).sort()).toEqual(['atlas', 'other', '未知工作区'].sort());
    expect(migrationSummary(sessions, new Set(['a']))).toContain('已选 1 段');
  });
});

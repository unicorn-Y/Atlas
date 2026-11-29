// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest';
import { filterProjectRows, type ProjectManagementRow } from './ProjectManagementPanel';

const rows: ProjectManagementRow[] = [
  { project_id: 'a', name: 'Alpha', workspace_path: 'C:/a', device: 'local', status: 'active', pinned: false, conversation_count: 4, last_active_at: 200, idle_days: 1, unused: false, missing_directory: false, idle_90d: false },
  { project_id: 'b', name: 'Beta', workspace_path: 'D:/b', device: 'local', status: 'archived', pinned: true, conversation_count: 0, last_active_at: null, idle_days: null, unused: true, missing_directory: true, idle_90d: false },
  { project_id: 'c', name: 'Gamma', workspace_path: 'ssh://box/c', device: 'ssh:box', status: 'active', pinned: false, conversation_count: 1, last_active_at: 100, idle_days: 120, unused: false, missing_directory: false, idle_90d: true },
];

describe('project management rows', () => {
  it('pins first and sorts by recent activity', () => {
    expect(filterProjectRows(rows, 'all', '', 'recent').map((row) => row.project_id)).toEqual(['b', 'a', 'c']);
    expect(filterProjectRows(rows, 'all', '', 'name').map((row) => row.project_id)).toEqual(['b', 'a', 'c']);
    expect(filterProjectRows(rows, 'all', '', 'idle').map((row) => row.project_id)).toEqual(['b', 'c', 'a']);
  });

  it('filters by usage, missing directory, idle and search text', () => {
    expect(filterProjectRows(rows, 'unused', '', 'recent').map((row) => row.project_id)).toEqual(['b']);
    expect(filterProjectRows(rows, 'missing', '', 'recent').map((row) => row.project_id)).toEqual(['b']);
    expect(filterProjectRows(rows, 'idle90', '', 'recent').map((row) => row.project_id)).toEqual(['c']);
    expect(filterProjectRows(rows, 'active', 'gamma', 'recent').map((row) => row.project_id)).toEqual(['c']);
    expect(filterProjectRows(rows, 'archived', 'alpha', 'recent')).toEqual([]);
    expect(filterProjectRows(rows, 'all', 'ssh', 'recent').map((row) => row.project_id)).toEqual(['c']);
  });
});
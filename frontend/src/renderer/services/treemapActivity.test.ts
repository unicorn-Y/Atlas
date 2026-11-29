import { describe, expect, it } from 'vitest';
import {
  buildActivityTree,
  classifyActivityOperation,
  extractLiveToolActivity,
  extractToolActivity,
  layoutActivityTiles,
  summarizeActivity,
} from './treemapActivity';

const messages = [
  { id: 'u1', role: 'user', content: 'fix it' },
  {
    id: 'a1', role: 'assistant', content: '', created_at: '2026-11-29T10:00:00Z',
    metadata: {
      tool_calls: [
        { id: 'c1', function: { name: 'read_file', arguments: '{"path":"src/app.ts"}' } },
        { id: 'c2', function: { name: 'edit_file', arguments: '{"file_path":"src/app.ts"}' } },
        { id: 'c3', function: { name: 'search_files', arguments: '{"path":"src/lib"}' } },
        { id: 'c4', function: { name: 'write_file', arguments: '{"path":"docs/readme.md"}' } },
      ],
    },
  },
  { id: 'u2', role: 'user', content: 'next' },
  {
    id: 'a2', role: 'assistant', content: '',
    metadata: {
      tool_calls: [
        { id: 'c5', function: { name: 'read_file', arguments: '{"path":"src/new.ts"}' } },
        { id: 'c6', function: { name: 'delete_file', arguments: '{"path":"src/old.ts"}' } },
      ],
    },
  },
];

describe('treemap activity model', () => {
  it('classifies tool calls into read/search/write/create/delete', () => {
    expect(classifyActivityOperation('read_file')).toBe('read');
    expect(classifyActivityOperation('Grep')).toBe('search');
    expect(classifyActivityOperation('edit_file')).toBe('write');
    expect(classifyActivityOperation('create_file')).toBe('create');
    expect(classifyActivityOperation('delete_file')).toBe('delete');
    expect(classifyActivityOperation('terminal')).toBeNull();
  });

  it('extracts turn-scoped events from durable tool calls', () => {
    const all = extractToolActivity(messages, { workspace: 'C:/repo' });
    expect(all.map((event) => event.path)).toEqual([
      'src/app.ts', 'src/app.ts', 'src/lib', 'docs/readme.md', 'src/new.ts', 'src/old.ts',
    ]);
    expect(all.map((event) => event.turnIndex)).toEqual([0, 0, 0, 0, 1, 1]);
    const current = extractToolActivity(messages, { workspace: 'C:/repo', scope: 'current-turn' });
    expect(current.map((event) => event.path)).toEqual(['src/new.ts', 'src/old.ts']);
    const summary = summarizeActivity(all);
    expect(summary.files).toBe(5);
    expect(summary.views).toBe(3);
    expect(summary.diff).toBe(3);
    expect(summary.weight).toBe(1 + 3 + 1 + 3 + 1 + 5);
  });

  it('builds weighted directory tree and squarified tiles', () => {
    const events = extractToolActivity(messages);
    const tree = buildActivityTree(events, 'repo');
    expect(tree.weight).toBe(14);
    const src = tree.children.find((node) => node.name === 'src');
    expect(src?.weight).toBe(11);
    expect(src?.children.map((node) => node.name).sort()).toEqual(['app.ts', 'lib', 'new.ts', 'old.ts']);
    const tiles = layoutActivityTiles(tree.children, { x: 0, y: 0, width: 100, height: 100 });
    expect(tiles.length).toBe(tree.children.length);
    expect(tiles.reduce((sum, tile) => sum + tile.rect.width * tile.rect.height, 0)).toBeCloseTo(10_000, 0);
  });

  it('returns no events for non-tool messages', () => {
    expect(extractToolActivity([{ role: 'assistant', content: 'hello' }])).toEqual([]);
  });

  it('reads live run tool events before persistence', () => {
    const live = extractLiveToolActivity([
      { id: 'e1', type: 'tool.started', data: { tool_call_id: 'call-1', name: 'read_file', arguments: '{"path":"src/live.ts"}' } },
      { id: 'e2', type: 'tool.completed', data: { tool_call_id: 'call-1', name: 'read_file' } },
      { id: 'e3', type: 'tool.started', data: { tool_call_id: 'call-2', name: 'edit_file', arguments: { file_path: 'src/live.ts' } } },
    ], { workspace: 'C:/repo', turnIndex: 2 });
    expect(live).toHaveLength(2);
    expect(live[0]).toMatchObject({ path: 'src/live.ts', operation: 'read', turnIndex: 2 });
    expect(live[1]).toMatchObject({ operation: 'write', weight: 3 });
  });
});
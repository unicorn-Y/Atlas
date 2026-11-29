import { describe, expect, it } from 'vitest';
import { buildSuggestionRows, type MentionItem } from './Composer';

const mention = (id: string, label: string, group: string, groupLabel: string, groupCurrent = false): MentionItem => ({
  kind: 'conversation', id, label, group, groupLabel, groupCurrent,
});

const candidates: MentionItem[] = [
  mention('a1', 'Alpha one', 'project:alpha', '当前 · Alpha project', true),
  mention('a2', 'Alpha two', 'project:alpha', '当前 · Alpha project', true),
  mention('b1', 'Beta one', 'project:beta', 'Beta project'),
];

describe('grouped mention suggestion rows', () => {
  it('renders a header per project with the current project first and counts', () => {
    const rows = buildSuggestionRows(candidates, {});
    expect(rows[0]).toMatchObject({ type: 'group', label: '当前 · Alpha project', current: true, count: 2, collapsed: false });
    expect(rows[1]).toMatchObject({ type: 'item', index: 0 });
    expect(rows[2]).toMatchObject({ type: 'item', index: 1 });
    expect(rows[3]).toMatchObject({ type: 'group', label: 'Beta project', current: false, count: 1 });
    expect(rows[4]).toMatchObject({ type: 'item', index: 2 });
  });

  it('keeps a collapsed group header and renumbers visible keyboard items', () => {
    const rows = buildSuggestionRows(candidates, { 'project:alpha': true });
    expect(rows[0]).toMatchObject({ type: 'group', collapsed: true, label: '当前 · Alpha project' });
    expect(rows.filter((row) => row.type === 'item').map((row) => row.index)).toEqual([0]);
    expect(rows.map((row) => row.type === 'item' ? row.item.label : row.label)).toEqual(['当前 · Alpha project', 'Beta project', 'Beta one']);
  });
});

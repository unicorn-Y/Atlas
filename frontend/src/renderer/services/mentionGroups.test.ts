import { describe, expect, it } from 'vitest';
import { groupConversationMentions, type ConversationMentionCandidate, type MentionProjectSummary } from './mentionGroups';

const conversation = (id: string, title: string, updated_at: string, workspace = 'C:/work/a'): ConversationMentionCandidate => ({ id, title, updated_at, workspace });
const project = (id: string, name: string, workspace_path: string, conversation_ids: string[], updated_at = '2026-01-01'): MentionProjectSummary => ({ project_id: id, name, workspace_path, conversation_ids, updated_at });

const conversations: ConversationMentionCandidate[] = [
  conversation('active', 'Current task', '2026-11-28T10:00:00Z', 'C:/work/shared'),
  conversation('a1', 'Alpha one', '2026-11-28T09:00:00Z', 'C:/work/shared'),
  conversation('a2', 'Alpha two', '2026-11-27T09:00:00Z', 'C:/work/shared'),
  conversation('b1', 'Beta one', '2026-11-28T11:00:00Z', 'C:/work/shared'),
  conversation('b2', 'Beta two', '2026-11-26T09:00:00Z', 'C:/work/shared'),
  conversation('solo', 'Solo workspace task', '2026-11-25T09:00:00Z', 'C:/work/solo'),
  { ...conversation('archived', 'Archived task', '2026-11-29T09:00:00Z', 'C:/work/a'), archived: true },
];
const projects: MentionProjectSummary[] = [
  project('alpha', 'Alpha project', 'C:/work/shared', ['active', 'a1', 'a2']),
  project('beta', 'Beta project', 'C:/work/shared', ['b1', 'b2']),
];

describe('conversation mention grouping', () => {
  it('puts the active conversation project first even when another project is newer', () => {
    const groups = groupConversationMentions(conversations, projects, { activeConversationId: 'active', activeWorkspace: 'C:/work/shared' });
    expect(groups.map((group) => group.id)).toEqual(['project:alpha', 'project:beta', 'workspace:C:/work/solo']);
    expect(groups[0].current).toBe(true);
    expect(groups[0].items.map((item) => item.id)).toEqual(['a1', 'a2']);
    expect(groups[1].items.map((item) => item.id)).toEqual(['b1', 'b2']);
  });

  it('keeps same-directory projects in separate groups', () => {
    const groups = groupConversationMentions(conversations, projects, { activeConversationId: 'active', activeWorkspace: 'C:/work/shared' });
    expect(groups.find((group) => group.id === 'project:alpha')?.items.map((item) => item.id)).toEqual(['a1', 'a2']);
    expect(groups.find((group) => group.id === 'project:beta')?.items.map((item) => item.id)).toEqual(['b1', 'b2']);
  });

  it('groups unprojected conversations by workspace and marks the active workspace current', () => {
    const groups = groupConversationMentions(conversations, [], { activeConversationId: 'active', activeWorkspace: 'C:/work/shared' });
    expect(groups[0]).toMatchObject({ id: 'workspace:C:/work/shared', current: true });
    expect(groups[0].items.map((item) => item.id)).toEqual(['b1', 'a1', 'a2', 'b2']);
    expect(groups[1]).toMatchObject({ id: 'workspace:C:/work/solo', current: false });
  });

  it('filters by title and excludes the active and archived conversations', () => {
    const groups = groupConversationMentions(conversations, projects, { activeConversationId: 'active', query: 'two' });
    expect(groups.flatMap((group) => group.items.map((item) => item.id))).toEqual(['a2', 'b2']);
    expect(groups.flatMap((group) => group.items.map((item) => item.id))).not.toContain('archived');
  });

  it('returns more than the old eight-candidate cap for a busy project', () => {
    const many = Array.from({ length: 20 }, (_, index) => conversation(`m${index}`, `Many task ${index}`, `2026-11-${String(28 - (index % 9)).padStart(2, '0')}T09:00:00Z`));
    const groups = groupConversationMentions(many, [project('many', 'Many', 'C:/work/a', many.map((item) => item.id))], { activeConversationId: '' });
    expect(groups[0].items.length).toBe(20);
  });

  it('applies per-group and total limits without duplicating capped rows', () => {
    const many = Array.from({ length: 12 }, (_, index) => conversation(`m${index}`, `Task ${index}`, `2026-11-${String(28 - (index % 9)).padStart(2, '0')}T09:00:00Z`));
    const groups = groupConversationMentions(many, [project('many', 'Many', 'C:/work/a', many.map((item) => item.id))], { perGroupLimit: 5, totalLimit: 7 });
    expect(groups).toHaveLength(1);
    expect(groups[0].items).toHaveLength(5);
    expect(groups.flatMap((group) => group.items.map((item) => item.id)).filter((id) => id === 'm0')).toHaveLength(1);
  });
});

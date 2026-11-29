import { describe, expect, it } from 'vitest';
import { readComposerDraft, writeComposerDraft, type ComposerDraft } from './composerDraft';

const empty: ComposerDraft = { text: '', mentions: [], attachments: [] };
function memoryStorage(initial: Record<string, string> = {}) {
  const values = new Map(Object.entries(initial));
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value); },
    removeItem: (key: string) => { values.delete(key); },
  };
}

describe('workspace-scoped blank composer drafts', () => {
  it('keeps drafts independent between workspaces', () => {
    const storage = memoryStorage();
    writeComposerDraft(storage, '', { ...empty, text: 'workspace A draft' }, 'C:/work/a');
    writeComposerDraft(storage, '', { ...empty, text: 'workspace B draft' }, 'C:/work/b');

    expect(readComposerDraft(storage, '', 'C:/work/a').text).toBe('workspace A draft');
    expect(readComposerDraft(storage, '', 'C:/work/b').text).toBe('workspace B draft');
  });

  it('derives App blank-draft scope from the persisted selected workspace', () => {
    const storage = memoryStorage({ 'atlas.conversations.draft-workspace': 'C:/work/a' });
    writeComposerDraft(storage, '', { ...empty, text: 'project draft' });
    expect(readComposerDraft(storage, '').text).toBe('project draft');
    storage.setItem('atlas.conversations.draft-workspace', 'C:/work/b');
    expect(readComposerDraft(storage, '')).toEqual(empty);
  });

  it('does not leak the legacy global blank draft into a selected workspace', () => {
    const storage = memoryStorage({ 'atlas.draft.home': 'legacy global draft' });
    expect(readComposerDraft(storage, '', 'C:/work/a')).toEqual(empty);
    expect(readComposerDraft(storage, '')).toEqual({ ...empty, text: 'legacy global draft' });
  });

  it('keeps blank drafts independent for two projects that share one directory', () => {
    const storage = memoryStorage();
    const scopeA = { projectId: 'project-a' };
    const scopeB = { projectId: 'project-b' };
    writeComposerDraft(storage, '', { ...empty, text: 'project A draft' }, 'C:/work/shared', scopeA);
    writeComposerDraft(storage, '', { ...empty, text: 'project B draft' }, 'C:/work/shared', scopeB);

    expect(readComposerDraft(storage, '', 'C:/work/shared', scopeA).text).toBe('project A draft');
    expect(readComposerDraft(storage, '', 'C:/work/shared', scopeB).text).toBe('project B draft');
    // The unscoped workspace draft must not absorb either project's draft.
    expect(readComposerDraft(storage, '', 'C:/work/shared')).toEqual(empty);
  });

  it('restores the same project draft across reloads via the persisted project scope', () => {
    const storage = memoryStorage({ 'atlas.conversations.draft-workspace': 'C:/work/shared', 'atlas.conversations.draft-project': 'project-a' });
    writeComposerDraft(storage, '', { ...empty, text: 'restored in project A' });
    storage.setItem('atlas.conversations.draft-workspace', 'C:/unrelated');
    storage.setItem('atlas.conversations.draft-project', 'project-b');
    expect(readComposerDraft(storage, '', 'C:/work/shared')).toEqual(empty);

    storage.setItem('atlas.conversations.draft-workspace', 'C:/work/shared');
    storage.setItem('atlas.conversations.draft-project', 'project-a');
    expect(readComposerDraft(storage, '', 'C:/work/shared').text).toBe('restored in project A');
    expect(readComposerDraft(storage, '').text).toBe('restored in project A');
  });

  it('treats an explicit empty scope as unscoped instead of reading the selected project', () => {
    const storage = memoryStorage({ 'atlas.conversations.draft-project': 'project-a' });
    writeComposerDraft(storage, '', { ...empty, text: 'unscoped' }, 'C:/work/shared', {});
    expect(readComposerDraft(storage, '', 'C:/work/shared', {}).text).toBe('unscoped');
    expect(readComposerDraft(storage, '', 'C:/work/shared', { projectId: 'project-a' })).toEqual(empty);
  });

  it('separates the same directory reached through two hosts', () => {
    const storage = memoryStorage();
    writeComposerDraft(storage, '', { ...empty, text: 'host one' }, 'ssh://one.example/srv/app', { host: 'one.example' });
    writeComposerDraft(storage, '', { ...empty, text: 'host two' }, 'ssh://one.example/srv/app', { host: 'two.example' });

    expect(readComposerDraft(storage, '', 'ssh://one.example/srv/app', { host: 'one.example' }).text).toBe('host one');
    expect(readComposerDraft(storage, '', 'ssh://one.example/srv/app', { host: 'two.example' }).text).toBe('host two');
  });

  it('still restores a legacy workspace draft when no project identity exists', () => {
    const storage = memoryStorage({ 'atlas.draft.v3.workspace.C%3A%2Fwork%2Fa': JSON.stringify({ ...empty, text: 'legacy workspace draft' }) });
    expect(readComposerDraft(storage, '', 'C:/work/a').text).toBe('legacy workspace draft');
  });
});

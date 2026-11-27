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
});

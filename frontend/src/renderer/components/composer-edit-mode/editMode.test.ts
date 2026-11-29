import { describe, expect, it } from 'vitest';
import {
  EMPTY_COMPOSER_DRAFT, buildComposerEditSubmit, cancelComposerEdit, composerEditDirty,
  composerEditSummary, createComposerEditSession, isEditableUserMessage,
} from './editMode';

const draft = {
  text: '新内容',
  attachments: ['data:image/png;base64,AAA'],
  files: [{ name: 'a.txt', mime: 'text/plain', data_base64: 'AAA', size: 3 }],
  mentions: [{ kind: 'file', id: 'src/a.ts', label: 'a.ts' }],
};

describe('composer edit mode', () => {
  it('stashes and restores the pre-edit draft on cancel', () => {
    const session = createComposerEditSession({ messageId: 'm1', originalText: '旧内容' }, draft);
    const restored = cancelComposerEdit(session);
    expect(restored).toEqual(draft);
    expect(restored).not.toBe(draft);
    expect(restored.attachments).not.toBe(draft.attachments);
  });

  it('builds a full edit payload including attachments, files, mentions and rewind', () => {
    const session = createComposerEditSession({ messageId: 'm1', originalText: '旧内容' });
    const result = buildComposerEditSubmit(session, draft, { rewindFiles: true });
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.payload).toMatchObject({
        messageId: 'm1',
        text: '新内容',
        rewindFiles: true,
        attachments: draft.attachments,
        files: draft.files,
        mentions: draft.mentions,
      });
    }
  });

  it('rejects empty and unchanged edits', () => {
    const session = createComposerEditSession({ messageId: 'm1', originalText: '旧内容' });
    expect(buildComposerEditSubmit(session, { ...EMPTY_COMPOSER_DRAFT, text: '  ' }).ok).toBe(false);
    expect(buildComposerEditSubmit(session, { ...EMPTY_COMPOSER_DRAFT, text: '旧内容' }).ok).toBe(false);
    expect(composerEditDirty(session, { ...EMPTY_COMPOSER_DRAFT, text: '旧内容', attachments: ['x'] })).toBe(true);
  });

  it('only allows the last ordinary user message to enter edit mode', () => {
    expect(isEditableUserMessage({ role: 'user' }, true)).toBe(true);
    expect(isEditableUserMessage({ role: 'user' }, false)).toBe(false);
    expect(isEditableUserMessage({ role: 'assistant' }, true)).toBe(false);
    expect(isEditableUserMessage({ role: 'user', synthetic: true }, true)).toBe(false);
    expect(isEditableUserMessage({ role: 'user', display_kind: 'auto_recap' }, true)).toBe(false);
  });

  it('summarizes attachment counts for the edit bar', () => {
    expect(composerEditSummary(draft)).toBe('1 张图片 · 1 个文件 · 1 个引用');
    expect(composerEditSummary(EMPTY_COMPOSER_DRAFT)).toBe('');
  });
});

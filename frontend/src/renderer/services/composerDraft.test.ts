import { describe, expect, it } from 'vitest';
import { quotedMessageIds, readComposerDraft, writeComposerDraft, serializeMentionContext, type ComposerDraft } from './composerDraft';

describe('composer drafts', () => {
  it('round trips text and semantic chips in session-scoped storage', () => {
    const values = new Map<string, string>();
    const storage = {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => { values.set(key, value); },
      removeItem: (key: string) => { values.delete(key); },
    };
    const draft: ComposerDraft = {
      text: 'Review this',
      mentions: [{ kind: 'file', id: 'src/main.ts', label: 'main.ts', hint: 'src/main.ts' }],
      attachments: [],
    };

    writeComposerDraft(storage, 'conversation-1', draft);

    expect(readComposerDraft(storage, 'conversation-1')).toEqual(draft);
    expect(readComposerDraft(storage, 'conversation-2')).toEqual({ text: '', mentions: [], attachments: [] });
  });

  it('includes every chip kind in the model-facing text', () => {
    expect(serializeMentionContext('Review this', [
      { kind: 'file', id: 'src/main.ts', label: 'main.ts' },
      { kind: 'conversation', id: 'conv-7', label: 'Design' },
      { kind: 'resource', id: 'server\nfile:///notes', label: 'Notes' },
      { kind: 'element', id: 'slide-1', label: 'Title' },
    ])).toBe('Review this\n\n引用上下文：\n- 文件 main.ts（src/main.ts）\n- 请用 read_session 读取会话 conv-7（Design）\n- MCP 资源 Notes（server\nfile:///notes）\n- 请根据 PPT 元素引用进行精确修改：Title（文件/定位：slide-1）');
  });

  it('keeps quoted messages out of the prompt text and returns their ids separately', () => {
    const mentions = [
      { kind: 'file' as const, id: 'src/main.ts', label: 'main.ts' },
      { kind: 'quote' as const, id: 'm-1', label: 'Earlier answer', hint: 'Earlier answer body' },
      { kind: 'quote' as const, id: 'm-2', label: 'More context' },
      { kind: 'quote' as const, id: 'm-1', label: 'Repeated quote' },
    ];

    // Backend re-reads the original messages; embedding the text again would duplicate context.
    expect(serializeMentionContext('Explain this', mentions)).toBe('Explain this\n\n引用上下文：\n- 文件 main.ts（src/main.ts）');
    expect(serializeMentionContext('Explain this', mentions.slice(1))).toBe('Explain this');
    expect(quotedMessageIds(mentions)).toEqual(['m-1', 'm-2']);
    expect(quotedMessageIds([{ kind: 'file', id: 'src/main.ts', label: 'main.ts' }])).toEqual([]);
  });

  it('restores quote chips from a saved draft', () => {
    const values = new Map<string, string>();
    const storage = {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => { values.set(key, value); },
      removeItem: (key: string) => { values.delete(key); },
    };
    const draft: ComposerDraft = {
      text: 'Follow up',
      mentions: [{ kind: 'quote', id: 'm-9', label: 'Quoted paragraph', hint: 'Quoted paragraph' }],
      attachments: [],
    };

    writeComposerDraft(storage, 'conversation-quote', draft);

    expect(readComposerDraft(storage, 'conversation-quote')).toEqual(draft);
  });
});

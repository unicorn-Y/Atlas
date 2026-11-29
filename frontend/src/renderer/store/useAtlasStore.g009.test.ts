import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage } from '@atlas/backend-adapter';
import { composerEditStateFromMessage } from '../services/messageEdit';
import { backend, useAtlasStore } from './useAtlasStore';

const message = (id: string, role: ConversationMessage['role'] = 'user'): ConversationMessage => ({
  id, conversation_id: 'source', role, content: id, created_at: '',
});

beforeEach(() => {
  vi.stubGlobal('window', new EventTarget());
  vi.spyOn(backend, 'liveBackendRuns').mockResolvedValue([]);
  vi.spyOn(backend, 'summarizeConversationBranch').mockResolvedValue({} as never);
  useAtlasStore.setState({
    activeConversationId: 'source', activeRunId: null,
    conversations: [{ id: 'source', title: 'Source', workspace: 'D:/project' }],
    conversationMessages: {
      source: [message('user-1'), message('assistant-1', 'assistant'), message('user-2'), message('assistant-2', 'assistant')],
    },
    messagesHasEarlier: {}, loadingEarlierConversationId: null, runs: [], queue: {},
    pendingSteers: {}, queuePaused: {}, error: null,
  });
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

describe('G009 editing a historical message', () => {
  it('truncates once and resends the preserved attachments, files and references', async () => {
    const truncate = vi.spyOn(backend, 'truncateConversation').mockResolvedValue({} as never);
    const start = vi.spyOn(backend, 'startRun').mockResolvedValue(undefined);
    const image = 'data:image/png;base64,AQID';
    const file = { name: 'notes.txt', mime: 'text/plain', data_base64: 'QUJD' };

    await useAtlasStore.getState().editMessage(
      'user-2', 'Revised question', [image], [file],
      { files: ['src/main.ts'], conversations: [], quotes: ['m-9'] },
      { text: 'Revised question', mentions: [{ kind: 'quote', id: 'm-9', label: 'Earlier answer' }] },
    );

    expect(truncate).toHaveBeenCalledTimes(1);
    expect(truncate).toHaveBeenCalledWith('source', 'user-2');
    expect(start).toHaveBeenCalledTimes(1);
    expect(start.mock.calls[0][0]).toMatchObject({
      content: 'Revised question',
      conversation_id: 'source',
      attachments: [image],
      files: [file],
      context_files: ['src/main.ts'],
      quoted_message_ids: ['m-9'],
      composer_text: 'Revised question',
      composer_mentions: [{ kind: 'quote', id: 'm-9', label: 'Earlier answer' }],
    });
    // The old user row and everything after it are gone: no duplicate branch.
    expect(useAtlasStore.getState().conversationMessages.source.map((row) => row.id))
      .toEqual(['user-1', 'assistant-1']);
  });

  it('uses exactly the attachment list passed by the composer, so removals and additions are honored', async () => {
    vi.spyOn(backend, 'truncateConversation').mockResolvedValue({} as never);
    const start = vi.spyOn(backend, 'startRun').mockResolvedValue(undefined);
    const kept = 'data:image/png;base64,AQID';
    const added = 'data:image/webp;base64,BAUG';

    await useAtlasStore.getState().editMessage(
      'user-2', 'Keep one, add one', [kept, added], [], undefined,
      { text: 'Keep one, add one', mentions: [] },
    );

    // The removed original image is absent; the newly picked image is present.
    expect(start.mock.calls[0][0].attachments).toEqual([kept, added]);
    expect(start).toHaveBeenCalledTimes(1);
  });

  it('restores the original attachments, then honors removing one and adding a new one', async () => {
    const first = 'd'.repeat(64);
    const second = 'e'.repeat(64);
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith(first)) return new Response(new Uint8Array([1, 2, 3]));
      if (url.endsWith(second)) return new Response(new Uint8Array([4, 5, 6]));
      return new Response(null, { status: 404 });
    });
    const original = {
      id: 'user-2', conversation_id: 'source', role: 'user', content: 'Review',
      metadata: {
        composer_context: {
          text: 'Review', mentions: [],
          attachments: [
            { digest: first, mime: 'image/png', size: 3 },
            { digest: second, mime: 'image/png', size: 3 },
          ],
          files: [],
        },
      },
    } as unknown as ConversationMessage;
    const restored = await composerEditStateFromMessage(original, 'http://127.0.0.1:8765');
    expect(restored.attachments).toEqual([
      'data:image/png;base64,AQID',
      'data:image/png;base64,BAUG',
    ]);

    const kept = restored.attachments.slice(1); // the user removed the first image
    const added = 'data:image/webp;base64,BwgJ'; // and picked a new one
    vi.spyOn(backend, 'truncateConversation').mockResolvedValue({} as never);
    const start = vi.spyOn(backend, 'startRun').mockResolvedValue(undefined);
    await useAtlasStore.getState().editMessage(
      'user-2', 'Review', [...kept, added], [], undefined,
      { text: 'Review', mentions: [] },
    );

    expect(start.mock.calls[0][0].attachments).toEqual([kept[0], added]);
    expect(start).toHaveBeenCalledTimes(1);
  });

  it('uses the rewind endpoint instead of a bare truncate when workspace files must return', async () => {
    const rewind = {
      rewind_id: 'rewind-edit', removed_messages: 2, restored_files: ['src/main.ts'], skipped: [],
    };
    const rewindCall = vi.spyOn(backend, 'rewindConversation').mockResolvedValue(rewind as never);
    const truncate = vi.spyOn(backend, 'truncateConversation').mockResolvedValue({} as never);
    const start = vi.spyOn(backend, 'startRun').mockResolvedValue(undefined);
    const image = 'data:image/png;base64,AQID';

    await expect(useAtlasStore.getState().editMessage(
      'user-2', 'Revised with rollback', [image], [],
      undefined,
      { text: 'Revised with rollback', mentions: [] },
      { rewindFiles: true },
    )).resolves.toBe(rewind);

    expect(rewindCall).toHaveBeenCalledWith('source', 'user-2', true);
    expect(truncate).not.toHaveBeenCalled();
    expect(start).toHaveBeenCalledTimes(1);
    expect(start.mock.calls[0][0]).toMatchObject({
      content: 'Revised with rollback',
      attachments: [image],
    });
    expect(useAtlasStore.getState().conversationMessages.source.map((row) => row.id))
      .toEqual(['user-1', 'assistant-1']);
  });

  it('keeps the text-only edit behavior unchanged', async () => {
    const truncate = vi.spyOn(backend, 'truncateConversation').mockResolvedValue({} as never);
    const start = vi.spyOn(backend, 'startRun').mockResolvedValue(undefined);

    await useAtlasStore.getState().editMessage('user-2', 'Text only');

    expect(truncate).toHaveBeenCalledWith('source', 'user-2');
    expect(start.mock.calls[0][0]).toMatchObject({ content: 'Text only', conversation_id: 'source' });
    expect(start.mock.calls[0][0].attachments).toEqual([]);
    expect(start).toHaveBeenCalledTimes(1);
  });
});

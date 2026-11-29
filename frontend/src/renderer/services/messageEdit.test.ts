// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage } from '@atlas/backend-adapter';
import { composerContextInput, composerEditStateFromMessage } from './messageEdit';

const DIGEST_IMAGE = 'a'.repeat(64);
const DIGEST_FILE = 'b'.repeat(64);
const DIGEST_EXTRA = 'c'.repeat(64);

function responseFor(bytes: number[]): Response {
  return new Response(new Uint8Array(bytes), { status: 200 });
}

afterEach(() => { vi.restoreAllMocks(); });

describe('historical message composer restore', () => {
  it('restores raw text, mentions, images and files from composer_context', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith(DIGEST_IMAGE)) return responseFor([1, 2, 3]);
      if (url.endsWith(DIGEST_FILE)) return responseFor([65, 66, 67]);
      if (url.endsWith(DIGEST_EXTRA)) return responseFor([9, 9]);
      return new Response(null, { status: 404 });
    });
    const message: ConversationMessage = {
      id: 'user-2', conversation_id: 'c1', role: 'user', content: 'Please review',
      metadata: {
        composer_context: {
          text: 'Please review @main.ts',
          mentions: [{ kind: 'file', id: 'src/main.ts', label: 'main.ts' }],
          attachments: [{ digest: DIGEST_IMAGE, mime: 'image/png', size: 3 }],
          files: [{ digest: DIGEST_FILE, name: 'notes.txt', mime: 'text/plain', size: 3 }],
        },
      },
    };

    const state = await composerEditStateFromMessage(message, 'http://127.0.0.1:8765');

    expect(state.text).toBe('Please review @main.ts');
    expect(state.mentions).toEqual([{ kind: 'file', id: 'src/main.ts', label: 'main.ts' }]);
    expect(state.attachments).toEqual(['data:image/png;base64,AQID']);
    expect(state.files).toEqual([{ name: 'notes.txt', mime: 'text/plain', data_base64: 'QUJD', size: 3 }]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('falls back to multimodal content blocks for messages stored before composer_context', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(null, { status: 404 }));
    const message: ConversationMessage = {
      id: 'user-1', conversation_id: 'c1', role: 'user',
      content: [
        { type: 'text', text: 'Old prompt' },
        { type: 'image_url', image_url: { url: 'data:image/png;base64,AQID', media_type: 'image/png' } },
        { type: 'input_file', file_data: { url: 'data:text/plain;base64,QUJD', media_type: 'text/plain' }, filename: 'old.txt' },
      ] as unknown as string,
    };

    const state = await composerEditStateFromMessage(message, 'http://127.0.0.1:8765');

    expect(state.text).toBe('Old prompt');
    expect(state.attachments).toEqual(['data:image/png;base64,AQID']);
    expect(state.files).toEqual([{ name: 'old.txt', mime: 'text/plain', data_base64: 'QUJD', size: 3 }]);
  });

  it('serializes the raw composer state for run.start', () => {
    expect(composerContextInput('Hello', [
      { kind: 'quote', id: 'm-1', label: 'Earlier answer', hint: 'body' },
    ])).toEqual({ text: 'Hello', mentions: [{ kind: 'quote', id: 'm-1', label: 'Earlier answer', hint: 'body' }] });
  });
});

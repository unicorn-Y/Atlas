import { describe, expect, it, vi } from 'vitest';
import { dropItemCount, hasFileDropPayload, isBlockedFileDropTarget, readDroppedItems } from './fileDrop';

describe('file drop routing', () => {
  it('recognizes native file payloads and ignores internal text drags', () => {
    expect(hasFileDropPayload({ types: ['Files'] } as unknown as DataTransfer)).toBe(true);
    expect(hasFileDropPayload({ types: ['text/plain'] } as unknown as DataTransfer)).toBe(false);
  });

  it('counts drag items before drop and falls back to files', () => {
    expect(dropItemCount({ items: [{}, {}, {}], files: [] } as unknown as DataTransfer)).toBe(3);
    expect(dropItemCount({ items: [], files: [{}, {}] } as unknown as DataTransfer)).toBe(2);
    expect(dropItemCount({} as DataTransfer)).toBe(0);
  });

  it('keeps drops on interactive controls and dedicated drag surfaces out of the window handler', () => {
    const closest = vi.fn((selector: string) => selector.includes('button') ? {} as Element : null);
    expect(isBlockedFileDropTarget({ closest } as unknown as EventTarget)).toBe(true);
    expect(isBlockedFileDropTarget({ closest: vi.fn(() => null) } as unknown as EventTarget)).toBe(false);
    expect(isBlockedFileDropTarget(null)).toBe(false);
  });

  it('retains ordinary files from a DataTransfer payload', async () => {
    const file = new File(['hello'], 'note.txt', { type: 'text/plain' });
    const transfer = {
      items: [{ webkitGetAsEntry: () => null, getAsFile: () => file }],
      files: [file],
    } as unknown as DataTransfer;
    await expect(readDroppedItems(transfer)).resolves.toEqual({ files: [file], folders: [] });
  });
});

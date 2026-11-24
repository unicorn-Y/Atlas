import { describe, expect, it } from 'vitest';
import {
  MAX_TEXT_BYTES,
  binaryNotice,
  clipText,
  decodeTextBytes,
  isBinaryData,
  largeFileNotice,
  resolveTextContent,
  truncationNotice,
} from './guards';

const bytesOf = (text: string): Uint8Array => new TextEncoder().encode(text);

describe('binary sniffing', () => {
  it('accepts ordinary UTF-8 text including tabs and newlines', () => {
    expect(isBinaryData(bytesOf('hello\tworld\r\nnext\n'))).toBe(false);
    expect(isBinaryData(new Uint8Array())).toBe(false);
  });

  it('rejects NUL bytes anywhere in the sniff window', () => {
    expect(isBinaryData(new Uint8Array([0x41, 0x00, 0x42]))).toBe(true);
  });

  it('rejects heavily controlled content', () => {
    const noisy = new Uint8Array(100).fill(0x01);
    noisy[0] = 0x41;
    expect(isBinaryData(noisy)).toBe(true);
  });

  it('only sniffs the first 8 KB', () => {
    const data = new Uint8Array(9000).fill(0x41);
    data[8500] = 0;
    expect(isBinaryData(data)).toBe(false);
    data[100] = 0;
    expect(isBinaryData(data)).toBe(true);
  });
});

describe('decoding and clipping', () => {
  it('decodes UTF-8 and reports the original byte count', () => {
    const decoded = decodeTextBytes(bytesOf('你好\n世界'));
    expect(decoded.text).toBe('你好\n世界');
    expect(decoded.truncated).toBe(false);
    expect(decoded.totalBytes).toBe(13);
  });

  it('truncates byte content past the preview limit', () => {
    const data = new Uint8Array(MAX_TEXT_BYTES + 16).fill(0x61);
    const decoded = decodeTextBytes(data);
    expect(decoded.truncated).toBe(true);
    expect(decoded.totalBytes).toBe(MAX_TEXT_BYTES + 16);
    expect(decoded.text.length).toBe(MAX_TEXT_BYTES);
  });

  it('clips long strings without touching short ones', () => {
    expect(clipText('abc', 2)).toEqual({ text: 'ab', clipped: true });
    expect(clipText('abc', 3)).toEqual({ text: 'abc', clipped: false });
    expect(clipText('abc', 0)).toEqual({ text: 'abc', clipped: false });
  });

  it('unifies text and byte content', () => {
    expect(resolveTextContent({ kind: 'text', text: 'x', truncated: true })).toEqual({
      text: 'x', truncated: true, binary: false,
    });
    expect(resolveTextContent({ kind: 'bytes', data: bytesOf('hello') })).toEqual({
      text: 'hello', truncated: false, binary: false, totalBytes: 5,
    });
    expect(resolveTextContent({ kind: 'bytes', data: new Uint8Array([0, 1, 2]) })).toEqual({
      text: '', truncated: false, binary: true, totalBytes: 3,
    });
  });

  it('explains truncation, large files, and binaries', () => {
    expect(truncationNotice(false)).toBeUndefined();
    expect(truncationNotice(true)).toContain('512 KB');
    expect(largeFileNotice(3 * 1024 * 1024)).toContain('3.0 MB');
    expect(largeFileNotice(1024)).toBeUndefined();
    expect(binaryNotice()).toContain('二进制');
  });
});
import { describe, expect, it } from 'vitest';
import type { ClipboardImageSource, NativeImageLike } from './clipboardImage.js';
import { clipboardImageLimits, DEFAULT_CLIPBOARD_IMAGE_MAX_BYTES, DEFAULT_CLIPBOARD_IMAGE_MAX_DIMENSION, readClipboardImage } from './clipboardImage.js';

function image(width: number, height: number, options: { pngBytes?: number; jpegBytes?: number; empty?: boolean } = {}): NativeImageLike {
  const pngBytes = options.pngBytes ?? 32;
  const jpegBytes = options.jpegBytes ?? 16;
  return {
    isEmpty: () => options.empty === true,
    getSize: () => ({ width, height }),
    resize: ({ width: nextWidth, height: nextHeight }) => image(nextWidth ?? width, nextHeight ?? height, options),
    toPNG: () => Buffer.alloc(pngBytes, 1),
    toJPEG: () => Buffer.alloc(jpegBytes, 2),
  };
}

const limits = { maxBytes: 1024, maxDimension: 100 };

describe('clipboard image readback', () => {
  it('returns bounded PNG bytes and dimensions for a normal synthetic image', async () => {
    const result = await readClipboardImage({ readImage: () => image(40, 30) }, limits);
    expect(result).toMatchObject({ status: 'ok', format: 'png', width: 40, height: 30, resized: false });
    if (result.status !== 'ok') throw new Error('expected ok');
    expect(result.dataUrl.startsWith('data:image/png;base64,')).toBe(true);
  });

  it('downscales an oversized image before encoding', async () => {
    const result = await readClipboardImage({ readImage: () => image(400, 200) }, limits);
    expect(result).toMatchObject({ status: 'ok', format: 'png', width: 100, height: 50, resized: true });
  });

  it('falls back to JPEG when PNG bytes exceed the limit', async () => {
    const result = await readClipboardImage({ readImage: () => image(20, 10, { pngBytes: 2048, jpegBytes: 128 }) }, limits);
    expect(result).toMatchObject({ status: 'ok', format: 'jpeg', byteLength: 128 });
    if (result.status !== 'ok') throw new Error('expected ok');
    expect(result.dataUrl.startsWith('data:image/jpeg;base64,')).toBe(true);
  });

  it('reports an empty clipboard as an explicit state', async () => {
    await expect(readClipboardImage({ readImage: () => null }, limits)).resolves.toEqual({ status: 'empty' });
    await expect(readClipboardImage({ readImage: () => image(10, 10, { empty: true }) }, limits)).resolves.toEqual({ status: 'empty' });
  });

  it('rejects images that remain over the byte limit after re-encoding', async () => {
    await expect(readClipboardImage({ readImage: () => image(20, 10, { pngBytes: 4096, jpegBytes: 4096 }) }, limits))
      .resolves.toMatchObject({ status: 'too-large', limitBytes: 1024 });
  });

  it('turns a clipboard read failure into an error state instead of throwing', async () => {
    const source: ClipboardImageSource = { readImage: () => { throw new Error('clipboard unavailable'); } };
    await expect(readClipboardImage(source, limits)).resolves.toMatchObject({ status: 'error', message: expect.stringContaining('clipboard unavailable') });
  });

  it('clamps environment limits so a bad value cannot disable the guard', () => {
    expect(clipboardImageLimits({ ATLAS_CLIPBOARD_IMAGE_MAX_BYTES: '1', ATLAS_CLIPBOARD_IMAGE_MAX_DIMENSION: '0' }))
      .toEqual({ maxBytes: 64 * 1024, maxDimension: 64 });
    expect(clipboardImageLimits({ ATLAS_CLIPBOARD_IMAGE_MAX_BYTES: 'nope' }))
      .toEqual({ maxBytes: DEFAULT_CLIPBOARD_IMAGE_MAX_BYTES, maxDimension: DEFAULT_CLIPBOARD_IMAGE_MAX_DIMENSION });
  });
});
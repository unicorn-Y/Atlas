import type { ClipboardImageResult } from '../shared/ipc.js';
import { execFile } from 'node:child_process';

const WSL_CLIPBOARD_IMAGE_PS = '$ErrorActionPreference="Stop"; Add-Type -AssemblyName System.Windows.Forms; $img=[System.Windows.Forms.Clipboard]::GetImage(); if ($null -eq $img) { exit 0 }; $ms=New-Object System.IO.MemoryStream; $img.Save($ms,[System.Drawing.Imaging.ImageFormat]::Png); [Convert]::ToBase64String($ms.ToArray())';

/** Convert supported Linux/WSL drive paths to the equivalent Windows path. */
export function wslPathToWindowsPath(value: string): string | null {
  if (value.includes('\\') || /[\0\r\n]/.test(value)) return null;
  const match = value.match(/^\/mnt\/([a-z])(?:\/(.*))?$/i);
  if (!match) return null;
  const segments = (match[2] ?? '').split('/').filter(Boolean);
  const reserved = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$/i;
  if (segments.some(segment => segment === '.' || segment === '..' || segment.includes(':') || reserved.test(segment))) return null;
  return `${match[1].toUpperCase()}:\\${segments.join('\\')}`;
}

/** Read the Windows host image clipboard from WSLg, returning only verified PNG bytes. */
export async function readWslWindowsClipboardImage(options: {
  platform?: NodeJS.Platform; env?: NodeJS.ProcessEnv;
  exec?: (file: string, args: string[], options: { encoding: 'utf8'; windowsHide: boolean; timeout: number; maxBuffer: number }) => Promise<string | Buffer>;
} = {}): Promise<Buffer | null> {
  const platform = options.platform ?? process.platform;
  const env = options.env ?? process.env;
  if (platform !== 'linux' || (!env.WSL_DISTRO_NAME && !env.WSL_INTEROP)) return null;
  const exec = options.exec ?? ((file, args, execOptions) => new Promise<string>((resolve, reject) => {
    execFile(file, args, execOptions, (error, stdout) => error ? reject(error) : resolve(stdout));
  }));
  const encoded = Buffer.from(WSL_CLIPBOARD_IMAGE_PS, 'utf16le').toString('base64');
  const signature = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  for (const executable of ['powershell.exe', '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe']) {
    try {
      const output = await exec(executable, ['-NoProfile', '-NonInteractive', '-STA', '-EncodedCommand', encoded], {
        encoding: 'utf8', windowsHide: true, timeout: 8000, maxBuffer: 64 * 1024 * 1024,
      });
      const text = String(output).trim();
      if (!text) return null;
      const bytes = Buffer.from(text, 'base64');
      return bytes.subarray(0, signature.length).equals(signature) ? bytes : null;
    } catch { /* Try the absolute Windows PowerShell path if WSL interop PATH is stripped. */ }
  }
  return null;
}

/** The subset of Electron.NativeImage the clipboard readback needs; injectable for tests. */
export interface NativeImageLike {
  isEmpty(): boolean;
  getSize(): { width: number; height: number };
  resize(options: { width?: number; height?: number; quality?: 'good' | 'better' | 'best' }): NativeImageLike;
  toPNG(): Buffer;
  toJPEG(quality: number): Buffer;
}

/** Only the clipboard method is injected; tests never touch the real OS clipboard. */
export interface ClipboardImageSource {
  readImage(): NativeImageLike | null | Promise<NativeImageLike | null>;
}

export interface ClipboardImageLimits {
  maxBytes: number;
  maxDimension: number;
}

export const DEFAULT_CLIPBOARD_IMAGE_MAX_BYTES = 8 * 1024 * 1024;
export const DEFAULT_CLIPBOARD_IMAGE_MAX_DIMENSION = 2048;

function boundedInteger(raw: string | undefined, fallback: number, min: number, max: number): number {
  if (raw === undefined || raw === '') return fallback;
  const value = Number(raw);
  if (!Number.isFinite(value)) return fallback;
  return Math.max(min, Math.min(max, Math.floor(value)));
}

/** Limits are configurable for packaging/probes; values are clamped so a bad env cannot disable them. */
export function clipboardImageLimits(env: NodeJS.ProcessEnv = process.env): ClipboardImageLimits {
  return {
    maxBytes: boundedInteger(env.ATLAS_CLIPBOARD_IMAGE_MAX_BYTES, DEFAULT_CLIPBOARD_IMAGE_MAX_BYTES, 64 * 1024, 64 * 1024 * 1024),
    maxDimension: boundedInteger(env.ATLAS_CLIPBOARD_IMAGE_MAX_DIMENSION, DEFAULT_CLIPBOARD_IMAGE_MAX_DIMENSION, 64, 8192),
  };
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Read one clipboard image, downscale it to the dimension limit and encode the smallest
 * representation that fits the byte limit. Empty clipboard and oversize outcomes are
 * explicit result states, not exceptions, so the renderer never has to guess.
 */
export async function readClipboardImage(
  source: ClipboardImageSource,
  limits: ClipboardImageLimits = { maxBytes: DEFAULT_CLIPBOARD_IMAGE_MAX_BYTES, maxDimension: DEFAULT_CLIPBOARD_IMAGE_MAX_DIMENSION },
): Promise<ClipboardImageResult> {
  let image: NativeImageLike | null;
  try {
    image = await source.readImage();
  } catch (error) {
    return { status: 'error', message: `无法读取剪贴板图片：${messageOf(error)}` };
  }
  try {
    if (!image || image.isEmpty()) return { status: 'empty' };
    const sourceSize = image.getSize();
    if (!Number.isFinite(sourceSize.width) || !Number.isFinite(sourceSize.height) || sourceSize.width <= 0 || sourceSize.height <= 0) {
      return { status: 'error', message: '剪贴板图片尺寸无效。' };
    }
    let target = image;
    let resized = false;
    if (sourceSize.width > limits.maxDimension || sourceSize.height > limits.maxDimension) {
      const scale = Math.min(limits.maxDimension / sourceSize.width, limits.maxDimension / sourceSize.height);
      const width = Math.max(1, Math.round(sourceSize.width * scale));
      const height = Math.max(1, Math.round(sourceSize.height * scale));
      target = image.resize({ width, height, quality: 'good' });
      if (!target || target.isEmpty()) return { status: 'error', message: '剪贴板图片缩放失败。' };
      resized = true;
    }
    const size = target.getSize();
    if (!Number.isFinite(size.width) || !Number.isFinite(size.height) || size.width <= 0 || size.height <= 0) {
      return { status: 'error', message: '剪贴板图片尺寸无效。' };
    }
    const png = target.toPNG();
    if (png.length > 0 && png.length <= limits.maxBytes) {
      return {
        status: 'ok', format: 'png', width: size.width, height: size.height, byteLength: png.length,
        dataUrl: `data:image/png;base64,${png.toString('base64')}`, resized,
      };
    }
    const jpeg = target.toJPEG(85);
    if (jpeg.length > 0 && jpeg.length <= limits.maxBytes) {
      return {
        status: 'ok', format: 'jpeg', width: size.width, height: size.height, byteLength: jpeg.length,
        dataUrl: `data:image/jpeg;base64,${jpeg.toString('base64')}`, resized,
      };
    }
    return { status: 'too-large', width: size.width, height: size.height, byteLength: Math.max(png.length, jpeg.length), limitBytes: limits.maxBytes };
  } catch (error) {
    return { status: 'error', message: `无法解码剪贴板图片：${messageOf(error)}` };
  }
}

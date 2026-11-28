/**
 * 文本预览的守卫：二进制嗅探、字节解码、大小截断。
 *
 * 全部是纯函数（除 TextDecoder 外无环境依赖），方便测试；界面层只负责把
 * 结论翻译成提示文案。
 */
import { t } from '../../../../services/i18n';
import type { DocumentContent } from '../document/contract';

/** 单次文本预览最多展示的字节数（与后端 512 KB 的截断保持一致）。 */
export const MAX_TEXT_BYTES = 512 * 1024;

/** 超过这个字节数时提示“预览可能较慢”。 */
export const LARGE_FILE_BYTES = 2 * 1024 * 1024;

/** 二进制嗅探只看前 8 KB。 */
const BINARY_SNIFF_BYTES = 8192;

/** 出现 NUL，或控制字符占比超过 30%，按二进制处理。 */
const BINARY_SUSPICIOUS_RATIO = 0.3;

/**
 * 判断一段字节是否不像文本。
 * @param data - 原始字节。
 * @returns 出现 NUL 或控制字符占比过高时为 true。
 */
export function isBinaryData(data: Uint8Array): boolean {
  const limit = Math.min(data.length, BINARY_SNIFF_BYTES);
  if (limit === 0) return false;
  let suspicious = 0;
  for (let index = 0; index < limit; index += 1) {
    const byte = data[index] ?? 0;
    if (byte === 0) return true;
    // 允许 \t(9) \n(10) \v(11) \f(12) \r(13)，其余 C0 控制字符计入可疑。
    if (byte < 7 || (byte > 13 && byte < 32)) suspicious += 1;
  }
  return suspicious / limit > BINARY_SUSPICIOUS_RATIO;
}

/**
 * 按 UTF-8 解码字节，并在超过 {@link MAX_TEXT_BYTES} 时截断。
 * @param data - 原始字节。
 * @returns 解码文本、是否截断、原始字节数。
 */
export function decodeTextBytes(data: Uint8Array): {
  readonly text: string;
  readonly truncated: boolean;
  readonly totalBytes: number;
} {
  const truncated = data.length > MAX_TEXT_BYTES;
  const slice = truncated ? data.subarray(0, MAX_TEXT_BYTES) : data;
  let text: string;
  try {
    text = new TextDecoder('utf-8', { fatal: false }).decode(slice);
  } catch {
    // 平台缺少 TextDecoder 时退回 Latin-1 近似；不应该发生，但不能让预览崩掉。
    text = Array.from(slice, (byte) => String.fromCharCode(byte)).join('');
  }
  return { text, truncated, totalBytes: data.length };
}

/**
 * 将字符串裁剪到渲染上限。
 * @param text - 原始文本。
 * @param limit - 字符上限，默认与 {@link MAX_TEXT_BYTES} 一致。
 * @returns 裁剪后的文本与是否发生裁剪。
 */
export function clipText(text: string, limit = MAX_TEXT_BYTES): { readonly text: string; readonly clipped: boolean } {
  if (!Number.isFinite(limit) || limit <= 0 || text.length <= limit) return { text, clipped: false };
  return { text: text.slice(0, limit), clipped: true };
}

/** 统一后的文本内容。 */
export interface ResolvedText {
  /** 可渲染的文本；二进制内容为空字符串。 */
  readonly text: string;
  /** 内容是否被截断（调用方标记或字节上限触发）。 */
  readonly truncated: boolean;
  /** 内容是否为二进制。 */
  readonly binary: boolean;
  /** 字节内容的总字节数；文本内容为 undefined。 */
  readonly totalBytes?: number;
}

/**
 * 把契约内容统一成文本视图。
 * @param content - 文本或字节内容。
 * @returns 文本、截断与二进制标记。
 */
export function resolveTextContent(content: DocumentContent): ResolvedText {
  if (content.kind === 'text') {
    return { text: content.text, truncated: content.truncated === true, binary: false };
  }
  if (isBinaryData(content.data)) {
    return { text: '', truncated: false, binary: true, totalBytes: content.data.length };
  }
  const decoded = decodeTextBytes(content.data);
  return {
    text: decoded.text,
    truncated: decoded.truncated,
    binary: false,
    totalBytes: decoded.totalBytes,
  };
}

/** 截断提示；未截断时为 undefined。 */
export function truncationNotice(truncated: boolean): string | undefined {
  return truncated ? `文件较大，只显示了前 ${Math.round(MAX_TEXT_BYTES / 1024)} KB。` : undefined;
}

/** 大文件提示；未超过 {@link LARGE_FILE_BYTES} 时为 undefined。 */
export function largeFileNotice(bytes: number): string | undefined {
  if (!Number.isFinite(bytes) || bytes <= LARGE_FILE_BYTES) return undefined;
  return t(`文件共 ${(bytes / (1024 * 1024)).toFixed(1)} MB，预览可能较慢。`);
}

/** 二进制内容的提示。 */
export function binaryNotice(): string {
  return t("这是二进制文件，不能按文本预览。");
}
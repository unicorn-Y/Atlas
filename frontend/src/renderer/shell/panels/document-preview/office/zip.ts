import { t } from '../../../../services/i18n';
/**
 * 最小 ZIP 读取器（只读，按中央目录索引条目）。
 *
 * 只为 docx/pptx/odt 这类 OPC/ODF 容器服务：支持 stored (0) 与 deflate (8)，
 * 拒绝加密、ZIP64 与超出上限的条目。解压用浏览器/Node 都提供的
 * `DecompressionStream('deflate-raw')`，不额外引入压缩库。
 */

/** ZIP 条目上限：条目数、单条解压后字节、全部解压后字节。 */
export const ZIP_LIMITS = {
  maxEntries: 10_000,
  maxEntryBytes: 64 * 1024 * 1024,
  maxTotalBytes: 160 * 1024 * 1024,
} as const;

/** 读取失败的原因，便于 UI 区分“不是 ZIP”和“太大/加密”。 */
export class ZipReadError extends Error {
  constructor(readonly code: 'invalid' | 'unsupported' | 'encrypted' | 'tooLarge', message: string) {
    super(message);
    this.name = 'ZipReadError';
  }
}

const EOCD_SIGNATURE = 0x06054b50;
const CENTRAL_SIGNATURE = 0x02014b50;
const LOCAL_SIGNATURE = 0x04034b50;

function findEndOfCentralDirectory(bytes: Uint8Array): number {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const lowest = Math.max(0, bytes.byteLength - 65_557);
  for (let offset = bytes.byteLength - 22; offset >= lowest; offset -= 1) {
    if (view.getUint32(offset, true) === EOCD_SIGNATURE) return offset;
  }
  throw new ZipReadError('invalid', t("不是有效的 ZIP 容器（找不到中央目录）"));
}

/**
 * 解压一个 ZIP 容器。
 * @param bytes - 完整 ZIP 字节。
 * @returns 条目名 → 解压后字节；目录条目与重复名跳过/合并。
 */
export async function readZip(bytes: Uint8Array): Promise<Map<string, Uint8Array>> {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const eocd = findEndOfCentralDirectory(bytes);
  const count = view.getUint16(eocd + 10, true);
  const directoryOffset = view.getUint32(eocd + 16, true);
  if (count > ZIP_LIMITS.maxEntries) throw new ZipReadError('tooLarge', t(`ZIP 条目太多（${count}）`));
  if (directoryOffset >= bytes.byteLength) throw new ZipReadError('invalid', t("ZIP 中央目录越界"));
  const entries = new Map<string, Uint8Array>();
  let cursor = directoryOffset;
  let total = 0;
  for (let index = 0; index < count; index += 1) {
    if (cursor + 46 > bytes.byteLength || view.getUint32(cursor, true) !== CENTRAL_SIGNATURE) {
      throw new ZipReadError('invalid', t("ZIP 中央目录损坏"));
    }
    const flags = view.getUint16(cursor + 8, true);
    const method = view.getUint16(cursor + 10, true);
    const compressedSize = view.getUint32(cursor + 20, true);
    const uncompressedSize = view.getUint32(cursor + 24, true);
    const nameLength = view.getUint16(cursor + 28, true);
    const extraLength = view.getUint16(cursor + 30, true);
    const commentLength = view.getUint16(cursor + 32, true);
    const localOffset = view.getUint32(cursor + 42, true);
    if ((flags & 0x1) !== 0) throw new ZipReadError('encrypted', t("ZIP 条目已加密，预览不支持"));
    if (compressedSize === 0xffffffff || uncompressedSize === 0xffffffff || localOffset === 0xffffffff) {
      throw new ZipReadError('unsupported', t("ZIP64 容器暂不支持"));
    }
    const nameBytes = bytes.subarray(cursor + 46, cursor + 46 + nameLength);
    const name = new TextDecoder((flags & 0x800) !== 0 ? 'utf-8' : 'latin1').decode(nameBytes);
    cursor += 46 + nameLength + extraLength + commentLength;
    if (name.endsWith('/') || name.length === 0) continue;
    if (uncompressedSize > ZIP_LIMITS.maxEntryBytes) throw new ZipReadError('tooLarge', t(`ZIP 条目过大：${name}`));
    total += uncompressedSize;
    if (total > ZIP_LIMITS.maxTotalBytes) throw new ZipReadError('tooLarge', t("ZIP 解压后总量超过预览上限"));
    if (entries.has(name)) continue;
    if (localOffset + 30 > bytes.byteLength || view.getUint32(localOffset, true) !== LOCAL_SIGNATURE) {
      throw new ZipReadError('invalid', t(`ZIP 条目头损坏：${name}`));
    }
    const localNameLength = view.getUint16(localOffset + 26, true);
    const localExtraLength = view.getUint16(localOffset + 28, true);
    const start = localOffset + 30 + localNameLength + localExtraLength;
    const end = start + compressedSize;
    if (end > bytes.byteLength) throw new ZipReadError('invalid', t(`ZIP 条目数据越界：${name}`));
    const packed = bytes.subarray(start, end);
    if (method === 0) entries.set(name, packed.slice());
    else if (method === 8) entries.set(name, await inflateRaw(packed));
    else throw new ZipReadError('unsupported', t(`ZIP 压缩方法 ${method} 不受支持`));
  }
  return entries;
}

async function inflateRaw(packed: Uint8Array): Promise<Uint8Array> {
  if (typeof DecompressionStream === 'undefined') {
    throw new ZipReadError('unsupported', t("当前环境没有 DecompressionStream，无法解压"));
  }
  try {
    const copy = packed.buffer.slice(packed.byteOffset, packed.byteOffset + packed.byteLength) as ArrayBuffer;
    const stream = new Blob([copy]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
    const inflated = new Uint8Array(await new Response(stream).arrayBuffer());
    // 中央目录声明的解压大小可以被伪造；以实际解压结果再守一次上限。
    if (inflated.byteLength > ZIP_LIMITS.maxEntryBytes) {
      throw new ZipReadError('tooLarge', t("ZIP 条目解压后超过预览上限"));
    }
    return inflated;
  } catch (error) {
    if (error instanceof ZipReadError) throw error;
    throw new ZipReadError('invalid', t(`ZIP 解压失败：${error instanceof Error ? error.message : String(error)}`));
  }
}

/**
 * 按名称读取 ZIP 中的文本条目（OOXML/ODF 都是 UTF-8）。
 * @param entries - {@link readZip} 的结果。
 * @param name - 条目名，大小写不敏感回退。
 * @returns 解码文本；不存在时抛 {@link ZipReadError}。
 */
export function zipText(entries: Map<string, Uint8Array>, name: string): string {
  const direct = entries.get(name);
  const found = direct ?? [...entries.entries()].find(([key]) => key.toLowerCase() === name.toLowerCase())?.[1];
  if (found === undefined) throw new ZipReadError('invalid', t(`缺少文档部件：${name}`));
  const bytes = found;
  const decoder = (bytes[0] === 0xff && bytes[1] === 0xfe) || (bytes[0] === 0x3c && bytes[1] === 0)
    ? new TextDecoder('utf-16le')
    : (bytes[0] === 0xfe && bytes[1] === 0xff) || (bytes[0] === 0 && bytes[1] === 0x3c)
      ? new TextDecoder('utf-16be')
      : new TextDecoder('utf-8');
  const text = decoder.decode(bytes);
  return text.startsWith('\uFEFF') ? text.slice(1) : text;
}

/**
 * 列出 ZIP 中匹配正则的条目名。
 * @param entries - ZIP 条目。
 * @param pattern - 匹配规则。
 * @returns 排序后的条目名。
 */
export function zipNames(entries: Map<string, Uint8Array>, pattern: RegExp): string[] {
  return [...entries.keys()].filter((name) => pattern.test(name)).sort();
}
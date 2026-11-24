/**
 * 已知二进制容器后缀，且没有任何预览实现。
 *
 * 这些后缀的字节永远不是可读文本，所以路由时直接进入“不可预览”，不再退回
 * 纯文本。不确定的后缀（例如 key / 凭据文件）刻意留在列表外：它们可能是文本，
 * 宁可退回纯文本也不要误报。
 */
import { documentFileName, matchedSuffixLength } from './suffix';

/** lazy 占位注册的展示原因。 */
export const LAZY_REASON = '尚未接入';

/** 命中二进制后缀、且没有专门渲染器时的原因。 */
export const UNVIEWABLE_BINARY_REASON = '这是二进制文件，当前没有可用的预览实现。';

/** 注册表里没有任何可用实现时的原因。 */
export const NO_VIEWER_REASON = '没有能显示这个文件的预览实现。';

/** 已知二进制后缀。`key` 刻意不在此列：它常与可读的密钥/凭据文本冲突。 */
export const UNVIEWABLE_BINARY_EXTENSIONS: readonly string[] = [
  // 视频
  'mp4', 'mov', 'avi', 'mkv', 'webm', 'flv', 'wmv', 'm4v',
  // 音频
  'mp3', 'wav', 'flac', 'ogg', 'm4a', 'aac', 'wma', 'opus',
  // 压缩包
  'zip', 'gz', 'tgz', 'bz2', 'xz', 'zst', '7z', 'rar', 'tar', 'jar',
  // Office 文档（Phase 2 会由 lazy 槽接管；这里保留兜底）
  'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'odt', 'ods', 'odp', 'pages', 'numbers',
  // 可执行文件与编译产物
  'exe', 'dll', 'so', 'dylib', 'bin', 'o', 'class', 'pyc', 'wasm',
  // 字体
  'ttf', 'otf', 'woff', 'woff2', 'eot',
  // 磁盘镜像与数据库
  'dmg', 'iso', 'img', 'sqlite', 'db',
  // 设计文件与没有渲染器的图片格式
  'psd', 'ai', 'sketch', 'tiff', 'tif', 'heic', 'heif', 'avif',
];

/**
 * 文件名的后缀是否属于已知的二进制容器。
 * @param path - 解码后的文件名或路径。
 * @returns 命中二进制后缀时为 true。
 */
export function unviewableBinaryPath(path: string): boolean {
  return matchedSuffixLength(documentFileName(path), UNVIEWABLE_BINARY_EXTENSIONS) > 0;
}
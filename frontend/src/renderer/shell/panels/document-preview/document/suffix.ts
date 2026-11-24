/**
 * 文件名后缀匹配：任何消费方（注册表、不可预览判断、集成层）都用同一套
 * 归一化规则，避免同一条路径在不同地方得到不同结论。
 *
 * 规则：
 * - 后缀忽略大小写，声明时可以带或不带前导点；
 * - 只做“文件名以 `.后缀` 结尾”的精确匹配，不做模糊/包含匹配；
 * - 复合后缀（如 `tar.gz`）按长度参与竞争，最长者胜出。
 */

/**
 * 归一化一个声明的后缀。
 * @param extension - 声明后缀，可带前导点。
 * @returns 去掉前导点并转小写的后缀。
 */
export function normalizeSuffix(extension: string): string {
  return extension.toLowerCase().replace(/^\./u, '');
}

/**
 * 路径用来做后缀匹配的文件名部分。
 * @param path - 解码后的文件名或路径；接受 `\` 作为分隔符。
 * @returns 小写的最后一段路径。
 */
export function documentFileName(path: string): string {
  const normalized = path.replaceAll('\\', '/').toLowerCase();
  return normalized.slice(normalized.lastIndexOf('/') + 1);
}

/**
 * 文件名命中的最长声明后缀长度。
 * @param name - {@link documentFileName} 得到的小写文件名。
 * @param extensions - 声明后缀；接受 `tar.gz` 这类复合后缀。
 * @returns 命中的归一化后缀长度；没有命中时为 0。
 */
export function matchedSuffixLength(name: string, extensions: readonly string[]): number {
  return Math.max(0, ...extensions
    .map(normalizeSuffix)
    .filter((extension) => extension.length > 0 && name.endsWith(`.${extension}`))
    .map((extension) => extension.length));
}

/**
 * 文件名的最后一段后缀，用于语言推断等只需要一个后缀的场景。
 * @param path - 解码后的文件名或路径。
 * @returns 小写后缀（可能为空字符串）。
 */
export function suffixOf(path: string): string {
  const name = documentFileName(path);
  const index = name.lastIndexOf('.');
  return index === -1 ? '' : name.slice(index + 1);
}
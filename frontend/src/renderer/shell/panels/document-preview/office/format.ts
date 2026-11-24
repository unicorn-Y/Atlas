/**
 * Office 后缀与降级判定。
 *
 * 单独成文件是为了让 FilesPanel 的接线只依赖这份轻量元数据，不把 ZIP/XML
 * 解析器拉进面板所在的 chunk。
 */

/** 预览认可的 Office 后缀。 */
export type OfficeFormat = 'docx' | 'doc' | 'odt' | 'pptx' | 'ppt' | 'odp' | 'pages' | 'numbers';

/** 能用 ZIP+XML 解析的后缀。 */
export const OFFICE_PARSEABLE_FORMATS: readonly OfficeFormat[] = ['docx', 'odt', 'pptx', 'odp'];

/** 只能降级到隔离渲染/外部程序的旧格式。 */
export const OFFICE_LEGACY_FORMATS: readonly OfficeFormat[] = ['doc', 'ppt', 'pages', 'numbers'];

/**
 * 从路径取 Office 格式。
 * @param path - 文件路径。
 * @returns 认可的后缀，或 undefined。
 */
export function officeFormat(path: string): OfficeFormat | undefined {
  const suffix = path.replaceAll('\\', '/').split('/').at(-1)?.split('.').at(-1)?.toLowerCase();
  return (['docx', 'doc', 'odt', 'pptx', 'ppt', 'odp', 'pages', 'numbers'] as const)
    .find((format) => format === suffix);
}

/**
 * 是否是需要降级的旧二进制格式。
 * @param format - {@link officeFormat} 的结果。
 */
export function isLegacyOffice(format: OfficeFormat | undefined): boolean {
  return format !== undefined && (OFFICE_LEGACY_FORMATS as readonly string[]).includes(format);
}
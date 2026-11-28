/** Office 文档预览的注册入口（Phase 2 已接管）。 */
import { t } from '../../../../services/i18n';
import type { DocumentPreviewDefinition } from '../document/contract';
import { LazyOfficeBody } from './LazyOfficeBody';

/** Office 实现的稳定 id。 */
export const OFFICE_PREVIEW_ID = 'document-preview/office';

/**
 * Word/OpenDocument/Keynote 等后缀。`key` 刻意不在此列：它常与可读的密钥/
 * 凭据文件同名，误判成二进制会隐藏本应可读的文本。
 */
export const OFFICE_EXTENSIONS: readonly string[] = [
  'doc', 'docx', 'odt', 'ppt', 'pptx', 'odp', 'pages', 'numbers',
];

/** @returns Office 的 ready 描述；解析器通过 {@link LazyOfficeBody} 按需加载。 */
export function officePreviewDefinition(): DocumentPreviewDefinition {
  return {
    id: OFFICE_PREVIEW_ID,
    extensions: OFFICE_EXTENSIONS,
    binaryExtensions: OFFICE_EXTENSIONS,
    priority: 'builtin',
    title: () => t('Office 文档'),
    loading: 'bytes',
    wrap: false,
    renderer: LazyOfficeBody,
  };
}

export { LazyOfficeBody };
/** PDF 预览的注册入口（Phase 2 已接管）。 */
import type { DocumentPreviewDefinition } from '../document/contract';
import { LazyPdfBody } from './LazyPdfBody';

/** PDF 实现的稳定 id。 */
export const PDF_PREVIEW_ID = 'document-preview/pdf';

/** PDF 后缀。 */
export const PDF_EXTENSIONS: readonly string[] = ['pdf'];

/** @returns PDF 的 ready 描述；阅读器通过 {@link LazyPdfBody} 按需加载。 */
export function pdfPreviewDefinition(): DocumentPreviewDefinition {
  return {
    id: PDF_PREVIEW_ID,
    extensions: PDF_EXTENSIONS,
    binaryExtensions: PDF_EXTENSIONS,
    priority: 'builtin',
    title: () => 'PDF',
    loading: 'bytes',
    wrap: false,
    renderer: LazyPdfBody,
  };
}

export { LazyPdfBody };
/**
 * document-preview 的公开面。
 *
 * 路由访问：
 *   documentPreviews.register(...) / .resolve(path) / .getSnapshot()
 *   或便捷函数 registerDocumentPreview / resolveDocumentPreview / routingTable。
 *
 * 组件：
 *   <DocumentPreview path content|load onClose />。
 */
import { ensureBuiltinDocumentPreviews } from './builtins';
import { documentPreviews } from './document/previews';
import type { DocumentPreviewDefinition } from './document/contract';

// 模块首次求值时装入内置实现；重复导入是幂等的。
ensureBuiltinDocumentPreviews();

export { DocumentPreview, useDocumentPreviewDefinitions } from './DocumentPreview';
export { documentPreviews } from './document/previews';
export {
  DocumentPreviewRegistry,
  binaryDocumentPath,
  matchingDocumentPreviews,
  resolveDocumentPreview,
} from './document/registry';
export { documentFileName, matchedSuffixLength, normalizeSuffix, suffixOf } from './document/suffix';
export { documentPreviewRoutingTable, type DocumentRoutingRow } from './document/routing';
export {
  LAZY_REASON,
  NO_VIEWER_REASON,
  UNVIEWABLE_BINARY_EXTENSIONS,
  UNVIEWABLE_BINARY_REASON,
  unviewableBinaryPath,
} from './document/unviewable';
export { lazyDocumentPreview } from './document/lazy';

export type {
  DocumentBodyProps,
  DocumentContent,
  DocumentLoadMode,
  DocumentPreviewDefinition,
  DocumentPreviewProps,
  DocumentPreviewStatus,
  DocumentResolution,
} from './document/contract';

export { PLAIN_TEXT_FALLBACK_ID, TEXT_EXTENSIONS, TEXT_PREVIEW_ID, textPreviewDefinition } from './text/index';
export { CODE_EXTENSIONS, CODE_PREVIEW_ID, codePreviewDefinition } from './code/index';
export { fenceFor, fencedCode, languageForPath } from './code/language';
export { MARKDOWN_EXTENSIONS, MARKDOWN_PREVIEW_ID, markdownPreviewDefinition } from './markdown/index';
export { parseFrontmatter, splitFrontmatter } from './markdown/frontmatter';
export type { FrontmatterEntry, FrontmatterField, FrontmatterParse, FrontmatterSplit, FrontmatterValue } from './markdown/frontmatter';
export { IMAGE_EXTENSIONS, IMAGE_PREVIEW_ID, imageMediaType, imagePreviewDefinition } from './image/index';
export {
  MAX_SCALE,
  MIN_SCALE,
  ZOOM_STEPS,
  clampPan,
  clampScale,
  displaySize,
  fitScale,
  nextZoom,
  normalizeRotation,
  panBounds,
  rotatedSize,
  zoomAboutPoint,
} from './image/geometry';
export type { Point, Size, ZoomMode, ZoomState } from './image/geometry';
export { HTML_EXTENSIONS, HTML_PREVIEW_ID, HTML_UNVIEWABLE_REASON, htmlPreviewDefinition } from './html/index';
export { PDF_EXTENSIONS, PDF_PREVIEW_ID, pdfPreviewDefinition } from './pdf/index';
export { EXCEL_EXTENSIONS, EXCEL_BINARY_EXTENSIONS, EXCEL_PREVIEW_ID, excelPreviewDefinition } from './excel/index';
export { OFFICE_EXTENSIONS, OFFICE_PREVIEW_ID, officePreviewDefinition } from './office/index';
export { appendCitation, citationFileName, formatDocumentCitation, MAX_CITATION_SELECTION } from './document/citation';
export type { CiteToChat, DocumentCitation } from './document/contract';
export { FIT_WIDTH, MAX_ZOOM, MIN_ZOOM, ZOOM_STEPS as DOCUMENT_ZOOM_STEPS } from './zoom/types';
export type { ZoomLabels, ZoomPreference } from './zoom/types';
export { clampZoom, fitWidthZoom, stepZoom, zoomAboutPointer, zoomPercent } from './zoom/geometry';
export { ZoomViewport } from './zoom/ZoomViewport';
export { MAX_TEXT_BYTES, binaryNotice, clipText, decodeTextBytes, isBinaryData, resolveTextContent, truncationNotice } from './text/guards';
export { DEFAULT_PAGE_LINES, MAX_PAGE_LINES, formatLineNumber, gutterWidth, lineCountOf, lineWindow, pageIndexForLine, pageWindow, paginateText } from './text/lines';
export type { TextPage } from './text/lines';
export {
  FILES_PANEL_TEXT_EXTENSIONS,
  FILES_PANEL_TEXT_PREVIEW_ID,
  registerFilesPanelTextPreviews,
} from './filesPanel';

/**
 * 向共享注册表登记一个实现。
 * @param definition - 唯一实现与后缀。
 * @returns 注销函数；重复 id 等非法声明会抛错。
 */
export function registerDocumentPreview(definition: DocumentPreviewDefinition): () => void {
  return documentPreviews.register(definition);
}
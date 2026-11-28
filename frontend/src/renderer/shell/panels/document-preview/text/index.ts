/** 纯文本与纯文本回退的注册入口。 */
import { t } from '../../../../services/i18n';
import type { DocumentPreviewDefinition } from '../document/contract';
import { TextPreview } from './TextPreview';

/** 明确声明为纯文本的实现的稳定 id。 */
export const TEXT_PREVIEW_ID = 'document-preview/text';

/** 未知后缀回退实现的稳定 id。 */
export const PLAIN_TEXT_FALLBACK_ID = 'document-preview/plain-text';

/** 明确按纯文本预览的后缀；其余未知后缀由回退项兜底。`csv`/`tsv` 由表格阅读器接管。 */
export const TEXT_EXTENSIONS: readonly string[] = [
  'txt', 'text', 'log', 'out', 'err', 'ini', 'cfg', 'conf', 'env',
  'properties', 'rst', 'adoc', 'tex', 'srt', 'vtt',
  'gitignore', 'gitattributes', 'editorconfig', 'dockerignore', 'npmrc', 'nvmrc',
];

/** @returns 明确声明的纯文本定义（带分页、行号与行锚）。 */
export function textPreviewDefinition(): DocumentPreviewDefinition {
  return {
    id: TEXT_PREVIEW_ID,
    extensions: TEXT_EXTENSIONS,
    priority: 'builtin',
    title: () => t('纯文本'),
    loading: 'text',
    wrap: true,
    sourceLines: true,
    renderer: TextPreview,
  };
}

/**
 * 未知后缀的回退定义。注册表的 `resolve` 只在没有任何后缀命中、且不是已知
 * 二进制后缀时使用它，所以它不参与后缀竞争。
 * @returns 带 `fallback: true` 的纯文本定义。
 */
export function plainTextFallbackDefinition(): DocumentPreviewDefinition {
  return {
    id: PLAIN_TEXT_FALLBACK_ID,
    extensions: [],
    fallback: true,
    priority: 'builtin',
    title: () => t('纯文本'),
    loading: 'text',
    wrap: true,
    sourceLines: true,
    renderer: TextPreview,
  };
}
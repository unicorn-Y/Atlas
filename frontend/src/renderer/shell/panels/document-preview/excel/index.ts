/** 电子表格预览的注册入口（Phase 2 已接管，含 CSV/TSV）。 */
import { t } from '../../../../services/i18n';
import type { DocumentPreviewDefinition } from '../document/contract';
import { LazyExcelBody } from './LazyExcelBody';

/** Excel 实现的稳定 id。 */
export const EXCEL_PREVIEW_ID = 'document-preview/excel';

/** 电子表格后缀；`csv`/`tsv` 也由表格阅读器接管（按字段原样显示）。 */
export const EXCEL_EXTENSIONS: readonly string[] = ['xls', 'xlsx', 'xlsm', 'xlsb', 'ods', 'csv', 'tsv'];

/** 字节不是可读文本的后缀；CSV/TSV 仍按字节解码，但允许文本回退。 */
export const EXCEL_BINARY_EXTENSIONS: readonly string[] = ['xls', 'xlsx', 'xlsm', 'xlsb', 'ods'];

/** @returns Excel 的 ready 描述；阅读器通过 {@link LazyExcelBody} 按需加载。 */
export function excelPreviewDefinition(): DocumentPreviewDefinition {
  return {
    id: EXCEL_PREVIEW_ID,
    extensions: EXCEL_EXTENSIONS,
    binaryExtensions: EXCEL_BINARY_EXTENSIONS,
    priority: 'builtin',
    title: () => t('表格'),
    loading: 'bytes',
    wrap: false,
    renderer: LazyExcelBody,
  };
}

export { LazyExcelBody };
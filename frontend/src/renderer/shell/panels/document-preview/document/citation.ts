import { t } from '../../../../services/i18n';
/**
 * 把预览器的引用描述格式化成输入框里的一段 Markdown。
 *
 * 这里只有纯函数：预览器负责给出“引用了什么”，App 负责把它放进草稿。
 * 同一个文件被引用多次时，宿主按原样追加，不做去重（用户可能想引用不同页）。
 */
import type { DocumentCitation } from './contract';

/** 选区文本最多带多少字符，避免一次引用把输入框塞满。 */
export const MAX_CITATION_SELECTION = 4_000;

/** 路径最后一段，用于展示。 */
export function citationFileName(path: string): string {
  const parts = path.replaceAll('\\', '/').split('/').filter(Boolean);
  return parts.at(-1) ?? path;
}

const lines = (range: readonly [number, number]): string => range[0] === range[1]
  ? `第 ${range[0] + 1} 行`
  : `第 ${range[0] + 1}–${range[1] + 1} 行`;

/**
 * 生成可以直接粘进对话的引用文本。
 * @param citation - 预览器给出的引用描述。
 * @returns Markdown 文本；选区部分以引用块呈现。
 */
export function formatDocumentCitation(citation: DocumentCitation): string {
  const name = citation.label ?? citationFileName(citation.path);
  const head = `引用自 \`${citation.path}\``;
  const selection = citation.selection?.trim().slice(0, MAX_CITATION_SELECTION);
  switch (citation.kind) {
    case 'pdf-page':
      return t(`${head} · 第 ${citation.page ?? 1} 页（${name}）`);
    case 'office-slide': {
      const element = citation.slideElementId !== undefined ? ` · 元素 ${citation.slideElementId}`
        : citation.anchor === undefined ? '' : ` · ${citation.anchor}`;
      const cell = citation.tableCell === undefined ? '' : ` · 表格单元格 R${citation.tableCell.row}C${citation.tableCell.column}`;
      return t(`${head} · 第 ${citation.page ?? 1} 张幻灯片${element}${cell}${citation.fingerprint ? ` · 内容指纹 ${citation.fingerprint}` : ''}${selection ? `：\n\n${selection.split('\n').map((line) => `> ${line}`).join('\n')}` : ''}（${name}）`);
    }
    case 'excel-sheet': {
      const where = [`工作表「${citation.sheet ?? 'Sheet1'}」`];
      if (citation.rows !== undefined) where.push(lines(citation.rows));
      if (citation.columns !== undefined) where.push(`列 ${citation.columns[0] + 1}–${citation.columns[1] + 1}`);
      return `${head} · ${where.join(' · ')}（${name}）`;
    }
    case 'text-selection': {
      const where = citation.anchor === undefined ? '' : ` · ${citation.anchor}`;
      return selection === undefined || selection.length === 0
        ? `${head}${where} 的选中文本（${name}）`
        : `${head}${where} 的选中文本（${name}）：\n\n${selection.split('\n').map((line) => `> ${line}`).join('\n')}`;
    }
    case 'text-lines':
      return citation.lines === undefined
        ? `${head}（${name}）`
        : `${head} · ${lines(citation.lines)}（${name}）`;
    case 'file':
    default:
      return `${head}（${name}）`;
  }
}

/**
 * 把一段引用追加到现有草稿末尾。
 * @param draft - 当前输入框内容。
 * @param citation - 新的引用。
 * @returns 追加后的草稿；草稿为空时不留下前导空行。
 */
export function appendCitation(draft: string, citation: DocumentCitation): string {
  const block = formatDocumentCitation(citation);
  if (draft.trim().length === 0) return block;
  return `${draft.trimEnd()}\n\n${block}`;
}

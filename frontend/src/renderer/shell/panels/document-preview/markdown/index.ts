/** Markdown 预览的注册入口。 */
import type { DocumentPreviewDefinition } from '../document/contract';
import { MarkdownBody } from './MarkdownBody';

/** Markdown 实现的稳定 id。 */
export const MARKDOWN_PREVIEW_ID = 'document-preview/markdown';

/** 认作 Markdown 的后缀；`mdx` 按普通 Markdown 渲染（不执行 JSX）。 */
export const MARKDOWN_EXTENSIONS: readonly string[] = ['md', 'markdown', 'mdown', 'mkd', 'mdx'];

/** @returns Markdown 预览定义。 */
export function markdownPreviewDefinition(): DocumentPreviewDefinition {
  return {
    id: MARKDOWN_PREVIEW_ID,
    extensions: MARKDOWN_EXTENSIONS,
    priority: 'builtin',
    title: () => 'Markdown',
    loading: 'text',
    wrap: true,
    sourceLines: true,
    renderer: MarkdownBody,
  };
}
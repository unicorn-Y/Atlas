import { t } from '../../../../services/i18n';
/**
 * Markdown 预览：react-markdown + remark-gfm + rehype-highlight + KaTeX。
 * 前导 frontmatter 会被拆出来用字段面板展示，而不是当成正文标题。
 */
import { X } from 'lucide-react';
import { useMemo, type ReactNode } from 'react';
import ReactMarkdown from 'react-markdown';
import rehypeHighlight from 'rehype-highlight';
import rehypeKatex from 'rehype-katex';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import 'katex/dist/katex.min.css';
import type { DocumentBodyProps } from '../document/contract';
import { UnviewableBody } from '../components/UnviewableBody';
import { binaryNotice, clipText, resolveTextContent, truncationNotice } from '../text/guards';
import { splitFrontmatter } from './frontmatter';
import { FrontmatterFields } from './frontmatter-fields';

/**
 * 渲染 Markdown。
 * @param props - 文档内容与路径。
 * @returns 带 frontmatter 面板与截断提示的 Markdown 视图。
 */
export function MarkdownBody({ path, content, onClose }: DocumentBodyProps): ReactNode {
  const resolved = useMemo(() => resolveTextContent(content), [content]);
  const split = useMemo(() => splitFrontmatter(resolved.text), [resolved.text]);
  const clipped = useMemo(() => clipText(split?.body ?? resolved.text), [split, resolved.text]);
  const truncated = resolved.truncated || clipped.clipped;
  const notice = truncated ? (resolved.truncated ? truncationNotice(true) : '文件较大，只显示了前 512 KB。') : undefined;

  if (resolved.binary) {
    return <UnviewableBody path={path} reason={binaryNotice()} onClose={onClose} />;
  }

  return <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-markdown-preview>
    <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-2.5 py-1.5 text-[11.5px] text-fg-3">
      <span className="min-w-0 flex-1 truncate font-mono">{path}</span>
      {split !== undefined && <span className="shrink-0 rounded bg-sunken px-1.5 py-0.5 text-[10.5px]">frontmatter</span>}
      {truncated && <span className="shrink-0 rounded bg-warn-soft px-1.5 py-0.5 text-[10.5px] text-fg-2">{t(`已截断`)}</span>}
      {onClose !== undefined && <button type="button" aria-label={t("关闭预览")} title={t("关闭预览")} onClick={onClose}
        className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>}
    </div>
    <div className="min-h-0 flex-1 overflow-auto">
      {split !== undefined && <div className="border-b border-line bg-sunken px-4 py-2" data-frontmatter>
        <FrontmatterFields source={split.source} />
      </div>}
      <div className="prose-atlas px-4 py-3 text-[13.5px]">
        <ReactMarkdown remarkPlugins={[remarkGfm, [remarkMath, { singleDollarTextMath: true }]]}
          rehypePlugins={[rehypeHighlight, [rehypeKatex, { throwOnError: false, strict: false }]]}>{clipped.text}</ReactMarkdown>
      </div>
      {notice !== undefined && <p className="m-0 border-t border-line bg-sunken px-4 py-1.5 text-[11px] text-fg-3">{notice}</p>}
    </div>
  </div>;
}
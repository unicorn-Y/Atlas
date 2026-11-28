/**
 * 源码预览：用 rehype-highlight 做语法高亮；语言无法识别或高亮失败时退回
 * 纯 `<pre>`。这里没有行号（行号属于 TextPreview），但保留了换行切换与截断提示。
 */
import { t } from '../../../../services/i18n';
import { WrapText, X } from 'lucide-react';
import { useMemo, useRef, useState, type ReactNode } from 'react';
import ReactMarkdown from 'react-markdown';
import rehypeHighlight from 'rehype-highlight';
import remarkGfm from 'remark-gfm';
import type { DocumentBodyProps } from '../document/contract';
import { cn } from '../../../../ui/cn';
import { UnviewableBody } from '../components/UnviewableBody';
import { CitationButton } from '../components/CitationButton';
import { MAX_CITATION_SELECTION } from '../document/citation';
import { previewSelection } from '../document/selection';
import { binaryNotice, clipText, resolveTextContent, truncationNotice } from '../text/guards';
import { lineCountOf } from '../text/lines';
import { fencedCode, languageForPath } from './language';

/**
 * 渲染源码。
 * @param props - 文档内容与路径。
 * @returns 高亮代码块，或二进制不可预览提示。
 */
export function CodeBody({ path, definition, content, onClose, onCiteToChat }: DocumentBodyProps): ReactNode {
  const resolved = useMemo(() => resolveTextContent(content), [content]);
  const [wrap, setWrap] = useState(definition.wrap !== false);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const clipped = useMemo(() => clipText(resolved.text), [resolved.text]);
  const language = languageForPath(path);
  const markdown = useMemo(
    () => (language === undefined ? undefined : fencedCode(clipped.text, language)),
    [clipped.text, language],
  );
  const truncated = resolved.truncated || clipped.clipped;

  if (resolved.binary) {
    return <UnviewableBody path={path} reason={binaryNotice()} onClose={onClose} />;
  }

  const cite = onCiteToChat === undefined ? undefined : (): void => {
    const selection = previewSelection(bodyRef.current);
    if (selection !== undefined) {
      onCiteToChat({ kind: 'text-selection', path, selection: selection.text.slice(0, MAX_CITATION_SELECTION) });
      return;
    }
    onCiteToChat({ kind: 'file', path });
  };

  return <div ref={bodyRef} className="flex min-h-0 flex-1 flex-col overflow-hidden" data-code-preview>
    <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-2.5 py-1.5 text-[11.5px] text-fg-3">
      <span className="min-w-0 flex-1 truncate font-mono">{path}</span>
      <CitationButton onClick={cite} title={t("引用选中代码或文件到对话")} />
      {language !== undefined && <span className="shrink-0 rounded bg-sunken px-1.5 py-0.5 font-mono text-[10.5px] text-fg-2">{language}</span>}
      <span className="shrink-0 tabular-nums">{t(`${lineCountOf(clipped.text)} 行`)}</span>
      {truncated && <span className="shrink-0 rounded bg-warn-soft px-1.5 py-0.5 text-[10.5px] text-fg-2" title={truncationNotice(true)}>{t(`已截断`)}</span>}
      <button type="button" aria-label={t("切换自动换行")} aria-pressed={wrap} title={t("切换自动换行")} onClick={() => setWrap((value) => !value)}
        className={cn('grid size-6 place-items-center rounded hover:bg-hover', wrap ? 'bg-selected text-fg' : 'text-fg-3 hover:text-fg')}><WrapText size={12} /></button>
      {onClose !== undefined && <button type="button" aria-label={t("关闭预览")} title={t("关闭预览")} onClick={onClose}
        className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>}
    </div>
    {truncated && <p className="m-0 shrink-0 border-b border-line bg-sunken px-3 py-1 text-[11px] text-fg-3">{truncationNotice(true)}</p>}
    {markdown === undefined
      ? <pre className={cn('m-0 min-h-0 flex-1 overflow-auto bg-code p-3 font-mono text-[12px] leading-[1.6] text-fg-2',
        wrap ? 'whitespace-pre-wrap break-words' : 'whitespace-pre')}>{clipped.text}</pre>
      : <div className={cn(
        'min-h-0 flex-1 overflow-auto bg-code p-3 text-fg-2',
        '[&_pre]:m-0 [&_pre]:overflow-visible [&_pre]:bg-transparent [&_pre]:p-0 [&_pre]:font-mono [&_pre]:text-[12px] [&_pre]:leading-[1.6]',
        wrap ? '[&_pre]:whitespace-pre-wrap [&_pre]:break-words' : '[&_pre]:whitespace-pre',
      )}>
        <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[rehypeHighlight]}>{markdown}</ReactMarkdown>
      </div>}
  </div>;
}
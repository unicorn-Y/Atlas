import { t } from '../services/i18n';
import { useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { ExternalLink, Maximize2, X } from 'lucide-react';
import styles from '../App.module.css';
import ImagePreview from './message-actions/ImagePreview';
import { classifyMarkdownLink, safeMarkdownImageSource, splitMarkdownDestination } from '../services/markdownLinks';

// 图片排在最前：`![alt](src)` 不能先被链接分支吃掉。
const INLINE_PATTERN = /(!\[[^\]]*\]\([^)]+\)|`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*|\[[^\]]+\]\([^)]+\))/g;

export type AnnotatedImageAttach = (pngDataUrl: string) => void | boolean;

function splitTableRow(line: string): string[] {
  return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((cell) => cell.trim());
}

function MarkdownTable({ rows, onAttachAnnotatedImage }: { rows: string[][]; onAttachAnnotatedImage?: AnnotatedImageAttach }) {
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState('');
  const copy = async (format: 'markdown' | 'tsv') => {
    const text = format === 'tsv'
      ? rows.map((row) => row.join('\t')).join('\n')
      : [
        `| ${rows[0].join(' | ')} |`,
        `| ${rows[0].map(() => '---').join(' | ')} |`,
        ...rows.slice(1).map((row) => `| ${row.join(' | ')} |`),
      ].join('\n');
    try { await navigator.clipboard.writeText(text); setStatus(format === 'tsv' ? t("已复制 TSV") : t("已复制 Markdown")); }
    catch { setStatus(t("复制失败，请检查剪贴板权限")); }
  };
  const exportCsv = () => {
    const csv = `\uFEFF${rows.map((row) => row.map((cell) => `"${cell.replace(/"/g, '""')}"`).join(',')).join('\r\n')}`;
    const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
    const anchor = document.createElement('a');
    anchor.href = url; anchor.download = 'markdown-table.csv'; anchor.rel = 'noopener';
    document.body.append(anchor); anchor.click(); anchor.remove(); window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const table = <table className="min-w-full border-collapse text-left text-[13px]"><thead><tr>{rows[0].map((cell, index) => <th key={index} scope="col" className="border-b border-line bg-sunken px-3 py-2 font-semibold text-heading">{inline(cell, onAttachAnnotatedImage)}</th>)}</tr></thead>
    <tbody>{rows.slice(1).map((row, rowIndex) => <tr key={rowIndex} className="border-b border-line last:border-0">{rows[0].map((_, colIndex) => <td key={colIndex} className="px-3 py-2 align-top text-fg-2">{inline(row[colIndex] ?? '', onAttachAnnotatedImage)}</td>)}</tr>)}</tbody></table>;
  return <div className="my-3 min-w-0">
    <div className="mb-1 flex flex-wrap items-center justify-end gap-1">
      <button type="button" onClick={() => void copy('markdown')} className="rounded-md px-2 py-1 text-[11.5px] text-fg-3 hover:bg-hover hover:text-fg">{t(`复制 Markdown`)}</button>
      <button type="button" onClick={() => void copy('tsv')} className="rounded-md px-2 py-1 text-[11.5px] text-fg-3 hover:bg-hover hover:text-fg">{t(`复制 TSV`)}</button>
      <button type="button" onClick={exportCsv} className="rounded-md px-2 py-1 text-[11.5px] text-fg-3 hover:bg-hover hover:text-fg">{t(`导出 CSV`)}</button>
      <button type="button" onClick={() => setOpen(true)} aria-label={t("全屏预览表格")} className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11.5px] text-fg-3 hover:bg-hover hover:text-fg"><Maximize2 size={12} />{t("全屏预览")}</button>
      {status && <span role="status" className="px-1 text-[11px] text-fg-3">{status}</span>}
    </div>
    <div className="scroll-contain max-w-full overflow-x-auto rounded-lg border border-line">{table}</div>
    {open && createPortal(<div className="fixed inset-0 z-[120] grid place-items-center bg-black/60 p-3" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setOpen(false); }}>
      <section role="dialog" aria-modal="true" aria-label={t("全屏表格预览")} className="flex h-[min(94vh,100%)] w-full flex-col overflow-hidden rounded-xl border border-line bg-panel shadow-2xl">
        <header className="flex items-center border-b border-line px-4 py-2"><strong className="flex-1 text-sm text-heading">{t(`表格预览`)}</strong><button type="button" aria-label={t("关闭表格预览")} onClick={() => setOpen(false)} className="grid size-8 place-items-center rounded-md text-fg-3 hover:bg-hover"><X size={16} /></button></header>
        <div className="scroll-contain min-h-0 flex-1 overflow-auto p-3">{table}</div>
      </section>
    </div>, document.body)}
  </div>;
}

function inline(text: string, onAttachAnnotatedImage?: AnnotatedImageAttach): ReactNode[] {
  const nodes: ReactNode[] = [];
  let cursor = 0;
  for (const match of text.matchAll(INLINE_PATTERN)) {
    const token = match[0];
    const start = match.index ?? 0;
    if (start > cursor) nodes.push(text.slice(cursor, start));
    if (token.startsWith('`')) nodes.push(<code key={start}>{token.slice(1, -1)}</code>);
    else if (token.startsWith('**')) nodes.push(<strong key={start}>{token.slice(2, -2)}</strong>);
    else if (token.startsWith('*')) nodes.push(<em key={start}>{token.slice(1, -1)}</em>);
    else if (token.startsWith('![')) {
      const image = /^!\[([^\]]*)\]\(([^)]+)\)$/.exec(token);
      const source = image ? safeMarkdownImageSource(image[2]) : null;
      // 非绝对 HTTP(S) 的图片不进入 DOM；保留 alt 文本，和 DSH markdown 契约一致。
      if (image && source) nodes.push(<ImagePreview key={start} src={source} alt={image[1]} title={splitMarkdownDestination(image[2]).title} onAttachAnnotatedImage={onAttachAnnotatedImage} />);
      else nodes.push(image?.[1] || '图片');
    } else {
      const link = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(token);
      const classified = link ? classifyMarkdownLink(link[2]) : null;
      if (link && classified?.kind === 'external') {
        nodes.push(<a key={start} href={classified.href} target="_blank" rel="noopener noreferrer" title={splitMarkdownDestination(link[2]).title}
          className="inline-flex items-center gap-0.5"><ExternalLink size={11} aria-hidden="true" />{link[1]}</a>);
      } else if (link) {
        // 片段、相对路径与不安全协议都退化为纯文本，不生成可点击节点。
        nodes.push(link[1]);
      } else nodes.push(token);
    }
    cursor = start + token.length;
  }
  if (cursor < text.length) nodes.push(text.slice(cursor));
  return nodes;
}

export function renderMarkdown(source: string, options: { onAttachAnnotatedImage?: AnnotatedImageAttach } = {}): ReactNode[] {
  const lines = source.replace(/\r\n?/g, '\n').split('\n');
  const renderInline = (value: string) => inline(value, options.onAttachAnnotatedImage);
  const blocks: ReactNode[] = [];
  let paragraph: string[] = [];
  let list: string[] = [];
  let ordered = false;
  let code: string[] | null = null;
  let codeLanguage = '';
  const isTableDivider = (line: string) => {
    const cells = splitTableRow(line);
    return cells.length > 1 && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
  };
  const flushParagraph = () => {
    if (paragraph.length) blocks.push(<p key={`p-${blocks.length}`}>{renderInline(paragraph.join(' '))}</p>);
    paragraph = [];
  };
  const flushList = () => {
    if (!list.length) return;
    const Items = list.map((item, index) => <li key={index}>{renderInline(item)}</li>);
    blocks.push(ordered ? <ol key={`l-${blocks.length}`}>{Items}</ol> : <ul key={`l-${blocks.length}`}>{Items}</ul>);
    list = [];
  };

  for (let lineIndex = 0; lineIndex < lines.length; lineIndex += 1) {
    const line = lines[lineIndex];
    if (/^```/.test(line)) {
      flushParagraph(); flushList();
      if (code) {
        blocks.push(<pre key={`c-${blocks.length}`} data-language={codeLanguage || undefined}><code>{code.join('\n')}</code></pre>);
        code = null;
        codeLanguage = '';
      } else {
        code = [];
        codeLanguage = line.slice(3).trim().split(/\s+/, 1)[0] ?? '';
      }
      continue;
    }
    if (code) { code.push(line); continue; }
    if (line.includes('|') && lines[lineIndex + 1] && isTableDivider(lines[lineIndex + 1])) {
      flushParagraph(); flushList();
      const tableRows = [splitTableRow(line)];
      let rowIndex = lineIndex + 2;
      while (rowIndex < lines.length && lines[rowIndex].includes('|') && lines[rowIndex].trim()) {
        tableRows.push(splitTableRow(lines[rowIndex]));
        rowIndex += 1;
      }
      blocks.push(<MarkdownTable key={`t-${blocks.length}`} rows={tableRows} onAttachAnnotatedImage={options.onAttachAnnotatedImage} />);
      lineIndex = rowIndex - 1;
      continue;
    }
    if (!line.trim()) { flushParagraph(); flushList(); continue; }
    const heading = /^(#{1,6})\s+(.+)$/.exec(line);
    if (heading) {
      flushParagraph(); flushList();
      const level = heading[1].length;
      const Heading = `h${level}` as keyof JSX.IntrinsicElements;
      blocks.push(<Heading key={`h-${blocks.length}`}>{renderInline(heading[2])}</Heading>);
      continue;
    }
    const item = /^(\s*)([-*+]\s+|\d+[.)]\s+)(.+)$/.exec(line);
    if (item) {
      flushParagraph();
      const isOrdered = /^\d/.test(item[2]);
      if (list.length && ordered !== isOrdered) flushList();
      ordered = isOrdered;
      list.push(item[3]);
      continue;
    }
    flushList(); paragraph.push(line.trim());
  }
  if (code) blocks.push(<pre key={`c-${blocks.length}`} data-language={codeLanguage || undefined}><code>{code.join('\n')}</code></pre>);
  flushParagraph(); flushList();
  return blocks;
}

export default function MarkdownContent({ content, onAttachAnnotatedImage }: { content: string; onAttachAnnotatedImage?: AnnotatedImageAttach }) {
  return <div className={styles.markdownContent}>{renderMarkdown(content, { onAttachAnnotatedImage })}</div>;
}

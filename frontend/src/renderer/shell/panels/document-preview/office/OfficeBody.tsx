import { localizeTable, t } from '../../../../services/i18n';
/**
 * Office 阅读器：docx / pptx / odt / odp 的只读文本视图。
 *
 * 解析走 {@link officePreviewCache}（LRU + retain/release），同一文件在一次
 * 会话里重开不会重复解压；旧二进制格式不伪造内容，明确降级。
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { ExternalLink, FileWarning, RotateCcw } from 'lucide-react';
import { cn } from '../../../../ui/cn';
import type { CiteToChat, DocumentBodyProps, DocumentCitation } from '../document/contract';
import { parseDocumentAnchor } from '../document/anchors';
import { documentViewerStore, useDocumentViewerAnchor } from '../document/viewerStore';
import { CitationButton } from '../components/CitationButton';
import { LoadingIndicator } from '../components/LoadingIndicator';
import { UnviewableBody } from '../components/UnviewableBody';
import { contentCacheKey, OfficePreviewCache, type OfficeCacheLease } from './cache';
import { OfficePreviewError } from './error';
import {
  DEFAULT_OFFICE_LIMITS, parseOffice,
  type OfficeBlock, type OfficePreview, type OfficeSlide,
} from './extract';
import { isLegacyOffice, officeFormat, type OfficeFormat } from './format';
import { FontNotice } from './FontNotice';
import { missingOfficeFonts } from './font';
import { PresentationView } from './PresentationView';
import { WordPaperView } from './WordPaperView';

/** 进程内共享的 Office 预览缓存。 */
export const officePreviewCache = new OfficePreviewCache<OfficePreview>({ maxEntries: 8, maxBytes: 32 * 1024 * 1024 },
  (preview) => preview.charCount * 2 + preview.fonts.length * 64);

const FORMAT_LABEL: Record<OfficeFormat, string> = localizeTable({
  docx: 'Word 文档', doc: 'Word 97-2003 文档', odt: 'OpenDocument 文本',
  pptx: 'PowerPoint 演示文稿', ppt: 'PowerPoint 97-2003 演示文稿', odp: 'OpenDocument 演示文稿',
  pages: 'Pages 文档', numbers: 'Numbers 表格',
});

type State =
  | { readonly kind: 'parsing' }
  | { readonly kind: 'failed'; readonly message: string }
  | { readonly kind: 'ready'; readonly preview: OfficePreview };

/**
 * Office 预览主体。
 * @param props - 文件字节、引用与外部打开回调。
 * @returns 文档文本、演示文稿卡片或明确降级。
 */
export function OfficeBody({ path, content, onCiteToChat, onOpenExternal }: DocumentBodyProps): ReactNode {
  const data = content.kind === 'bytes' ? content.data : undefined;
  const format = officeFormat(path);
  const [state, setState] = useState<State>();
  const [attempt, setAttempt] = useState(0);
  const [documentView, setDocumentView] = useState<'paper' | 'text'>('paper');
  const controller = useRef<AbortController | null>(null);
  const lease = useRef<OfficeCacheLease<OfficePreview> | null>(null);
  const root = useRef<HTMLDivElement | null>(null);
  const viewerAnchor = useDocumentViewerAnchor(path);

  const citeToChat = useMemo<CiteToChat | undefined>(() => onCiteToChat === undefined ? undefined : (citation: DocumentCitation) => {
    const anchor = citation.anchor ?? (citation.kind === 'office-slide' && citation.page !== undefined ? `slide:${citation.page}` : undefined);
    documentViewerStore.report(path, anchor, citation.fingerprint);
    onCiteToChat(citation);
  }, [onCiteToChat, path]);

  const legacy = isLegacyOffice(format);

  useEffect(() => {
    if (data === undefined || format === undefined || legacy) return;
    controller.current?.abort();
    lease.current?.release();
    lease.current = null;
    const lifetime = new AbortController();
    controller.current = lifetime;
    setState({ kind: 'parsing' });
    const key = contentCacheKey(path, data);
    void officePreviewCache.retain(key, (signal) => parseOffice(data, format, DEFAULT_OFFICE_LIMITS, { signal }), lifetime.signal).then(
      (held) => {
        if (controller.current !== lifetime) { held.release(); return; }
        if (lifetime.signal.aborted) { held.release(); return; }
        lease.current = held;
        setState({ kind: 'ready', preview: held.value });
      },
      (error: unknown) => {
        if (controller.current !== lifetime) return;
        if (lifetime.signal.aborted || (error instanceof OfficePreviewError && error.code === 'cancelled')) {
          setState({ kind: 'failed', message: t("已取消解析。") });
          return;
        }
        setState({ kind: 'failed', message: error instanceof Error ? error.message : String(error) });
      },
    );
    return () => {
      if (controller.current === lifetime) controller.current = null;
      lifetime.abort();
    };
  }, [attempt, data, format, legacy, path]);

  useEffect(() => () => { lease.current?.release(); lease.current = null; }, []);

  const cancel = useCallback((): void => { controller.current?.abort(); }, []);

  const preview = state?.kind === 'ready' ? state.preview : undefined;
  const missingFonts = useMemo(() => preview === undefined ? [] : missingOfficeFonts(preview.fonts), [preview]);

  useEffect(() => {
    if (viewerAnchor === undefined || preview === undefined || root.current === null) return;
    const parsed = parseDocumentAnchor(viewerAnchor);
    if (parsed === undefined) return;
    const node = root.current;
    const timer = requestAnimationFrame(() => {
      if (parsed.kind === 'pptx') {
        const slide = [...node.querySelectorAll<HTMLElement>('[data-pptx-slide]')]
          .find((element) => element.dataset.pptxSlide === String(parsed.slide));
        slide?.scrollIntoView({ block: 'start', behavior: 'smooth' });
        return;
      }
      if (parsed.kind === 'docx') {
        const target = parsed.type === 'paragraph' ? `p:${parsed.index}` : `t:${parsed.index}`;
        const block = [...node.querySelectorAll<HTMLElement>('[data-office-anchor]')]
          .find((element) => element.dataset.officeAnchor === target);
        block?.scrollIntoView({ block: 'center', behavior: 'smooth' });
      }
    });
    return () => { cancelAnimationFrame(timer); };
  }, [preview, viewerAnchor]);

  if (data === undefined) {
    return <UnviewableBody path={path} reason={t("Office 预览需要原始字节，而不是文本内容。")} title={t("Office 文档")} />;
  }
  if (format === undefined) {
    return <UnviewableBody path={path} reason={t("这个后缀不在 Office 预览的支持范围内。")} title={t("Office 文档")} />;
  }
  if (legacy) {
    return <div role="status" data-office-legacy className="grid min-h-0 flex-1 place-items-center overflow-auto bg-sunken/40 p-6">
      <div className="flex max-w-md flex-col items-center gap-2 text-center">
        <FileWarning size={28} className="text-warn" aria-hidden />
        <p className="m-0 text-[13.5px] font-medium text-fg">{t(`${FORMAT_LABEL[format]}使用旧二进制格式`)}</p>
        <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{t(`
 前端不解析 .${format} 的二进制内容，也不会执行宏。可以用外部程序打开，或在文件面板里使用隔离预览作为降级。
 `)}</p>
        <code className="max-w-full truncate rounded-md bg-code px-2 py-1 font-mono text-[11px] text-fg-3">{path}</code>
        {onOpenExternal !== undefined && <button type="button" onClick={() => { onOpenExternal(path); }}
          className="mt-1 inline-flex items-center gap-1 rounded-md border border-line px-2.5 py-1 text-[12px] text-fg-2 hover:bg-hover hover:text-fg">
          <ExternalLink size={12} />{t("用外部程序打开")}
        </button>}
      </div>
    </div>;
  }

  return <div ref={root} className="flex min-h-0 flex-1 flex-col overflow-hidden" data-office-preview>
    <div className="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-line px-2.5 py-1.5 text-[11.5px] text-fg-3">
      <span className="min-w-0 flex-1 truncate font-mono" title={path}>{path}</span>
      <span className="shrink-0 rounded bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-2">{FORMAT_LABEL[format]}</span>
      {preview?.kind === 'document' && preview.sections !== undefined && preview.sections.length > 0 && <span role="group" aria-label={t("Word 视图")}
        className="flex shrink-0 overflow-hidden rounded border border-line text-[10.5px]">
        <button type="button" onClick={() => { setDocumentView('paper'); }} aria-pressed={documentView === 'paper'}
          className={`px-1.5 py-0.5 ${documentView === 'paper' ? 'bg-brand text-white' : 'text-fg-3 hover:bg-hover'}`}>{t("纸张版式")}</button>
        <button type="button" onClick={() => { setDocumentView('text'); }} aria-pressed={documentView === 'text'}
          className={`px-1.5 py-0.5 ${documentView === 'text' ? 'bg-brand text-white' : 'text-fg-3 hover:bg-hover'}`}>{t("文本流")}</button>
      </span>}
      {missingFonts.length > 0 && <FontNotice fonts={missingFonts} />}
      <CitationButton onClick={citeToChat === undefined || state?.kind !== 'ready' ? undefined : () => {
        citeToChat({ kind: 'file', path, label: FORMAT_LABEL[format] });
      }} title={t("引用这个文档到对话")} />
      {state?.kind === 'parsing' && <button type="button" onClick={cancel}
        className="shrink-0 rounded px-1.5 py-1 text-[11px] text-fg-3 hover:bg-hover hover:text-fg">{t("取消解析")}</button>}
    </div>
    {state?.kind === 'parsing' && <LoadingIndicator label={t("正在解析 Office 文档…")} detail={t("解压容器并解析段落 / 表格 / 纸张版式与幻灯片元素")} />}
    {state?.kind === 'failed' && <div role="alert" className="grid min-h-0 flex-1 place-items-center p-6">
      <div className="flex max-w-md flex-col items-center gap-2 text-center text-[12.5px]">
        <p className="m-0 font-medium text-fg">{t(`无法解析 Office 文档`)}</p>
        <p className="m-0 break-words text-danger">{state.message}</p>
        <button type="button" onClick={() => { setState({ kind: 'parsing' }); setAttempt((value) => value + 1); }}
          className="mt-1 inline-flex items-center gap-1 rounded-md border border-line px-2.5 py-1 text-[12px] hover:bg-hover">
          <RotateCcw size={12} />{t("重试")}
        </button>
        {onOpenExternal !== undefined && <button type="button" onClick={() => { onOpenExternal(path); }}
          className="inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[12px] text-brand hover:bg-hover">
          <ExternalLink size={12} />{t("用外部程序打开")}
        </button>}
      </div>
    </div>}
    {preview?.truncated === true && <p role="note" className="m-0 shrink-0 border-b border-line bg-warn-soft px-3 py-1 text-[11px] text-fg-2">{t(`
 文档较大，预览只保留前 ${preview.charCount.toLocaleString()} 个字符；其余内容请用外部程序查看。
 `)}</p>}
    {preview?.kind === 'document' && documentView === 'paper' && preview.sections !== undefined && preview.sections.length > 0
      && <WordPaperView path={path} document={preview} onCiteToChat={citeToChat} activeAnchor={viewerAnchor} />}
    {preview?.kind === 'document' && (documentView === 'text' || preview.sections === undefined || preview.sections.length === 0)
      && <div className="min-h-0 flex-1 overflow-auto px-5 py-4" data-office-document>
      {preview.blocks.length === 0 && <p className="m-0 text-[12.5px] text-fg-3">{t(`这个文档没有可提取的正文文本。`)}</p>}
      {preview.blocks.map((block, index) => <OfficeBlockView key={index} block={block} onCite={citeToChat === undefined ? undefined : () => {
        citeToChat({ kind: 'text-selection', path, anchor: block.anchor,
          selection: block.kind === 'table' ? block.rows.map((row) => row.join('\t')).join('\n') : block.text });
      }} />)}
    </div>}
    {preview?.kind === 'presentation' && (preview.slides.some((slide) => slide.layout !== undefined)
      ? <PresentationView path={path} slides={preview.slides} onCiteToChat={citeToChat} activeAnchor={viewerAnchor} />
      : <div className="min-h-0 flex-1 overflow-auto p-3" data-office-presentation>
        {preview.slides.length === 0 && <p className="m-0 p-3 text-[12.5px] text-fg-3">{t(`这个演示文稿没有可提取的文本。`)}</p>}
        <div className="grid gap-3">{preview.slides.map((slide) => <OfficeSlideView key={slide.number} slide={slide} onCite={citeToChat === undefined ? undefined : (citation) => {
          citeToChat({ kind: 'office-slide', path, page: slide.number, fingerprint: citation.fingerprint, slideElementId: citation.slideElementId, selection: citation.selection });
        }} />)}</div>
      </div>)}
  </div>;
}

function OfficeBlockView({ block, onCite }: { readonly block: OfficeBlock; readonly onCite?: () => void }): ReactNode {
  if (block.kind === 'table') {
    return <div className="group relative my-3 overflow-x-auto" data-office-anchor={block.anchor}>
      <table className="border-collapse text-[12px]" data-office-table>
        <tbody>{block.rows.map((row, rowIndex) => <tr key={rowIndex}>
          {row.map((cell, cellIndex) => <td key={cellIndex} className="max-w-96 border border-line px-2 py-1 align-top whitespace-pre-wrap break-words">{cell}</td>)}
        </tr>)}</tbody>
      </table>
      {onCite !== undefined && <button type="button" onClick={onCite}
        className="absolute right-1 top-1 hidden rounded border border-line bg-white px-1.5 py-0.5 text-[10px] text-fg-3 shadow-sm group-hover:block">{t("引用此表格")}</button>}
    </div>;
  }
  if (block.heading !== undefined) {
    const level = block.heading;
    const className = level <= 1 ? 'mt-4 mb-2 text-[17px] font-semibold' : level === 2 ? 'mt-3 mb-1.5 text-[15px] font-semibold' : 'mt-2 mb-1 text-[13.5px] font-semibold';
    return level <= 1
      ? <h2 className={cn('m-0 text-fg', className)}>{block.text}</h2>
      : level === 2
        ? <h3 className={cn('m-0 text-fg', className)}>{block.text}</h3>
        : <h4 className={cn('m-0 text-fg', className)}>{block.text}</h4>;
  }
  return <p className="m-0 my-2 whitespace-pre-wrap break-words text-[13px] leading-[1.75] text-fg-2">{block.text}</p>;
}

function OfficeSlideView({ slide, onCite }: { readonly slide: OfficeSlide; readonly onCite?: (citation: { slideElementId?: string; fingerprint: string; selection?: string }) => void }): ReactNode {
  return <section className="rounded-xl border border-line bg-white p-4 text-[#20242a] shadow-sm" data-office-slide={slide.number}>
    <div className="flex items-center gap-2 border-b border-[#ddd] pb-2">
      <h3 className="m-0 min-w-0 flex-1 text-[15px]">{t(`第 ${slide.number} 页 · ${slide.title}`)}</h3>
      {onCite !== undefined && <button type="button" onClick={() => { onCite({ fingerprint: slide.fingerprint }); }}
        className="shrink-0 rounded-md bg-[#eeeaff] px-2 py-1 text-[11px] text-[#4937ac] hover:bg-[#e2dcff]">{t("引用本页")}</button>}
    </div>
    <div className="mt-2 grid gap-1">
      {slide.lines.map((line, index) => <p key={index} className="m-0 whitespace-pre-wrap break-words text-[13px] leading-[1.6]"
        style={{ paddingLeft: `${line.level * 18}px` }}>{line.text}</p>)}
    </div>
    {slide.elements.length > 0 && <div className="mt-3 border-t border-[#ddd] pt-2" aria-label={t("幻灯片元素引用")}>
      <p className="m-0 mb-1 text-[10.5px] text-[#707780]">{t(`按元素引用`)}</p>
      <div className="flex flex-wrap gap-1">{slide.elements.map((element) => <button key={element.id} type="button"
        title={`${element.kind} · ${element.fingerprint}`} onClick={() => { onCite?.({ slideElementId: element.id, fingerprint: element.fingerprint, selection: element.text }); }}
        disabled={onCite === undefined} className="max-w-full truncate rounded border border-[#ddd] px-1.5 py-1 text-left text-[10.5px] hover:bg-[#f5f3ff] disabled:opacity-60">
        <span className="mr-1 text-[#777]">#{element.id}</span>{element.text.slice(0, 72)}
      </button>)}</div>
    </div>}
  </section>;
}

/**
 * PowerPoint 演示文稿工作台：缩略图 + 真实版面画布 + 缩放 + 讲者备注。
 *
 * 每个幻灯片按 `p:sldSz` 的真实比例渲染；左侧缩略图可跳转，画布点击由
 * {@link SlideCanvas} 完成元素/表格单元格命中。元素详情栏保留键盘可达的
 * “按元素引用”按钮。
 */
import { localizeTable, t } from '../../../../services/i18n';
import { useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from 'react';
import type { CiteToChat } from '../document/contract';
import { ZoomViewport } from '../zoom/ZoomViewport';
import { FIT_WIDTH, type ZoomPreference } from '../zoom/types';
import type { OfficeSlide } from './extract';
import { SlideCanvas, type SlideCitation } from './SlideCanvas';
import { emuToPx, slideShapeText, type OfficeSlideHit } from './slides';

const zoomByPath = new Map<string, ZoomPreference>();

const ZOOM_LABELS = localizeTable({
  controls: '幻灯片缩放', out: '缩小', into: '放大', fitWidth: '适应宽度', reset: '重置为 100%',
  value: (percent: number) => `${percent}%`,
});

export interface PresentationViewProps {
  readonly path: string;
  readonly slides: readonly OfficeSlide[];
  readonly onCiteToChat?: CiteToChat;
  readonly activeAnchor?: string;
}

/** 幻灯片在 100% 下的像素宽度。 */
function slideWidthPx(slide: OfficeSlide): number {
  return emuToPx(slide.layout?.widthEmu ?? 12192000);
}

function slideHeightPx(slide: OfficeSlide): number {
  return emuToPx(slide.layout?.heightEmu ?? 6858000);
}

function citation(path: string, hit: SlideCitation): Parameters<CiteToChat>[0] {
  return {
    kind: 'office-slide',
    path,
    page: hit.slideNumber,
    ...(hit.slideElementId === undefined ? {} : { slideElementId: hit.slideElementId }),
    ...(hit.tableCell === undefined ? {} : { tableCell: hit.tableCell }),
    ...(hit.anchor === undefined ? {} : { anchor: hit.anchor }),
    fingerprint: hit.fingerprint,
    ...(hit.selection === undefined ? {} : { selection: hit.selection }),
  };
}

/** 缩略图条目。 */
function Thumbnail({ slide, width, active, onSelect }: {
  readonly slide: OfficeSlide;
  readonly width: number;
  readonly active: boolean;
  readonly onSelect: () => void;
}): ReactNode {
  const scale = width / slideWidthPx(slide);
  return <button type="button" onClick={onSelect} aria-label={t(`跳转到第 ${slide.number} 页`)}
    data-pptx-thumbnail={slide.number}
    className={`group block w-full rounded-md border p-0.5 text-left ${active ? 'border-brand bg-brand/10' : 'border-transparent hover:border-line'}`}>
    <div className="overflow-hidden rounded-sm bg-white shadow-sm" style={{ width: `${width}px`, height: `${slideHeightPx(slide) * scale}px` }}>
      <SlideCanvas slide={slide} scale={scale} interactive={false} />
    </div>
    <span className="mt-0.5 flex items-center gap-1 px-0.5 text-[10.5px] text-fg-3">
      <span className="tabular-nums">{slide.number}</span>
      <span className="min-w-0 truncate">{slide.title}</span>
    </span>
  </button>;
}

/** 元素详情栏：视觉选择之外，提供可聚焦的引用按钮。 */
function ElementList({ slide, activeAnchor, onPick }: {
  readonly slide: OfficeSlide;
  readonly activeAnchor?: string;
  readonly onPick: (hit: OfficeSlideHit) => void;
}): ReactNode {
  const shapes = slide.layout?.shapes ?? [];
  if (shapes.length === 0) return null;
  return <div className="mt-2 border-t border-line pt-2" aria-label={t("幻灯片元素")}>
    <p className="m-0 mb-1 text-[10.5px] text-fg-3">{t("按元素引用")}</p>
    <div className="flex flex-wrap gap-1">{shapes.map((shape) => {
      const anchor = `shape:${shape.id}`;
      const selected = activeAnchor !== undefined && activeAnchor.includes(anchor);
      const text = slideShapeText(shape);
      const hit: OfficeSlideHit = {
        shape, anchor: `slide:${slide.number}/${anchor}`, text,
        fingerprint: shape.fingerprint,
      };
      return <button key={shape.id} type="button" onClick={() => { onPick(hit); }}
        title={`${shape.kind} · ${shape.fingerprint}`}
        className={`max-w-full truncate rounded border px-1.5 py-1 text-left text-[10.5px] ${selected ? 'border-brand bg-brand/10 text-brand' : 'border-line hover:bg-hover'}`}>
        <span className="mr-1 text-fg-3">#{shape.id}</span>{(shape.name ?? (text || shape.kind)).slice(0, 60)}
      </button>;
    })}</div>
  </div>;
}

/**
 * 演示文稿工作台。
 * @param props - 幻灯片列表、路径与引用回调。
 */
export function PresentationView({ path, slides, onCiteToChat, activeAnchor }: PresentationViewProps): ReactNode {
  const [preference, setPreference] = useState<ZoomPreference>(() => zoomByPath.get(path) ?? FIT_WIDTH);
  const [renderZoom, setRenderZoom] = useState(1);
  const [current, setCurrent] = useState(slides[0]?.number ?? 1);
  const [selectedAnchor, setSelectedAnchor] = useState<string | undefined>(activeAnchor);
  const sectionRefs = useRef(new Map<number, HTMLElement>());
  const intrinsicWidth = useMemo(() => Math.max(...slides.map(slideWidthPx), 1), [slides]);
  useEffect(() => {
    if (activeAnchor === undefined) return;
    setSelectedAnchor(activeAnchor);
    const slide = /^slide:(\d+)/.exec(activeAnchor);
    if (slide !== null) setCurrent(Number(slide[1]));
  }, [activeAnchor]);
  const setPreferenceAndRemember = (next: ZoomPreference): void => {
    zoomByPath.set(path, next);
    setPreference(next);
  };
  const jumpTo = (number: number): void => {
    setCurrent(number);
    sectionRefs.current.get(number)?.scrollIntoView({ block: 'start', behavior: 'smooth' });
  };
  const handleHit = (slide: OfficeSlide, hit: OfficeSlideHit): void => {
    setSelectedAnchor(hit.anchor);
    setCurrent(slide.number);
    if (onCiteToChat !== undefined) {
      const payload: SlideCitation = {
        slideElementId: hit.shape.id,
        ...(hit.cell === undefined ? {} : { tableCell: { row: hit.cell.row, column: hit.cell.column } }),
        fingerprint: hit.fingerprint,
        selection: hit.text,
        anchor: hit.anchor,
        slideNumber: slide.number,
      };
      onCiteToChat(citation(path, payload));
    }
  };
  return <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-pptx-workbench>
    <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-2.5 py-1.5 text-[11.5px] text-fg-3">
      <span className="min-w-0 flex-1 truncate font-mono" title={path}>{path}</span>
      <span className="shrink-0 tabular-nums">{t(`${current} / ${slides.length} 张幻灯片`)}</span>
    </div>
    <div className="flex min-h-0 flex-1 overflow-hidden">
      {slides.length > 1 && <nav className="w-[138px] shrink-0 overflow-y-auto border-r border-line bg-sunken/30 p-1.5"
        aria-label={t("幻灯片缩略图")} data-pptx-thumbnails>
        <div className="grid gap-1.5">
          {slides.map((slide) => <Thumbnail key={slide.number} slide={slide} width={118} active={slide.number === current}
            onSelect={() => { jumpTo(slide.number); }} />)}
        </div>
      </nav>}
      <ZoomViewport preference={preference} intrinsicWidth={intrinsicWidth} horizontalInset={40}
        labels={ZOOM_LABELS} onPreference={setPreferenceAndRemember} onRenderZoom={setRenderZoom}>
        <div className="flex flex-col items-center gap-5 px-3 py-4">
          {slides.map((slide) => <section key={slide.number} data-pptx-slide={slide.number}
            ref={(node) => { if (node === null) sectionRefs.current.delete(slide.number); else sectionRefs.current.set(slide.number, node); }}
            className="w-fit" style={{ zoom: renderZoom } as CSSProperties}>
            <div className="mb-1 flex items-center gap-2 text-[11px] text-fg-3">
              <span className="tabular-nums">{t(`第 ${slide.number} 页`)}</span>
              <span className="min-w-0 truncate">{slide.title}</span>
            </div>
            <SlideCanvas slide={slide} scale={1} interactive onSelect={(hit) => { handleHit(slide, hit); }}
              activeAnchor={selectedAnchor} />
            {slide.notes !== undefined && slide.notes.length > 0 && <details className="mt-1 max-w-full rounded-md border border-line bg-sunken/30 px-2 py-1 text-[11.5px] text-fg-2">
              <summary className="cursor-pointer select-none text-fg-3">{t("讲者备注")}</summary>
              <p className="m-0 mt-1 whitespace-pre-wrap">{slide.notes}</p>
            </details>}
            <ElementList slide={slide} activeAnchor={selectedAnchor} onPick={(hit) => { handleHit(slide, hit); }} />
          </section>)}
        </div>
      </ZoomViewport>
    </div>
  </div>;
}

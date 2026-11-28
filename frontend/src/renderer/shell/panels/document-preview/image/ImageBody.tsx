/**
 * 图片预览：完整字节 → Blob URL，适应窗口/实际大小两种模式，可平移、缩放、
 * 旋转（可选）。几何计算全在 `geometry.ts`，这里只负责 DOM 状态。
 *
 * SVG 也走 `<img>` 的 Blob URL：浏览器在图片模式下不执行 SVG 里的脚本，
 * 不会得到与页面同源的 DOM 访问。
 */
import { t } from '../../../../services/i18n';
import { Image as ImageIcon, Maximize2, RotateCw, X, ZoomIn, ZoomOut } from 'lucide-react';
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import type { DocumentBodyProps } from '../document/contract';
import { suffixOf } from '../document/suffix';
import { cn } from '../../../../ui/cn';
import { UnviewableBody } from '../components/UnviewableBody';
import {
  clampPan,
  clampScale,
  displaySize,
  fitScale,
  nextZoom,
  normalizeRotation,
  panBounds,
  zoomAboutPoint,
  type Point,
  type Size,
} from './geometry';

const IMAGE_MEDIA_TYPES: Readonly<Record<string, string>> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  webp: 'image/webp',
  bmp: 'image/bmp',
  ico: 'image/x-icon',
  svg: 'image/svg+xml',
};

/**
 * 由后缀决定图片的 MIME。
 * @param path - 解码后的路径。
 * @returns 支持的 MIME；未注册的后缀为 undefined。
 */
export function imageMediaType(path: string): string | undefined {
  return IMAGE_MEDIA_TYPES[suffixOf(path)];
}

/** 图片预览支持的完整后缀。 */
export const IMAGE_EXTENSIONS: readonly string[] = Object.keys(IMAGE_MEDIA_TYPES);

/**
 * 渲染图片预览。
 * @param props - 字节内容与路径。
 * @returns 可缩放/平移/旋转的图片视图，或不可预览提示。
 */
export function ImageBody({ path, content, onClose }: DocumentBodyProps): ReactNode {
  const mediaType = imageMediaType(path);
  const bytes = content.kind === 'bytes' ? content.data : undefined;
  const [url, setUrl] = useState<string>();
  const [failed, setFailed] = useState(false);
  const [intrinsic, setIntrinsic] = useState<Size>();
  const [viewport, setViewport] = useState<Size>({ width: 0, height: 0 });
  const [mode, setMode] = useState<'fit' | 'actual'>('fit');
  const [manualScale, setManualScale] = useState(1);
  const [offset, setOffset] = useState<Point>({ x: 0, y: 0 });
  const [rotation, setRotation] = useState(0);
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const dragRef = useRef<{ pointerId: number; startX: number; startY: number; origin: Point }>();

  useEffect(() => {
    if (bytes === undefined || mediaType === undefined) return;
    let objectUrl: string | undefined;
    try {
      // Uint8Array 的 buffer 在类型上是 ArrayBufferLike；Blob 只接受 ArrayBuffer 支撑的视图。
      objectUrl = URL.createObjectURL(new Blob([bytes as unknown as BlobPart], { type: mediaType }));
      setUrl(objectUrl);
      setFailed(false);
    } catch {
      setFailed(true);
    }
    return () => {
      if (objectUrl !== undefined) URL.revokeObjectURL(objectUrl);
    };
  }, [bytes, mediaType]);

  useEffect(() => {
    const node = viewportRef.current;
    if (node === null) return;
    const measure = (): void => setViewport({ width: node.clientWidth, height: node.clientHeight });
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => { observer.disconnect(); };
  }, []);

  const scale = intrinsic === undefined ? 1 : mode === 'fit' ? fitScale(viewport, intrinsic, 16) : clampScale(manualScale);
  const shown = intrinsic === undefined ? undefined : displaySize(intrinsic, scale, rotation);
  const bounds = shown === undefined ? { x: 0, y: 0 } : panBounds(shown, viewport);
  const settled = useMemo(() => clampPan(offset, bounds), [offset, bounds]);

  // ctrl + 滚轮缩放；必须用非 passive 监听，React 的 onWheel 不能可靠 preventDefault。
  useEffect(() => {
    const node = viewportRef.current;
    if (node === null) return;
    const wheel = (event: WheelEvent): void => {
      if (!event.ctrlKey) return;
      event.preventDefault();
      const rect = node.getBoundingClientRect();
      const point = {
        x: event.clientX - rect.left - rect.width / 2,
        y: event.clientY - rect.top - rect.height / 2,
      };
      const delta = Math.max(-40, Math.min(40, event.deltaY));
      const zoomed = zoomAboutPoint({ scale, x: settled.x, y: settled.y }, point, clampScale(scale * Math.exp(-delta * 0.01)));
      setMode('actual');
      setManualScale(zoomed.scale);
      setOffset(clampPan(zoomed, shown === undefined ? bounds : panBounds(displaySize(intrinsic ?? { width: 0, height: 0 }, zoomed.scale, rotation), viewport)));
    };
    node.addEventListener('wheel', wheel, { passive: false });
    return () => node.removeEventListener('wheel', wheel);
  }, [bounds, intrinsic, rotation, scale, settled.x, settled.y, shown, viewport]);

  if (mediaType === undefined) {
    return <UnviewableBody path={path} reason={t("这个图片后缀还没有注册预览实现。")} onClose={onClose} />;
  }
  if (bytes === undefined) {
    return <UnviewableBody path={path} reason={t("图片预览需要原始字节；当前只拿到了文本内容。")} onClose={onClose} />;
  }

  const resetOffset = (): void => setOffset({ x: 0, y: 0 });
  const zoomBy = (direction: 'in' | 'out'): void => {
    setMode('actual');
    setManualScale(nextZoom(scale, direction));
  };
  const rotate = (): void => {
    setRotation((value) => normalizeRotation(value + 90));
  };
  const elementWidth = intrinsic === undefined ? undefined : intrinsic.width * scale;
  const elementHeight = intrinsic === undefined ? undefined : intrinsic.height * scale;

  return <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-image-preview>
    <div className="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-line px-2.5 py-1.5 text-[11.5px] text-fg-3">
      <ImageIcon size={12} className="shrink-0" aria-hidden />
      <span className="min-w-0 flex-1 truncate font-mono">{path}</span>
      {shown !== undefined && <span className="shrink-0 tabular-nums">{Math.round(shown.width)} × {Math.round(shown.height)}</span>}
      <span className="shrink-0 tabular-nums" title={t("当前缩放")}>{Math.round(scale * 100)}%</span>
      <button type="button" aria-pressed={mode === 'fit'} title={t("适应窗口")} onClick={() => { setMode('fit'); resetOffset(); }}
        className={cn('grid size-6 place-items-center rounded hover:bg-hover', mode === 'fit' ? 'bg-selected text-fg' : 'text-fg-3 hover:text-fg')}><Maximize2 size={12} /></button>
      <button type="button" aria-pressed={mode === 'actual'} title={t("实际大小")} onClick={() => { setMode('actual'); setManualScale(1); resetOffset(); }}
        className={cn('rounded px-1.5 py-0.5 font-mono text-[10.5px] hover:bg-hover', mode === 'actual' ? 'bg-selected text-fg' : 'text-fg-3 hover:text-fg')}>1:1</button>
      <button type="button" aria-label={t("缩小图片")} title={t("缩小")} onClick={() => zoomBy('out')}
        className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><ZoomOut size={12} /></button>
      <button type="button" aria-label={t("放大图片")} title={t("放大")} onClick={() => zoomBy('in')}
        className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><ZoomIn size={12} /></button>
      <button type="button" aria-label={t("顺时针旋转 90 度")} title={t("顺时针旋转 90 度")} onClick={rotate}
        className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><RotateCw size={12} /></button>
      {onClose !== undefined && <button type="button" aria-label={t("关闭预览")} title={t("关闭预览")} onClick={onClose}
        className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>}
    </div>
    <div ref={viewportRef} data-image-scrollport
      className={cn('relative min-h-0 flex-1 overflow-hidden bg-code', bounds.x > 0 || bounds.y > 0 ? 'cursor-grab active:cursor-grabbing' : 'cursor-default')}
      onPointerDown={(event) => {
        if (event.button !== 0 || (bounds.x === 0 && bounds.y === 0)) return;
        dragRef.current = { pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, origin: settled };
        event.currentTarget.setPointerCapture(event.pointerId);
      }}
      onPointerMove={(event) => {
        const drag = dragRef.current;
        if (drag === undefined || drag.pointerId !== event.pointerId) return;
        setOffset(clampPan({ x: drag.origin.x + event.clientX - drag.startX, y: drag.origin.y + event.clientY - drag.startY }, bounds));
      }}
      onPointerUp={(event) => {
        if (dragRef.current?.pointerId !== event.pointerId) return;
        dragRef.current = undefined;
      }}
      onPointerCancel={() => { dragRef.current = undefined; }}>
      {failed
        ? <p role="alert" className="m-0 p-4 text-[12.5px] text-danger">{t(`图片解码失败。`)}</p>
        : url === undefined
          ? <p role="status" className="m-0 p-4 text-[12.5px] text-fg-3">{t(`正在解码图片…`)}</p>
          : <div className="absolute left-1/2 top-1/2 select-none"
            style={{ transform: `translate(calc(-50% + ${settled.x}px), calc(-50% + ${settled.y}px))` }}>
            <img src={url} alt={path} draggable={false}
              style={{ width: elementWidth, height: elementHeight, transform: `rotate(${rotation}deg)`, maxWidth: intrinsic === undefined ? '100%' : undefined }}
              onLoad={(event) => { setIntrinsic({ width: event.currentTarget.naturalWidth, height: event.currentTarget.naturalHeight }); }}
              onError={() => setFailed(true)} />
          </div>}
    </div>
  </div>;
}
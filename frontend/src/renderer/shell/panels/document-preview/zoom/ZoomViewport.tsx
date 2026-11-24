/**
 * 共享缩放视口：Ctrl+滚轮（触控板捏合）、指针锚定、fit-width 与工具栏按钮。
 *
 * 组件只负责“怎么缩放与滚动”，内容渲染仍归各 Body。内容通过
 * `data-document-zoom-surface` 包一层，宽度由视口按倍率计算。
 */
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react';
import { Maximize2, ZoomIn, ZoomOut } from 'lucide-react';
import { cn } from '../../../../ui/cn';
import { clampZoom, fitWidthZoom, stepZoom, zoomAboutPointer, zoomPercent } from './geometry';
import { FIT_WIDTH, type ZoomLabels, type ZoomPreference } from './types';

/** 捏合结束后多久提交偏好，避免每个滚轮事件都写一次 store。 */
const PINCH_SETTLE_MS = 140;

export interface ZoomViewportProps {
  /** 当前缩放偏好（受控）。 */
  readonly preference: ZoomPreference;
  /** 内容在 100% 下的原始宽度；未测出时 fit-width 退化为 100%。 */
  readonly intrinsicWidth?: number;
  /** fit-width 时左右预留的像素。 */
  readonly horizontalInset?: number;
  /** 控件文案。 */
  readonly labels: ZoomLabels;
  /** 卸载/切换文档时中止监听。 */
  readonly signal?: AbortSignal;
  /** 用户改变缩放（点击按钮或捏合结束）。 */
  readonly onPreference: (preference: ZoomPreference) => void;
  /** 实际生效倍率变化时通知内容重新栅格化。 */
  readonly onRenderZoom?: (zoom: number) => void;
  /** 额外根节点样式。 */
  readonly className?: string;
  readonly children: ReactNode;
}

/**
 * 带缩放控件的滚动视口。
 * @param props - 缩放偏好、内容宽度、文案与内容。
 * @returns 可滚动的内容区与右下角缩放控件。
 */
export function ZoomViewport({
  preference, intrinsicWidth, horizontalInset = 0, labels, signal, onPreference, onRenderZoom, className, children,
}: ZoomViewportProps): ReactNode {
  const scrollport = useRef<HTMLDivElement | null>(null);
  const [viewportWidth, setViewportWidth] = useState(0);
  const [liveZoom, setLiveZoom] = useState<number | null>(null);
  const pinchTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const fitZoom = fitWidthZoom(viewportWidth, intrinsicWidth, horizontalInset);
  const preferenceZoom = preference.kind === 'fit-width' ? fitZoom : clampZoom(preference.scale);
  const zoom = liveZoom ?? preferenceZoom;
  const zoomRef = useRef(zoom);
  zoomRef.current = zoom;

  useEffect(() => {
    const node = scrollport.current;
    if (node === null) return;
    const measure = (): void => { setViewportWidth(node.clientWidth); };
    measure();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure);
      return () => { window.removeEventListener('resize', measure); };
    }
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => { observer.disconnect(); };
  }, []);

  useEffect(() => {
    if (liveZoom !== null) return;
    onRenderZoom?.(preferenceZoom);
  }, [liveZoom, onRenderZoom, preferenceZoom]);

  const clearPendingPinch = (): void => {
    if (pinchTimer.current === undefined) return;
    clearTimeout(pinchTimer.current);
    pinchTimer.current = undefined;
  };

  const commit = (next: ZoomPreference): void => {
    clearPendingPinch();
    setLiveZoom(null);
    onPreference(next);
  };

  useEffect(() => {
    const node = scrollport.current;
    if (node === null) return;
    const wheel = (event: WheelEvent): void => {
      if (!event.ctrlKey || signal?.aborted === true) return;
      event.preventDefault();
      const unit = event.deltaMode === WheelEvent.DOM_DELTA_LINE ? 16
        : event.deltaMode === WheelEvent.DOM_DELTA_PAGE ? node.clientHeight : 1;
      const delta = Math.max(-40, Math.min(40, event.deltaY * unit));
      const previous = zoomRef.current;
      const next = clampZoom(previous * Math.exp(-delta * 0.01));
      if (next === previous) return;
      const bounds = node.getBoundingClientRect();
      const position = zoomAboutPointer({
        scrollLeft: node.scrollLeft,
        scrollTop: node.scrollTop,
        pointerX: event.clientX - bounds.left,
        pointerY: event.clientY - bounds.top,
        previousZoom: previous,
        nextZoom: next,
      });
      zoomRef.current = next;
      setLiveZoom(next);
      node.scrollLeft = position.scrollLeft;
      node.scrollTop = position.scrollTop;
      onRenderZoom?.(next);
      clearTimeout(pinchTimer.current);
      pinchTimer.current = setTimeout(() => {
        pinchTimer.current = undefined;
        setLiveZoom(null);
        onPreference({ kind: 'fixed', scale: next });
      }, PINCH_SETTLE_MS);
    };
    node.addEventListener('wheel', wheel, { passive: false });
    return () => { node.removeEventListener('wheel', wheel); clearPendingPinch(); };
  }, [onPreference, onRenderZoom, signal]);

  useEffect(() => () => { clearPendingPinch(); }, []);

  const surfaceWidth = intrinsicWidth === undefined || intrinsicWidth <= 0
    ? '100%'
    : preference.kind === 'fit-width' && liveZoom === null
      ? Math.min(intrinsicWidth, Math.max(1, viewportWidth - horizontalInset))
      : intrinsicWidth * zoom;

  return (
    <div data-document-zoom-frame data-document-zoom-mode={liveZoom === null ? preference.kind : 'fixed'}
      className={cn('relative flex min-h-0 flex-1 flex-col overflow-hidden', className)}>
      <div ref={scrollport} data-document-zoom-scrollport className="min-h-0 flex-1 overflow-auto">
        <div data-document-zoom-surface className="mx-auto"
          style={{ width: typeof surfaceWidth === 'number' ? `${Math.max(1, surfaceWidth)}px` : surfaceWidth } as CSSProperties}>
          {children}
        </div>
      </div>
      <div className="pointer-events-auto absolute bottom-2 right-2 z-10 flex items-center gap-0.5 rounded-lg border border-line bg-overlay/95 px-1 py-0.5 shadow-lg backdrop-blur"
        role="group" aria-label={labels.controls} data-document-zoom-controls>
        <button type="button" title={labels.fitWidth} aria-label={labels.fitWidth} aria-pressed={preference.kind === 'fit-width'}
          onClick={() => { commit(FIT_WIDTH); }}
          className={cn('grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg',
            preference.kind === 'fit-width' && liveZoom === null && 'bg-selected text-fg')}><Maximize2 size={12} /></button>
        <button type="button" title={labels.out} aria-label={labels.out} disabled={zoom <= 0.25}
          onClick={() => { commit({ kind: 'fixed', scale: stepZoom(zoomRef.current, -1) }); }}
          className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><ZoomOut size={12} /></button>
        <button type="button" title={labels.reset} aria-label={labels.reset}
          onClick={() => { commit({ kind: 'fixed', scale: 1 }); }}
          className="min-w-10 rounded px-1 py-0.5 text-center text-[10.5px] tabular-nums text-fg-2 hover:bg-hover hover:text-fg">{labels.value(zoomPercent(zoom))}</button>
        <button type="button" title={labels.into} aria-label={labels.into} disabled={zoom >= 4}
          onClick={() => { commit({ kind: 'fixed', scale: stepZoom(zoomRef.current, 1) }); }}
          className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><ZoomIn size={12} /></button>
      </div>
    </div>
  );
}
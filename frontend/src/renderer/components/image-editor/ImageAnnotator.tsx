import { t } from '../../services/i18n';
import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react';
import { createPortal } from 'react-dom';
import { ArrowUpRight, Circle, MousePointer2, Pencil, Redo2, RotateCcw, Save, Square, Trash2, Type, Undo2, X } from 'lucide-react';
import { cn } from '../../ui/cn';
import {
  ANNOTATION_COLORS, DEFAULT_ANNOTATION_COLOR, DEFAULT_STROKE_WIDTH,
  beginBox, beginPen, clampPoint, drawAnnotations, extendBox, extendPen, isDegenerate,
  shapeInRect, textShape,
  type AnnotationShape, type AnnotationTool, type BoxShape, type PenShape, type Point,
} from './annotations';

type Draft = PenShape | BoxShape | null;

const TOOLS: Array<{ id: AnnotationTool; label: string; icon: typeof Pencil }> = [
  { id: 'select', label: '选择/擦除', icon: MousePointer2 },
  { id: 'pen', label: '画笔', icon: Pencil },
  { id: 'text', label: '文字', icon: Type },
  { id: 'rect', label: '矩形', icon: Square },
  { id: 'ellipse', label: '椭圆', icon: Circle },
  { id: 'arrow', label: '箭头', icon: ArrowUpRight },
];

type History = {
  shapes: AnnotationShape[];
  past: AnnotationShape[][];
  future: AnnotationShape[][];
};

const EMPTY_HISTORY: History = { shapes: [], past: [], future: [] };

export default function ImageAnnotator({
  open, src, alt = '', onClose, onSave,
}: {
  open: boolean;
  src?: string;
  alt?: string;
  onClose: () => void;
  onSave: (pngDataUrl: string) => void | boolean;
}) {
  const imageRef = useRef<HTMLImageElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const draftRef = useRef<Draft>(null);
  const [size, setSize] = useState<{ width: number; height: number }>({ width: 0, height: 0 });
  const [tool, setTool] = useState<AnnotationTool>('pen');
  const [color, setColor] = useState<string>(DEFAULT_ANNOTATION_COLOR);
  const [strokeWidth, setStrokeWidth] = useState(DEFAULT_STROKE_WIDTH);
  const [history, setHistory] = useState<History>(EMPTY_HISTORY);
  const [draft, setDraft] = useState<Draft>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!open) return;
    setSize({ width: 0, height: 0 });
    setHistory(EMPTY_HISTORY);
    setDraft(null);
    setError('');
  }, [open, src]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        requestClose();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  });

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !size.width || !size.height) return;
    const context = canvas.getContext('2d');
    if (!context) return;
    context.clearRect(0, 0, size.width, size.height);
    if (imageRef.current) context.drawImage(imageRef.current, 0, 0, size.width, size.height);
    drawAnnotations(context, history.shapes);
    if (draft) drawAnnotations(context, [draft]);
  }, [draft, history.shapes, size]);

  const dirty = history.shapes.length > 0;

  const requestClose = () => {
    if (dirty) {
      const confirmed = typeof window !== 'undefined' && typeof window.confirm === 'function'
        ? window.confirm(t("有未保存的批注，确定放弃吗？"))
        : true;
      if (!confirmed) return;
    }
    onClose();
  };

  const point = (event: ReactPointerEvent<HTMLCanvasElement>): Point => {
    const canvas = event.currentTarget;
    const rect = canvas.getBoundingClientRect();
    const scaleX = size.width / Math.max(rect.width, 1);
    const scaleY = size.height / Math.max(rect.height, 1);
    return clampPoint({ x: (event.clientX - rect.left) * scaleX, y: (event.clientY - rect.top) * scaleY }, size.width, size.height);
  };

  const commit = (shape: AnnotationShape) => {
    setHistory((current) => ({
      shapes: [...current.shapes, shape],
      past: [...current.past, current.shapes],
      future: [],
    }));
    setDraft(null);
  };

  const undo = () => setHistory((current) => {
    if (!current.past.length) return current;
    const previous = current.past[current.past.length - 1];
    return {
      shapes: previous,
      past: current.past.slice(0, -1),
      future: [current.shapes, ...current.future],
    };
  });
  const redo = () => setHistory((current) => {
    if (!current.future.length) return current;
    const next = current.future[0];
    return {
      shapes: next,
      past: [...current.past, current.shapes],
      future: current.future.slice(1),
    };
  });
  const reset = () => setHistory((current) => current.shapes.length ? {
    shapes: [], past: [...current.past, current.shapes], future: [],
  } : current);

  const onPointerDown = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (!size.width || !size.height) return;
    const at = point(event);
    if (tool === 'select') return;
    if (tool === 'text') {
      const text = typeof window !== 'undefined' && typeof window.prompt === 'function' ? window.prompt(t("输入批注文字")) : null;
      if (text?.trim()) commit(textShape(at, text.trim().slice(0, 200), color, Math.max(16, strokeWidth * 6)));
      return;
    }
    event.currentTarget.setPointerCapture?.(event.pointerId);
    const shape = tool === 'pen' ? beginPen(at, color, strokeWidth) : beginBox(tool, at, color, strokeWidth);
    draftRef.current = shape;
    setDraft(shape);
  };

  const onPointerMove = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    const current = draftRef.current;
    if (!current) return;
    const at = point(event);
    const next = current.tool === 'pen' ? extendPen(current, at) : extendBox(current, at);
    draftRef.current = next;
    setDraft(next);
  };

  const onPointerUp = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    const current = draftRef.current;
    draftRef.current = null;
    if (!current) return;
    event.currentTarget.releasePointerCapture?.(event.pointerId);
    if (isDegenerate(current)) { setDraft(null); return; }
    commit(current);
  };

  const selectAt = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (tool !== 'select') return;
    const at = point(event);
    const hit = history.shapes.find((shape) => shapeInRect(shape, { x: at.x - 6, y: at.y - 6 }, { x: at.x + 6, y: at.y + 6 }));
    if (!hit) return;
    setHistory((current) => ({
      shapes: current.shapes.filter((shape) => shape.id !== hit.id),
      past: [...current.past, current.shapes],
      future: [],
    }));
  };

  const save = () => {
    const canvas = canvasRef.current;
    const image = imageRef.current;
    if (!canvas || !image || !size.width || !size.height) {
      setError(t("图片还没有加载完成。"));
      return;
    }
    try {
      const output = document.createElement('canvas');
      output.width = size.width;
      output.height = size.height;
      const context = output.getContext('2d');
      if (!context) throw new Error(t("浏览器无法创建图片画布"));
      context.drawImage(image, 0, 0, size.width, size.height);
      drawAnnotations(context, history.shapes);
      const dataUrl = output.toDataURL('image/png');
      const accepted = onSave(dataUrl);
      if (accepted === false) {
        setError(t("输入框暂时无法接收图片，请稍后重试。"));
        return;
      }
      setHistory(EMPTY_HISTORY);
      onClose();
    } catch (reason) {
      setError(t(`无法导出批注图片：${reason instanceof Error ? reason.message : String(reason)}`));
    }
  };

  if (!open || typeof document === 'undefined') return null;
  const fitWidth = size.width ? Math.min(size.width, Math.max(320, window.innerWidth * 0.72)) : 640;

  return createPortal(
    <div className="fixed inset-0 z-[120] grid place-items-center bg-black/92 p-3" role="dialog" aria-modal="true" aria-label={t("图片批注编辑")}>
      <div className="flex h-full max-h-[96vh] w-full max-w-[97vw] flex-col gap-2 text-white">
        <header className="flex flex-wrap items-center gap-2">
          <h2 className="m-0 min-w-0 flex-1 truncate text-sm font-medium">{t("批注图片")}{alt ? ` · ${alt}` : ''}</h2>
          <button type="button" aria-label={t("放弃批注并关闭")} onClick={requestClose} className="grid size-8 place-items-center rounded-lg hover:bg-white/15"><X size={16} /></button>
        </header>

        <div className="flex flex-wrap items-center gap-1 rounded-xl bg-white/10 p-1.5">
          <div className="flex items-center gap-0.5" role="group" aria-label={t("批注工具")}>
            {TOOLS.map((item) => {
              const Icon = item.icon;
              return <button key={item.id} type="button" aria-label={t(item.label)} aria-pressed={tool === item.id} title={t(item.label)}
                onClick={() => setTool(item.id)}
                className={cn('grid size-8 place-items-center rounded-lg hover:bg-white/15', tool === item.id && 'bg-white text-black hover:bg-white')}><Icon size={15} /></button>;
            })}
          </div>
          <span className="mx-1 h-6 w-px bg-white/20" />
          <div className="flex items-center gap-1" role="group" aria-label={t("批注颜色")}>
            {ANNOTATION_COLORS.map((value) => <button key={value} type="button" aria-label={t(`颜色 ${value}`)} aria-pressed={color === value}
              onClick={() => setColor(value)} style={{ backgroundColor: value }}
              className={cn('size-6 rounded-full border border-white/40', color === value && 'ring-2 ring-white ring-offset-1 ring-offset-black/40')} />)}
          </div>
          <label className="ml-2 inline-flex items-center gap-1 text-[11px] text-white/70">{t("粗细")}
            <select aria-label={t("线条粗细")} value={strokeWidth} onChange={(event) => setStrokeWidth(Number(event.target.value))}
              className="h-7 rounded-md bg-black/40 px-1 text-[11px] text-white outline-none">
              {[2, 4, 6, 10].map((value) => <option key={value} value={value}>{value}px</option>)}
            </select>
          </label>
          <span className="flex-1" />
          <button type="button" aria-label={t("撤销")} title={t("撤销")} disabled={!history.past.length} onClick={undo}
            className="grid size-8 place-items-center rounded-lg hover:bg-white/15 disabled:opacity-35"><Undo2 size={15} /></button>
          <button type="button" aria-label={t("重做")} title={t("重做")} disabled={!history.future.length} onClick={redo}
            className="grid size-8 place-items-center rounded-lg hover:bg-white/15 disabled:opacity-35"><Redo2 size={15} /></button>
          <button type="button" aria-label={t("清空批注")} title={t("清空")} disabled={!dirty} onClick={reset}
            className="grid size-8 place-items-center rounded-lg hover:bg-white/15 disabled:opacity-35"><Trash2 size={15} /></button>
          <button type="button" aria-label={t("重置并撤销全部批注")} title={t("重置")} onClick={() => setHistory(EMPTY_HISTORY)}
            className="grid size-8 place-items-center rounded-lg hover:bg-white/15"><RotateCcw size={14} /></button>
          <button type="button" disabled={!dirty || loading} onClick={save}
            className="inline-flex h-8 items-center gap-1 rounded-lg bg-white px-3 text-[12px] font-medium text-black disabled:opacity-45"><Save size={14} />{t("保存并添加到输入框")}</button>
        </div>

        <div className="relative grid min-h-0 flex-1 place-items-center overflow-auto rounded-xl bg-black/40">
          {src && <img ref={imageRef} src={src} alt={alt || t("待批注图片")} onLoad={(event) => setSize({ width: event.currentTarget.naturalWidth, height: event.currentTarget.naturalHeight })}
            onError={() => setLoading(false)} className="hidden" />}
          <div className="relative" style={{ width: fitWidth }}>
            <canvas ref={canvasRef} width={size.width || 1} height={size.height || 1}
              onPointerDown={(event) => { setLoading(false); if (tool === 'select') selectAt(event); else onPointerDown(event); }}
              onPointerMove={onPointerMove}
              onPointerUp={onPointerUp}
              onPointerCancel={onPointerUp}
              className={cn('block max-h-[78vh] w-full touch-none rounded-lg bg-[repeating-conic-gradient(#333_0_25%,#222_0_50%)] bg-[length:16px_16px]', tool === 'select' ? 'cursor-pointer' : tool === 'text' ? 'cursor-text' : 'cursor-crosshair')}
              aria-label={t("批注画布")} />
            {!size.width && <p className="absolute inset-0 m-0 grid place-items-center p-6 text-center text-[12px] text-white/70">{loading ? t("正在加载图片…") : t("图片尚未加载完成，或此图片不允许批注。")}</p>}
          </div>
        </div>
        {error && <p role="alert" className="m-0 rounded-lg bg-red-500/20 px-2 py-1 text-[11.5px] text-red-100">{error}</p>}
        <p className="m-0 text-[10.5px] text-white/55">{t("选择工具后在图片上拖动；文字工具点击位置后输入。保存会把原图与批注合成为 PNG 并添加到输入框。")}</p>
      </div>
    </div>,
    document.body,
  );
}
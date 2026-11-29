import { useCallback, useEffect, useRef, useState, type PointerEvent as ReactPointerEvent, type ReactNode } from 'react';
import { Brush, Download, Eraser, ImagePlus, Pencil, Redo2, Trash2, Undo2, X } from 'lucide-react';
import { t } from '../../services/i18n';
import {
  WHITEBOARD_DEFAULT_COLOR,
  WHITEBOARD_MAX_ATTACH_BYTES,
  createWhiteboardPngDataUrl,
  createWhiteboardStroke,
  dataUrlByteLength,
  dispatchWhiteboardAttach,
  downloadWhiteboardPng,
  drawWhiteboardDocument,
  type WhiteboardDocument,
  type WhiteboardPoint,
  type WhiteboardStroke,
  type WhiteboardTool,
} from './whiteboardModel';
import { useWhiteboardStore } from './whiteboardStore';

const SWATCHES = ['#111827', '#2563eb', '#16a34a', '#dc2626', '#ca8a04', '#7c3aed'];
const WIDTHS = [2, 5, 10, 18];

export default function WhiteboardPane({ workspacePath, workspaceIdentity, boardId, onAttachImage, onRequestClose }: {
  workspacePath: string;
  workspaceIdentity?: string;
  boardId: string;
  /** Return false when the message attachment budget rejects the PNG. */
  onAttachImage?: (dataUrl: string, board: WhiteboardDocument) => boolean | Promise<boolean>;
  onRequestClose?: () => void;
}) {
  const workspaceKey = workspaceIdentity?.trim() || workspacePath;
  const board = useWhiteboardStore((state) => state.workspaces[workspaceKey]?.boardsById[boardId]);
  const renameBoard = useWhiteboardStore((state) => state.renameBoard);
  const addStroke = useWhiteboardStore((state) => state.addStroke);
  const undoStroke = useWhiteboardStore((state) => state.undoStroke);
  const redoStroke = useWhiteboardStore((state) => state.redoStroke);
  const clearBoard = useWhiteboardStore((state) => state.clearBoard);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const draftStrokeRef = useRef<WhiteboardStroke | null>(null);
  const activePointerIdRef = useRef<number | null>(null);
  const [tool, setTool] = useState<WhiteboardTool>('pen');
  const [color, setColor] = useState(WHITEBOARD_DEFAULT_COLOR);
  const [strokeWidth, setStrokeWidth] = useState(5);
  const [nameDraft, setNameDraft] = useState('');
  const [cursor, setCursor] = useState<WhiteboardPoint>({ x: 0.5, y: 0.5 });
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  const renderCanvas = useCallback((draft: WhiteboardStroke | null = draftStrokeRef.current) => {
    if (!board) return;
    const canvas = canvasRef.current;
    if (!canvas) return;
    const pixelRatio = typeof window === 'undefined' ? 1 : Math.max(1, window.devicePixelRatio || 1);
    const width = Math.round(board.width * pixelRatio);
    const height = Math.round(board.height * pixelRatio);
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
    }
    const context = canvas.getContext('2d');
    if (!context) return;
    drawWhiteboardDocument(context, board, { draftStroke: draft, scale: pixelRatio });
  }, [board]);

  useEffect(() => {
    draftStrokeRef.current = null;
    renderCanvas(null);
  }, [renderCanvas]);

  useEffect(() => setNameDraft(board?.name ?? ''), [board?.id, board?.name]);

  const pointFromEvent = useCallback((event: ReactPointerEvent<HTMLCanvasElement>): WhiteboardPoint | null => {
    if (!board) return null;
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    return {
      x: Math.min(board.width, Math.max(0, ((event.clientX - rect.left) / rect.width) * board.width)),
      y: Math.min(board.height, Math.max(0, ((event.clientY - rect.top) / rect.height) * board.height)),
    };
  }, [board]);

  const beginStroke = (point: WhiteboardPoint, pointerId?: number) => {
    if (!board) return;
    draftStrokeRef.current = createWhiteboardStroke({
      color,
      points: [point],
      tool,
      width: tool === 'eraser' ? Math.max(14, strokeWidth * 3) : strokeWidth,
    });
    if (pointerId !== undefined) activePointerIdRef.current = pointerId;
    renderCanvas();
  };

  const handlePointerDown = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (!board || event.button !== 0) return;
    const point = pointFromEvent(event);
    if (!point) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    beginStroke(point, event.pointerId);
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    const point = pointFromEvent(event);
    if (point) setCursor({ x: point.x / (board?.width ?? 1), y: point.y / (board?.height ?? 1) });
    if (!board || activePointerIdRef.current !== event.pointerId || !draftStrokeRef.current || !point) return;
    event.preventDefault();
    draftStrokeRef.current = { ...draftStrokeRef.current, points: [...draftStrokeRef.current.points, point] };
    renderCanvas();
  };

  const finishStroke = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (activePointerIdRef.current !== event.pointerId) return;
    const stroke = draftStrokeRef.current;
    activePointerIdRef.current = null;
    draftStrokeRef.current = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
    if (!stroke || stroke.points.length === 0) {
      renderCanvas(null);
      return;
    }
    addStroke({ boardId, stroke, workspaceIdentity, workspacePath });
  };

  const addKeyboardMark = () => {
    if (!board) return;
    const stroke = createWhiteboardStroke({
      color,
      tool,
      width: tool === 'eraser' ? Math.max(14, strokeWidth * 3) : strokeWidth,
      points: [{ x: cursor.x * board.width, y: cursor.y * board.height }],
    });
    addStroke({ boardId, stroke, workspaceIdentity, workspacePath });
    setNotice(`已在画布 ${Math.round(cursor.x * 100)}%、${Math.round(cursor.y * 100)}% 位置落笔`);
  };

  const attach = async () => {
    setError('');
    setNotice('');
    if (!board) return;
    try {
      const dataUrl = createWhiteboardPngDataUrl(board);
      const bytes = dataUrlByteLength(dataUrl);
      if (bytes > WHITEBOARD_MAX_ATTACH_BYTES) {
        setNotice(t('白板图片超过 4 MiB，无法附加'));
        return;
      }
      if (onAttachImage) {
        const accepted = await onAttachImage(dataUrl, board);
        if (!accepted) {
          setNotice(t('白板没有附加。请移除部分附件后再试；绘图仍然保留。'));
          return;
        }
      } else if (!dispatchWhiteboardAttach({ boardId, name: board.name, dataUrl, bytes })) {
        setNotice(t('白板没有附加。请移除部分附件后再试；绘图仍然保留。'));
        return;
      }
      setNotice(t('白板已作为图片附加到当前消息'));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };

  const exportPng = () => {
    setError('');
    try {
      if (board) downloadWhiteboardPng(board);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  };

  if (!board) {
    return <div className="flex h-full items-center justify-center bg-panel px-4 text-[13px] text-fg-3">{t('白板不存在或已被删除')}</div>;
  }

  const canUndo = board.strokes.length > 0;
  const canRedo = board.undoneStrokes.length > 0;
  const toolButton = (next: WhiteboardTool, label: string, icon: ReactNode) => <button type="button" aria-label={label} aria-pressed={tool === next}
    onClick={() => setTool(next)}
    className={`grid size-8 place-items-center rounded-lg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand ${tool === next ? 'bg-brand-soft text-brand' : 'text-fg-2 hover:bg-hover hover:text-fg'}`}>{icon}</button>;

  return <div className="flex h-full min-h-0 flex-col bg-panel text-fg">
    <div className="flex min-h-10 flex-wrap items-center gap-2 border-b border-line px-2">
      <input
        value={nameDraft}
        onChange={(event) => {
          const name = event.target.value;
          setNameDraft(name);
          if (name.trim()) renameBoard({ boardId, name, workspaceIdentity, workspacePath });
        }}
        onBlur={() => { if (!nameDraft.trim()) setNameDraft(board.name); }}
        aria-label={t('白板名称')}
        className="w-36 min-w-0 rounded-md border border-line bg-surface px-2 py-1 text-[12.5px] text-fg outline-none focus-visible:ring-1 focus-visible:ring-brand"
      />
      <div className="ml-auto flex min-w-0 flex-wrap items-center gap-1" aria-label={t('白板工具')}>
        <button type="button" aria-label={t('附加到消息')} title={t('附加到消息')} onClick={() => void attach()} disabled={!canUndo}
          className="grid size-8 place-items-center rounded-lg text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:opacity-40"><ImagePlus size={15} /></button>
        <button type="button" aria-label={t('导出 PNG')} title={t('导出 PNG')} onClick={exportPng}
          className="grid size-8 place-items-center rounded-lg text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand"><Download size={15} /></button>
        <span className="mx-0.5 h-6 w-px bg-line" />
        {toolButton('pen', t('画笔'), <Pencil size={15} />)}
        {toolButton('eraser', t('橡皮擦'), <Eraser size={15} />)}
        <div className="flex items-center gap-1" aria-label={t('颜色')}>
          {SWATCHES.map((swatch) => <button key={swatch} type="button" aria-label={t(`颜色：${swatch}`)} aria-pressed={color === swatch && tool === 'pen'}
            onClick={() => { setColor(swatch); setTool('pen'); }}
            className={`grid size-6 place-items-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand ${color === swatch && tool === 'pen' ? 'ring-2 ring-brand ring-offset-1 ring-offset-panel' : ''}`}>
            <span className="size-4 rounded-full border border-black/10" style={{ backgroundColor: swatch }} />
          </button>)}
        </div>
        <div className="flex items-center gap-1" aria-label={t('笔画粗细')}>
          {WIDTHS.map((width) => <button key={width} type="button" aria-label={t(`笔画粗细 ${width}`)} aria-pressed={strokeWidth === width}
            onClick={() => setStrokeWidth(width)}
            className={`grid size-7 place-items-center rounded-lg hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand ${strokeWidth === width ? 'bg-brand-soft' : ''}`}>
            <span className="rounded-full bg-fg" style={{ width: width + 2, height: width + 2 }} />
          </button>)}
        </div>
        <span className="mx-0.5 h-6 w-px bg-line" />
        <button type="button" aria-label={t('撤销')} title={t('撤销')} disabled={!canUndo} onClick={() => undoStroke({ boardId, workspaceIdentity, workspacePath })}
          className="grid size-8 place-items-center rounded-lg text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:opacity-40"><Undo2 size={15} /></button>
        <button type="button" aria-label={t('重做')} title={t('重做')} disabled={!canRedo} onClick={() => redoStroke({ boardId, workspaceIdentity, workspacePath })}
          className="grid size-8 place-items-center rounded-lg text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:opacity-40"><Redo2 size={15} /></button>
        <button type="button" aria-label={t('清空白板')} title={t('清空白板')} disabled={!canUndo} onClick={() => clearBoard({ boardId, workspaceIdentity, workspacePath })}
          className="grid size-8 place-items-center rounded-lg text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:opacity-40"><Trash2 size={15} /></button>
        {onRequestClose && <button type="button" aria-label={t('关闭白板')} title={t('关闭白板')} onClick={onRequestClose}
          className="grid size-8 place-items-center rounded-lg text-fg-2 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand"><X size={15} /></button>}
      </div>
    </div>
    <div className="flex min-h-0 flex-1 items-center justify-center bg-sunken p-3">
      <div className="relative aspect-[16/10] max-h-full w-full overflow-hidden rounded-lg border border-line bg-white shadow-sm">
        <canvas
          ref={canvasRef}
          className="h-full w-full touch-none cursor-crosshair"
          role="application"
          aria-label={t('白板画布')}
          tabIndex={0}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={finishStroke}
          onPointerCancel={finishStroke}
          onLostPointerCapture={finishStroke}
          onKeyDown={(event) => {
            const delta = event.shiftKey ? 0.05 : 0.02;
            const moves: Record<string, WhiteboardPoint> = {
              ArrowLeft: { x: -delta, y: 0 }, ArrowRight: { x: delta, y: 0 },
              ArrowUp: { x: 0, y: -delta }, ArrowDown: { x: 0, y: delta },
            };
            const move = moves[event.key];
            if (move) {
              event.preventDefault();
              setCursor((point) => ({ x: Math.max(0, Math.min(1, point.x + move.x)), y: Math.max(0, Math.min(1, point.y + move.y)) }));
            } else if (event.key === ' ' || event.key === 'Enter') {
              event.preventDefault();
              addKeyboardMark();
            }
          }}
        />
        <span aria-hidden="true" className="pointer-events-none absolute size-3 -translate-x-1/2 -translate-y-1/2 rounded-full border border-brand" style={{ left: `${cursor.x * 100}%`, top: `${cursor.y * 100}%` }} />
        <span className="pointer-events-none absolute left-2 top-2 rounded-full bg-white/90 p-1 text-fg-3 shadow-sm sm:hidden"><Brush size={13} /></span>
      </div>
    </div>
    <div className="flex items-center justify-between gap-2 px-2 py-1 text-[11.5px] text-fg-3">
      <span>{t(`鼠标或触屏拖动绘制；键盘可聚焦画布后用方向键移动、空格或回车落笔。白板会作为 PNG 图片附加到当前消息。`)}</span>
      <span className="shrink-0 tabular-nums">{board.strokes.length} 笔</span>
    </div>
    <span role="status" aria-live="polite" className="sr-only">{notice}</span>
    {(notice || error) && <div className={`border-t border-line px-3 py-1.5 text-[11.5px] ${error ? 'text-danger' : 'text-fg-2'}`} role={error ? 'alert' : 'status'}>{error || notice}</div>}
  </div>;
}

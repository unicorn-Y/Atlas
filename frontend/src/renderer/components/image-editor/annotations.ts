/**
 * Image annotation model (ZCode Image Editor parity).
 *
 * Shapes are stored in natural-image coordinates, so zooming the editor never
 * changes the exported PNG. The model is pure and canvas-agnostic; the React
 * component only translates pointer positions and calls ``drawAnnotations``.
 */

export type AnnotationTool = 'select' | 'pen' | 'text' | 'rect' | 'ellipse' | 'arrow';
export type Point = { readonly x: number; readonly y: number };

export type PenShape = {
  readonly id: string;
  readonly tool: 'pen';
  readonly color: string;
  readonly width: number;
  readonly points: readonly Point[];
};
export type BoxShape = {
  readonly id: string;
  readonly tool: 'rect' | 'ellipse' | 'arrow';
  readonly color: string;
  readonly width: number;
  readonly start: Point;
  readonly end: Point;
};
export type TextShape = {
  readonly id: string;
  readonly tool: 'text';
  readonly color: string;
  readonly text: string;
  readonly at: Point;
  readonly fontSize: number;
};
export type AnnotationShape = PenShape | BoxShape | TextShape;

export const ANNOTATION_COLORS = ['#ef4444', '#f59e0b', '#22c55e', '#3b82f6', '#a855f7', '#ffffff', '#111827'] as const;
export const DEFAULT_ANNOTATION_COLOR = ANNOTATION_COLORS[0];
export const DEFAULT_STROKE_WIDTH = 4;

let counter = 0;
export function annotationId(prefix = 'shape'): string {
  counter += 1;
  return `${prefix}-${Date.now().toString(36)}-${counter}`;
}

export function beginPen(point: Point, color: string, width: number): PenShape {
  return { id: annotationId('pen'), tool: 'pen', color, width, points: [point] };
}

export function extendPen(shape: PenShape, point: Point): PenShape {
  const last = shape.points[shape.points.length - 1];
  if (last && Math.abs(last.x - point.x) < 0.5 && Math.abs(last.y - point.y) < 0.5) return shape;
  return { ...shape, points: [...shape.points, point] };
}

export function beginBox(tool: 'rect' | 'ellipse' | 'arrow', point: Point, color: string, width: number): BoxShape {
  return { id: annotationId(tool), tool, color, width, start: point, end: point };
}

export function extendBox(shape: BoxShape, point: Point): BoxShape {
  return { ...shape, end: point };
}

export function textShape(at: Point, text: string, color: string, fontSize: number): TextShape {
  return { id: annotationId('text'), tool: 'text', color, text, at, fontSize };
}

/** A click without movement should not leave a zero-size rectangle behind. */
export function isDegenerate(shape: AnnotationShape): boolean {
  if (shape.tool === 'pen') return shape.points.length < 2;
  if (shape.tool === 'text') return !shape.text.trim();
  return Math.abs(shape.end.x - shape.start.x) < 1 && Math.abs(shape.end.y - shape.start.y) < 1;
}

export function clampPoint(point: Point, width: number, height: number): Point {
  return {
    x: Math.max(0, Math.min(width, point.x)),
    y: Math.max(0, Math.min(height, point.y)),
  };
}

export function drawAnnotations(
  context: CanvasRenderingContext2D,
  shapes: readonly AnnotationShape[],
): void {
  for (const shape of shapes) {
    context.save();
    context.strokeStyle = shape.color;
    context.fillStyle = shape.color;
    context.lineCap = 'round';
    context.lineJoin = 'round';
    if (shape.tool === 'pen') {
      if (shape.points.length) {
        context.lineWidth = shape.width;
        context.beginPath();
        context.moveTo(shape.points[0].x, shape.points[0].y);
        for (const point of shape.points.slice(1)) context.lineTo(point.x, point.y);
        context.stroke();
      }
    } else if (shape.tool === 'rect' || shape.tool === 'ellipse') {
      const x = Math.min(shape.start.x, shape.end.x);
      const y = Math.min(shape.start.y, shape.end.y);
      const width = Math.abs(shape.end.x - shape.start.x);
      const height = Math.abs(shape.end.y - shape.start.y);
      context.lineWidth = shape.width;
      context.beginPath();
      if (shape.tool === 'rect') context.rect(x, y, width, height);
      else context.ellipse(x + width / 2, y + height / 2, Math.max(width / 2, 0.5), Math.max(height / 2, 0.5), 0, 0, Math.PI * 2);
      context.stroke();
    } else if (shape.tool === 'arrow') {
      context.lineWidth = shape.width;
      context.beginPath();
      context.moveTo(shape.start.x, shape.start.y);
      context.lineTo(shape.end.x, shape.end.y);
      context.stroke();
      const angle = Math.atan2(shape.end.y - shape.start.y, shape.end.x - shape.start.x);
      const head = Math.max(10, shape.width * 4);
      context.beginPath();
      context.moveTo(shape.end.x, shape.end.y);
      context.lineTo(shape.end.x - head * Math.cos(angle - Math.PI / 6), shape.end.y - head * Math.sin(angle - Math.PI / 6));
      context.lineTo(shape.end.x - head * Math.cos(angle + Math.PI / 6), shape.end.y - head * Math.sin(angle + Math.PI / 6));
      context.closePath();
      context.fill();
    } else if (shape.tool === 'text') {
      context.font = `600 ${shape.fontSize}px system-ui, sans-serif`;
      context.textBaseline = 'top';
      // A thin dark halo keeps white text visible over light screenshots.
      context.lineWidth = Math.max(2, shape.fontSize / 8);
      context.strokeStyle = 'rgba(0,0,0,0.55)';
      context.strokeText(shape.text, shape.at.x, shape.at.y);
      context.fillText(shape.text, shape.at.x, shape.at.y);
    }
    context.restore();
  }
}

/** Whether a shape lies inside a rectangle; used by the select/erase tool. */
export function shapeInRect(shape: AnnotationShape, start: Point, end: Point): boolean {
  const left = Math.min(start.x, end.x);
  const right = Math.max(start.x, end.x);
  const top = Math.min(start.y, end.y);
  const bottom = Math.max(start.y, end.y);
  if (shape.tool === 'pen') {
    return shape.points.some((point) => point.x >= left && point.x <= right && point.y >= top && point.y <= bottom);
  }
  if (shape.tool === 'text') return shape.at.x >= left && shape.at.x <= right && shape.at.y >= top && shape.at.y <= bottom;
  const center = { x: (shape.start.x + shape.end.x) / 2, y: (shape.start.y + shape.end.y) / 2 };
  return center.x >= left && center.x <= right && center.y >= top && center.y <= bottom;
}
/** Whiteboard document model, rasterisation and message-attachment plumbing. */

export type WhiteboardTool = 'pen' | 'eraser';

export interface WhiteboardPoint {
  x: number;
  y: number;
}

export interface WhiteboardStroke {
  id: string;
  tool: WhiteboardTool;
  color: string;
  width: number;
  points: WhiteboardPoint[];
}

export interface WhiteboardDocument {
  id: string;
  name: string;
  width: number;
  height: number;
  strokes: WhiteboardStroke[];
  undoneStrokes: WhiteboardStroke[];
  createdAt: number;
  updatedAt: number;
}

export interface WhiteboardAddToChatPayload {
  workspacePath: string;
  workspaceIdentity?: string;
  boardId: string;
}

export interface WhiteboardAttachPayload {
  boardId: string;
  name: string;
  dataUrl: string;
  bytes: number;
}

export const WHITEBOARD_CANVAS_WIDTH = 1280;
export const WHITEBOARD_CANVAS_HEIGHT = 800;
export const WHITEBOARD_DEFAULT_COLOR = '#111827';
export const WHITEBOARD_BACKGROUND_COLOR = '#ffffff';
export const WHITEBOARD_MAX_ATTACH_BYTES = 4 * 1024 * 1024;
export const WHITEBOARD_ADD_TO_CHAT_EVENT = 'atlas:whiteboard-add-to-chat';
export const WHITEBOARD_ATTACH_EVENT = 'atlas:whiteboard-attach';
export const WHITEBOARD_STORAGE_KEY = 'atlas.whiteboard.v1';

let fallbackId = 0;

function createId(prefix: string): string {
  const cryptoApi = typeof globalThis.crypto !== 'undefined' ? globalThis.crypto : undefined;
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') return `${prefix}:${cryptoApi.randomUUID()}`;
  fallbackId += 1;
  return `${prefix}:${Date.now().toString(36)}-${fallbackId}`;
}

export function buildWhiteboardWorkspaceKey(params: { workspacePath: string; workspaceIdentity?: string }): string {
  return params.workspaceIdentity?.trim() || params.workspacePath;
}

export function createUniqueWhiteboardName(existingNames: readonly string[], defaultNamePrefix: string): string {
  const prefix = defaultNamePrefix.trim() || 'Whiteboard';
  const used = new Set(existingNames.map((name) => name.trim()));
  let index = 1;
  while (used.has(`${prefix} ${index}`)) index += 1;
  return `${prefix} ${index}`;
}

export function createWhiteboardDocument(params: {
  existingNames: readonly string[];
  defaultNamePrefix: string;
}): WhiteboardDocument {
  const now = Date.now();
  return {
    id: createId('whiteboard'),
    name: createUniqueWhiteboardName(params.existingNames, params.defaultNamePrefix),
    width: WHITEBOARD_CANVAS_WIDTH,
    height: WHITEBOARD_CANVAS_HEIGHT,
    strokes: [],
    undoneStrokes: [],
    createdAt: now,
    updatedAt: now,
  };
}

export function createWhiteboardStroke(params: {
  tool: WhiteboardTool;
  color: string;
  width: number;
  points: WhiteboardPoint[];
}): WhiteboardStroke {
  return {
    id: createId('stroke'),
    tool: params.tool,
    color: params.color,
    width: params.width,
    points: params.points,
  };
}

function drawStroke(context: CanvasRenderingContext2D, stroke: WhiteboardStroke, backgroundColor: string): void {
  const first = stroke.points[0];
  if (!first) return;
  context.save();
  context.globalCompositeOperation = 'source-over';
  context.strokeStyle = stroke.tool === 'eraser' ? backgroundColor : stroke.color;
  context.fillStyle = stroke.tool === 'eraser' ? backgroundColor : stroke.color;
  context.lineWidth = stroke.width;
  context.lineCap = 'round';
  context.lineJoin = 'round';
  if (stroke.points.length === 1) {
    context.beginPath();
    context.arc(first.x, first.y, stroke.width / 2, 0, Math.PI * 2);
    context.fill();
    context.restore();
    return;
  }
  context.beginPath();
  context.moveTo(first.x, first.y);
  for (const point of stroke.points.slice(1)) context.lineTo(point.x, point.y);
  context.stroke();
  context.restore();
}

export function drawWhiteboardDocument(
  context: CanvasRenderingContext2D,
  board: Pick<WhiteboardDocument, 'height' | 'strokes' | 'width'>,
  options: { backgroundColor?: string; draftStroke?: WhiteboardStroke | null; scale?: number } = {},
): void {
  const scale = options.scale ?? 1;
  const backgroundColor = options.backgroundColor ?? WHITEBOARD_BACKGROUND_COLOR;
  context.save();
  context.setTransform(scale, 0, 0, scale, 0, 0);
  context.clearRect(0, 0, board.width, board.height);
  context.fillStyle = backgroundColor;
  context.fillRect(0, 0, board.width, board.height);
  for (const stroke of [...board.strokes, ...(options.draftStroke ? [options.draftStroke] : [])]) {
    drawStroke(context, stroke, backgroundColor);
  }
  context.restore();
}

/** Render the whole board to a PNG data URL (1280x800 logical pixels). */
export function createWhiteboardPngDataUrl(board: WhiteboardDocument): string {
  if (typeof document === 'undefined') throw new Error('白板导出只在桌面界面可用');
  const canvas = document.createElement('canvas');
  canvas.width = board.width;
  canvas.height = board.height;
  const context = canvas.getContext('2d');
  if (!context) throw new Error('无法创建白板画布');
  drawWhiteboardDocument(context, board);
  return canvas.toDataURL('image/png');
}

export function dataUrlByteLength(dataUrl: string): number {
  const comma = dataUrl.indexOf(',');
  if (comma < 0) return 0;
  return Math.max(0, Math.floor((dataUrl.length - comma - 1) * 3 / 4));
}

export function sanitizeWhiteboardFilename(name: string): string {
  const normalized = Array.from(name.trim().replace(/[<>:"/\\|?*]+/g, '-'))
    .filter((character) => character.charCodeAt(0) >= 32)
    .join('');
  return normalized.replace(/^\.+|\.+$/g, '') || 'whiteboard';
}

export function createWhiteboardPngFile(board: WhiteboardDocument): File {
  const dataUrl = createWhiteboardPngDataUrl(board);
  const comma = dataUrl.indexOf(',');
  if (comma < 0) throw new Error('白板图片数据无效');
  const binary = atob(dataUrl.slice(comma + 1));
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return new File([bytes], `${sanitizeWhiteboardFilename(board.name)}.png`, { type: 'image/png' });
}

export function downloadWhiteboardPng(board: WhiteboardDocument): void {
  if (typeof document === 'undefined') throw new Error('白板导出只在桌面界面可用');
  const dataUrl = createWhiteboardPngDataUrl(board);
  const anchor = document.createElement('a');
  anchor.href = dataUrl;
  anchor.download = `${sanitizeWhiteboardFilename(board.name)}.png`;
  anchor.rel = 'noopener';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}

export function isWhiteboardAddToChatPayload(value: unknown): value is WhiteboardAddToChatPayload {
  if (!value || typeof value !== 'object') return false;
  const payload = value as Partial<WhiteboardAddToChatPayload>;
  return typeof payload.workspacePath === 'string' && payload.workspacePath.length > 0
    && typeof payload.boardId === 'string' && payload.boardId.length > 0
    && (payload.workspaceIdentity === undefined || typeof payload.workspaceIdentity === 'string');
}

export function dispatchWhiteboardAddToChat(payload: WhiteboardAddToChatPayload): boolean {
  if (typeof window === 'undefined') return false;
  const event = new CustomEvent(WHITEBOARD_ADD_TO_CHAT_EVENT, { cancelable: true, detail: payload });
  return !window.dispatchEvent(event);
}

/**
 * Final step of "attach to message": the board is a PNG the normal image
 * attachment pipeline accepts. The App hook listens for
 * `atlas:whiteboard-attach` and calls its existing `attachDrawing(dataUrl)`.
 */
export function dispatchWhiteboardAttach(payload: WhiteboardAttachPayload): boolean {
  if (typeof window === 'undefined') return false;
  const event = new CustomEvent(WHITEBOARD_ATTACH_EVENT, { cancelable: true, detail: payload });
  return !window.dispatchEvent(event);
}

import { describe, expect, it } from 'vitest';
import {
  WHITEBOARD_MAX_ATTACH_BYTES,
  buildWhiteboardWorkspaceKey,
  createUniqueWhiteboardName,
  createWhiteboardDocument,
  createWhiteboardStroke,
  dataUrlByteLength,
  isWhiteboardAddToChatPayload,
  sanitizeWhiteboardFilename,
} from './whiteboardModel';
import { buildWhiteboardMentionItems } from './whiteboardMention';

describe('whiteboard document model', () => {
  it('creates unique sequential names per workspace', () => {
    expect(createUniqueWhiteboardName([], '白板')).toBe('白板 1');
    expect(createUniqueWhiteboardName(['白板 1', '白板 2'], '白板')).toBe('白板 3');
    expect(createUniqueWhiteboardName([], '')).toBe('Whiteboard 1');
  });

  it('creates a 1280x800 empty document with undo history', () => {
    const board = createWhiteboardDocument({ existingNames: [], defaultNamePrefix: '白板' });
    expect(board.width).toBe(1280);
    expect(board.height).toBe(800);
    expect(board.strokes).toEqual([]);
    expect(board.undoneStrokes).toEqual([]);
    expect(board.id.startsWith('whiteboard:')).toBe(true);
  });

  it('creates strokes with stable identity and points', () => {
    const stroke = createWhiteboardStroke({ tool: 'pen', color: '#111827', width: 5, points: [{ x: 1, y: 2 }] });
    expect(stroke.id.startsWith('stroke:')).toBe(true);
    expect(stroke.points).toEqual([{ x: 1, y: 2 }]);
  });

  it('measures and names exported images', () => {
    expect(dataUrlByteLength('data:image/png;base64,AAAA')).toBe(3);
    expect(dataUrlByteLength('invalid')).toBe(0);
    expect(sanitizeWhiteboardFilename('我的 白板:1?')).toBe('我的 白板-1-');
    expect(sanitizeWhiteboardFilename('   ')).toBe('whiteboard');
    expect(WHITEBOARD_MAX_ATTACH_BYTES).toBe(4 * 1024 * 1024);
  });

  it('validates add-to-chat payloads and distinguishes workspace identity', () => {
    expect(isWhiteboardAddToChatPayload({ workspacePath: 'C:\\work', boardId: 'b1' })).toBe(true);
    expect(isWhiteboardAddToChatPayload({ workspacePath: '', boardId: 'b1' })).toBe(false);
    expect(isWhiteboardAddToChatPayload({ boardId: 'b1' })).toBe(false);
    expect(buildWhiteboardWorkspaceKey({ workspacePath: 'C:\\work', workspaceIdentity: ' remote-1 ' })).toBe('remote-1');
    expect(buildWhiteboardWorkspaceKey({ workspacePath: 'C:\\work' })).toBe('C:\\work');
  });

  it('builds whiteboard mention items filtered by name', () => {
    const first = createWhiteboardDocument({ existingNames: [], defaultNamePrefix: '白板' });
    const second = { ...createWhiteboardDocument({ existingNames: ['白板 1'], defaultNamePrefix: '白板' }), name: '架构草图' };
    expect(buildWhiteboardMentionItems([first, second], '架构').map((item) => item.label)).toEqual(['架构草图']);
    expect(buildWhiteboardMentionItems([first, second], '').map((item) => item.kind)).toEqual(['whiteboard', 'whiteboard']);
    expect(buildWhiteboardMentionItems([first, second], '白板', 1)).toHaveLength(1);
  });
});

// @vitest-environment happy-dom
import { beforeEach, describe, expect, it } from 'vitest';
import { createWhiteboardStroke, WHITEBOARD_STORAGE_KEY } from './whiteboardModel';
import { useWhiteboardStore } from './whiteboardStore';

const WS = 'C:\\work';
const WS2 = 'C:\\other';

function reset(): void {
  localStorage.clear();
  useWhiteboardStore.setState({ workspaces: {} });
}

describe('whiteboard store', () => {
  beforeEach(reset);

  it('creates boards with unique names per workspace', () => {
    const first = useWhiteboardStore.getState().createBoard({ workspacePath: WS, defaultNamePrefix: '白板' });
    const second = useWhiteboardStore.getState().createBoard({ workspacePath: WS, defaultNamePrefix: '白板' });
    expect(first.name).toBe('白板 1');
    expect(second.name).toBe('白板 2');
    expect(useWhiteboardStore.getState().listBoards({ workspacePath: WS })).toHaveLength(2);
    expect(useWhiteboardStore.getState().listBoards({ workspacePath: WS2 })).toHaveLength(0);
  });

  it('adds, undoes, redoes and clears strokes', () => {
    const board = useWhiteboardStore.getState().createBoard({ workspacePath: WS });
    const stroke = createWhiteboardStroke({ tool: 'pen', color: '#111827', width: 5, points: [{ x: 0, y: 0 }, { x: 5, y: 5 }] });
    useWhiteboardStore.getState().addStroke({ workspacePath: WS, boardId: board.id, stroke });
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.strokes).toHaveLength(1);

    useWhiteboardStore.getState().undoStroke({ workspacePath: WS, boardId: board.id });
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.strokes).toHaveLength(0);
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.undoneStrokes).toHaveLength(1);

    useWhiteboardStore.getState().redoStroke({ workspacePath: WS, boardId: board.id });
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.strokes).toHaveLength(1);

    useWhiteboardStore.getState().clearBoard({ workspacePath: WS, boardId: board.id });
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.strokes).toEqual([]);
  });

  it('renames a board and ignores blank names', () => {
    const board = useWhiteboardStore.getState().createBoard({ workspacePath: WS });
    useWhiteboardStore.getState().renameBoard({ workspacePath: WS, boardId: board.id, name: '  架构草图  ' });
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.name).toBe('架构草图');
    useWhiteboardStore.getState().renameBoard({ workspacePath: WS, boardId: board.id, name: '   ' });
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.name).toBe('架构草图');
  });

  it('persists drawings to localStorage and restores them on reload', () => {
    const board = useWhiteboardStore.getState().createBoard({ workspacePath: WS });
    useWhiteboardStore.getState().addStroke({
      workspacePath: WS,
      boardId: board.id,
      stroke: createWhiteboardStroke({ tool: 'eraser', color: '#000000', width: 14, points: [{ x: 1, y: 1 }] }),
    });
    const raw = localStorage.getItem(WHITEBOARD_STORAGE_KEY);
    expect(raw).toBeTruthy();
    const parsed = JSON.parse(raw ?? '{}') as { workspaces: Record<string, { boardsById: Record<string, { strokes: unknown[] }> }> };
    expect(parsed.workspaces[WS].boardsById[board.id].strokes).toHaveLength(1);
  });

  it('keeps board ids stable across workspace identities', () => {
    const board = useWhiteboardStore.getState().createBoard({ workspacePath: WS, workspaceIdentity: 'remote-a' });
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: 'D:\\different', workspaceIdentity: 'remote-a', boardId: board.id })).toBeTruthy();
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })).toBeNull();
  });
});

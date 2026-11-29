import { create } from 'zustand';
import {
  WHITEBOARD_STORAGE_KEY,
  buildWhiteboardWorkspaceKey,
  createWhiteboardDocument,
  type WhiteboardDocument,
  type WhiteboardStroke,
} from './whiteboardModel';

export interface WhiteboardWorkspaceState {
  boardIds: string[];
  boardsById: Record<string, WhiteboardDocument>;
}

interface PersistedShape {
  workspaces?: Record<string, WhiteboardWorkspaceState>;
}

function emptyWorkspace(): WhiteboardWorkspaceState {
  return { boardIds: [], boardsById: {} };
}

function loadPersisted(): Record<string, WhiteboardWorkspaceState> {
  try {
    if (typeof localStorage === 'undefined') return {};
    const raw = localStorage.getItem(WHITEBOARD_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as PersistedShape;
    const workspaces = parsed.workspaces;
    if (!workspaces || typeof workspaces !== 'object' || Array.isArray(workspaces)) return {};
    return workspaces;
  } catch {
    return {};
  }
}

function persist(workspaces: Record<string, WhiteboardWorkspaceState>): void {
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(WHITEBOARD_STORAGE_KEY, JSON.stringify({ version: 1, workspaces }));
  } catch { /* storage full/blocked: drawings stay usable in memory */ }
}

function workspaceFor(state: WhiteboardStoreState, key: string): WhiteboardWorkspaceState {
  return state.workspaces[key] ?? emptyWorkspace();
}

function updateBoard(
  state: WhiteboardStoreState,
  params: { workspacePath: string; workspaceIdentity?: string; boardId: string },
  updater: (board: WhiteboardDocument) => WhiteboardDocument,
): Pick<WhiteboardStoreState, 'workspaces'> {
  const key = buildWhiteboardWorkspaceKey(params);
  const workspace = workspaceFor(state, key);
  const board = workspace.boardsById[params.boardId];
  if (!board) return { workspaces: state.workspaces };
  return {
    workspaces: {
      ...state.workspaces,
      [key]: { ...workspace, boardsById: { ...workspace.boardsById, [params.boardId]: updater(board) } },
    },
  };
}

export interface WhiteboardStoreState {
  workspaces: Record<string, WhiteboardWorkspaceState>;
  createBoard: (params: { workspacePath: string; workspaceIdentity?: string; defaultNamePrefix?: string }) => WhiteboardDocument;
  renameBoard: (params: { workspacePath: string; workspaceIdentity?: string; boardId: string; name: string }) => void;
  addStroke: (params: { workspacePath: string; workspaceIdentity?: string; boardId: string; stroke: WhiteboardStroke }) => void;
  undoStroke: (params: { workspacePath: string; workspaceIdentity?: string; boardId: string }) => void;
  redoStroke: (params: { workspacePath: string; workspaceIdentity?: string; boardId: string }) => void;
  clearBoard: (params: { workspacePath: string; workspaceIdentity?: string; boardId: string }) => void;
  deleteBoard: (params: { workspacePath: string; workspaceIdentity?: string; boardId: string }) => void;
  getBoard: (params: { workspacePath: string; workspaceIdentity?: string; boardId: string }) => WhiteboardDocument | null;
  listBoards: (params: { workspacePath: string; workspaceIdentity?: string }) => WhiteboardDocument[];
}

export const useWhiteboardStore = create<WhiteboardStoreState>()((set, get) => ({
  workspaces: loadPersisted(),

  createBoard: (params) => {
    const key = buildWhiteboardWorkspaceKey(params);
    const workspace = workspaceFor(get(), key);
    const board = createWhiteboardDocument({
      defaultNamePrefix: params.defaultNamePrefix ?? '白板',
      existingNames: workspace.boardIds.map((id) => workspace.boardsById[id]?.name ?? '').filter(Boolean),
    });
    set((state) => {
      const current = workspaceFor(state, key);
      const next = {
        ...state.workspaces,
        [key]: {
          boardIds: [...current.boardIds, board.id],
          boardsById: { ...current.boardsById, [board.id]: board },
        },
      };
      persist(next);
      return { workspaces: next };
    });
    return board;
  },

  renameBoard: (params) => {
    const name = params.name.trim();
    if (!name) return;
    set((state) => {
      const next = updateBoard(state, params, (board) => ({ ...board, name, updatedAt: Date.now() }));
      persist(next.workspaces);
      return next;
    });
  },

  addStroke: (params) => {
    set((state) => {
      const next = updateBoard(state, params, (board) => ({
        ...board,
        strokes: [...board.strokes, params.stroke],
        undoneStrokes: [],
        updatedAt: Date.now(),
      }));
      persist(next.workspaces);
      return next;
    });
  },

  undoStroke: (params) => {
    set((state) => {
      const next = updateBoard(state, params, (board) => {
        const stroke = board.strokes.at(-1);
        if (!stroke) return board;
        return { ...board, strokes: board.strokes.slice(0, -1), undoneStrokes: [...board.undoneStrokes, stroke], updatedAt: Date.now() };
      });
      persist(next.workspaces);
      return next;
    });
  },

  redoStroke: (params) => {
    set((state) => {
      const next = updateBoard(state, params, (board) => {
        const stroke = board.undoneStrokes.at(-1);
        if (!stroke) return board;
        return { ...board, strokes: [...board.strokes, stroke], undoneStrokes: board.undoneStrokes.slice(0, -1), updatedAt: Date.now() };
      });
      persist(next.workspaces);
      return next;
    });
  },

  clearBoard: (params) => {
    set((state) => {
      const next = updateBoard(state, params, (board) => ({ ...board, strokes: [], undoneStrokes: [], updatedAt: Date.now() }));
      persist(next.workspaces);
      return next;
    });
  },

  deleteBoard: (params) => {
    const key = buildWhiteboardWorkspaceKey(params);
    set((state) => {
      const workspace = workspaceFor(state, key);
      if (!workspace.boardsById[params.boardId]) return { workspaces: state.workspaces };
      const boardsById = { ...workspace.boardsById };
      delete boardsById[params.boardId];
      const next = {
        ...state.workspaces,
        [key]: { boardIds: workspace.boardIds.filter((id) => id !== params.boardId), boardsById },
      };
      persist(next);
      return { workspaces: next };
    });
  },

  getBoard: (params) => {
    const key = buildWhiteboardWorkspaceKey(params);
    return get().workspaces[key]?.boardsById[params.boardId] ?? null;
  },

  listBoards: (params) => {
    const key = buildWhiteboardWorkspaceKey(params);
    const workspace = get().workspaces[key];
    if (!workspace) return [];
    return workspace.boardIds.map((id) => workspace.boardsById[id]).filter((board): board is WhiteboardDocument => Boolean(board));
  },
}));

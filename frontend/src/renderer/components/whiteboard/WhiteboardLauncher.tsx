import { useState } from 'react';
import { Brush } from 'lucide-react';
import { t } from '../../services/i18n';
import { useAtlasStore } from '../../store/useAtlasStore';
import { Dialog } from '../../ui/Dialog';
import WhiteboardPane from './WhiteboardPane';
import type { WhiteboardDocument } from './whiteboardModel';
import { useWhiteboardStore } from './whiteboardStore';

/**
 * Ready-to-mount replacement for the simple `DrawingPad`: opens the persisted
 * conversation whiteboard and attaches the rendered PNG through `onAttachImage`
 * (the same `attachDrawing(dataUrl)` path the composer already uses).
 *
 * Hookup point (Composer.tsx:1055): replace `<DrawingPad .../>` with
 * `<WhiteboardLauncher onAttachImage={(dataUrl) => props.onAttachDrawing?.(dataUrl) ?? false} />`.
 */
export default function WhiteboardLauncher({ workspacePath, workspaceIdentity, onAttachImage, contextKey }: {
  workspacePath?: string;
  workspaceIdentity?: string;
  onAttachImage?: (dataUrl: string, board: WhiteboardDocument) => boolean | Promise<boolean>;
  /** Recreate the panel state when the conversation changes. */
  contextKey?: string;
}) {
  const [open, setOpen] = useState(false);
  const [boardId, setBoardId] = useState('');
  const storeWorkspace = useAtlasStore((state) => {
    const conversation = state.conversations.find((item) => item.id === state.activeConversationId);
    return conversation?.worktree_path || conversation?.workspace || state.draftWorkspace || '';
  });
  const createBoard = useWhiteboardStore((state) => state.createBoard);
  const resolvedWorkspace = workspacePath || storeWorkspace;

  const openBoard = () => {
    if (!boardId) {
      const existing = useWhiteboardStore.getState().listBoards({ workspacePath: resolvedWorkspace, workspaceIdentity })
        .sort((left, right) => right.updatedAt - left.updatedAt);
      const board = existing[0] ?? createBoard({ workspacePath: resolvedWorkspace, workspaceIdentity, defaultNamePrefix: '白板' });
      setBoardId(board.id);
    }
    setOpen(true);
  };

  return <>
    <button type="button" aria-label={t('打开会话白板')} onClick={openBoard} disabled={!resolvedWorkspace}
      className="grid size-8 shrink-0 place-items-center rounded-[9px] text-fg-3 hover:bg-hover hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand disabled:opacity-40">
      <Brush size={16} />
    </button>
    <Dialog open={open} onOpenChange={setOpen} label={t('会话白板')} className="w-[min(1100px,96vw)] bg-panel p-0 shadow-xl">
      <div className="h-[min(78vh,820px)] min-h-0">
        {open && boardId && <WhiteboardPane key={`${contextKey ?? ''}:${boardId}`} workspacePath={resolvedWorkspace} workspaceIdentity={workspaceIdentity} boardId={boardId}
          onRequestClose={() => setOpen(false)}
          onAttachImage={onAttachImage ? async (dataUrl, board) => {
            const accepted = await onAttachImage(dataUrl, board);
            if (accepted) setOpen(false);
            return accepted;
          } : undefined} />}
      </div>
    </Dialog>
  </>;
}

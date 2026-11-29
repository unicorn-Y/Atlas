import type { WhiteboardDocument } from './whiteboardModel';

/** A composer mention item; `kind: 'whiteboard'` must be added to the union. */
export interface WhiteboardMentionItem {
  kind: 'whiteboard';
  id: string;
  label: string;
  hint: string;
  boardId: string;
}

/**
 * Whiteboard mention catalogue. Composer currently types `MentionItem.kind` as
 * `file | conversation | resource | element | quote`; wiring this provider
 * requires adding `'whiteboard'` there and serialising the mention as
 * `@<name>` plus the board id in message metadata. `buildWhiteboardMentionItems`
 * intentionally stays pure so the composer can call it from `findMentions`.
 */
export function buildWhiteboardMentionItems(boards: readonly WhiteboardDocument[], query: string, limit = 8): WhiteboardMentionItem[] {
  const needle = query.trim().toLowerCase();
  return boards
    .filter((board) => !needle || board.name.toLowerCase().includes(needle) || board.id.toLowerCase().includes(needle))
    .sort((left, right) => right.updatedAt - left.updatedAt)
    .slice(0, Math.max(1, limit))
    .map((board) => ({
      kind: 'whiteboard',
      id: `whiteboard:${board.id}`,
      label: board.name,
      hint: `${board.strokes.length} 笔`,
      boardId: board.id,
    }));
}

/** Mention text the user sees in the composer; the board id travels separately. */
export function whiteboardMentionText(item: WhiteboardMentionItem): string {
  return `@${item.label}`;
}

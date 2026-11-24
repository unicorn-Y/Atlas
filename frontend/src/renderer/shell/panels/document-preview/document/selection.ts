/**
 * 读取预览器内部的文本选区。
 *
 * 只有选区确实落在传入的预览容器里才返回，避免把页面上别处的选区误引用。
 * 行号来自 TextPreview 的 `data-textpreview-line` 行锚；没有行锚的预览只
 * 返回文本。
 */

/** 选区信息。 */
export interface PreviewSelection {
  readonly text: string;
  /** 1 起的行区间；选区跨多行时取首尾行。 */
  readonly lines?: readonly [number, number];
}

/**
 * 读取容器内的用户选区。
 * @param container - 预览内容根节点。
 * @returns 非空选区；没有选区或选区不在容器内返回 undefined。
 */
export function previewSelection(container: HTMLElement | null): PreviewSelection | undefined {
  if (container === null || typeof window === 'undefined' || typeof window.getSelection !== 'function') return undefined;
  const selection = window.getSelection();
  if (selection === null || selection === undefined || selection.isCollapsed) return undefined;
  const text = selection.toString();
  if (text.trim().length === 0) return undefined;
  const { anchorNode, focusNode } = selection;
  if (anchorNode === null || focusNode === null) return undefined;
  if (!container.contains(anchorNode) || !container.contains(focusNode)) return undefined;
  const anchorLine = lineOf(anchorNode);
  const focusLine = lineOf(focusNode);
  return {
    text,
    lines: anchorLine === undefined || focusLine === undefined
      ? undefined
      : [Math.min(anchorLine, focusLine), Math.max(anchorLine, focusLine)],
  };
}

function lineOf(node: Node): number | undefined {
  const element = node instanceof Element ? node : node.parentElement;
  const row = element?.closest<HTMLElement>('[data-textpreview-line]');
  const value = Number(row?.dataset.textpreviewLine);
  return Number.isSafeInteger(value) && value >= 1 ? value : undefined;
}
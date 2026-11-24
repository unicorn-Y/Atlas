/**
 * FilesPanel 的最小接入：把 Phase 1 的纯文本/源码预览注册进既有的
 * `documentPreviewRegistry`，让选中文本类文件时“预览”入口可用。
 *
 * 只注册既有注册表没有认领的后缀（源码与纯文本），Markdown / 图片 / PDF /
 * Office 仍走面板原有分支，避免改变 Phase 0 的行为。
 */
import type { ReactNode } from 'react';
import {
  registerDocumentPreview as registerHostDocumentPreview,
  type DocumentPreviewProps as HostDocumentPreviewProps,
} from '../documentPreviewRegistry';
import { DocumentPreview } from './DocumentPreview';
import { ensureBuiltinDocumentPreviews } from './builtins';
import { CODE_EXTENSIONS } from './code/language';
import { TEXT_EXTENSIONS } from './text/index';

// 独立导入本模块（例如测试）时也要保证路由表里已有内置实现。
ensureBuiltinDocumentPreviews();

/** 接入面板认领的后缀：源码 + 纯文本，刻意不含 Markdown/图片/PDF/Office。 */
export const FILES_PANEL_TEXT_EXTENSIONS: readonly string[] = [...new Set([...CODE_EXTENSIONS, ...TEXT_EXTENSIONS])];

/** 接入用的稳定渲染器 id。 */
export const FILES_PANEL_TEXT_PREVIEW_ID = 'atlas/document-preview-text';

/**
 * 渲染面板中的文本类文件。
 * @param props - 既有注册表的 `{ file, workspace, fallback }` 输入。
 * @returns Phase 1 的 DocumentPreview（文本或源码）。
 */
function FilesPanelTextPreview({ file }: HostDocumentPreviewProps): ReactNode {
  return <DocumentPreview path={file.path}
    content={{ kind: 'text', text: file.content, truncated: file.truncated }} />;
}

let references = 0;
let unregister: (() => void) | undefined;

/**
 * 注册面板文本预览；按引用计数成对注销，StrictMode 与多个面板实例都安全。
 * @returns 注销函数。
 */
export function registerFilesPanelTextPreviews(): () => void {
  if (references === 0) {
    unregister = registerHostDocumentPreview({
      id: FILES_PANEL_TEXT_PREVIEW_ID,
      extensions: FILES_PANEL_TEXT_EXTENSIONS,
      renderer: FilesPanelTextPreview,
    });
  }
  references += 1;
  let released = false;
  return () => {
    if (released) return;
    released = true;
    references -= 1;
    if (references === 0) {
      unregister?.();
      unregister = undefined;
    }
  };
}
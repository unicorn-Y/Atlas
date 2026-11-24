/**
 * 默认注册项集合：纯文本 / 源码 / Markdown / 图片 / PDF / 表格 / Office
 * 都是 ready；PDF/表格/Office 的渲染器本身通过 React.lazy 按需加载，
 * 主包只保留轻量的注册元数据。HTML 明确不可预览。
 */
import type { DocumentPreviewDefinition } from './document/contract';
import { documentPreviews } from './document/previews';
import { DocumentPreviewRegistry } from './document/registry';
import { codePreviewDefinition } from './code/index';
import { markdownPreviewDefinition } from './markdown/index';
import { imagePreviewDefinition } from './image/index';
import { plainTextFallbackDefinition, textPreviewDefinition } from './text/index';
import { htmlPreviewDefinition } from './html/index';
import { pdfPreviewDefinition } from './pdf/index';
import { excelPreviewDefinition } from './excel/index';
import { officePreviewDefinition } from './office/index';

/**
 * 内置注册项的声明顺序。
 * @returns 全部内置定义。
 */
export function builtinDocumentPreviews(): readonly DocumentPreviewDefinition[] {
  return [
    codePreviewDefinition(),
    markdownPreviewDefinition(),
    imagePreviewDefinition(),
    textPreviewDefinition(),
    plainTextFallbackDefinition(),
    htmlPreviewDefinition(),
    pdfPreviewDefinition(),
    excelPreviewDefinition(),
    officePreviewDefinition(),
  ];
}

/**
 * 把内置实现装进一个注册表；已存在的 id 跳过，保证 HMR/重复安装幂等。
 * @param registry - 目标注册表；默认是进程内共享实例。
 * @returns 注销这次新装项的函数。
 */
export function registerBuiltinDocumentPreviews(
  registry: DocumentPreviewRegistry = documentPreviews,
): () => void {
  const disposers: Array<() => void> = [];
  for (const definition of builtinDocumentPreviews()) {
    if (registry.get(definition.id) !== undefined) continue;
    disposers.push(registry.register(definition));
  }
  return () => {
    for (const dispose of disposers) dispose();
    disposers.length = 0;
  };
}

let installed = false;

/** 幂等地安装内置实现。 */
export function ensureBuiltinDocumentPreviews(): void {
  if (installed) return;
  installed = true;
  registerBuiltinDocumentPreviews();
}
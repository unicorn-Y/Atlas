/**
 * HTML 预览的决策：**默认不渲染，按不可预览处理。**
 *
 * 理由：
 * - 渲染任意 HTML 需要 iframe + Blob/srcdoc，沙箱属性一旦放松就会拿到脚本执行；
 * - 文档里的相对资源（图片、CSS、脚本）会触达文件系统或网络，需要额外的读取器
 *   与资源白名单，Phase 1 没有这部分预算；
 * - 直接用 `<iframe sandbox="allow-scripts">` 渲染用户文件，等于在面板里开一个
 *   可执行任意脚本的上下文；宁可不渲染，也不做“看起来能用”的半隔离。
 *
 * Phase 2 若接入，必须同时具备：不透明来源的 Blob URL、`sandbox` 不含
 * `allow-same-origin`、相对资源通过受控读取器解析、以及明确的“交互预览”开关。
 */
import type { DocumentPreviewDefinition } from '../document/contract';

/** HTML 实现的稳定 id。 */
export const HTML_PREVIEW_ID = 'document-preview/html';

/** 展示给用户的明确原因。 */
export const HTML_UNVIEWABLE_REASON = '出于安全考虑，Atlas 不在预览面板中渲染原始 HTML。请用浏览器打开，或下载后查看。';

/** 被本决策拦截的 HTML 后缀。 */
export const HTML_EXTENSIONS: readonly string[] = ['html', 'htm', 'xhtml', 'shtml'];

/** @returns HTML 的不可预览注册项（不带 renderer）。 */
export function htmlPreviewDefinition(): DocumentPreviewDefinition {
  return {
    id: HTML_PREVIEW_ID,
    extensions: HTML_EXTENSIONS,
    priority: 'builtin',
    title: () => 'HTML',
    loading: 'bytes',
    status: 'unviewable',
    reason: HTML_UNVIEWABLE_REASON,
  };
}
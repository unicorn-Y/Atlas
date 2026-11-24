/**
 * 进程内共享的默认注册表。
 *
 * 单独成模块是为了打破循环依赖：`builtins.ts` 与 `index.ts` 都从这里取同一个
 * 实例，而各 Body 只依赖类型与纯函数。
 */
import { DocumentPreviewRegistry } from './registry';

/** Atlas 默认的文档预览注册表。 */
export const documentPreviews = new DocumentPreviewRegistry();
/** 路由表：给测试与自查用的只读视图。 */
import type { DocumentPreviewDefinition } from './contract';
import { documentPreviews } from './previews';
import { resolveDocumentPreview } from './registry';

/** 一行路由结果。 */
export interface DocumentRoutingRow {
  readonly path: string;
  readonly resolution: 'preview' | 'fallback' | 'unviewable';
  readonly id?: string;
  readonly status?: string;
  readonly reason?: string;
}

/**
 * 对一组代表性路径求路由结果。
 * @param paths - 文件名列表。
 * @param definitions - 可选的自定义快照；默认使用进程内共享注册表。
 * @returns 每行的路径、实现 id 与状态。
 */
export function documentPreviewRoutingTable(
  paths: readonly string[],
  definitions?: readonly DocumentPreviewDefinition[],
): readonly DocumentRoutingRow[] {
  return paths.map((path) => {
    const route = definitions === undefined
      ? documentPreviews.resolve(path)
      : resolveDocumentPreview(definitions, path);
    if (route.kind === 'unviewable') return { path, resolution: 'unviewable', reason: route.reason };
    return {
      path,
      resolution: route.fallback ? 'fallback' : 'preview',
      id: route.definition.id,
      status: route.definition.status ?? 'ready',
      ...(route.definition.reason === undefined ? {} : { reason: route.definition.reason }),
    };
  });
}
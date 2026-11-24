/** 未接入实现的懒注册描述。 */
import type { DocumentPreviewDefinition, DocumentLoadMode } from './contract';
import { LAZY_REASON } from './unviewable';

/**
 * 构造一个 lazy 占位注册项：路由会命中它，但只展示“尚未接入”，绝不伪造渲染。
 * @param id - 唯一实现 id。
 * @param title - 展示名。
 * @param extensions - 认领的后缀。
 * @param loading - Phase 2 打算使用的内容交付方式。
 */
export function lazyDocumentPreview(
  id: string,
  title: string,
  extensions: readonly string[],
  loading: DocumentLoadMode = 'bytes',
): DocumentPreviewDefinition {
  return {
    id,
    extensions,
    priority: 'builtin',
    title: () => title,
    loading,
    status: 'lazy',
    reason: LAZY_REASON,
  };
}
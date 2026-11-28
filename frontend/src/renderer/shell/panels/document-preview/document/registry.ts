/**
 * 文档预览注册表：按后缀路由（精确、忽略大小写、最长后缀优先），
 * 没有命中时退回纯文本回退项，再不行就进入“不可预览”。
 */
import { t } from '../../../../services/i18n';
import type { DocumentPreviewDefinition, DocumentResolution } from './contract';
import { documentFileName, matchedSuffixLength, normalizeSuffix } from './suffix';
import { NO_VIEWER_REASON, UNVIEWABLE_BINARY_REASON, unviewableBinaryPath } from './unviewable';

/**
 * 按自动选择顺序列出命中的实现。
 * @param definitions - 按注册顺序排列的实现。
 * @param path - 解码后的文件名或路径。
 * @returns 先按优先级（extension 优先于 builtin），再按后缀长度降序，最后按注册顺序。
 */
export function matchingDocumentPreviews(
  definitions: readonly DocumentPreviewDefinition[],
  path: string,
): readonly DocumentPreviewDefinition[] {
  const name = documentFileName(path);
  return definitions
    .map((definition, order) => ({
      definition,
      order,
      rank: definition.priority === 'builtin' ? 0 : 1,
      length: matchedSuffixLength(name, definition.extensions),
    }))
    .filter((candidate) => candidate.length > 0)
    .sort((left, right) => right.rank - left.rank || right.length - left.length || left.order - right.order)
    .map((candidate) => candidate.definition);
}

/**
 * 文件名是否命中某个实现声明的二进制后缀。
 * @param definitions - 已注册实现。
 * @param path - 解码后的文件名或路径。
 */
export function binaryDocumentPath(definitions: readonly DocumentPreviewDefinition[], path: string): boolean {
  const name = documentFileName(path);
  return definitions.some((definition) => matchedSuffixLength(name, definition.binaryExtensions ?? []) > 0);
}

/**
 * 纯函数路由，供组件在订阅到的快照上求值。
 * @param definitions - 当前实现快照。
 * @param path - 解码后的文件名或路径。
 * @returns 命中的实现（可能带 fallback 标记），或不可预览原因。
 */
export function resolveDocumentPreview(
  definitions: readonly DocumentPreviewDefinition[],
  path: string,
): DocumentResolution {
  const matches = matchingDocumentPreviews(definitions, path);
  const matched = matches[0];
  if (matched !== undefined) return { kind: 'definition', definition: matched, fallback: false };
  if (unviewableBinaryPath(path)) return { kind: 'unviewable', reason: UNVIEWABLE_BINARY_REASON };
  const plain = definitions.find((definition) => definition.fallback === true);
  if (plain !== undefined) return { kind: 'definition', definition: plain, fallback: true };
  return { kind: 'unviewable', reason: NO_VIEWER_REASON };
}

/** 可观察的预览实现注册表。 */
export class DocumentPreviewRegistry {
  private readonly registered = new Map<string, DocumentPreviewDefinition>();
  private readonly listeners = new Set<() => void>();
  private snapshot: readonly DocumentPreviewDefinition[] = [];

  /** @returns 注册变化前保持同一引用的快照。 */
  readonly getSnapshot = (): readonly DocumentPreviewDefinition[] => this.snapshot;

  /**
   * 订阅注册变化。
   * @param listener - 变化观察者。
   * @returns 取消订阅函数。
   */
  readonly subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  /** @returns 指定 id 的注册项。 */
  get(id: string): DocumentPreviewDefinition | undefined {
    return this.registered.get(id);
  }

  /**
   * 注册一个实现。
   * @param definition - 唯一 id 与可用后缀；`binaryExtensions` 必须都在 `extensions` 中。
   * @returns 幂等的注销函数；重复 id、空后缀、越界的二进制后缀或缺少原因会抛错。
   */
  register(definition: DocumentPreviewDefinition): () => void {
    if (definition.id.trim().length === 0) {
      throw new Error(t("documentPreviews: 预览实现的 id 不能为空"));
    }
    if (this.registered.has(definition.id)) {
      throw new Error(t(`documentPreviews: 重复的预览实现 "${definition.id}"`));
    }
    const declared = new Set<string>();
    for (const extension of definition.extensions) {
      const normalized = normalizeSuffix(extension);
      if (normalized.length === 0) {
        throw new Error(t(`documentPreviews: "${definition.id}" 声明了空后缀`));
      }
      declared.add(normalized);
    }
    if (declared.size === 0 && definition.fallback !== true) {
      throw new Error(t(`documentPreviews: "${definition.id}" 需要至少一个文件后缀`));
    }
    for (const extension of definition.binaryExtensions ?? []) {
      if (!declared.has(normalizeSuffix(extension))) {
        throw new Error(
          t(`documentPreviews: "${definition.id}" 的二进制后缀 "${extension}" 不在 extensions 中`),
        );
      }
    }
    const status = definition.status ?? 'ready';
    if (status !== 'ready' && (definition.reason ?? '').trim().length === 0) {
      throw new Error(t(`documentPreviews: "${definition.id}" 是 ${status} 实现，必须给出原因`));
    }
    if (status === 'ready' && definition.renderer === undefined) {
      throw new Error(t(`documentPreviews: "${definition.id}" 缺少渲染组件`));
    }
    const registered: DocumentPreviewDefinition = {
      ...definition,
      extensions: definition.extensions.map(normalizeSuffix),
    };
    this.registered.set(definition.id, registered);
    this.publish();
    let active = true;
    return () => {
      if (!active) return;
      active = false;
      if (this.registered.get(definition.id) !== registered) return;
      this.registered.delete(definition.id);
      this.publish();
    };
  }

  /**
   * 在自动选择顺序下列出候选实现。
   * @param path - 解码后的文件名或路径；不触发任何文件系统访问。
   */
  candidates(path: string): readonly DocumentPreviewDefinition[] {
    return matchingDocumentPreviews(this.snapshot, path);
  }

  /**
   * 路由一个路径。
   * @param path - 解码后的文件名或路径。
   */
  resolve(path: string): DocumentResolution {
    return resolveDocumentPreview(this.snapshot, path);
  }

  private publish(): void {
    const next = [...this.registered.values()];
    this.snapshot = next;
    for (const listener of this.listeners) listener();
  }
}
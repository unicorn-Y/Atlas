/**
 * 文档预览的契约：内容由调用方（或渲染器自己的 loader）提供，渲染器只负责呈现。
 *
 * 这里刻意不引入任何宿主（DSH / Atlas 适配层）类型，注册表与各 Body 都能被
 * 单独测试，也能在 FilesPanel 之外复用。
 */
import type { ComponentType } from 'react';

/** 内容交付方式：普通文本，或完整字节。 */
export type DocumentLoadMode = 'text' | 'bytes';

/**
 * 注册项状态：
 * - `ready`：已实现，按 loading 方式取内容并渲染；
 * - `lazy`：占位注册，路由到“尚未接入”（PDF / Excel / Office 的 Phase 2 位）；
 * - `unviewable`：明确不渲染（HTML 的安全决策）。
 */
export type DocumentPreviewStatus = 'ready' | 'lazy' | 'unviewable';

/** 已加载的文档内容。字节数组只是临时 UI 输入，不进入任何持久化状态。 */
export type DocumentContent =
  | { readonly kind: 'text'; readonly text: string; readonly truncated?: boolean }
  | { readonly kind: 'bytes'; readonly data: Uint8Array };

/**
 * 一键引用到对话的引用描述。
 *
 * 只描述“引用的是什么”，不携带任何发送/存储行为；宿主（FilesPanel → App）
 * 决定如何放进输入框。预览器绝不自己发消息。
 */
export interface DocumentCitation {
  /** 被引用的文件路径（与预览打开时一致）。 */
  readonly path: string;
  /** 引用粒度。 */
  readonly kind: 'file' | 'text-selection' | 'text-lines' | 'pdf-page' | 'excel-sheet' | 'office-slide';
  /** 可选展示名；缺省由宿主从 path 推断。 */
  readonly label?: string;
  /** 1 起的 PDF 页号。 */
  readonly page?: number;
  /** PPTX element id within the 1-based slide at `page`. */
  readonly slideElementId?: string;
  /** PPTX 表格单元格（1 起行列，与 PowerPoint 的 R1C1 一致）。 */
  readonly tableCell?: { readonly row: number; readonly column: number };
  /** 文档锚点（`p:3` / `slide:2/shape:5` / `Sheet1!A1` / `page:4`）。 */
  readonly anchor?: string;
  /** Fingerprint of the selected content, used to detect citation drift. */
  readonly fingerprint?: string;
  /** 电子表格的工作表名。 */
  readonly sheet?: string;
  /** 0 起的行区间（闭区间）。 */
  readonly rows?: readonly [number, number];
  /** 0 起的列区间（闭区间）。 */
  readonly columns?: readonly [number, number];
  /** 1 起的源码行区间（闭区间）。 */
  readonly lines?: readonly [number, number];
  /** 选区文本（已裁剪）。 */
  readonly selection?: string;
}

/** 引用回调；宿主没提供时预览器不渲染引用按钮。 */
export type CiteToChat = (citation: DocumentCitation) => void;

/** 每个 Body 拿到的输入。 */
export interface DocumentBodyProps {
  /** 解码后的文件名或路径，只用于展示与语言推断。 */
  readonly path: string;
  /** 命中的注册项，Body 可读取 wrap / sourceLines 等偏好。 */
  readonly definition: DocumentPreviewDefinition;
  /** 已加载内容；调用 DocumentPreview 时保证存在。 */
  readonly content: DocumentContent;
  /** 1 起的源码行号，文本类渲染器会高亮它。 */
  readonly highlightLine?: number;
  /** 可选关闭回调；不传就不渲染关闭按钮。 */
  readonly onClose?: () => void;
  /** 一键引用到对话；不传就不渲染引用按钮。 */
  readonly onCiteToChat?: CiteToChat;
  /** 让旧格式（doc/ppt/pages）交给本机程序打开；不传就不渲染该按钮。 */
  readonly onOpenExternal?: (path: string) => void;
}

/** 一个预览实现的元数据；组件本身通过 key 由 DocumentPreview 选取。 */
export interface DocumentPreviewDefinition {
  /** 唯一实现名。 */
  readonly id: string;
  /** 不带前导点的后缀；复合后缀（`tar.gz`）可以参与最长匹配。 */
  readonly extensions: readonly string[];
  /**
   * `extensions` 中字节不是可读文本的后缀。命中它的文件不会退回纯文本预览。
   * 每一项都必须出现在 `extensions` 里，注册时会校验。
   */
  readonly binaryExtensions?: readonly string[];
  /** 外部实现优先于产品实现；默认按普通实现排序。 */
  readonly priority?: 'builtin' | 'extension';
  /** 展示名，在渲染工具栏时求值。 */
  readonly title: () => string;
  /** 内容交付方式。 */
  readonly loading: DocumentLoadMode;
  /** `ready` 状态必须提供；`lazy` / `unviewable` 可以没有。 */
  readonly renderer?: ComponentType<DocumentBodyProps>;
  /** 是否消费文档的换行偏好。 */
  readonly wrap?: boolean;
  /** 是否暴露源码行锚点（用于按行跳转）。 */
  readonly sourceLines?: boolean;
  /** 缺省为 `ready`。 */
  readonly status?: DocumentPreviewStatus;
  /** `lazy` / `unviewable` 的展示原因，必须非空。 */
  readonly reason?: string;
  /**
   * 纯文本回退项：允许 `extensions` 为空，只在前面的后缀都没有命中时使用。
   * 每个注册表最多一个。
   */
  readonly fallback?: boolean;
}

/** 路由结果。 */
export type DocumentResolution =
  | { readonly kind: 'definition'; readonly definition: DocumentPreviewDefinition; readonly fallback: boolean }
  | { readonly kind: 'unviewable'; readonly reason: string };

/** 对外 DocumentPreview 组件的输入。 */
export interface DocumentPreviewProps {
  /** 解码后的文件名或路径。 */
  readonly path: string;
  /** 已就绪内容；提供时不再调用 `load`。 */
  readonly content?: DocumentContent;
  /** 内容加载器；`load` 与 `content` 都不提供时显示“没有可读取的内容”。 */
  readonly load?: (signal: AbortSignal) => Promise<DocumentContent>;
  /** 可选关闭回调。 */
  readonly onClose?: () => void;
  /** 1 起的源码行号，文本类渲染器会高亮并滚动到它。 */
  readonly highlightLine?: number;
  /** 一键引用到对话；透传给命中的 Body。 */
  readonly onCiteToChat?: CiteToChat;
  /** 让旧格式交给本机程序打开；透传给命中的 Body。 */
  readonly onOpenExternal?: (path: string) => void;
  /** 额外根节点样式。 */
  readonly className?: string;
}

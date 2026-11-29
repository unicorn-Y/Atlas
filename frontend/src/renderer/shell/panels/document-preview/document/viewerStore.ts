/**
 * 文档查看器共享状态：Agent / 文件面板 / 预览器通过同一份“当前展示位置”协作。
 *
 * 这是一个纯渲染进程 store，不直接发请求。宿主（MCP 查看器工具、命令面板）
 * 调用 {@link documentViewerStore.show} 后派发 `atlas:document-show` 事件；
 * 各预览 Body 用 {@link useDocumentViewerAnchor} 订阅并滚动到锚点。用户点选
 * 元素后 {@link documentViewerStore.report} 派发 `atlas:document-report`，
 * 宿主可把位置回传给后端会话。
 */
import { useSyncExternalStore } from 'react';

/** 查看器状态；anchor 使用 `document/anchors.ts` 的语法。 */
export interface DocumentViewerState {
  readonly path?: string;
  readonly anchor?: string;
  readonly revision?: string;
  /** 可选文档会话 id；由后端 document service 分配。 */
  readonly documentId?: string;
  readonly updatedAt: number;
}

const EMPTY: DocumentViewerState = { updatedAt: 0 };

function normalized(path: string): string {
  return path.replaceAll('\\', '/').replace(/^\.\//, '');
}

/** 路径是否指向同一文档（允许一个是另一个的路径后缀）。 */
export function sameDocumentPath(left: string | undefined, right: string | undefined): boolean {
  if (left === undefined || right === undefined) return false;
  const a = normalized(left);
  const b = normalized(right);
  return a === b || a.endsWith(`/${b}`) || b.endsWith(`/${a}`);
}

type Listener = () => void;

class DocumentViewerStore {
  private state: DocumentViewerState = EMPTY;
  private readonly listeners = new Set<Listener>();

  getSnapshot = (): DocumentViewerState => this.state;

  subscribe = (listener: Listener): (() => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  /** 请求打开文档并定位到锚点。 */
  show(path: string, anchor?: string, revision?: string, documentId?: string): void {
    this.state = {
      path, ...(anchor === undefined ? {} : { anchor }),
      ...(revision === undefined ? {} : { revision }),
      ...(documentId === undefined ? {} : { documentId }),
      updatedAt: Date.now(),
    };
    this.emit();
    this.dispatch('atlas:document-show', { path, anchor, revision, documentId });
  }

  /** 预览器主动上报用户当前位置（不改变其他面板的打开文档）。 */
  report(path: string, anchor?: string, revision?: string): void {
    this.dispatch('atlas:document-report', { path, anchor, revision });
  }

  /** 关闭文档时清空定位，但不广播“打开”。 */
  clear(): void {
    this.state = EMPTY;
    this.emit();
  }

  private emit(): void {
    for (const listener of this.listeners) listener();
  }

  private dispatch(name: string, detail: Record<string, unknown>): void {
    if (typeof window === 'undefined' || typeof window.dispatchEvent !== 'function') return;
    window.dispatchEvent(new CustomEvent(name, { detail }));
  }
}

/** 全局查看器 store（单渲染进程一份）。 */
export const documentViewerStore = new DocumentViewerStore();

/**
 * 订阅当前文档的锚点。
 * @param path - 当前预览的文件路径。
 * @returns 与路径匹配的锚点；不匹配时 undefined。
 */
export function useDocumentViewerAnchor(path: string): string | undefined {
  const state = useSyncExternalStore(documentViewerStore.subscribe, documentViewerStore.getSnapshot, documentViewerStore.getSnapshot);
  return sameDocumentPath(state.path, path) ? state.anchor : undefined;
}

import { t } from '../../../services/i18n';
/**
 * DocumentPreview：按注册表路由后渲染对应 Body。
 *
 * 路由结论只有三种：命中某个实现（可能是纯文本回退）、不可预览（带原因），
 * 或内容还没准备好（加载中 / 加载失败 / 调用方没给内容）。
 */
import { Component, useEffect, useMemo, useState, useSyncExternalStore, type ReactNode } from 'react';
import { cn } from '../../../ui/cn';
import { ensureBuiltinDocumentPreviews } from './builtins';
import { documentPreviews } from './document/previews';
import { resolveDocumentPreview } from './document/registry';
import type { DocumentContent, DocumentPreviewDefinition, DocumentPreviewProps } from './document/contract';
import { LAZY_REASON, NO_VIEWER_REASON } from './document/unviewable';
import { UnviewableBody } from './components/UnviewableBody';

// 直接使用 DocumentPreview（不经过 index 桶文件）时也保证路由表已有内置实现。
ensureBuiltinDocumentPreviews();

/**
 * 订阅共享注册表。
 * @returns 当前实现快照；注册变化时重新渲染。
 */
export function useDocumentPreviewDefinitions(): readonly DocumentPreviewDefinition[] {
  return useSyncExternalStore(
    documentPreviews.subscribe,
    documentPreviews.getSnapshot,
    documentPreviews.getSnapshot,
  );
}

type ContentState =
  | { readonly state: 'ready'; readonly content: DocumentContent }
  | { readonly state: 'loading' }
  | { readonly state: 'failed'; readonly message: string }
  | { readonly state: 'absent' };

function useDocumentContent(
  content: DocumentContent | undefined,
  load: ((signal: AbortSignal) => Promise<DocumentContent>) | undefined,
  path: string,
): ContentState {
  const [state, setState] = useState<ContentState>(() =>
    content !== undefined ? { state: 'ready', content } : { state: 'absent' });
  useEffect(() => {
    if (content !== undefined) return;
    if (load === undefined) {
      setState({ state: 'absent' });
      return;
    }
    const controller = new AbortController();
    let active = true;
    setState({ state: 'loading' });
    void load(controller.signal).then(
      (result) => { if (active) setState({ state: 'ready', content: result }); },
      (error: unknown) => {
        if (active) setState({ state: 'failed', message: error instanceof Error ? error.message : String(error) });
      },
    );
    return () => { active = false; controller.abort(); };
  }, [content, load, path]);
  return content !== undefined ? { state: 'ready', content } : state;
}

interface BoundaryProps {
  readonly fallback: (message: string) => ReactNode;
  readonly children: ReactNode;
}

/** 渲染器抛错时不让整个面板崩掉，改为展示原因。 */
class PreviewErrorBoundary extends Component<BoundaryProps, { readonly failure: string }> {
  state = { failure: '' };

  static getDerivedStateFromError(error: unknown): { failure: string } {
    return { failure: error instanceof Error ? error.message : String(error) };
  }

  render(): ReactNode {
    return this.state.failure.length > 0 ? this.props.fallback(this.state.failure) : this.props.children;
  }
}

/**
 * 文档预览入口。
 * @param props - 路径、内容/加载器与可选关闭回调。
 * @returns 命中的预览 Body，或带明确原因的不可预览状态。
 */
export function DocumentPreview({ path, content, load, onClose, highlightLine, className, onCiteToChat, onOpenExternal }: DocumentPreviewProps): ReactNode {
  const definitions = useDocumentPreviewDefinitions();
  const resolution = useMemo(() => resolveDocumentPreview(definitions, path), [definitions, path]);
  const contentState = useDocumentContent(content, load, path);
  const [lineRanges, setLineRanges] = useState<readonly { start: number; end: number }[]>([]);
  useEffect(() => {
    const normalize = (value: string) => value.replace(/\\/g, '/').replace(/^\.\//, '');
    const onRanges = (event: Event) => {
      const detail = (event as CustomEvent<{ file?: string; ranges?: Array<{ start: number; end: number }> }>).detail;
      if (!detail?.file || normalize(detail.file) !== normalize(path) || !Array.isArray(detail.ranges)) return;
      const valid = detail.ranges.filter((range) => Number.isInteger(range.start) && Number.isInteger(range.end)
        && range.start > 0 && range.end >= range.start);
      setLineRanges(valid);
    };
    window.addEventListener('atlas:file-open-ranges', onRanges);
    return () => window.removeEventListener('atlas:file-open-ranges', onRanges);
  }, [path]);

  const unviewable = (reason: string, title?: string): ReactNode => (
    <UnviewableBody path={path} reason={reason} onClose={onClose} title={title} />
  );

  let body: ReactNode;
  if (resolution.kind === 'unviewable') {
    body = unviewable(resolution.reason);
  } else {
    const definition = resolution.definition;
    const status = definition.status ?? 'ready';
    if (status === 'lazy') {
      body = unviewable(definition.reason ?? LAZY_REASON);
    } else if (status === 'unviewable') {
      body = unviewable(definition.reason ?? NO_VIEWER_REASON);
    } else if (definition.renderer === undefined) {
      body = unviewable(NO_VIEWER_REASON);
    } else if (contentState.state === 'loading') {
      body = <p role="status" className="m-0 grid min-h-0 flex-1 place-items-center p-6 text-[12.5px] text-fg-3">{t(`正在读取文件…`)}</p>;
    } else if (contentState.state === 'failed') {
      body = <p role="alert" className="m-0 grid min-h-0 flex-1 place-items-center p-6 text-[12.5px] text-danger">{t(`读取文件失败：${contentState.message}`)}</p>;
    } else if (contentState.state === 'absent') {
      body = unviewable('没有可读取的内容。');
    } else {
      const Renderer = definition.renderer;
      const rendererProps = { path, definition, content: contentState.content, highlightLine: lineRanges[0]?.start ?? highlightLine,
        lineRanges, onClose, onCiteToChat, onOpenExternal };
      body = <PreviewErrorBoundary key={`${definition.id}:${path}`}
        fallback={(message) => unviewable(`预览渲染失败：${message}`, '渲染失败')}>
        <Renderer {...rendererProps} />
      </PreviewErrorBoundary>;
    }
  }

  return <div data-document-preview data-document-path={path}
    className={cn('flex min-h-0 flex-1 flex-col overflow-hidden', className)}>{body}</div>;
}

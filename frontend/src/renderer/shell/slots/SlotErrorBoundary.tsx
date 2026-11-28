import { t } from '../../services/i18n';
import { Component, Fragment, type ErrorInfo, type ReactNode } from 'react';
import { RotateCcw, TriangleAlert } from 'lucide-react';
import { cn } from '../../ui/cn';

export interface SlotErrorBoundaryProps {
  /** Human name of the seat, shown in the fallback. */
  slotName: string;
  /** Extension that owns the crashing entry, when known. */
  owner?: string;
  /** Called after the boundary resets; lets the host refetch or retry. */
  onReset?: () => void;
  /** Called with the caught error for diagnostics. */
  onError?: (error: Error, info: ErrorInfo) => void;
  compact?: boolean;
  className?: string;
  children: ReactNode;
}

interface SlotErrorBoundaryState {
  error: Error | null;
  resetKey: number;
  stack: string | null;
}

/**
 * Per-slot React error boundary.
 *
 * A plugin or Inspector panel that throws during render must not blank the
 * app. This boundary catches the error, logs it with the slot and owner, and
 * paints a recoverable card: "重载插槽" remounts the subtree (bumping a key),
 * "查看详情" exposes the stack for a bug report. It is intentionally separate
 * from the generic `components/ErrorBoundary` because it also carries slot
 * identity and reports resets to the host.
 */
export class SlotErrorBoundary extends Component<SlotErrorBoundaryProps, SlotErrorBoundaryState> {
  state: SlotErrorBoundaryState = { error: null, resetKey: 0, stack: null };

  static getDerivedStateFromError(error: Error): Partial<SlotErrorBoundaryState> {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    this.setState({ stack: info.componentStack ?? null });
    const { slotName, owner } = this.props;
    console.error(`[slot] ${slotName}${owner ? ` (owner: ${owner})` : ''} crashed:`, error, info.componentStack);
    try {
      this.props.onError?.(error, info);
    } catch (reportingError) {
      console.error('[slot] onError handler threw:', reportingError);
    }
  }

  reload = (): void => {
    this.setState((state) => ({ error: null, stack: null, resetKey: state.resetKey + 1 }));
    try {
      this.props.onReset?.();
    } catch (error) {
      console.error('[slot] onReset handler threw:', error);
    }
  };

  render(): ReactNode {
    const { error, resetKey, stack } = this.state;
    if (error) {
      return <SlotFailureCard
        slotName={this.props.slotName}
        owner={this.props.owner}
        error={error}
        stack={stack}
        compact={this.props.compact}
        className={this.props.className}
        onReload={this.reload}
      />;
    }
    return <Fragment key={resetKey}>{this.props.children}</Fragment>;
  }
}

function SlotFailureCard({
  slotName, owner, error, stack, compact, className, onReload,
}: {
  slotName: string;
  owner?: string;
  error: Error;
  stack: string | null;
  compact?: boolean;
  className?: string;
  onReload: () => void;
}) {
  return <div
    role="alert"
    data-slot-error={slotName}
    data-slot-owner={owner}
    className={cn(
      'grid gap-2 rounded-xl border border-warn/40 bg-warn-soft/40 text-fg',
      compact ? 'px-3 py-2.5' : 'px-4 py-3.5', className,
    )}
  >
    <div className="flex items-start gap-2.5">
      <TriangleAlert aria-hidden className={cn('mt-0.5 shrink-0 text-warn', compact ? 'size-4' : 'size-[18px]')} />
      <div className="min-w-0 flex-1">
        <p className="m-0 text-[13px] font-medium text-fg">{t(`插槽「${slotName}」加载失败`)}{owner ? <span className="font-normal text-fg-3"> · {owner}</span> : null}</p>
        <p className="m-0 mt-0.5 text-[11.5px] leading-[1.45] text-fg-3">{t(`这一块已隔离，其他面板与对话不受影响。可以重载插槽；若反复失败，展开详情复制错误给插件作者。`)}</p>
        <pre className="mt-1 mb-0 max-h-24 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] text-fg-2">{error.message || error.name}</pre>
      </div>
    </div>
    <div className="flex flex-wrap items-center gap-1.5">
      <button
        type="button"
        onClick={onReload}
        className="inline-flex h-7 items-center gap-1.5 rounded-lg bg-brand px-2.5 text-[12px] font-medium text-on-primary hover:brightness-[1.06] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand"
      >
        <RotateCcw aria-hidden className="size-3.5" />{t("重载插槽")}
      </button>
      {stack && <details className="min-w-0 basis-full">
        <summary className="cursor-pointer text-[11.5px] text-fg-3 hover:text-fg">{t(`查看详情`)}</summary>
        <pre className="mt-1 mb-0 max-h-40 overflow-auto whitespace-pre-wrap break-words font-mono text-[10.5px] leading-[1.45] text-fg-3">{stack}</pre>
      </details>}
    </div>
  </div>;
}

export default SlotErrorBoundary;
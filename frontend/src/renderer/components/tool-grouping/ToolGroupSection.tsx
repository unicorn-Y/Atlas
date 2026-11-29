import { t } from '../../services/i18n';
import { useState, type ReactNode } from 'react';
import { AlertTriangle, ChevronRight, LoaderCircle } from 'lucide-react';
import { cn } from '../../ui/cn';
import { toolGroupStatusLabel, type ToolGroup } from './toolGrouping';

export interface ToolGroupSectionProps {
  readonly group: ToolGroup;
  /** Renders one step using the host's existing StepLine/ToolExecutionCard. */
  readonly renderStep: (step: ToolGroup['steps'][number]) => ReactNode;
  /** Force the initial open state; defaults to open while running or failed. */
  readonly defaultOpen?: boolean;
}

/**
 * One collapsible tool section ("修改了 3 个文件", "运行了 2 条命令").
 * Purely presentational: the caller keeps rendering individual steps.
 */
export default function ToolGroupSection({ group, renderStep, defaultOpen }: ToolGroupSectionProps) {
  const [open, setOpen] = useState(defaultOpen ?? (group.running || group.failed > 0));
  const status = toolGroupStatusLabel(group);
  return <section data-tool-group={group.kind} data-tool-group-id={group.id} className="min-w-0 rounded-lg">
    <button
      type="button"
      aria-expanded={open}
      onClick={() => setOpen((value) => !value)}
      className={cn(
        'pressable flex min-h-7 w-full min-w-0 items-center gap-2 rounded-lg px-2 py-1 text-left text-[12.5px] hover:bg-hover',
        group.failed > 0 && 'text-danger',
      )}
    >
      <ChevronRight size={12} className={cn('shrink-0 text-fg-3 transition-transform', open && 'rotate-90')} aria-hidden="true" />
      {group.running
        ? <LoaderCircle size={13} className="spin shrink-0 text-brand" aria-hidden="true" />
        : group.failed > 0
          ? <AlertTriangle size={13} className="shrink-0" aria-hidden="true" />
          : null}
      <span className="min-w-0 flex-1 truncate font-medium">{t(group.label)}</span>
      <span className="shrink-0 text-[11px] text-fg-3">{t(`${group.steps.length} 步`)}</span>
      <span className={cn('shrink-0 text-[11px]', group.failed > 0 ? 'text-danger' : group.running ? 'text-brand' : 'text-fg-3')}>{t(status)}</span>
    </button>
    {open && <div className="grid gap-0.5">{group.steps.map((step) => <div key={step.id} data-tool-group-step={step.id}>{renderStep(step)}</div>)}</div>}
  </section>;
}

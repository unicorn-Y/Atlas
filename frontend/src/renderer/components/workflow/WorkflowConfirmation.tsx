import { ChevronDown, Workflow } from 'lucide-react';
import { t } from '../../services/i18n';

export interface WorkflowPreviewPhase {
  title: string;
  detail?: string | null;
  nodes?: string[];
}

export interface WorkflowPreviewSaved {
  name: string;
  scope: string;
  path?: string;
  args?: Record<string, unknown>;
}

export interface WorkflowPreviewPredecessor {
  run_id: string;
  status?: string;
  script_inherited?: boolean;
  will_stop?: boolean;
}

/** The bounded confirmation payload carried by an approval event. */
export interface WorkflowPreview {
  kind?: string;
  name: string;
  language?: string;
  phaseCount?: number;
  phases?: WorkflowPreviewPhase[];
  steps?: Array<{ id: string; title?: string; phase?: string | null }>;
  asks?: number;
  valid?: boolean;
  script?: string;
  scriptTruncated?: boolean;
  scriptPath?: string;
  saved?: WorkflowPreviewSaved | null;
  args?: Record<string, unknown>;
  maxConcurrency?: number | null;
  subagentModel?: string | null;
  predecessor?: WorkflowPreviewPredecessor | null;
}

export function isWorkflowPreview(value: unknown): value is WorkflowPreview {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const payload = value as Record<string, unknown>;
  return payload.kind === 'workflow' && typeof payload.name === 'string';
}

/**
 * The workflow block inside the permission card: name and phase count, the
 * phase timeline, the settings the run will use, the saved-source badge, and
 * the collapsed script. It is pure display; the approval card owns the four
 * answers (Allow / Always / Deny / Refine).
 */
export default function WorkflowConfirmation({ preview, amend = false }: {
  preview: WorkflowPreview;
  amend?: boolean;
}) {
  const phases = Array.isArray(preview.phases) ? preview.phases : [];
  const phaseCount = preview.phaseCount ?? phases.length;
  const saved = preview.saved;
  const predecessor = preview.predecessor;
  const scriptLines = (preview.script || '').split('\n');
  return <section data-testid="workflow-confirmation" aria-label={t('工作流确认')} className="grid gap-2.5">
    <header className="flex items-start gap-2">
      <span className="mt-0.5 grid size-7 shrink-0 place-items-center rounded-lg bg-brand-soft text-brand"><Workflow size={15} /></span>
      <div className="min-w-0 flex-1">
        <h3 className="m-0 text-[14px] font-semibold text-heading">
          {amend ? t('调整此工作流？') : t('运行此工作流？')} · {preview.name}
        </h3>
        <p className="m-0 mt-0.5 text-[11.5px] text-fg-3">
          {phaseCount ? t(`${phaseCount} 个阶段`) : t('未声明阶段')}
          {preview.language ? ` · ${preview.language === 'typescript' ? 'TypeScript' : 'Atlas DSL'}` : ''}
          {typeof preview.asks === 'number' && preview.asks > 0 ? ` · ${preview.asks} ${t('个子代理任务')}` : ''}
        </p>
      </div>
    </header>

    {predecessor && <p className="m-0 rounded-lg bg-sunken px-2.5 py-1.5 text-[11.5px] text-fg-2">
      {t('调整运行')} <code className="text-[10.5px]">{predecessor.run_id.slice(0, 16)}</code>
      {predecessor.script_inherited ? ` · ${t('脚本不变')}` : ''}
      {predecessor.will_stop ? ` · ${t('仍在运行，将被停止')}` : ''}
    </p>}

    <div className="grid gap-1 text-[11.5px] text-fg-2">
      {preview.subagentModel !== undefined && preview.subagentModel !== null && preview.subagentModel !== '' && <p className="m-0">{t('子代理运行在')} <code>{preview.subagentModel}</code></p>}
      {typeof preview.maxConcurrency === 'number' && <p className="m-0">{t('最多')} {preview.maxConcurrency} {t('个子代理同时运行')}</p>}
    </div>

    {saved && <div data-testid="workflow-saved-badge" className="rounded-lg border border-line bg-sunken px-2.5 py-2 text-[11.5px] text-fg-2">
      <b className="text-fg">{t('已保存的工作流')}</b> · {saved.scope === 'global' ? t('全局') : t('项目')} · {saved.name}
      {saved.path && <div className="mt-0.5 break-all font-mono text-[10px] text-fg-3">{saved.path}</div>}
    </div>}

    {phases.length > 0 && <div data-testid="workflow-phase-timeline">
      <p className="m-0 mb-1 text-[11px] font-medium text-fg-3">{t('阶段时间线')}</p>
      <ol className="m-0 flex list-none flex-wrap items-center gap-1 p-0">
        {phases.map((phase, index) => <li key={`${phase.title}-${index}`} className="flex items-center gap-1">
          {index > 0 && <span aria-hidden className="text-fg-3">→</span>}
          <span data-testid="workflow-phase-pill" className="inline-flex max-w-[16rem] items-center gap-1 rounded-full border border-line bg-card px-2 py-0.5 text-[11px] text-fg">
            <span className="grid size-4 place-items-center rounded-full bg-brand-soft text-[9px] font-semibold text-brand">{index + 1}</span>
            <span className="truncate" title={phase.title}>{phase.title}</span>
            {phase.nodes?.length ? <span className="text-fg-3">{phase.nodes.length}</span> : null}
          </span>
        </li>)}
      </ol>
    </div>}

    {preview.script ? <details data-testid="workflow-script" className="group rounded-lg border border-line bg-sunken/60">
      <summary className="flex cursor-pointer list-none items-center gap-1.5 px-2.5 py-1.5 text-[11.5px] font-medium text-fg-2">
        <ChevronDown size={12} className="transition-transform group-open:rotate-180" />
        {t('显示完整脚本')}
        {preview.scriptPath && <code className="ml-auto truncate text-[10px] font-normal text-fg-3">{preview.scriptPath}</code>}
      </summary>
      <div className="max-h-64 overflow-auto border-t border-line bg-code px-2.5 py-2">
        <pre className="m-0 whitespace-pre font-mono text-[11px] leading-5 text-fg-2">{scriptLines.map((line, index) => <span key={index} className="grid grid-cols-[2.5rem_minmax(0,1fr)]">
          <span aria-hidden className="select-none pr-2 text-right text-fg-3">{index + 1}</span>
          <span className="whitespace-pre-wrap break-words">{line || ' '}</span>
        </span>)}</pre>
        {preview.scriptTruncated && <p className="m-0 mt-1 text-[10.5px] text-warn">{t('脚本预览已截断，完整文件见上方路径。')}</p>}
      </div>
    </details> : null}
  </section>;
}
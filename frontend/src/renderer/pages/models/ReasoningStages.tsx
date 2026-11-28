import { localizeTable, t } from '../../services/i18n';
import type { ReasoningEffort, ReasoningStagesConfig } from '@atlas/backend-adapter';
import { cn } from '../../ui/cn';

interface ReasoningStagesProps {
  config: ReasoningStagesConfig;
  busy?: boolean;
  /** Called for every change; the parent decides when to persist. */
  onChange: (config: ReasoningStagesConfig) => void;
}

const EFFORTS: Array<[ReasoningEffort, string]> = localizeTable([['minimal', '最低'], ['low', '低'], ['medium', '中'], ['high', '高']]);

type Stage = Exclude<keyof ReasoningStagesConfig, 'enabled'>;
const STAGES: Array<[Stage, string, string]> = localizeTable([
  ['planning', '规划档', '首轮对话和计划模式下用：想清楚要做什么'],
  ['execution', '执行档', '正常干活时用：执行工具、写代码'],
  ['verification', '验收档', '完成前自检时用：核对结果有没有做对'],
]);

/** Split the thinking budget per run phase; off = one effort for everything (the old behaviour). */
export default function ReasoningStages({ config, busy, onChange }: ReasoningStagesProps) {
  return <div className="grid gap-3 text-[13px] text-fg-2">
    <div className="set-list">
      <div className="set-row">
        <div className="min-w-0">
          <div className="font-medium text-fg">{t(`开启分阶段思考量`)}</div>
          <small className="mt-0.5 block text-[12px] leading-[1.6] text-fg-3">{t(`关闭时和以前一样：整个任务共用一个推理档位。开启后，不同阶段可以给不同的思考量，省钱又稳。`)}</small>
        </div>
        <button type="button" role="switch" aria-checked={config.enabled} aria-label={t("开启分阶段思考量")} disabled={busy}
          className="switch" onClick={() => onChange({ ...config, enabled: !config.enabled })} />
      </div>
    </div>
    {config.enabled && <div className="grid gap-3 rounded-xl bg-sunken px-3.5 py-3 sm:grid-cols-3">
      {STAGES.map(([stage, label, hint]) => <div key={stage} className="grid min-w-0 content-start gap-1.5">
        <span className="text-[12.5px] font-medium text-fg-2">{label}</span>
        <div role="radiogroup" aria-label={t(`${label}思考量`)} className="inline-flex w-full gap-0.5 rounded-lg bg-surface p-[3px] shadow-[inset_0_0_0_1px_var(--line)]">
          {EFFORTS.map(([value, text]) => <button key={value} type="button" role="radio" aria-checked={config[stage] === value} disabled={busy}
            onClick={() => onChange({ ...config, [stage]: value })}
            className={cn('h-7 min-w-0 flex-1 rounded-md px-1 text-[12px]', config[stage] === value ? 'bg-raised text-fg shadow-sm' : 'text-fg-2 hover:text-fg')}>{text}</button>)}
        </div>
        <small className="text-[11.5px] leading-[1.55] text-fg-3">{hint}</small>
      </div>)}
    </div>}
  </div>;
}

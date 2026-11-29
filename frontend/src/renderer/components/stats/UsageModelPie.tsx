import { t } from '../../services/i18n';
import { modelTokenSlices, type ModelUsageRow } from './stats-usage';

/** Stable series colors shared by the usage pie, daily bars and legends. */
export const MODEL_COLORS = ['var(--brand)', 'var(--ok)', 'var(--warn)', 'var(--danger)', 'var(--fg-2)', 'var(--fg-3)'];

const formatTokens = (value: number) => value >= 1_000_000
  ? `${(value / 1_000_000).toFixed(1)}M`
  : value >= 1000 ? `${(value / 1000).toFixed(value >= 10_000 ? 0 : 1)}k` : String(value);

export interface UsageModelPieProps {
  /** Any row with input/output token counts; extra fields are ignored. */
  readonly rows: readonly ModelUsageRow[];
  /** Number of slices before the tail collapses into "其他模型". */
  readonly limit?: number;
  readonly title?: string;
  readonly className?: string;
}

/**
 * Token share per model as a donut plus a readable legend. Pure props-in; no
 * fetching so both the usage page and Inspector can reuse it.
 */
export default function UsageModelPie({ rows, limit = 5, title, className }: UsageModelPieProps) {
  const slices = modelTokenSlices(rows, limit);
  if (!slices.length) return null;
  const radius = 48;
  const circumference = 2 * Math.PI * radius;
  let offset = 0;
  return <figure data-usage-model-pie className={className ? `m-0 ${className}` : 'm-0 rounded-2xl card-surface px-4 pt-3 pb-4'}>
    <figcaption className="mb-3 text-[12px] text-fg-3">{title ?? t("模型 Token 占比（输入 + 输出）")}</figcaption>
    <div className="flex flex-wrap items-center gap-6">
      <svg viewBox="0 0 120 120" className="size-32 shrink-0" role="img" aria-label={t("模型 Token 占比")}>
        <circle cx="60" cy="60" r={radius} fill="none" stroke="var(--sunken)" strokeWidth="16" />
        {slices.map((slice, index) => {
          const dash = slice.share * circumference;
          const segment = <circle key={slice.key} data-usage-pie-slice={slice.key} cx="60" cy="60" r={radius} fill="none"
            stroke={MODEL_COLORS[index % MODEL_COLORS.length]} strokeWidth="16"
            strokeDasharray={`${dash} ${circumference - dash}`} strokeDashoffset={-offset}
            transform="rotate(-90 60 60)" />;
          offset += dash;
          return segment;
        })}
      </svg>
      <ul aria-label={t("模型占比图例")} className="m-0 grid min-w-40 flex-1 list-none gap-1.5 p-0 text-[12px]">
        {slices.map((slice, index) => <li key={slice.key} data-usage-pie-legend={slice.key} className="flex items-center gap-2">
          <span className="size-2.5 shrink-0 rounded-full" style={{ background: MODEL_COLORS[index % MODEL_COLORS.length] }} />
          <span className="min-w-0 flex-1 truncate text-fg" title={slice.key}>{slice.key.replace(/^[a-z]+\//, '')}</span>
          <span className="shrink-0 tabular-nums text-fg-3">{formatTokens(slice.tokens)} · {Math.round(slice.share * 100)}%</span>
        </li>)}
      </ul>
    </div>
  </figure>;
}

import { t } from '../services/i18n';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { CalendarDays, CircleAlert, LoaderCircle } from 'lucide-react';
import { api } from '../services/api';
import { Button } from '../ui/Button';
import { PageState } from '../ui/PageState';
import { cn } from '../ui/cn';

interface ThinkbackMonth {
  month: number; label: string; future: boolean; has_records: boolean; outside_coverage: boolean;
  recorded_days: number; runs: number; input_tokens: number; output_tokens: number;
  est_cost: number | null; known_cost: number; unpriced_records: number;
}
interface ThinkbackReport {
  year: number; start_date: string; end_date: string; coverage_start: string | null; coverage_end: string | null;
  recorded_days: number; conversation_count: number; busiest_month: number | null; top_model: string | null;
  months: ThinkbackMonth[]; data_status: 'available' | 'empty';
  usage: { runs?: number; input_tokens?: number; output_tokens?: number; cached_input_tokens?: number; cache_hit_rate?: number | null; est_cost?: number | null; known_cost?: number; unpriced_records?: number };
}

const number = (value: number | undefined) => (value ?? 0).toLocaleString();
const token = (value: number | undefined) => (value ?? 0) >= 1_000_000 ? `${((value ?? 0) / 1_000_000).toFixed(1)}M` : (value ?? 0) >= 1000 ? `${((value ?? 0) / 1000).toFixed(1)}k` : number(value);
const money = (value: number | null | undefined) => value === null || value === undefined ? '未知' : `≈ $${value.toFixed(2)} USD`;
const panel = 'rounded-2xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]';
const friendlyError = (text: string) => /failed to fetch/i.test(text)
  ? '后端暂时没有回应，确认 Atlas 后端已启动后再试一次。'
  : text;

export default function ThinkbackPage({ apiBaseUrl }: { apiBaseUrl: string }) {
  const currentYear = new Date().getFullYear();
  const [year, setYear] = useState(currentYear);
  const [report, setReport] = useState<ThinkbackReport | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [activeIndex, setActiveIndex] = useState(0);
  const [playing, setPlaying] = useState(false);
  const requestId = useRef(0);

  const load = useCallback(async () => {
    const id = ++requestId.current;
    setLoading(true); setError(''); setReport(null); setActiveIndex(0); setPlaying(false);
    try {
      const value = await api<ThinkbackReport>(apiBaseUrl, `/api/u4/thinkback?year=${year}`);
      if (id !== requestId.current) return;
      setReport(value);
      const fromEnd = [...value.months].reverse().findIndex((month) => month.has_records);
      setActiveIndex(fromEnd < 0 ? 0 : 11 - fromEnd);
    } catch (cause: unknown) {
      if (id === requestId.current) setError(friendlyError(cause instanceof Error ? cause.message : String(cause)));
    } finally { if (id === requestId.current) setLoading(false); }
  }, [apiBaseUrl, year]);

  useEffect(() => { void load(); return () => { requestId.current += 1; }; }, [load]);

  useEffect(() => {
    if (!playing || report?.data_status !== 'available') return;
    const timer = window.setInterval(() => setActiveIndex((index) => (index + 1) % 12), 1100);
    return () => window.clearInterval(timer);
  }, [playing, report?.data_status]);

  const months = report?.months ?? [];
  const activeMonth = months[activeIndex];
  const maxRuns = useMemo(() => Math.max(...months.map((month) => month.runs), 1), [months]);
  const usage = report?.usage;
  const setIndex = (index: number) => { setPlaying(false); setActiveIndex(Math.max(0, Math.min(11, index))); };
  const monthStatus = (month: ThinkbackMonth) => month.future ? '尚未到来' : month.has_records ? `${number(month.runs)} 轮 · ${number(month.recorded_days)} 个有记录日` : month.outside_coverage ? '超出账本覆盖范围' : '账本没有记录';

  return <div className="screen page"><div className="page-inner">
    <header className="page-head">
      <div className="min-w-0 flex-1"><h1>{t(`年度使用回顾`)}</h1><p>{t(`根据本机 Atlas 用量账本回看全年活动；缺失数据会明确标出，不补造趋势。`)}</p></div>
      <div className="btns shrink-0"><label className="flex items-center gap-2 text-[12px] text-fg-2">{t("年份")}<select aria-label={t("回顾年份")} value={year} onChange={(event) => setYear(Number(event.target.value))} className="h-9 rounded-lg bg-sunken px-2.5 text-[13px] tabular-nums text-fg shadow-[inset_0_0_0_1px_var(--line)] outline-none focus:shadow-[inset_0_0_0_1px_var(--brand)]">{Array.from({ length: currentYear - 1999 }, (_, index) => currentYear - index).map((item) => <option key={item} value={item}>{item}</option>)}</select></label></div>
    </header>

    {loading && <PageState icon={LoaderCircle} tone="loading" title={"正在读取 " + year + " 年用量记录"} />}
    {error && <PageState icon={CircleAlert} tone="error" title={t("年度回顾暂时读不到")}
      action={<Button size="sm" variant="secondary" onClick={() => void load()}>{t(`重试`)}</Button>}>{error}</PageState>}
    {report?.data_status === 'empty' && <PageState icon={CalendarDays} title={t(`${year} 年没有用量记录`)}>{t(`可以切换年份查看已有记录。`)}</PageState>}
    {report?.data_status === 'available' && <>
      <p className="mb-4 mt-0 rounded-xl bg-sunken px-3 py-2 text-[11.5px] leading-[1.65] tabular-nums text-fg-3">{t(`查询区间：${report.start_date} 至 ${report.end_date}（UTC）。账本首末记录：${report.coverage_start && report.coverage_end ? `${report.coverage_start} 至 ${report.coverage_end}` : '无记录'}；有记录日：${number(report.recorded_days)} 天。此范围描述账本现有数据覆盖，区间以外及空白月份不代表没有发生使用。`)}</p>
      <div className="page-stat-grid mb-5">
        <Metric label={t("模型调用")} value={number(usage?.runs)} />
        <Metric label={t("对话数")} value={number(report.conversation_count)} />
        <Metric label={t("输入 Token")} value={token(usage?.input_tokens)} />
        <Metric label={t("输出 Token")} value={token(usage?.output_tokens)} />
        <Metric label={t("估算费用")} value={money(usage?.est_cost)} detail={usage?.unpriced_records ? `${number(usage.unpriced_records)} 条记录缺价格` : undefined} />
        <Metric label={t("常用模型")} value={report.top_model || '未知'} />
      </div>
      {usage?.est_cost === null && usage.unpriced_records ? <p className="mb-4 mt-0 text-[11.5px] tabular-nums text-fg-3">{t(`显示已知价格部分 ≈ $${Number(usage.known_cost ?? 0).toFixed(4)} USD；其余 ${number(usage.unpriced_records)} 条调用没有可用价格，因此全年总费用未知。`)}</p> : null}

      <section aria-label={t("年度时间线")} className={cn(panel, 'p-4')}>
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <h2 className="m-0 min-w-0 flex-1 text-[14px] font-semibold text-heading">{t(`${year} 月度时间线`)}</h2>
          <Button type="button" size="sm" variant="secondary" aria-label={t("上一个月")} disabled={activeIndex === 0} onClick={() => setIndex(activeIndex - 1)}>{t(`上一月`)}</Button>
          <Button type="button" size="sm" variant="primary" aria-label={playing ? '暂停回顾播放' : '播放年度回顾'} onClick={() => setPlaying((value) => !value)}>{playing ? t("暂停") : t("播放回顾")}</Button>
          <Button type="button" size="sm" variant="secondary" aria-label={t("下一个月")} disabled={activeIndex === 11} onClick={() => setIndex(activeIndex + 1)}>{t(`下一月`)}</Button>
        </div>
        <div role="group" aria-label={t("选择回顾月份")} className="page-month-grid">
          {months.map((month, index) => <button key={month.month} type="button" aria-pressed={activeIndex === index} aria-label={t(`${year} 年 ${month.label}：${monthStatus(month)}`)} onClick={() => setIndex(index)}
            className={cn('flex min-h-20 flex-col justify-end rounded-lg px-1.5 pb-2 pt-1 text-center ring-1', activeIndex === index ? 'bg-raised text-heading shadow-sm ring-brand' : 'text-fg-3 ring-line hover:bg-hover')}>
            <span className="mb-1 text-[10.5px] tabular-nums">{month.label.replace(' 月', '')}</span>
            <span className="mx-auto mb-1 w-2/3 rounded-t bg-brand/70" style={{ height: month.has_records ? `${Math.max(4, (month.runs / maxRuns) * 40)}px` : '2px', opacity: month.has_records ? 1 : 0.2 }} />
            <span className="truncate text-[9px] tabular-nums">{month.future ? '—' : month.has_records ? t(`${month.runs} 轮`) : t("无记录")}</span>
          </button>)}
        </div>
        <label className="sr-only" htmlFor="thinkback-month">{t(`选择月份`)}</label><input id="thinkback-month" aria-label={t("时间线月份")} type="range" min={0} max={11} value={activeIndex} onChange={(event) => setIndex(Number(event.target.value))} className="mt-4 w-full accent-[var(--brand)]" />
        {activeMonth && <article aria-live={playing ? 'polite' : 'off'} className="mt-3 rounded-xl bg-sunken p-4">
          <h3 className="m-0 text-[14px] font-semibold text-heading">{t(`${year} 年 ${activeMonth.label}`)}</h3>
          <p className="mb-0 mt-1 text-[12px] tabular-nums text-fg-3">{monthStatus(activeMonth)}{report.busiest_month === activeMonth.month ? t(" · 全年最活跃月份") : ''}</p>
          {activeMonth.has_records && <div className="mt-3 grid grid-cols-2 gap-2 text-[12px] tabular-nums text-fg-2 sm:grid-cols-4"><span>{t(`输入：${token(activeMonth.input_tokens)} tokens`)}</span><span>{t(`输出：${token(activeMonth.output_tokens)} tokens`)}</span><span>{t(`估算费用：${money(activeMonth.est_cost)}`)}</span><span>{t(`有记录日：${number(activeMonth.recorded_days)} 天`)}</span></div>}
          {activeMonth.unpriced_records > 0 && <p className="mb-0 mt-2 text-[11px] tabular-nums text-fg-3">{t(`${number(activeMonth.unpriced_records)} 条记录缺价格；已知部分约 $${activeMonth.known_cost.toFixed(4)} USD。`)}</p>}
        </article>}
      </section>
      <p className="mb-0 mt-4 text-[11px] leading-relaxed text-fg-3">{t(`费用按调用时可用的本地模型价格估算；缓存、Token 和费用只覆盖有本机账本记录的调用。删除的对话或账本尚未建立的历史活动不会被推测补全。`)}</p>
    </>}
  </div></div>;
}

function Metric({ label, value, detail }: { label: string; value: string; detail?: string }) {
  return <div className={cn(panel, 'min-w-0 px-3 py-3')}>
    <div className="text-[11px] text-fg-3">{label}</div>
    <div className="mt-1 truncate text-[17px] font-semibold tabular-nums text-heading" title={value}>{value}</div>
    {detail && <div className="mt-1 truncate text-[10px] tabular-nums text-fg-3" title={detail}>{detail}</div>}
  </div>;
}
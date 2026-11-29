import { localizeTable, t } from '../../../../services/i18n';
/**
 * 电子表格阅读器：多 Sheet、只读表格、按行分页与大文件进度/取消。
 *
 * 不引入 FortuneSheet 这类完整编辑器，只把解析后的显示矩阵画成可横向滚动
 * 的表格；数字/日期保留原始格式文本，公式只显示缓存结果并给出角标。
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { ChevronLeft, ChevronRight, CircleStop, RotateCcw } from 'lucide-react';
import { cn } from '../../../../ui/cn';
import type { DocumentBodyProps } from '../document/contract';
import { UnviewableBody } from '../components/UnviewableBody';
import { CitationButton } from '../components/CitationButton';
import { LoadingIndicator } from '../components/LoadingIndicator';
import { ProgressBar } from '../components/ProgressBar';
import { convertExcel, excelFormat, type ExcelFormat } from './convert';
import { ExcelPreviewError } from './error';
import {
  DEFAULT_EXCEL_LIMITS, columnLetter, rowWindow, type ExcelCell, type ExcelParseProgress, type ExcelPreview, type ExcelSheet,
} from './model';

/** 表格最多显示多少列；更多列解析时已裁剪，这里再限制 DOM 数量。 */
export const MAX_DISPLAY_COLUMNS = 128;

/** 工作表 tab 的键盘导航：方向键循环，Home/End 跳到首尾。 */
export function nextSheetIndex(current: number, key: string, count: number): number | undefined {
  if (count <= 0) return undefined;
  const last = count - 1;
  if (key === 'ArrowRight') return current >= last ? 0 : current + 1;
  if (key === 'ArrowLeft') return current <= 0 ? last : current - 1;
  if (key === 'Home') return 0;
  if (key === 'End') return last;
  return undefined;
}

type State =
  | { readonly kind: 'parsing'; readonly progress?: ExcelParseProgress }
  | { readonly kind: 'failed'; readonly message: string }
  | { readonly kind: 'ready'; readonly preview: ExcelPreview };

const ERROR_TEXT: Record<ExcelPreviewError['code'], string> = localizeTable({
  tooLarge: '文件超过预览大小上限；可以用外部程序打开。',
  timeout: '解析超时；文件可能过于复杂。',
  encoding: '文件编码无法识别。',
  cancelled: '已取消解析。',
  invalid: '无法解析这个工作簿；它可能已损坏或格式不受支持。',
});

/**
 * 表格预览主体。
 * @param props - 文件字节、引用回调与可选上限。
 * @returns 只读表格或明确的失败状态。
 */
export function ExcelBody({ path, content, onCiteToChat }: DocumentBodyProps): ReactNode {
  const [format, setFormat] = useState<ExcelFormat | undefined>(() => {
    try { return excelFormat(path); } catch { return undefined; }
  });
  const data = content.kind === 'bytes' ? content.data : undefined;
  const [state, setState] = useState<State>();
  const [attempt, setAttempt] = useState(0);
  const [sheetIndex, setSheetIndex] = useState(0);
  const [pageIndex, setPageIndex] = useState(0);
  const controller = useRef<AbortController | null>(null);

  useEffect(() => {
    setFormat((() => { try { return excelFormat(path); } catch { return undefined; } })());
  }, [path]);

  useEffect(() => {
    if (data === undefined || format === undefined) return;
    controller.current?.abort();
    const lifetime = new AbortController();
    controller.current = lifetime;
    setState({ kind: 'parsing' });
    setSheetIndex(0);
    setPageIndex(0);
    void convertExcel(data, format, DEFAULT_EXCEL_LIMITS, {
      signal: lifetime.signal,
      onProgress: (progress) => {
        if (!lifetime.signal.aborted) setState((current) => current?.kind === 'parsing' ? { kind: 'parsing', progress } : current);
      },
    }).then(
      (preview) => {
        if (controller.current !== lifetime || lifetime.signal.aborted) return;
        setState({ kind: 'ready', preview });
        const firstVisible = preview.sheets.findIndex((sheet) => !sheet.hidden);
        setSheetIndex(firstVisible < 0 ? 0 : firstVisible);
      },
      (error: unknown) => {
        if (controller.current !== lifetime) return;
        if (lifetime.signal.aborted || (error instanceof ExcelPreviewError && error.code === 'cancelled')) {
          setState({ kind: 'failed', message: ERROR_TEXT.cancelled });
          return;
        }
        const message = error instanceof ExcelPreviewError ? ERROR_TEXT[error.code]
          : error instanceof Error ? error.message : String(error);
        setState({ kind: 'failed', message });
      },
    );
    return () => {
      if (controller.current === lifetime) controller.current = null;
      lifetime.abort();
    };
  }, [attempt, data, format]);

  const cancel = useCallback((): void => { controller.current?.abort(); }, []);

  const sheet: ExcelSheet | undefined = state?.kind === 'ready' ? state.preview.sheets[Math.min(sheetIndex, state.preview.sheets.length - 1)] : undefined;
  const window = useMemo(() => rowWindow(sheet?.rowCount ?? 0, pageIndex, DEFAULT_EXCEL_LIMITS.rowsPerPage), [pageIndex, sheet?.rowCount]);
  const columns = Math.min(MAX_DISPLAY_COLUMNS, Math.max(1, sheet?.columnCount ?? 1));

  if (data === undefined) {
    return <UnviewableBody path={path} reason={t("表格预览需要原始字节，而不是文本内容。")} title={t("表格")} />;
  }
  if (format === undefined) {
    return <UnviewableBody path={path} reason={t("这个后缀不在表格预览的支持范围内。")} title={t("表格")} />;
  }

  const cite = (): void => {
    if (onCiteToChat === undefined || sheet === undefined) return;
    onCiteToChat({
      kind: 'excel-sheet',
      path,
      sheet: sheet.name,
      rows: window.end > window.start ? [window.start, window.end - 1] : [0, 0],
      columns: [0, Math.max(0, columns - 1)],
    });
  };

  return <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-excel-preview>
    <div className="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-line px-2.5 py-1.5 text-[11.5px] text-fg-3">
      <span className="min-w-0 flex-1 truncate font-mono" title={path}>{path}</span>
      {sheet !== undefined && <span className="shrink-0 tabular-nums">{t(`${sheet.rowCount.toLocaleString()} 行 × ${sheet.columnCount.toLocaleString()} 列`)}</span>}
      <CitationButton onClick={onCiteToChat === undefined || sheet === undefined ? undefined : cite}
        title={sheet === undefined ? undefined : `引用工作表「${sheet.name}」到对话`} />
    </div>
    {state?.kind === 'parsing' && <ProgressBar value={progressRatio(state.progress)} label={progressLabel(state.progress)}
      action={<button type="button" onClick={cancel} className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-fg-3 hover:bg-hover hover:text-fg">
        <CircleStop size={11} />{t("取消解析")}</button>} />}
    {state?.kind === 'parsing' && <LoadingIndicator label={t("正在解析表格…")} detail={state.progress?.sheet === undefined ? undefined : `工作表 ${state.progress.sheet}`} />}
    {state?.kind === 'failed' && <div role="alert" className="grid min-h-0 flex-1 place-items-center p-6">
      <div className="flex max-w-md flex-col items-center gap-2 text-center text-[12.5px]">
        <p className="m-0 font-medium text-fg">{t(`无法预览表格`)}</p>
        <p className="m-0 break-words text-danger">{state.message}</p>
        <button type="button" onClick={() => { setState({ kind: 'parsing' }); setAttempt((value) => value + 1); }}
          className="mt-1 inline-flex items-center gap-1 rounded-md border border-line px-2.5 py-1 text-[12px] hover:bg-hover">
          <RotateCcw size={12} />{t("重试")}
        </button>
      </div>
    </div>}
    {state?.kind === 'ready' && sheet !== undefined && <>
      {state.preview.sheets.length > 1 && <div className="flex shrink-0 gap-1 overflow-x-auto border-b border-line px-2 py-1" role="tablist" aria-label={t("工作表")}>
        {state.preview.sheets.map((item, index) => {
          const select = (next: number): void => {
            setSheetIndex(next);
            setPageIndex(0);
          };
          return <button key={`${index}:${item.name}`} role="tab" aria-selected={index === sheetIndex}
            tabIndex={index === sheetIndex ? 0 : -1}
            onClick={() => select(index)}
            onKeyDown={(event) => {
              const next = nextSheetIndex(index, event.key, state.preview.sheets.length);
              if (next === undefined) return;
              event.preventDefault();
              select(next);
              const tabs = event.currentTarget.parentElement?.querySelectorAll<HTMLElement>('[role="tab"]');
              tabs?.[next]?.focus();
            }}
            className={cn('shrink-0 rounded-md px-2 py-1 text-[11.5px]', index === sheetIndex ? 'bg-overlay text-fg shadow-sm' : 'text-fg-3 hover:bg-hover hover:text-fg')}>
            {item.name}{item.hidden ? t("（隐藏）") : ''}
          </button>;
        })}
      </div>}
      <ExcelNotices preview={state.preview} sheet={sheet} />
      <div className="min-h-0 flex-1 overflow-auto" data-excel-scroll>
        <table className="border-collapse text-[11.5px] tabular-nums" aria-label={t(`工作表 ${sheet.name}`)} data-excel-table>
          <thead className="sticky top-0 z-[2]">
            <tr>
              <th className="sticky left-0 z-[3] w-10 min-w-10 border border-line bg-sunken px-1 py-0.5 text-right font-normal text-fg-3">#</th>
              {Array.from({ length: columns }, (_, index) => <th key={index}
                className="min-w-16 border border-line bg-sunken px-1.5 py-0.5 text-left font-normal text-fg-3">{columnLetter(index)}</th>)}
            </tr>
          </thead>
          <tbody>
            {sheet.rows.slice(window.start, window.end).map((row, offset) => {
              const number = window.start + offset;
              return <tr key={number} className={cn(number % 2 === 0 && 'bg-sunken/40')}>
                <th scope="row" className="sticky left-0 z-[1] border border-line bg-sunken/80 px-1 py-0.5 text-right font-normal text-fg-3">{number + 1}</th>
                {Array.from({ length: columns }, (_, column) => <ExcelCellView key={column} cell={row[column]} />)}
              </tr>;
            })}
            {sheet.rows.length === 0 && <tr><td colSpan={columns + 1} className="border border-line px-3 py-6 text-center text-fg-3">{t(`这个工作表是空的。`)}</td></tr>}
          </tbody>
        </table>
      </div>
      <div className="flex shrink-0 items-center gap-1.5 border-t border-line bg-sunken px-2 py-1 text-[10.5px] text-fg-3">
        <span className="min-w-0 flex-1 truncate">{t(`第 ${window.start + 1}–${Math.max(window.start + 1, window.end)} 行，共 ${sheet.rowCount.toLocaleString()} 行`)}</span>
        <button type="button" aria-label={t("上一段行")} title={t("上一段行")} disabled={window.page <= 0}
          onClick={() => setPageIndex(window.page - 1)} className="grid size-6 place-items-center rounded hover:bg-hover disabled:opacity-40"><ChevronLeft size={12} /></button>
        <span className="tabular-nums">{window.page + 1} / {window.pageCount}</span>
        <button type="button" aria-label={t("下一段行")} title={t("下一段行")} disabled={window.page >= window.pageCount - 1}
          onClick={() => setPageIndex(window.page + 1)} className="grid size-6 place-items-center rounded hover:bg-hover disabled:opacity-40"><ChevronRight size={12} /></button>
      </div>
    </>}
  </div>;
}

function progressRatio(progress: ExcelParseProgress | undefined): number {
  if (progress === undefined) return 0;
  if (progress.phase === 'decode') return 0.05;
  if (progress.totalRows <= 0) return 0.5;
  return Math.min(1, progress.rows / progress.totalRows);
}

function progressLabel(progress: ExcelParseProgress | undefined): string {
  if (progress === undefined) return t("准备解析…");
  if (progress.phase === 'decode') return t("正在解码文本…");
  const sheet = progress.sheet === undefined ? '' : `「${progress.sheet}」`;
  return progress.totalRows > 0
    ? `解析${sheet} ${progress.rows.toLocaleString()} / ~${progress.totalRows.toLocaleString()} 行`
    : `解析${sheet} ${progress.rows.toLocaleString()} 行`;
}

function ExcelNotices({ preview, sheet }: { readonly preview: ExcelPreview; readonly sheet: ExcelSheet }): ReactNode {
  const notes: string[] = [];
  if (preview.formulaCount > 0) notes.push(`${preview.formulaCount.toLocaleString()} 个公式按缓存结果显示，未重新计算`);
  if (preview.missingFormulaResults > 0) notes.push(`${preview.missingFormulaResults.toLocaleString()} 个公式没有缓存结果，显示为空`);
  if (preview.dateCount > 0) notes.push(`${preview.dateCount.toLocaleString()} 个日期按原格式显示`);
  if (sheet.mergedCells > 0) notes.push(`${sheet.mergedCells.toLocaleString()} 个合并单元格按左上角值显示`);
  if (sheet.truncatedRows > 0) notes.push(`已裁剪 ${sheet.truncatedRows.toLocaleString()} 行（超过预览上限）`);
  if (sheet.truncatedColumns > 0) notes.push(`已裁剪 ${sheet.truncatedColumns.toLocaleString()} 列`);
  if (sheet.columnCount > MAX_DISPLAY_COLUMNS) notes.push(`表格只显示前 ${MAX_DISPLAY_COLUMNS} 列`);
  if (notes.length === 0) return null;
  return <p role="note" data-excel-notices className="m-0 shrink-0 border-b border-line bg-warn-soft px-2.5 py-1 text-[10.5px] leading-relaxed text-fg-2">{notes.join('；')}</p>;
}

function ExcelCellView({ cell }: { readonly cell: ExcelCell | undefined }): ReactNode {
  const value = cell ?? { text: '', kind: 'empty' as const, formula: false };
  return <td title={value.raw ?? (value.text.length > 0 ? value.text : undefined)}
    className={cn('max-w-80 min-w-16 overflow-hidden text-ellipsis whitespace-pre border border-line px-1.5 py-0.5',
      value.kind === 'number' && 'text-right',
      value.kind === 'date' && 'text-right text-brand',
      value.kind === 'error' && 'text-danger',
      value.kind === 'empty' && 'text-fg-3')}>
    {value.formula && <span aria-hidden className="mr-0.5 text-[9px] text-warn" title={t("公式（按缓存结果显示）")}>ƒ</span>}
    {value.text.length === 0 ? '\u00a0' : value.text}
  </td>;
}
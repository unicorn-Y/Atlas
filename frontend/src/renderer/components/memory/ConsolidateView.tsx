import { t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { Check, LoaderCircle, RefreshCw, Sparkles } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { EmptyState } from './common';

/**
 * 语义候选 —— the review surface for consolidation.
 *
 * Consolidation reads recent episodes and diary entries and proposes semantic
 * statements, each backed by a verbatim quote from something the user actually
 * said. Nothing is written to the memory library until the user applies it here.
 *
 * Two deliberate behaviours, both matching the backend:
 *  - 提出 (propose) needs a model and only rewrites 语义候选.md; it never touches
 *    memory. It is the expensive, optional step.
 *  - 采纳 (apply) needs no model and is what actually writes: it appends entries,
 *    lowers the importance of what they replace, and records the supersession.
 *    It never deletes anything, so applying is safe to try.
 */

type Source = { id: string; path: string; date: string; at: string; who: string; quote: string };
type Candidate = {
  id: string;
  key: string;
  text: string;
  value: string;
  quote: string;
  importance: number;
  reason: string;
  evidence: string;
  kind: 'single' | 'recurring';
  sources: Source[];
};

type Pending = {
  exists: boolean;
  path: string;
  pending: Candidate[];
  pending_count: number;
  applied_count: number;
  skipped_count: number;
};

type Props = {
  apiBaseUrl: string;
  connected: boolean;
  onToast: (text: string) => void;
};

export default function ConsolidateView({ apiBaseUrl, connected, onToast }: Props) {
  const [data, setData] = useState<Pending | null>(null);
  const [busy, setBusy] = useState<'load' | 'propose' | 'apply' | null>(null);
  const [error, setError] = useState('');
  const [expanded, setExpanded] = useState<string | null>(null);

  const load = useCallback(async () => {
    setBusy('load');
    setError('');
    try {
      setData(await api<Pending>(apiBaseUrl, '/api/memlib/consolidate'));
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : String(problem));
    } finally {
      setBusy(null);
    }
  }, [apiBaseUrl]);

  useEffect(() => { if (connected) void load(); }, [connected, load]);

  const propose = async () => {
    setBusy('propose');
    setError('');
    try {
      const result = await api<{ ok: boolean; candidates?: number; sources?: number; error?: string | null }>(
        apiBaseUrl, '/api/memlib/consolidate',
        { method: 'POST', json: { apply: false } },
      );
      if (result.error) onToast(result.error);
      else if (!result.candidates) onToast(t(`看了 ${result.sources ?? 0} 条原文，没有新的可整理内容`));
      else onToast(t(`整理出 ${result.candidates} 条，等你确认`));
      await load();
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : String(problem));
    } finally {
      setBusy(null);
    }
  };

  const apply = async () => {
    setBusy('apply');
    setError('');
    try {
      const result = await api<{ ok: boolean; added?: number; lowered?: number; superseded?: number; error?: string | null }>(
        apiBaseUrl, '/api/memlib/consolidate',
        { method: 'POST', json: { apply: true } },
      );
      if (result.error) onToast(result.error);
      else if (!result.added) onToast(t("没有可采纳的候选"));
      else onToast(t(`已并入 ${result.added} 条${result.lowered ? `，${result.lowered} 条旧说法降了优先级` : ''}`));
      await load();
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : String(problem));
    } finally {
      setBusy(null);
    }
  };

  const pending = data?.pending ?? [];

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="border-b border-line px-1 pb-3">
        <div className="flex flex-wrap items-center gap-2">
          <Sparkles size={16} className="text-brand" aria-hidden="true" />
          <b className="text-[13.5px] font-semibold text-heading">{t(`待确认的整理`)}</b>
          <span className="rounded-full bg-sunken px-2 py-0.5 text-[11px] tabular-nums text-fg-2">{t(`
 ${pending.length} 条待确认
 `)}</span>
          {data && data.applied_count > 0 ? (
            <span className="text-[11px] tabular-nums text-fg-3">{t(`已并入 ${data.applied_count}`)}</span>
          ) : null}
          <div className="ml-auto flex items-center gap-1.5">
            <Button
              variant="secondary"
              onClick={() => void propose()}
              disabled={!connected || busy !== null}
              title={t("读最近两周的经历和你说过的话，提出可整理的语义（需要模型，只写候选文件，不动记忆）")}
            >
              {busy === 'propose' ? <LoaderCircle size={13} className="animate-spin" /> : <RefreshCw size={13} />}
              {t("整理一次")}
            </Button>
            <Button
              variant="primary"
              onClick={() => void apply()}
              disabled={!connected || busy !== null || pending.length === 0}
              title={t("把上面的候选并入记忆：只追加，冲突的旧说法只降优先级，不删除任何东西")}
            >
              {busy === 'apply' ? <LoaderCircle size={13} className="animate-spin" /> : <Check size={13} />}
              {t("全部采纳")}
            </Button>
          </div>
        </div>
        <p className="mb-0 mt-2 text-[11.5px] leading-relaxed text-fg-3">
          {t("每条都带着你的原话和出处；看过没问题再采纳。采纳只往文件里追加，遇到和旧说法冲突的只会降低旧条目的优先级，")}<b className="font-medium text-fg-2">{t(`不会删除`)}</b>。
        </p>
      </div>

      <div className="min-h-0 flex-1 pt-3">
        {error ? (
          <div className="mb-3 flex items-center justify-between gap-2 rounded-lg bg-danger-soft px-3 py-2 text-[12px] text-danger">
            <span className="min-w-0 break-words">{error}</span>
            <button type="button" className="shrink-0 rounded-md px-1.5 py-0.5 underline hover:bg-hover" onClick={() => void load()}>{t(`重试`)}</button>
          </div>
        ) : null}

        {busy === 'load' && !data ? (
          <div role="status" className="flex items-center justify-center gap-2 rounded-2xl bg-card py-10 text-[12.5px] text-fg-3 ring-1 ring-line">
            <LoaderCircle size={15} className="animate-spin" /> {t("正在读候选…")}
          </div>
        ) : null}

        {!busy && data && pending.length === 0 ? (
          <EmptyState icon={<Sparkles size={18} />} title={t("暂时没有新候选")} hint={t("点「整理一次」让它读一下最近的经历，看有什么值得记下来的。")} action={<Button variant="secondary" disabled={!connected} onClick={() => void propose()}>{t(`整理一次`)}</Button>} />
        ) : null}

        <ul className="m-0 list-none overflow-hidden rounded-2xl bg-card p-0 ring-1 ring-line">
          {pending.map((candidate) => {
            const open = expanded === candidate.id;
            return (
              <li key={candidate.id} className="border-b border-line last:border-0">
                <button
                  type="button"
                  className="flex w-full items-start gap-2 px-4 py-2.5 text-left pressable hover:bg-hover"
                  aria-expanded={open}
                  onClick={() => setExpanded(open ? null : candidate.id)}
                >
                  <span className={`mt-0.5 shrink-0 rounded-full px-2 py-0.5 text-[10px] ${candidate.kind === 'recurring' ? 'bg-ok-soft text-ok' : 'bg-sunken text-fg-2'}`}>
                    {candidate.kind === 'recurring' ? t("多次说过") : t("只说过一次")}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block text-[13px] text-fg">{candidate.text}</span>
                    <span className="mt-0.5 block truncate text-[11px] tabular-nums text-fg-3">{t(`
 ${candidate.key} · 重要度 ${candidate.importance} · ${candidate.evidence}
 `)}</span>
                  </span>
                  <span className="shrink-0 text-[11px] text-fg-3">{open ? t("收起") : t("看原文")}</span>
                </button>
                {open ? (
                  <div className="border-t border-line bg-sunken/50 px-4 py-2">
                    {candidate.reason ? <p className="mb-1.5 mt-0 text-[11px] text-fg-2">{candidate.reason}</p> : null}
                    <ul className="m-0 grid list-none gap-1.5 p-0">
                      {candidate.sources.map((source) => (
                        <li key={`${candidate.id}-${source.id}`} className="text-[11px] leading-relaxed text-fg-2">
                          <span className="mr-1 shrink-0 rounded bg-sunken px-1.5 py-0.5 text-[10px] tabular-nums text-fg-3">
                            {source.who} · {source.date}
                          </span>
                          <q className="text-fg">{source.quote || t("（见原文）")}</q>
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}
              </li>
            );
          })}
        </ul>

        {data && !data.exists ? (
          <p className="mb-0 mt-4 text-[11px] text-fg-3">{t(`
 还没有 ${data.path.split(/[\\/]/).pop()}，点「整理一次」会生成它。
 `)}</p>
        ) : null}
      </div>
    </div>
  );
}
import { localizeTable, t } from '../../services/i18n';
import { useMemo, useState } from 'react';
import { Activity, Check, Copy, Crosshair, Download, Send, Trash2, Undo2, X } from 'lucide-react';
import type { DesignToken, DesignTokenPatch } from './designInspector';
import {
  formatBoxModel,
  sourceLocation,
  suggestionManifest,
  type DesignSuggestion,
  type ElementInspection,
  type SourceCandidate,
} from './elementInspector';
import {
  formatApplyPreview,
  pickSuggestionCandidate,
  type DesignApplyPlan,
} from './sourceEdit';
import {
  formatSignalSummary,
  signalEventLabel,
  signalRelativeTime,
  type PageSignalEvent,
  type PageSignalSummary,
} from './pageSignals';
import type { DesignTemplate } from './designTemplates';

const CATEGORY_LABELS = localizeTable({ color: '颜色', font: '字体', spacing: '间距', radius: '圆角', other: '其他' } as const);
const STRATEGY_LABELS: Record<string, string> = localizeTable({
  id: 'ID 选择器',
  'data-testid': 'data-testid',
  class: '唯一 class 组合',
  'nth-of-type': 'nth-of-type 路径',
  tag: '标签选择器',
});
const CANDIDATE_KIND_LABELS: Record<string, string> = localizeTable({
  token: 'token 定义',
  class: 'class',
  color: '颜色',
  spacing: '间距',
});

function CopyButton({ label, text, onCopy }: { label: string; text: string; onCopy: (label: string, text: string) => void }) {
  return <button type="button" aria-label={t(`复制${label}`)} title={t(`复制${label}`)} disabled={!text}
    onClick={() => onCopy(label, text)}
    className="inline-flex h-6 shrink-0 items-center gap-1 rounded-md px-1.5 text-[10.5px] text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-35">
    <Copy size={11} />{t("复制")}
  </button>;
}

export default function DesignOverlayToolbar({
  tokens, patches, onChange, onSend, onExport, onClose,
  inspection = null, inspectLoading = false, inspectError = '', onInspect, onClearInspection,
  applyPlan = null, applyError = '', applyStatus = '', applying = false, canRollback = false,
  onApplySuggestion, onApplyAllSuggestions, onConfirmApply, onCancelApply, onRollback,
  signalsOn = false, signalSummary = null, signalTimeline = [], signalError = '',
  onToggleSignals, onClearSignals,
  templates = [], onUseTemplate,
}: {
  tokens: DesignToken[];
  patches: DesignTokenPatch[];
  onChange: (name: string, value: string) => void;
  onSend: () => void;
  onExport: () => void;
  onClose: () => void;
  inspection?: ElementInspection | null;
  inspectLoading?: boolean;
  inspectError?: string;
  onInspect?: () => void;
  onClearInspection?: () => void;
  applyPlan?: DesignApplyPlan | null;
  applyError?: string;
  applyStatus?: string;
  applying?: boolean;
  canRollback?: boolean;
  onApplySuggestion?: (suggestion: DesignSuggestion, candidate: SourceCandidate) => void;
  onApplyAllSuggestions?: () => void;
  onConfirmApply?: () => void;
  onCancelApply?: () => void;
  onRollback?: () => void;
  signalsOn?: boolean;
  signalSummary?: PageSignalSummary | null;
  signalTimeline?: PageSignalEvent[];
  signalError?: string;
  onToggleSignals?: () => void;
  onClearSignals?: () => void;
  templates?: DesignTemplate[];
  onUseTemplate?: (template: DesignTemplate) => void;
}) {
  const [filter, setFilter] = useState<'all' | DesignToken['category']>('all');
  const [templateId, setTemplateId] = useState('');
  const [copyStatus, setCopyStatus] = useState('');
  const visibleTokens = useMemo(() => tokens.filter((token) => filter === 'all' || token.category === filter), [tokens, filter]);
  const copy = (label: string, text: string) => {
    if (!text) return;
    void navigator.clipboard.writeText(text)
      .then(() => setCopyStatus(`已复制${label}`))
      .catch(() => setCopyStatus('剪贴板不可用'));
  };
  const suggestions = inspection?.suggestions ?? [];
  const sourceCandidates = inspection?.sourceCandidates ?? [];
  const suggestionTargets = useMemo(() => suggestions.map((suggestion) => ({
    suggestion,
    candidate: pickSuggestionCandidate(suggestion, sourceCandidates),
  })), [suggestions, sourceCandidates]);
  const firstSignalTs = signalTimeline.length ? signalTimeline[0].ts : 0;

  return <section aria-label={t("Design 样式检查器")} className="shrink-0 rounded-xl border border-line bg-panel p-3 shadow-lg">
    <div className="flex items-center gap-2">
      <div className="min-w-0 flex-1">
        <p className="m-0 text-[12.5px] font-medium text-fg">{t(`Design · 样式检查器`)}</p>
        <p className="m-0 text-[10.5px] text-fg-3">{t(`实时预览保存在临时覆盖层，不改页面样式表。`)}</p>
      </div>
      <label className="sr-only" htmlFor="browser-design-category">{t(`筛选变量类别`)}</label>
      <select id="browser-design-category" value={filter} onChange={(event) => setFilter(event.target.value as typeof filter)} className="h-7 rounded-md bg-sunken px-2 text-[11px] text-fg">
        <option value="all">{t(`全部类别`)}</option>
        {Object.entries(CATEGORY_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select>
      <button type="button" aria-label={t("关闭 Design 检查器")} onClick={onClose} className="grid size-7 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={14} /></button>
    </div>
    <div className="mt-2 max-h-44 space-y-1 overflow-auto pr-1">
      {visibleTokens.length ? visibleTokens.map((token) => <label key={token.name} className="grid grid-cols-[minmax(0,1fr)_minmax(8rem,0.8fr)] items-center gap-2 text-[10.5px]">
        <span className="min-w-0 truncate font-mono text-fg-2" title={`${token.name} · ${CATEGORY_LABELS[token.category]}`}>{token.name}</span>
        <input aria-label={t(`编辑 ${token.name}`)} value={token.value} onChange={(event) => onChange(token.name, event.target.value)} className="h-7 min-w-0 rounded-md bg-sunken px-2 font-mono text-[10.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
      </label>) : <p className="m-0 py-3 text-center text-[11px] text-fg-3">{t(`此页面没有可读取的 :root 自定义属性`)}</p>}
    </div>
    {templates.length > 0 && <div className="mt-2 flex flex-wrap items-center gap-2 border-t border-line pt-2" aria-label={t("设计起点模板")}>
      <span className="min-w-0 flex-1 text-[10.5px] text-fg-3">{t(`设计起点模板 · ${templates.length} 个`)}</span>
      <label className="sr-only" htmlFor="browser-design-template">{t("选择设计模板")}</label>
      <select id="browser-design-template" value={templateId || templates[0]?.id || ''} onChange={(event) => setTemplateId(event.target.value)}
        className="h-7 max-w-44 rounded-md bg-sunken px-2 text-[11px] text-fg">
        {templates.map((template) => <option key={template.id} value={template.id}>{template.name}</option>)}
      </select>
      {onUseTemplate && <button type="button" onClick={() => {
        const template = templates.find((item) => item.id === (templateId || templates[0]?.id));
        if (template) onUseTemplate(template);
      }} className="inline-flex h-7 items-center gap-1 rounded-lg bg-brand-soft px-2 text-[11px] text-fg hover:bg-hover">
        <Send size={12} />{t("按模板实现")}
      </button>}
    </div>}
    <div className="mt-2 flex items-center gap-2 border-t border-line pt-2">
      <span className="min-w-0 flex-1 text-[10.5px] text-fg-3" aria-live="polite">{patches.length ? t(`${patches.length} 项待写回`) : t("尚未修改变量")}</span>
      <button type="button" disabled={!patches.length} onClick={onExport} className="inline-flex h-7 items-center gap-1 rounded-lg px-2 text-[11px] text-fg-2 hover:bg-hover disabled:opacity-40"><Download size={12} />{t("导出补丁")}</button>
      <button type="button" disabled={!patches.length} onClick={onSend} className="inline-flex h-7 items-center gap-1 rounded-lg bg-brand-soft px-2 text-[11px] text-fg hover:bg-hover disabled:opacity-40"><Send size={12} />{t("发给 Agent")}</button>
    </div>
    <div className="mt-2 border-t border-line pt-2" aria-label={t("页面元素检查")}>
      <div className="flex items-center gap-2">
        <div className="min-w-0 flex-1">
          <p className="m-0 text-[12px] font-medium text-fg">{t(`元素检查 · 只读`)}</p>
          <p className="m-0 text-[10.5px] text-fg-3">{t(`悬停高亮，点击选中；映射到项目 token 与源文件，不写文件。`)}</p>
        </div>
        {onInspect && <button type="button" aria-label={t("检查页面元素")} onClick={onInspect} disabled={inspectLoading}
          className="inline-flex h-7 shrink-0 items-center gap-1 rounded-lg bg-brand-soft px-2 text-[11px] text-fg hover:bg-hover disabled:opacity-40">
          <Crosshair size={12} />{inspectLoading ? t("点选页面元素…") : t("检查页面元素")}
        </button>}
        {inspection && onClearInspection && <button type="button" aria-label={t("清除元素检查结果")} onClick={onClearInspection}
          className="grid size-7 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>}
      </div>
      {inspectError && <p role="alert" className="m-0 mt-2 rounded-lg bg-danger/10 px-2 py-1.5 text-[11px] text-danger">{inspectError}</p>}
      {inspection && <div className="mt-2 max-h-72 space-y-2 overflow-auto pr-1">
        <div className="rounded-lg bg-sunken p-2">
          <div className="flex items-start gap-1.5">
            <code className="min-w-0 flex-1 break-all font-mono text-[11px] text-fg">{inspection.selector || t("（无选择器）")}</code>
            <CopyButton label={t("CSS 选择器")} text={inspection.selector} onCopy={copy} />
          </div>
          <p className="m-0 mt-1 text-[10.5px] text-fg-3">
            {STRATEGY_LABELS[inspection.selectorStrategy] ?? inspection.selectorStrategy} · {inspection.selectorStable ? t("稳定") : t("可能不唯一")} · {formatBoxModel(inspection.boxModel)}
          </p>
          <p className="m-0 mt-0.5 truncate text-[10.5px] text-fg-3" title={inspection.element.text}>
            {inspection.element.tag}{inspection.element.id ? `#${inspection.element.id}` : ''}{inspection.element.text ? ` · ${inspection.element.text}` : ''}
          </p>
          {inspection.selectorAlternatives.length > 0 && <p className="m-0 mt-0.5 truncate font-mono text-[10px] text-fg-3" title={inspection.selectorAlternatives.join('  ·  ')}>{t(`
 备选：${inspection.selectorAlternatives.join(' · ')}
 `)}</p>}
        </div>
        <div>
          <div className="flex items-center gap-2">
            <p className="m-0 min-w-0 flex-1 text-[11px] font-medium text-fg-2">{t(`Token 命中 · ${inspection.tokens.count}`)}</p>
            {inspection.tokens.sources.length > 0 && <span className="truncate font-mono text-[10px] text-fg-3" title={inspection.tokens.sources.join('\n')}>{inspection.tokens.sources[0]}</span>}
          </div>
          {inspection.tokens.matched.length ? <ul className="m-0 mt-1 list-none space-y-0.5 p-0">
            {inspection.tokens.matched.map((match) => <li key={`${match.property}:${match.token}`} className="flex items-start gap-1.5 text-[10.5px]">
              <span className="min-w-0 flex-1 break-words font-mono text-fg-2">
                <span className="text-fg-3">{match.property}</span> {match.value} → {match.canUseAsVar ? `var(${match.token})` : match.token}
                {match.source ? <span className="text-fg-3"> · {match.source}</span> : null}
              </span>
              {match.canUseAsVar && <CopyButton label={t("token 改写")} text={`${match.property}: var(${match.token});`} onCopy={copy} />}
            </li>)}
          </ul> : <p className="m-0 mt-1 text-[10.5px] text-fg-3">{t(`未在项目中找到与计算样式匹配的 token。`)}</p>}
        </div>
        <div>
          <div className="flex items-center gap-2">
            <p className="m-0 min-w-0 flex-1 text-[11px] font-medium text-fg-2">{t(`源候选 · ${sourceCandidates.length}`)}</p>
            {sourceCandidates.length > 0 && <button type="button" onClick={() => copy(t("全部源位置"), sourceCandidates.map(sourceLocation).join('\n'))}
              className="rounded-md px-1.5 py-0.5 text-[10.5px] text-fg-3 hover:bg-hover hover:text-fg">{t("复制全部位置")}</button>}
          </div>
          {sourceCandidates.length ? <ul className="m-0 mt-1 max-h-32 list-none space-y-0.5 overflow-auto p-0 pr-1">
            {sourceCandidates.slice(0, 20).map((candidate) => <li key={`${candidate.path}:${candidate.line}:${candidate.kind}:${candidate.term}`}
              className="flex min-w-0 items-start gap-1.5 text-[10.5px]">
              <button type="button" onClick={() => copy(t("源位置"), sourceLocation(candidate))} title={t(`复制 ${sourceLocation(candidate)}`)}
                className="shrink-0 rounded font-mono text-brand hover:bg-hover">{sourceLocation(candidate)}</button>
              <span className="min-w-0 flex-1 truncate text-fg-3" title={candidate.snippet || candidate.term}>
                {CANDIDATE_KIND_LABELS[candidate.kind] ?? candidate.kind} · {candidate.term}
              </span>
            </li>)}
          </ul> : <p className="m-0 mt-1 text-[10.5px] text-fg-3">{t(`未在项目中找到 class、颜色或间距的源位置。`)}</p>}
        </div>
        <div>
          <div className="flex items-center gap-2">
            <p className="m-0 min-w-0 flex-1 text-[11px] font-medium text-fg-2">{t(`修改建议 · ${suggestions.length}`)}</p>
            {suggestions.length > 0 && onApplyAllSuggestions && <button type="button" onClick={onApplyAllSuggestions} disabled={applying}
              className="inline-flex h-6 shrink-0 items-center gap-1 rounded-md bg-brand-soft px-1.5 text-[10.5px] text-fg hover:bg-hover disabled:opacity-40">
              <Check size={11} />{t("应用建议（需确认）")}
            </button>}
            {suggestions.length > 0 && <button type="button" onClick={() => copy(t("建议 CSS"), suggestionManifest(suggestions, inspection.selector))}
              className="rounded-md px-1.5 py-0.5 text-[10.5px] text-fg-3 hover:bg-hover hover:text-fg">{t("复制全部 CSS")}</button>}
          </div>
          {suggestions.length ? <ul className="m-0 mt-1 list-none space-y-0.5 p-0">
            {suggestionTargets.map(({ suggestion, candidate }) => <li key={`${suggestion.property}:${suggestion.token}`} className="flex items-start gap-1.5 text-[10.5px]">
              <code className="min-w-0 flex-1 break-all font-mono text-fg">{suggestion.declaration}</code>
              {onApplySuggestion && <button type="button" disabled={!candidate || applying}
                title={candidate ? `写入 ${candidate.path}:${candidate.line}（先 dry run）` : '没有可写入的样式表源位置'}
                onClick={() => candidate && onApplySuggestion(suggestion, candidate)}
                className="inline-flex h-6 shrink-0 items-center gap-1 rounded-md px-1.5 text-[10.5px] text-brand hover:bg-hover disabled:opacity-35">
                <Check size={11} />{t("应用")}
              </button>}
              <CopyButton label={t("修改建议")} text={suggestion.declaration} onCopy={copy} />
            </li>)}
          </ul> : <p className="m-0 mt-1 text-[10.5px] text-fg-3">{t(`没有可复制的 token 改写建议；可以按源候选手动检查。`)}</p>}
        </div>
        <p className="m-0 text-[10px] text-fg-3">{t(`只读建议：不会自动修改文件；请复制后手动应用。点“应用建议（需确认）”会先 dry run，只有确认 token 与文件 sha256 都匹配才写入 CSS 变量。`)}</p>
        <p aria-live="polite" className="m-0 text-[10px] text-fg-3">{copyStatus}</p>
      </div>}
      {applyError && <p role="alert" className="m-0 mt-2 rounded-lg bg-danger/10 px-2 py-1.5 text-[11px] text-danger">{applyError}</p>}
      {applyPlan && <div aria-label={t("应用建议确认")} className="mt-2 rounded-lg border border-line bg-sunken p-2">
        <p className="m-0 text-[11px] font-medium text-fg">{t(`待确认写入 · ${applyPlan.files.filter((file) => file.changed).length} 个文件 · dry run，尚未写入`)}</p>
        <pre aria-label={t("补丁预览")} className="m-0 mt-1 max-h-40 overflow-auto whitespace-pre rounded bg-panel p-1.5 font-mono text-[10px] text-fg-2">{formatApplyPreview(applyPlan) || t("没有可写入的差异")}</pre>
        <div className="mt-1.5 flex items-center gap-2">
          <button type="button" onClick={onConfirmApply} disabled={applying || !applyPlan.confirmToken || !applyPlan.changed}
            className="inline-flex h-7 items-center gap-1 rounded-lg bg-brand-soft px-2 text-[11px] text-fg hover:bg-hover disabled:opacity-40">
            <Check size={12} />{applying ? t("应用中…") : t("确认应用")}
          </button>
          <button type="button" onClick={onCancelApply} className="h-7 rounded-lg px-2 text-[11px] text-fg-3 hover:bg-hover hover:text-fg">{t(`取消`)}</button>
          <span className="min-w-0 flex-1 truncate text-[10px] text-fg-3">{t(`确认后按 sha256 校验并原子写入`)}</span>
        </div>
      </div>}
      {!applyPlan && onRollback && canRollback && <div className="mt-2 flex items-center gap-2">
        <button type="button" onClick={onRollback} className="inline-flex h-6 items-center gap-1 rounded-md px-1.5 text-[10.5px] text-fg-3 hover:bg-hover hover:text-fg">
          <Undo2 size={11} />{t("回滚上次应用")}
        </button>
      </div>}
      {applyStatus && <p aria-live="polite" className="m-0 mt-1 text-[10px] text-fg-3">{applyStatus}</p>}
    </div>
    <div className="mt-2 border-t border-line pt-2" aria-label={t("页面信号")}>
      <div className="flex items-center gap-2">
        <div className="min-w-0 flex-1">
          <p className="m-0 text-[12px] font-medium text-fg">{t(`页面信号 · ${signalsOn ? '采集中' : '未采集'}`)}</p>
          <p className="m-0 text-[10.5px] text-fg-3">{t(`DOM 变更、布局偏移、长任务与点击/输入；输入值不采集，文本脱敏并限长。`)}</p>
        </div>
        {onToggleSignals && <button type="button" aria-label={signalsOn ? '停止页面信号采集' : '开始页面信号采集'} aria-pressed={signalsOn}
          onClick={onToggleSignals}
          className={`inline-flex h-7 shrink-0 items-center gap-1 rounded-lg px-2 text-[11px] hover:bg-hover ${signalsOn ? 'bg-danger/10 text-danger' : 'bg-brand-soft text-fg'}`}>
          <Activity size={12} />{signalsOn ? t("停止采集") : t("开始采集")}
        </button>}
        {onClearSignals && signalTimeline.length > 0 && <button type="button" aria-label={t("清空页面信号")} onClick={onClearSignals}
          className="grid size-7 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><Trash2 size={12} /></button>}
      </div>
      {signalError && <p role="alert" className="m-0 mt-2 rounded-lg bg-danger/10 px-2 py-1.5 text-[11px] text-danger">{signalError}</p>}
      {signalSummary && <p className="m-0 mt-1.5 text-[10.5px] text-fg-2" aria-label={t("页面信号摘要")}>{formatSignalSummary(signalSummary)}</p>}
      {signalTimeline.length > 0 && <ul aria-label={t("页面信号时间线")} className="m-0 mt-1 max-h-32 list-none space-y-0.5 overflow-auto p-0 pr-1">
        {signalTimeline.slice(-8).reverse().map((event, index) => <li key={`${event.ts}:${event.type}:${index}`} className="flex min-w-0 items-start gap-1.5 text-[10.5px]">
          <span className="shrink-0 font-mono text-fg-3">{signalRelativeTime(event.ts, firstSignalTs)}</span>
          <span className="min-w-0 flex-1 truncate text-fg-2" title={signalEventLabel(event)}>{signalEventLabel(event)}</span>
        </li>)}
      </ul>}
    </div>
  </section>;
}
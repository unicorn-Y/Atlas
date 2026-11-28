import { localizeTable, t } from '../../services/i18n';
import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { Brain, Check, ChevronDown, Eye, Search, SlidersHorizontal, Wrench, type LucideIcon } from 'lucide-react';
import type { ModelCapabilities, ModelInfo, ReasoningEffort } from '@atlas/backend-adapter';
import { cn } from '../../ui/cn';
import { Popover, PopoverContent, PopoverTrigger } from '../primitives/Popover';

/** Canonical thinking levels, narrowest first. Mirrors `ReasoningEffort` in the adapter. */
export const REASONING_EFFORT_ORDER = ['off', 'minimal', 'low', 'medium', 'high'] as const;

const EFFORT_LABEL: Record<(typeof REASONING_EFFORT_ORDER)[number], string> = localizeTable({
  off: '关闭', minimal: '最低', low: '低', medium: '中', high: '高',
});

/** Provider id → display name. Unknown ids are title-cased instead of dropped. */
const PROVIDER_LABEL: Record<string, string> = localizeTable({
  anthropic: 'Anthropic', openai: 'OpenAI', google: 'Google', gemini: 'Google', deepseek: 'DeepSeek',
  mistral: 'Mistral', xai: 'xAI', meta: 'Meta', groq: 'Groq', ollama: 'Ollama', local: '本地',
});

const ITEM_ATTR = 'data-model-effort-item';
const ROW_BASE = 'flex w-full items-center gap-1.5 rounded-lg px-2 py-1.5 text-left text-[12.5px] outline-none';
const ROW_STATE = 'text-fg-2 hover:bg-hover hover:text-fg focus-visible:bg-hover focus-visible:text-fg focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-brand';
const ROW_ACTIVE = 'bg-brand-soft text-fg';

export function providerLabel(provider: string): string {
  const trimmed = provider.trim();
  if (!trimmed) return t("其他");
  return PROVIDER_LABEL[trimmed.toLowerCase()] ?? trimmed.charAt(0).toUpperCase() + trimmed.slice(1);
}

function providerOf(model: ModelInfo): string {
  return (model.provider ?? model.atlas_provider ?? '').trim();
}

/** Case-insensitive, trimmed match on the model name, ids and provider. */
export function filterModels(models: readonly ModelInfo[], query: string): ModelInfo[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return [...models];
  return models.filter((model) => [model.name, model.id, model.provider, model.atlas_provider, model.litellm_model]
    .some((value) => typeof value === 'string' && value.toLowerCase().includes(needle)));
}

export interface ModelProviderGroup { provider: string; label: string; models: ModelInfo[] }

/** Group by provider, preserving the catalog order; models without a provider come last. */
export function groupModelsByProvider(models: readonly ModelInfo[]): ModelProviderGroup[] {
  const groups = new Map<string, ModelInfo[]>();
  for (const model of models) {
    const provider = providerOf(model);
    const list = groups.get(provider);
    if (list) list.push(model);
    else groups.set(provider, [model]);
  }
  return [...groups]
    .sort(([a], [b]) => Number(!a) - Number(!b))
    .map(([provider, list]) => ({ provider, label: providerLabel(provider), models: list }));
}

/** Whether the composer should offer thinking levels for this model. */
export function modelSupportsReasoning(model: ModelInfo | undefined): boolean {
  if (!model) return false;
  if (model.supports_reasoning_effort === true) return true;
  if (Array.isArray(model.reasoning_efforts) && model.reasoning_efforts.length > 0) return true;
  return model.capabilities?.supports_reasoning === true;
}

/**
 * The levels offered for `model`: canonical order, narrowed by the model's declared
 * `reasoning_efforts` and, when the host supplies one, by its own allow-list.
 */
export function resolveEfforts(model: ModelInfo | undefined, available?: readonly string[]): ReasoningEffort[] {
  const declared = Array.isArray(model?.reasoning_efforts) ? model.reasoning_efforts : [];
  return REASONING_EFFORT_ORDER
    .filter((effort) => !declared.length || declared.includes(effort))
    .filter((effort) => !available || available.includes(effort));
}

function CapabilityBadges({ capabilities, reasoning }: { capabilities?: ModelCapabilities; reasoning: boolean }) {
  const badges = [
    capabilities?.supports_vision ? { key: 'vision', label: t("支持视觉输入"), Icon: Eye } : null,
    capabilities?.supports_tools ? { key: 'tools', label: t("支持工具调用"), Icon: Wrench } : null,
    reasoning ? { key: 'reasoning', label: t("支持思考档"), Icon: Brain } : null,
  ].filter((badge): badge is { key: string; label: string; Icon: LucideIcon } => badge !== null);
  if (!badges.length) return null;
  return <span className="flex shrink-0 items-center gap-0.5">
    {badges.map(({ key, label, Icon }) => <span key={key} role="img" aria-label={label} title={label}
      className="grid size-4 place-items-center rounded bg-sunken text-fg-3"><Icon size={10} aria-hidden="true" /></span>)}
  </span>;
}

export interface ModelEffortMenuProps {
  models: ModelInfo[];
  model: string;
  onSelectModel: (id: string) => void;
  onManageModels?: () => void;
  disabled?: boolean;
  /** Current thinking level; `''` means "model default". Omit to hide the whole effort section. */
  reasoningEffort?: ReasoningEffort | '';
  onSelectReasoningEffort?: (effort: ReasoningEffort | '') => void;
  /** Host allow-list; when omitted the current model's own `reasoning_efforts` decide. */
  reasoningEfforts?: readonly ReasoningEffort[];
}

/**
 * One composer entry for "which model" + "how hard should it think".
 *
 * The popover filters by name/id/provider, groups rows under provider headings,
 * marks capabilities and the current pick, and exposes the thinking levels as a
 * radio group when the current model supports them. Escape closes it and returns
 * focus to the trigger; Arrow keys/Home/End walk the rows.
 */
export default function ModelEffortMenu({
  models, model, onSelectModel, onManageModels, disabled,
  reasoningEffort = '', onSelectReasoningEffort, reasoningEfforts,
}: ModelEffortMenuProps) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const triggerRef = useRef<HTMLButtonElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const current = models.find((item) => item.id === model);
  const efforts = useMemo(() => resolveEfforts(current, reasoningEfforts), [current, reasoningEfforts]);
  const showEffort = Boolean(onSelectReasoningEffort) && modelSupportsReasoning(current) && efforts.length > 0;
  const selectedEffort = reasoningEffort || '';
  const effortLabel = showEffort && selectedEffort ? EFFORT_LABEL[selectedEffort] : '';
  const name = current?.name ?? current?.id ?? '默认模型';

  const groups = useMemo(() => groupModelsByProvider(filterModels(models, query)), [models, query]);

  useEffect(() => {
    if (!open) return;
    setQuery('');
    const timer = window.setTimeout(() => searchRef.current?.focus(), 0);
    return () => window.clearTimeout(timer);
  }, [open]);

  const restoreTriggerFocus = () => {
    // Wait for the popover to unmount before handing focus back.
    window.setTimeout(() => triggerRef.current?.focus(), 0);
  };

  const closeMenu = () => {
    setOpen(false);
    restoreTriggerFocus();
  };

  const focusItem = (step: 1 | -1 | 'first' | 'last') => {
    const items = Array.from(listRef.current?.querySelectorAll<HTMLElement>(`[${ITEM_ATTR}]`) ?? []);
    if (!items.length) return;
    const active = document.activeElement;
    const index = active instanceof HTMLElement ? items.indexOf(active) : -1;
    const next = step === 'first' ? 0 : step === 'last' ? items.length - 1
      : index === -1 ? (step > 0 ? 0 : items.length - 1) : (index + step + items.length) % items.length;
    items[next]?.focus();
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeMenu(); return; }
    if (event.key === 'ArrowDown') { event.preventDefault(); focusItem(1); return; }
    if (event.key === 'ArrowUp') { event.preventDefault(); focusItem(-1); return; }
    if (event.key === 'Home') { event.preventDefault(); focusItem('first'); return; }
    if (event.key === 'End') { event.preventDefault(); focusItem('last'); }
  };

  const chooseModel = (id: string) => {
    onSelectModel(id);
    closeMenu();
  };

  const chooseEffort = (effort: ReasoningEffort | '') => {
    onSelectReasoningEffort?.(effort);
  };

  return <Popover open={open} onOpenChange={setOpen}>
    <PopoverTrigger asChild>
      <button ref={triggerRef} type="button" disabled={disabled || !models.length}
        aria-label={t(`模型与思考档，当前${name}${effortLabel ? `，思考档${effortLabel}` : ''}`)} title={t("模型与思考档")}
        className="pressable inline-flex h-8 max-w-[230px] min-w-0 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-[12.5px] text-fg-2 hover:bg-hover hover:text-fg disabled:opacity-50">
        <span className={cn('size-1.5 shrink-0 rounded-full', current ? 'bg-ok' : 'bg-fg-3')} />
        <span className="min-w-0 truncate" title={name}>{name}</span>
        {effortLabel && <span className="shrink-0 rounded bg-brand-soft px-1 py-0.5 text-[10.5px] leading-none text-fg-2">{effortLabel}</span>}
        <ChevronDown size={14} className="shrink-0" />
      </button>
    </PopoverTrigger>
    <PopoverContent side="top" align="end" label={t("模型与思考档")}
      className="flex w-[340px] max-w-[calc(100vw-24px)] flex-col overflow-hidden p-0">
      <div className="shrink-0 border-b border-line p-2">
        <label className="flex h-8 items-center gap-1.5 rounded-lg bg-sunken px-2 ring-1 ring-line focus-within:ring-brand">
          <Search size={14} className="shrink-0 text-fg-3" aria-hidden="true" />
          <input ref={searchRef} type="search" value={query} onChange={(event) => setQuery(event.target.value)}
            onKeyDown={handleKeyDown} placeholder={t("搜索模型、ID 或服务商")} aria-label={t("搜索模型")}
            className="min-w-0 flex-1 bg-transparent text-[12.5px] text-fg outline-none placeholder:text-fg-3" />
        </label>
      </div>
      <div ref={listRef} className="min-h-0 flex-1 overflow-auto overscroll-contain p-1.5" onKeyDown={handleKeyDown}>
        {!groups.length && <p role="status" className="m-0 px-2 py-4 text-center text-[12.5px] text-fg-3">{t(`没有匹配的模型`)}</p>}
        {groups.map((group) => <section key={group.provider || 'other'} role="radiogroup" aria-label={t(`${group.label} 模型`)} className="mb-1 last:mb-0">
          <div className="flex items-center gap-1.5 px-2 pt-1 pb-0.5 text-[11.5px] text-fg-3">
            <span className="min-w-0 truncate">{group.label}</span>
            <span aria-hidden="true">·</span>
            <span className="tabular-nums">{group.models.length}</span>
          </div>
          {group.models.map((item) => {
            const selected = item.id === model;
            const label = item.name ?? item.id;
            return <button key={item.id} type="button" role="radio" aria-checked={selected} data-model-effort-item="model"
              onClick={() => chooseModel(item.id)}
              className={cn(ROW_BASE, 'min-w-0', selected ? ROW_ACTIVE : ROW_STATE)}>
              <span className="grid size-4 shrink-0 place-items-center text-brand">{selected && <Check size={14} aria-hidden="true" />}</span>
              <span className="min-w-0 flex-1 truncate" title={label}>{label}</span>
              <CapabilityBadges capabilities={item.capabilities} reasoning={modelSupportsReasoning(item)} />
            </button>;
          })}
        </section>)}
        {showEffort && <section role="radiogroup" aria-label={t("思考档")} className="mt-1 border-t border-line pt-1">
          <div className="flex items-center gap-1.5 px-2 pt-1 pb-0.5 text-[11.5px] text-fg-3">
            <Brain size={12} aria-hidden="true" /><span>{t(`思考档`)}</span>
          </div>
          <button type="button" role="radio" aria-checked={!selectedEffort} data-model-effort-item="effort"
            onClick={() => chooseEffort('')}
            className={cn(ROW_BASE, !selectedEffort ? ROW_ACTIVE : ROW_STATE)}>
            <span className="grid size-4 shrink-0 place-items-center text-brand">{!selectedEffort && <Check size={14} aria-hidden="true" />}</span>
            <span className="min-w-0 flex-1 truncate">{t(`模型默认`)}</span>
            <span className="shrink-0 font-mono text-[10.5px] text-fg-3">default</span>
          </button>
          {efforts.map((effort) => {
            const selected = selectedEffort === effort;
            return <button key={effort} type="button" role="radio" aria-checked={selected} data-model-effort-item="effort"
              onClick={() => chooseEffort(effort)}
              className={cn(ROW_BASE, selected ? ROW_ACTIVE : ROW_STATE)}>
              <span className="grid size-4 shrink-0 place-items-center text-brand">{selected && <Check size={14} aria-hidden="true" />}</span>
              <span className="min-w-0 flex-1 truncate">{EFFORT_LABEL[effort]}</span>
              <span className="shrink-0 font-mono text-[10.5px] text-fg-3">{effort}</span>
            </button>;
          })}
        </section>}
      </div>
      {onManageModels && <div className="shrink-0 border-t border-line p-1.5">
        <button type="button" onClick={() => { onManageModels(); closeMenu(); }}
          className={cn(ROW_BASE, 'gap-2', ROW_STATE)}>
          <SlidersHorizontal size={14} aria-hidden="true" />{t("管理模型与 API")}
        </button>
      </div>}
    </PopoverContent>
  </Popover>;
}
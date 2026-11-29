import { t } from '../services/i18n';
import { useMemo } from 'react';
import type { ModelCapabilities, ModelInfo, ProviderState } from '@atlas/backend-adapter';
import { cn } from '../ui/cn';

/**
 * Capability fields the settings backend understands but the compact adapter
 * type predates. Kept local so the selector can render modality badges without
 * widening the shared wire type.
 */
export interface ExtendedModelCapabilities extends ModelCapabilities {
  supports_pdf?: boolean;
  supports_audio?: boolean;
  supports_video?: boolean;
  supports_json_schema_output?: boolean;
  input_modalities?: string[];
  output_modalities?: string[];
}

export interface ModelConfigOption {
  model: ModelInfo;
  providerId: string;
  providerLabel: string;
}

export function modelCapabilities(model: ModelInfo | null | undefined): ExtendedModelCapabilities | undefined {
  return model?.capabilities as ExtendedModelCapabilities | undefined;
}

/** Declared input formats; falls back to the legacy vision flag. */
export function modelInputFormats(capabilities: ExtendedModelCapabilities | undefined): string[] {
  if (!capabilities) return [];
  const declared = Array.isArray(capabilities.input_modalities) ? capabilities.input_modalities : [];
  const formats = new Set(declared.filter((item) => typeof item === 'string'));
  if (!formats.size) {
    formats.add('text');
    if (capabilities.supports_vision) formats.add('image');
    if (capabilities.supports_pdf) formats.add('pdf');
    if (capabilities.supports_audio) formats.add('audio');
    if (capabilities.supports_video) formats.add('video');
  }
  return ['text', 'image', 'video', 'audio', 'pdf'].filter((item) => formats.has(item));
}

export interface CapabilityBadge {
  key: string;
  label: string;
}

export function capabilityBadges(model: ModelInfo | null | undefined): CapabilityBadge[] {
  const capabilities = modelCapabilities(model);
  if (!capabilities) return [];
  const formats = modelInputFormats(capabilities);
  const badges: CapabilityBadge[] = [];
  if (formats.includes('image')) badges.push({ key: 'image', label: t('图片输入') });
  if (formats.includes('pdf')) badges.push({ key: 'pdf', label: t('PDF 输入') });
  if (formats.includes('video')) badges.push({ key: 'video', label: t('视频输入') });
  if (formats.includes('audio')) badges.push({ key: 'audio', label: t('音频输入') });
  if (capabilities.supports_json_schema_output) badges.push({ key: 'json_schema', label: t('JSON Schema 输出') });
  if (capabilities.supports_tools) badges.push({ key: 'tools', label: t('工具调用') });
  if (capabilities.supports_reasoning || (model?.reasoning_efforts?.length ?? 0) > 0) {
    badges.push({ key: 'reasoning', label: t('思考档位') });
  }
  return badges;
}

/** Group models by their catalog provider, preserving catalog order. */
export function groupModelOptions(
  models: readonly ModelInfo[], providers: readonly ProviderState[],
): { providerId: string; label: string; models: ModelInfo[] }[] {
  const groups = new Map<string, { label: string; models: ModelInfo[] }>();
  for (const model of models) {
    const raw = (model.atlas_provider ?? model.provider ?? '').trim();
    const provider = providers.find((item) => item.id === raw || item.atlas_provider === raw);
    const providerId = provider?.id ?? raw;
    const label = provider?.label ?? (raw ? raw : t('其他'));
    const group = groups.get(providerId);
    if (group) group.models.push(model);
    else groups.set(providerId, { label, models: [model] });
  }
  return [...groups.entries()]
    .sort(([, left], [, right]) => Number(!left.label) - Number(!right.label))
    .map(([providerId, group]) => ({ providerId, label: group.label, models: group.models }));
}

export interface ModelConfigSelectProps {
  models: readonly ModelInfo[];
  providers?: readonly ProviderState[];
  value: string;
  onChange: (modelId: string) => void;
  disabled?: boolean;
  id?: string;
  label?: string;
  showDetails?: boolean;
  className?: string;
}

/**
 * Provider-grouped model picker used by settings screens. It keeps the native
 * `<select>` contract (keyboard, optgroups) and renders capability badges for
 * the current pick below the control.
 */
export default function ModelConfigSelect({
  models, providers = [], value, onChange, disabled, id, label, showDetails = true, className,
}: ModelConfigSelectProps) {
  const groups = useMemo(() => groupModelOptions(models, providers), [models, providers]);
  const selected = models.find((model) => model.id === value) ?? null;
  const badges = capabilityBadges(selected);
  return <div className={cn('grid min-w-0 gap-2', className)}>
    <select id={id} aria-label={label ?? t('选择模型')} className="h-9 w-full min-w-0 rounded-lg border border-line bg-sunken px-2.5 text-[12.5px] text-fg outline-none focus:border-brand"
      value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
      <option value="">{t('选择模型')}</option>
      {groups.map((group) => <optgroup key={group.providerId || 'other'} label={group.label}>
        {group.models.map((model) => <option key={model.id} value={model.id}>{model.name ?? model.id}</option>)}
      </optgroup>)}
    </select>
    {showDetails && selected && <div className="flex min-w-0 flex-wrap items-center gap-1 text-[11px]" aria-label={t('模型能力')}>
      {badges.length
        ? badges.map((badge) => <span key={badge.key} className="rounded bg-sunken px-1.5 py-0.5 text-fg-2 ring-1 ring-line">{badge.label}</span>)
        : <span className="text-fg-3">{t('未声明额外能力')}</span>}
      {typeof selected.capabilities?.context_window === 'number' && <span className="tabular-nums text-fg-3">{t(`上下文 ${selected.capabilities.context_window} token`)}</span>}
    </div>}
  </div>;
}

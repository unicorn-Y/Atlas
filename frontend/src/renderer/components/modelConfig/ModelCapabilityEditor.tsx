import { t } from '../../services/i18n';
import { useEffect, useState } from 'react';
import type { ModelInfo } from '@atlas/backend-adapter';
import { Button } from '../../ui/Button';
import { modelCapabilities, modelInputFormats, type ExtendedModelCapabilities } from '../ModelConfigSelect';

export interface ModelCapabilityState {
  inputFormats: string[];
  supportsTools: boolean;
  supportsReasoning: boolean;
  supportsJsonSchemaOutput: boolean;
}

/** Capability patch sent to PUT /api/models/custom/{id} (extended fields included). */
export interface ModelCapabilityPatch {
  input_modalities: string[];
  supports_vision: boolean;
  supports_pdf: boolean;
  supports_audio: boolean;
  supports_video: boolean;
  supports_tools: boolean;
  supports_reasoning: boolean;
  supports_json_schema_output: boolean;
}

const OPTIONAL_FORMATS = ['text', 'image', 'video', 'audio', 'pdf'] as const;
const FORMAT_LABELS: Record<(typeof OPTIONAL_FORMATS)[number], string> = {
  text: '文本', image: '图片', video: '视频', audio: '音频', pdf: 'PDF',
};

export function capabilityStateFromModel(model: ModelInfo | null | undefined): ModelCapabilityState {
  const capabilities: ExtendedModelCapabilities = modelCapabilities(model) ?? {};
  return {
    inputFormats: modelInputFormats(capabilities),
    supportsTools: capabilities.supports_tools ?? true,
    supportsReasoning: capabilities.supports_reasoning ?? true,
    supportsJsonSchemaOutput: capabilities.supports_json_schema_output === true,
  };
}

export function capabilityPatchFromState(state: ModelCapabilityState): ModelCapabilityPatch {
  const formats = new Set(state.inputFormats);
  formats.add('text');
  return {
    input_modalities: OPTIONAL_FORMATS.filter((item) => formats.has(item)),
    supports_vision: formats.has('image'),
    supports_pdf: formats.has('pdf'),
    supports_audio: formats.has('audio'),
    supports_video: formats.has('video'),
    supports_tools: state.supportsTools,
    supports_reasoning: state.supportsReasoning,
    supports_json_schema_output: state.supportsJsonSchemaOutput,
  };
}

export interface ModelCapabilityEditorProps {
  model: ModelInfo;
  busy?: boolean;
  disabled?: boolean;
  onSave: (patch: ModelCapabilityPatch) => Promise<boolean>;
}

/**
 * Per-model capability dialog for provider settings: input modalities,
 * structured-output support and tool/reasoning flags. Text input is always
 * kept; every other format is opt-in.
 */
export default function ModelCapabilityEditor({ model, busy, disabled, onSave }: ModelCapabilityEditorProps) {
  const [state, setState] = useState<ModelCapabilityState>(() => capabilityStateFromModel(model));
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    setState(capabilityStateFromModel(model));
    setSaved(false);
    setError('');
  }, [model.id]);

  const toggleFormat = (format: string) => {
    if (format === 'text') return;
    setState((current) => ({
      ...current,
      inputFormats: current.inputFormats.includes(format)
        ? current.inputFormats.filter((item) => item !== format)
        : [...current.inputFormats, format],
    }));
  };
  const toggle = (key: 'supportsTools' | 'supportsReasoning' | 'supportsJsonSchemaOutput') => {
    setState((current) => ({ ...current, [key]: !current[key] }));
  };
  const save = async () => {
    if (busy || disabled || saving) return;
    setSaving(true);
    setSaved(false);
    setError('');
    try {
      if (await onSave(capabilityPatchFromState(state))) setSaved(true);
      else setError(t('保存失败。'));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSaving(false);
    }
  };

  const pending = Boolean(busy) || saving;
  return <div className="grid gap-3 text-[13px] text-fg-2">
    <fieldset className="grid gap-2" disabled={disabled || pending}>
      <legend className="text-[12px] font-medium text-fg-3">{t('输入格式')}</legend>
      <div className="flex flex-wrap gap-2">
        {OPTIONAL_FORMATS.map((format) => <label key={format} className="inline-flex items-center gap-1.5 rounded-lg bg-sunken px-2.5 py-1.5 ring-1 ring-line">
          <input type="checkbox" checked={format === 'text' || state.inputFormats.includes(format)}
            disabled={format === 'text'} onChange={() => toggleFormat(format)} />
          <span>{t(FORMAT_LABELS[format])}</span>
        </label>)}
      </div>
    </fieldset>
    <div className="set-list">
      <div className="set-row">
        <div><div className="text-fg">{t('工具调用')}</div><small>{t('允许模型在对话中调用工具')}</small></div>
        <button type="button" role="switch" aria-checked={state.supportsTools} aria-label={t('工具调用')} disabled={disabled || pending}
          className="switch" onClick={() => toggle('supportsTools')} />
      </div>
      <div className="set-row">
        <div><div className="text-fg">{t('推理能力')}</div><small>{t('允许选择思考档位')}</small></div>
        <button type="button" role="switch" aria-checked={state.supportsReasoning} aria-label={t('推理能力')} disabled={disabled || pending}
          className="switch" onClick={() => toggle('supportsReasoning')} />
      </div>
      <div className="set-row">
        <div><div className="text-fg">{t('JSON Schema 结构化输出')}</div><small>{t('允许 responseJsonSchema 严格输出')}</small></div>
        <button type="button" role="switch" aria-checked={state.supportsJsonSchemaOutput} aria-label={t('JSON Schema 结构化输出')} disabled={disabled || pending}
          className="switch" onClick={() => toggle('supportsJsonSchemaOutput')} />
      </div>
    </div>
    <div className="flex flex-wrap items-center gap-3">
      <Button type="button" variant="primary" size="sm" disabled={disabled || pending} onClick={() => void save()}>{pending ? t('正在保存…') : t('保存模型能力')}</Button>
      {saved && <span role="status" className="text-[12.5px] text-ok">{t('已保存')}</span>}
      {error && <span role="alert" className="text-[12.5px] text-danger">{error}</span>}
    </div>
  </div>;
}

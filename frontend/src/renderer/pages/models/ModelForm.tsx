import { t } from '../../services/i18n';
import { useState, type FormEvent } from 'react';
import type { CustomModelRequest, CustomModelUpdateRequest, ModelCapabilities, ModelInfo, ProviderState } from '@atlas/backend-adapter';
import { Button } from '../../ui/Button';

/** Everything one model entry needs; empty strings mean "not set". */
export interface ModelFormValues {
  /** Provider-level API base URL (provider form only; saved via PUT /api/providers/{id}/config). */
  providerBaseUrl: string;
  /** Native model id, e.g. deepseek-v4.1-flash. */
  modelId: string;
  displayName: string;
  litellmModel: string;
  /** Per-model base URL override (edit dialog only; empty = follow the provider). */
  baseUrl: string;
  maxOutput: string;
  price: { input: string; output: string; cached_input: string };
  capabilities: { context_window: string; max_output_tokens: string; supports_vision: boolean; supports_tools: boolean; supports_reasoning: boolean; supports_priority_tier: boolean };
}

const numberOrNull = (value: string): number | undefined => {
  const trimmed = value.trim();
  return trimmed === '' || Number.isNaN(Number(trimmed)) ? undefined : Number(trimmed);
};

/** `auto`: only send the flags that are on (new model); `always`: also send false, so checks can be turned off. */
function buildCapabilities(input: ModelFormValues['capabilities'], booleans: 'auto' | 'always'): ModelCapabilities | undefined {
  const context = numberOrNull(input.context_window);
  const max = numberOrNull(input.max_output_tokens);
  const caps: ModelCapabilities = {
    ...(context !== undefined ? { context_window: context } : {}),
    ...(max !== undefined ? { max_output_tokens: max } : {}),
    ...(booleans === 'always' || input.supports_vision ? { supports_vision: input.supports_vision } : {}),
    ...(booleans === 'always' || input.supports_tools ? { supports_tools: input.supports_tools } : {}),
    ...(booleans === 'always' || input.supports_reasoning ? { supports_reasoning: input.supports_reasoning } : {}),
    ...(input.supports_priority_tier ? { service_tiers: ['default', 'priority'] } : {}),
  };
  return Object.keys(caps).length ? caps : undefined;
}

function buildPrice(price: ModelFormValues['price']): CustomModelRequest['price'] | undefined {
  const input = numberOrNull(price.input);
  const output = numberOrNull(price.output);
  const cachedInput = numberOrNull(price.cached_input);
  const entry = {
    ...(input !== undefined ? { input } : {}),
    ...(output !== undefined ? { output } : {}),
    ...(cachedInput !== undefined ? { cached_input: cachedInput } : {}),
  };
  return Object.keys(entry).length ? entry : undefined;
}

/** POST /api/models/custom payload for a model set up through its provider. */
export function buildCreateRequest(provider: ProviderState, values: ModelFormValues): CustomModelRequest {
  const litellm = values.litellmModel.trim() || `${provider.id}/${values.modelId.trim()}`;
  const max = numberOrNull(values.maxOutput);
  const price = buildPrice(values.price);
  const capabilities = buildCapabilities(values.capabilities, 'auto');
  return {
    id: litellm,
    name: values.displayName.trim() || values.modelId.trim(),
    provider: provider.id,
    litellm_model: litellm,
    atlas_provider: provider.atlas_provider,
    native_model: values.modelId.trim(),
    ...(max !== undefined ? { max_output_tokens: max } : {}),
    ...(price ? { price } : {}),
    ...(capabilities ? { capabilities } : {}),
  };
}

/** PUT /api/models/custom/{id} patch; `withBaseUrl` only when the per-model field is on screen. */
export function buildUpdatePatch(model: ModelInfo, values: ModelFormValues, withBaseUrl = true): CustomModelUpdateRequest {
  const max = numberOrNull(values.maxOutput);
  const price = buildPrice(values.price);
  return {
    name: values.displayName.trim() || model.name || model.id,
    ...(withBaseUrl ? { base_url: values.baseUrl.trim() || null } : {}),
    litellm_model: values.litellmModel.trim() || model.litellm_model || model.id,
    native_model: values.modelId.trim() || null,
    atlas_provider: model.atlas_provider ?? null,
    ...(max !== undefined ? { max_output_tokens: max } : {}),
    ...(price ? { price } : {}),
    capabilities: buildCapabilities(values.capabilities, 'always') ?? {},
  };
}

function initialValues(provider?: ProviderState | null, model?: ModelInfo | null): ModelFormValues {
  if (model) {
    const caps = model.capabilities ?? {};
    const price = model.price ?? {};
    const token = (value: number | undefined) => value === undefined || value === null ? '' : String(value);
    return {
      providerBaseUrl: '',
      modelId: model.native_model ?? '',
      displayName: model.name ?? '',
      litellmModel: model.litellm_model ?? model.id,
      baseUrl: model.base_url ?? '',
      maxOutput: token(model.max_output_tokens),
      price: { input: token(price.input), output: token(price.output), cached_input: token(price.cached_input) },
      capabilities: {
        context_window: token(caps.context_window),
        max_output_tokens: token(caps.max_output_tokens),
        supports_vision: Boolean(caps.supports_vision),
        supports_tools: caps.supports_tools ?? true,
        supports_reasoning: caps.supports_reasoning ?? true,
        supports_priority_tier: Array.isArray(caps.service_tiers) && caps.service_tiers.includes('priority'),
      },
    };
  }
  return {
    providerBaseUrl: provider ? (provider.base_url || provider.default_base_url) : '',
    modelId: '', displayName: '', litellmModel: '', baseUrl: '', maxOutput: '',
    price: { input: '', output: '', cached_input: '' },
    capabilities: { context_window: '', max_output_tokens: '', supports_vision: false, supports_tools: true, supports_reasoning: true, supports_priority_tier: false },
  };
}

interface ModelFormProps {
  /** Set in the provider form: shows the provider base URL and suggests `<provider>/<model>`. */
  provider?: ProviderState | null;
  /** Existing model to prefill from; absent = create a new model. */
  model?: ModelInfo | null;
  busy?: boolean;
  disabled?: boolean;
  submitLabel: string;
  /** Resolve true after the values were saved. */
  onSubmit: (values: ModelFormValues) => Promise<boolean>;
}

/** The fields of one model entry: ids, endpoint, price and capabilities. */
export default function ModelForm({ provider, model, busy, disabled, submitLabel, onSubmit }: ModelFormProps) {
  const [values, setValues] = useState<ModelFormValues>(() => initialValues(provider, model));
  const [litellmTouched, setLitellmTouched] = useState(Boolean(model));
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const pending = busy || submitting;
  const field = 'h-9 w-full rounded-lg border border-line bg-sunken px-3 text-[13.5px] text-fg placeholder:text-fg-3 outline-none focus:border-brand';
  const patch = (next: Partial<ModelFormValues>) => setValues((current) => ({ ...current, ...next }));
  const patchCaps = (next: Partial<ModelFormValues['capabilities']>) => setValues((current) => ({ ...current, capabilities: { ...current.capabilities, ...next } }));

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (pending || disabled) return;
    setSaved(false);
    setError('');
    setSubmitting(true);
    try {
      if (await onSubmit(values)) setSaved(true);
      else setError(t("保存失败。检查接口地址和模型标识后重试，已填写的内容仍在这里。"));
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); }
    finally { setSubmitting(false); }
  };

  return <form className="grid gap-4 text-[13px] text-fg-2" onSubmit={(event) => void submit(event)}>
    <fieldset className="grid min-w-0 gap-2">
      <legend className="text-[12px] font-medium text-fg-3">{t(`连接与标识`)}</legend>
      <div className="set-list">
        {provider && <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-provider-base" className="text-fg">{t(`API 地址`)}</label><small>{t(`默认 ${provider.default_base_url}；改回默认再保存即可去掉覆盖。`)}</small></div>
          <span className="w-[240px] min-w-0"><input id="model-provider-base" type="url" value={values.providerBaseUrl} disabled={disabled || pending} className={field}
            onChange={(event) => patch({ providerBaseUrl: event.target.value })} placeholder={provider.default_base_url} /></span>
        </div>}
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-native-id" className="text-fg">{t(`模型 ID`)}</label><small>{provider ? t("服务商原生模型名") : t("原生模型名，可不填")}</small></div>
          <span className="w-[240px] min-w-0"><input id="model-native-id" required={!model} value={values.modelId} disabled={disabled || pending} className={field}
            onChange={(event) => {
              const id = event.target.value;
              patch(provider && !litellmTouched ? { modelId: id, litellmModel: id ? `${provider.id}/${id}` : '' } : { modelId: id });
            }}
            placeholder="deepseek-v4.1-flash" /></span>
        </div>
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-litellm-id" className="text-fg">{t(`LiteLLM 模型名`)}</label><small>{t(`Atlas 路由里使用的完整模型标识`)}</small></div>
          <span className="w-[240px] min-w-0"><input id="model-litellm-id" required value={values.litellmModel} disabled={disabled || pending} className={field}
            onChange={(event) => { setLitellmTouched(true); patch({ litellmModel: event.target.value }); }}
            placeholder={provider ? `${provider.id}/模型ID` : 'provider/model'} /></span>
        </div>
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-display-name" className="text-fg">{t(`显示名称`)}</label><small>{t(`界面里显示的名字；留空用模型 ID`)}</small></div>
          <span className="w-[200px] min-w-0"><input id="model-display-name" value={values.displayName} disabled={disabled || pending} className={field}
            onChange={(event) => patch({ displayName: event.target.value })} placeholder={t("可不填")} /></span>
        </div>
        {!provider && <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-base-url" className="text-fg">{t(`接口地址`)}</label><small>{t(`每模型覆盖，留空则跟随服务商设置`)}</small></div>
          <span className="w-[240px] min-w-0"><input id="model-base-url" type="url" value={values.baseUrl} disabled={disabled || pending} className={field}
            onChange={(event) => patch({ baseUrl: event.target.value })} placeholder={t("留空则跟随服务商设置")} /></span>
        </div>}
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-max-output" className="text-fg">{t(`最长输出`)}</label><small>{t(`token，可不填，默认 16384`)}</small></div>
          <span className="w-[120px] min-w-0"><input id="model-max-output" inputMode="numeric" value={values.maxOutput} disabled={disabled || pending} className={field}
            onChange={(event) => patch({ maxOutput: event.target.value })} placeholder="16384" /></span>
        </div>
      </div>
    </fieldset>

    <fieldset className="grid min-w-0 gap-2">
      <legend className="text-[12px] font-medium text-fg-3">{t(`价格（每百万 token）`)}</legend>
      <div className="set-list">
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-price-input" className="text-fg">{t(`输入价格`)}</label><small>{t(`可不填；缺价格时费用显示为未知`)}</small></div>
          <span className="w-[120px] min-w-0"><input id="model-price-input" inputMode="decimal" value={values.price.input} disabled={disabled || pending} className={field}
            onChange={(event) => patch({ price: { ...values.price, input: event.target.value } })} placeholder={t("可不填")} /></span>
        </div>
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-price-output" className="text-fg">{t(`输出价格`)}</label><small>{t(`可不填`)}</small></div>
          <span className="w-[120px] min-w-0"><input id="model-price-output" inputMode="decimal" value={values.price.output} disabled={disabled || pending} className={field}
            onChange={(event) => patch({ price: { ...values.price, output: event.target.value } })} placeholder={t("可不填")} /></span>
        </div>
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-price-cached" className="text-fg">{t(`缓存命中价格`)}</label><small>{t(`可不填；命中缓存的输入按这个价格估算`)}</small></div>
          <span className="w-[120px] min-w-0"><input id="model-price-cached" inputMode="decimal" value={values.price.cached_input} disabled={disabled || pending} className={field}
            onChange={(event) => patch({ price: { ...values.price, cached_input: event.target.value } })} placeholder={t("可不填")} /></span>
        </div>
      </div>
    </fieldset>

    <fieldset className="grid min-w-0 gap-2">
      <legend className="text-[12px] font-medium text-fg-3">{t(`能力`)}</legend>
      <div className="set-list">
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><div className="text-fg">{t(`视觉（能看图）`)}</div><small>{t(`能读取对话里的图片`)}</small></div>
          <CapabilitySwitch label={t("视觉（能看图）")} checked={values.capabilities.supports_vision} disabled={disabled || pending} onChange={(checked) => patchCaps({ supports_vision: checked })} />
        </div>
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><div className="text-fg">{t(`工具调用`)}</div><small>{t(`允许 Atlas 让它调用工具`)}</small></div>
          <CapabilitySwitch label={t("工具调用")} checked={values.capabilities.supports_tools} disabled={disabled || pending} onChange={(checked) => patchCaps({ supports_tools: checked })} />
        </div>
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><div className="text-fg">{t(`推理（思考档位）`)}</div><small>{t(`支持按档位分配思考量`)}</small></div>
          <CapabilitySwitch label={t("推理（思考档位）")} checked={values.capabilities.supports_reasoning} disabled={disabled || pending} onChange={(checked) => patchCaps({ supports_reasoning: checked })} />
        </div>
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><div className="text-fg">{t(`priority 快速服务档`)}</div><small>{t(`服务商确认支持时再打开`)}</small></div>
          <CapabilitySwitch label={t("priority 快速服务档")} checked={values.capabilities.supports_priority_tier} disabled={disabled || pending} onChange={(checked) => patchCaps({ supports_priority_tier: checked })} />
        </div>
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-context-window" className="text-fg">{t(`上下文窗口`)}</label><small>{t(`token，可不填`)}</small></div>
          <span className="w-[140px] min-w-0"><input id="model-context-window" inputMode="numeric" value={values.capabilities.context_window} disabled={disabled || pending} className={field}
            onChange={(event) => patchCaps({ context_window: event.target.value })} placeholder="128000" /></span>
        </div>
        <div className="set-row settings-adaptive-row">
          <div className="min-w-0"><label htmlFor="model-cap-max-output" className="text-fg">{t(`最大输出`)}</label><small>{t(`token，可不填`)}</small></div>
          <span className="w-[140px] min-w-0"><input id="model-cap-max-output" inputMode="numeric" value={values.capabilities.max_output_tokens} disabled={disabled || pending} className={field}
            onChange={(event) => patchCaps({ max_output_tokens: event.target.value })} placeholder="8192" /></span>
        </div>
      </div>
    </fieldset>

    {error && <p role="alert" className="mt-0 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger [overflow-wrap:anywhere]">{error}</p>}
    <div className="flex flex-wrap items-center gap-3">
      <Button type="submit" variant="primary" size="md" disabled={disabled || pending}>{pending ? t("正在保存…") : submitLabel}</Button>
      {saved && <span role="status" className="text-[12.5px] text-ok">{t(`已保存`)}</span>}
    </div>
  </form>;
}

function CapabilitySwitch({ label, checked, disabled, onChange }: { label: string; checked: boolean; disabled?: boolean; onChange: (checked: boolean) => void }) {
  return <button type="button" role="switch" aria-checked={checked} aria-label={label} disabled={disabled}
    className="switch" onClick={() => onChange(!checked)} />;
}

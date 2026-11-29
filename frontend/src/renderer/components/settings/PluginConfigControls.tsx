import { t } from '../../services/i18n';
/**
 * Per-plugin `userConfig` editor.
 *
 * The manifest declares fields (type/title/description/sensitive/default); the
 * backend private options store holds only the user's overrides and scrubs
 * secret-shaped values. This component is the missing settings entry from
 * ZCode's PluginConfigControls: render the schema, keep sensitive values
 * write-only, allow clearing one override back to the manifest default.
 */
import { useCallback, useEffect, useState } from 'react';
import { Eye, EyeOff, LoaderCircle, Save, Trash2 } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';

export interface PluginConfigOption {
  value: string;
  label: string;
}

export interface PluginConfigField {
  key: string;
  type: 'string' | 'number' | 'integer' | 'boolean' | 'enum' | 'password';
  title: string;
  description?: string;
  required?: boolean;
  sensitive?: boolean;
  default?: string | number | boolean;
  options?: PluginConfigOption[];
}

export interface PluginConfigDocument {
  name: string;
  scope: string;
  options: Record<string, unknown>;
  configured_keys?: string[];
  fields?: PluginConfigField[];
}

type DraftValue = string | boolean;

const fieldClass = 'h-9 w-full rounded-lg border border-line bg-sunken px-3 text-[13px] text-fg placeholder:text-fg-3 outline-none focus:border-brand disabled:opacity-60';

function initialDraft(fields: PluginConfigField[], options: Record<string, unknown>): Record<string, DraftValue> {
  const draft: Record<string, DraftValue> = {};
  for (const field of fields) {
    const current = options[field.key];
    if (field.type === 'boolean') {
      draft[field.key] = typeof current === 'boolean' ? current : Boolean(field.default);
    } else if (current !== undefined && current !== null && !field.sensitive) {
      draft[field.key] = String(current);
    } else {
      draft[field.key] = '';
    }
  }
  return draft;
}

function coerce(field: PluginConfigField, value: DraftValue): unknown {
  if (field.type === 'boolean') return Boolean(value);
  const text = String(value);
  if (field.type === 'number' || field.type === 'integer') {
    if (!text.trim()) return undefined;
    const parsed = Number(text);
    return field.type === 'integer' ? Math.trunc(parsed) : parsed;
  }
  return text;
}

export default function PluginConfigControls({
  apiBaseUrl, pluginName, onSaved,
}: {
  apiBaseUrl: string;
  pluginName: string;
  onSaved?: (message: string) => void;
}) {
  const [fields, setFields] = useState<PluginConfigField[]>([]);
  const [draft, setDraft] = useState<Record<string, DraftValue>>({});
  const [configuredKeys, setConfiguredKeys] = useState<string[]>([]);
  const [clearedKeys, setClearedKeys] = useState<string[]>([]);
  const [visible, setVisible] = useState<Record<string, boolean>>({});
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const document = await api<PluginConfigDocument>(
        apiBaseUrl,
        `/api/plugins/${encodeURIComponent(pluginName)}/config?scope=user`,
      );
      const nextFields = Array.isArray(document.fields) ? document.fields : [];
      setFields(nextFields);
      setDraft(initialDraft(nextFields, document.options ?? {}));
      setConfiguredKeys(Array.isArray(document.configured_keys) ? document.configured_keys : Object.keys(document.options ?? {}));
      setClearedKeys([]);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setLoading(false);
    }
  }, [apiBaseUrl, pluginName]);

  useEffect(() => { void load(); }, [load]);

  const save = async () => {
    if (busy) return;
    setBusy(true);
    setError(''); setNotice('');
    try {
      const options: Record<string, unknown> = {};
      for (const field of fields) {
        if (field.sensitive && clearedKeys.includes(field.key)) continue;
        const value = coerce(field, draft[field.key] ?? '');
        if (value === undefined) continue;
        if (field.sensitive && String(value) === '') continue;
        if (field.type === 'boolean' || String(value) !== '') options[field.key] = value;
      }
      await api(apiBaseUrl, `/api/plugins/${encodeURIComponent(pluginName)}/config`, {
        method: 'PUT',
        json: { scope: 'user', options, clearOptionKeys: clearedKeys, dryRun: false },
      });
      setNotice(t("插件配置已保存。"));
      onSaved?.(t(`${pluginName} 的配置已保存。`));
      setClearedKeys([]);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  };

  const clearField = (field: PluginConfigField) => {
    setClearedKeys((current) => current.includes(field.key) ? current : [...current, field.key]);
    setDraft((current) => ({ ...current, [field.key]: field.type === 'boolean' ? Boolean(field.default) : '' }));
  };

  if (loading) return <p className="m-0 text-[11.5px] text-fg-3">{t("正在读取插件配置…")}</p>;
  if (!fields.length && !configuredKeys.length) {
    return <p className="m-0 text-[11.5px] text-fg-3">{t("该插件没有声明可编辑的用户配置。")}</p>;
  }

  return <section aria-label={t(`${pluginName} 插件配置`)} className="grid gap-2 rounded-lg bg-sunken/60 p-2.5">
    <header className="flex items-center justify-between gap-2">
      <span className="text-[11.5px] font-medium text-fg">{t("插件用户配置")}</span>
      <span className="rounded-md bg-sunken px-1.5 py-0.5 text-[10px] text-fg-3">{t("用户级")} · {configuredKeys.length} {t("项已设置")}</span>
    </header>
    {fields.map((field) => {
      const configured = configuredKeys.includes(field.key);
      const cleared = clearedKeys.includes(field.key);
      return <div key={field.key} data-plugin-config-field={field.key} className="grid gap-1">
        <label className="grid gap-1 text-[11.5px] text-fg-2">
          <span className="flex items-center gap-1.5">
            {field.title || field.key}
            {field.required && <span className="text-danger">*</span>}
            {field.sensitive && <span className="rounded bg-warn-soft px-1 py-0.5 text-[9.5px] text-warn">{t("敏感")}</span>}
            {configured && !cleared && <span className="rounded bg-ok/10 px-1 py-0.5 text-[9.5px] text-ok">{t("已设置")}</span>}
          </span>
          {field.type === 'boolean'
            ? <input aria-label={field.title || field.key} type="checkbox" checked={Boolean(draft[field.key])} disabled={busy}
              onChange={(event) => setDraft((current) => ({ ...current, [field.key]: event.target.checked }))} className="size-4" />
            : field.type === 'enum'
              ? <select aria-label={field.title || field.key} value={String(draft[field.key] ?? '')} disabled={busy}
                onChange={(event) => setDraft((current) => ({ ...current, [field.key]: event.target.value }))} className={fieldClass}>
                <option value="">{t("使用默认值")}</option>
                {(field.options ?? []).map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
              </select>
              : <span className="relative">
                <input aria-label={field.title || field.key} type={field.sensitive && !visible[field.key] ? 'password' : 'text'}
                  value={String(draft[field.key] ?? '')} disabled={busy} placeholder={cleared ? t("将恢复默认值") : field.sensitive ? t("留空表示不修改") : String(field.default ?? '')}
                  onChange={(event) => setDraft((current) => ({ ...current, [field.key]: event.target.value }))}
                  className={cn(fieldClass, field.sensitive && 'pr-9')} />
                {field.sensitive && <button type="button" aria-label={visible[field.key] ? t("隐藏值") : t("显示值")} disabled={busy}
                  onClick={() => setVisible((current) => ({ ...current, [field.key]: !current[field.key] }))}
                  className="absolute right-1.5 top-1.5 grid size-6 place-items-center rounded text-fg-3 hover:bg-hover">
                  {visible[field.key] ? <EyeOff size={13} /> : <Eye size={13} />}
                </button>}
              </span>}
        </label>
        {field.description && <p className="m-0 text-[10.5px] text-fg-3">{field.description}</p>}
        {configured && <button type="button" disabled={busy || cleared} onClick={() => clearField(field)} aria-label={t(`清除 ${field.key} 配置`)} className="justify-self-start text-[10.5px] text-fg-3 underline underline-offset-2 disabled:opacity-50">
          <Trash2 size={10} className="mr-1 inline" />{cleared ? t("已请求清除") : t("清除此配置，恢复默认")}
        </button>}
      </div>;
    })}
    {error && <p role="alert" className="m-0 text-[11.5px] text-danger">{error}</p>}
    {notice && <p role="status" className="m-0 text-[11.5px] text-ok">{notice}</p>}
    <div className="flex justify-end">
      <Button size="sm" variant="primary" disabled={busy} onClick={() => void save()}>
        {busy ? <LoaderCircle className="spin" /> : <Save />}{t("保存插件配置")}
      </Button>
    </div>
  </section>;
}

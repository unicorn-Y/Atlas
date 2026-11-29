import { t } from '../../services/i18n';
import { useEffect, useState, type FormEvent } from 'react';
import { MessageSquareText, Pencil, Plus, Save, Trash2 } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { usePanelAlive } from './panelLifecycle';
import OutputStyleSelector from './OutputStyleSelector';
import {
  BUILT_IN_OUTPUT_STYLES, outputStyleFromSettings, outputStyleNeedsPersona, outputStylePayload,
  type OutputStyleBackendPreset, type OutputStyleDefinition, type OutputStyleId,
} from './outputStyles';

type StoredStyle = {
  id: string;
  name: string;
  description: string;
  persona: string;
  preset: OutputStyleBackendPreset;
  builtin: boolean;
};

type OutputStyleSettings = {
  preset: OutputStyleBackendPreset;
  custom_persona: string;
  active_style?: string;
  style_id?: string;
  /** Multi-style ids in priority order; empty/absent = single active style. */
  enabled_styles?: string[];
  effective_styles?: string[];
  max_custom_persona_chars: number;
  applies_to: 'new_runs';
  styles?: StoredStyle[];
};

const EMPTY_FORM = { id: '', name: '', description: '', persona: '' };

function toDefinition(style: StoredStyle): OutputStyleDefinition {
  return {
    id: style.id,
    label: style.name,
    description: style.description,
    builtIn: style.builtin,
    preset: style.preset,
    persona: style.persona,
  };
}

export default function OutputStyleSettingsPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const alive = usePanelAlive();
  const [settings, setSettings] = useState<OutputStyleSettings | null>(null);
  const [styleId, setStyleId] = useState<OutputStyleId>('default');
  const [enabledStyles, setEnabledStyles] = useState<string[]>([]);
  const [customPersona, setCustomPersona] = useState('');
  const [userStyles, setUserStyles] = useState<StoredStyle[]>([]);
  const [form, setForm] = useState(EMPTY_FORM);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [styleBusy, setStyleBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const applySettings = (result: OutputStyleSettings) => {
    setSettings(result);
    const styles = (result.styles ?? []).filter((item) => !item.builtin);
    setUserStyles(styles);
    const active = result.active_style || result.style_id || '';
    setStyleId(active || outputStyleFromSettings(result.preset, result.custom_persona));
    setEnabledStyles([...(result.enabled_styles ?? [])]);
    setCustomPersona(result.custom_persona);
  };

  const load = async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await api<OutputStyleSettings>(apiBaseUrl, '/api/settings/output-style');
      if (!alive.current) return;
      applySettings(result);
    } catch (reason) {
      if (alive.current) setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      if (alive.current) setLoading(false);
    }
  };

  useEffect(() => { void load(); }, [alive, apiBaseUrl]);

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!settings || saving) return;
    const multi = enabledStyles.length > 0;
    const primary = multi ? enabledStyles[0] : styleId;
    const isUserStyle = userStyles.some((style) => style.id === primary);
    if (primary === 'custom' && !customPersona.trim()) {
      setError(t("请填写自定义 persona 描述。"));
      setMessage(null);
      return;
    }

    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const payload = outputStylePayload(primary, customPersona);
      const updated = await api<OutputStyleSettings>(apiBaseUrl, '/api/settings/output-style', {
        method: 'PUT',
        // A file-backed style is selected by id; built-ins keep the legacy
        // preset/persona payload so old clients and older tests stay valid.
        // Multi-style selection additionally sends the priority-ordered ids.
        json: multi
          ? { ...payload, style_id: enabledStyles[0], enabled_styles: enabledStyles }
          : (isUserStyle ? { ...payload, style_id: styleId } : payload),
      });
      applySettings(updated);
      setMessage(t("已保存，新启动的运行会采用此表达偏好。"));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setSaving(false);
    }
  };

  const toggleEnabledStyle = (id: string) => {
    setEnabledStyles((current) => current.includes(id)
      ? current.filter((item) => item !== id)
      : [...current, id]);
    setError(null);
    setMessage(null);
  };

  const submitStyle = async () => {
    if (styleBusy) return;
    if (!form.name.trim() || !form.persona.trim()) {
      setError(t("自定义风格需要名称和 persona。"));
      return;
    }
    setStyleBusy(true);
    setError(null);
    setMessage(null);
    try {
      const body = {
        name: form.name.trim(),
        description: form.description.trim(),
        persona: form.persona.trim(),
      };
      const result = await api<StoredStyle & { styles?: StoredStyle[] }>(
        apiBaseUrl,
        form.id ? `/api/settings/output-styles/${encodeURIComponent(form.id)}` : '/api/settings/output-styles',
        { method: form.id ? 'PUT' : 'POST', json: body },
      );
      const styles = (result.styles ?? []).filter((item) => !item.builtin);
      setUserStyles(styles);
      setForm(EMPTY_FORM);
      setMessage(form.id ? t("已更新自定义输出风格。") : t("已创建自定义输出风格。"));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setStyleBusy(false);
    }
  };

  const deleteStyle = async (style: StoredStyle) => {
    if (styleBusy) return;
    setStyleBusy(true);
    setError(null);
    try {
      const result = await api<{ styles?: StoredStyle[] }>(
        apiBaseUrl,
        `/api/settings/output-styles/${encodeURIComponent(style.id)}`,
        { method: 'DELETE' },
      );
      setUserStyles((result.styles ?? []).filter((item) => !item.builtin));
      if (styleId === style.id) setStyleId('default');
      if (form.id === style.id) setForm(EMPTY_FORM);
      setMessage(t("已删除自定义输出风格。"));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setStyleBusy(false);
    }
  };

  const maxChars = settings?.max_custom_persona_chars ?? 2000;
  const definitions = userStyles.map(toDefinition);

  return <section data-setting-search-item="profiles.output-style" className="grid max-w-[760px] gap-4 text-[12.5px] text-fg-2" aria-labelledby="output-style-title">
    <header className="grid gap-1">
      <h2 id="output-style-title" className="m-0 flex items-center gap-2 text-[15px] font-semibold text-fg"><MessageSquareText size={17} /> {t("输出风格")}</h2>
      <p className="m-0 text-[12px] text-fg-3">{t(`此用户级偏好用于新运行的表达方式；当前请求、工作区规则和 profile 指令仍然生效。`)}</p>
    </header>

    {loading && <p role="status" className="m-0 text-fg-3">{t(`正在读取输出风格设置…`)}</p>}
    {!loading && error && !settings && <div className="grid gap-2 rounded-xl bg-danger-soft p-3 text-danger" role="alert">
      <p className="m-0">{t(`无法读取输出风格设置：${error}`)}</p>
      <div><Button type="button" size="sm" onClick={() => void load()}>{t(`重试`)}</Button></div>
    </div>}

    {settings && <form onSubmit={(event) => void save(event)} className="grid gap-4">
      <OutputStyleSelector
        value={styleId}
        styles={definitions}
        disabled={loading || saving}
        onChange={(next) => { setStyleId(next); setError(null); setMessage(null); }}
      />

      <fieldset className="m-0 grid gap-2 border-0 p-0">
        <legend className="mb-1 text-[12.5px] font-medium text-fg">{t("同时启用多个风格（可选）")}</legend>
        <p className="m-0 text-[11.5px] text-fg-3">{t("勾选顺序就是组合优先级：冲突时排在前面的风格优先。未勾选时沿用上方单一风格。")}</p>
        <div className="grid gap-1.5 sm:grid-cols-2">
          {[...BUILT_IN_OUTPUT_STYLES.filter((item) => item.id !== 'custom'), ...definitions].map((option) => {
            const priority = enabledStyles.indexOf(option.id);
            return <label key={option.id} data-output-style-toggle={option.id}
              className={cn('flex cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-[12px]',
                priority >= 0 ? 'bg-brand-soft text-fg' : 'bg-sunken text-fg-2 hover:bg-hover')}>
              <input type="checkbox" checked={priority >= 0} disabled={loading || saving}
                onChange={() => toggleEnabledStyle(option.id)} />
              <span className="min-w-0 flex-1 truncate">{t(option.label)}</span>
              {priority >= 0 && <span className="rounded-full bg-surface px-1.5 py-0.5 text-[10px] text-brand">{t(`优先级 ${priority + 1}`)}</span>}
            </label>;
          })}
        </div>
      </fieldset>

      {outputStyleNeedsPersona(styleId) && <label className="grid gap-1.5">
        <span className="font-medium text-fg">{t(`Persona 描述`)}</span>
        <textarea
          aria-label={t("自定义输出风格 persona")}
          value={customPersona}
          onChange={(event) => { setCustomPersona(event.target.value); setError(null); setMessage(null); }}
          maxLength={maxChars}
          rows={5}
          placeholder={t("例如：语气自然友好，先概述结论，再用短段落解释关键点。")}
          className="min-h-28 resize-y rounded-[9px] bg-sunken px-3 py-2 text-[13px] leading-relaxed text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)] disabled:opacity-60"
          disabled={saving}
        />
        <span className="text-right text-[11.5px] text-fg-3">{customPersona.length} / {maxChars}</span>
      </label>}

      <div className="flex flex-wrap items-center gap-3">
        <Button type="submit" variant="primary" disabled={loading || saving}>
          <Save />{saving ? t("保存中…") : t("保存输出风格")}
        </Button>
        {message && <span role="status" className="text-[12px] text-brand">{message}</span>}
      </div>
    </form>}

    {error && settings && <p role="alert" className="m-0 whitespace-pre-wrap text-[12px] text-danger">{error}</p>}

    {settings && <section className="grid gap-2 border-t border-line pt-3" aria-labelledby="custom-output-styles-title">
      <header className="flex items-center justify-between gap-2">
        <h3 id="custom-output-styles-title" className="m-0 text-[13px] font-semibold text-fg">{t("自定义风格文件")}</h3>
        <span className="text-[11px] text-fg-3">{t("保存在 ~/.claude/output-styles")}</span>
      </header>
      {!userStyles.length && <p className="m-0 text-[11.5px] text-fg-3">{t("还没有自定义风格文件。下面可以新建一个。")}</p>}
      {userStyles.map((style) => <div key={style.id} data-output-style-row={style.id} className="flex flex-wrap items-center gap-2 rounded-lg bg-sunken px-2.5 py-1.5">
        <span className="min-w-0 flex-1 truncate font-medium text-fg" title={style.description || style.name}>{style.name}</span>
        <span className="max-w-[36ch] truncate text-[11px] text-fg-3">{style.description}</span>
        {styleId === style.id && <span className="rounded-full bg-brand-soft px-1.5 py-0.5 text-[10px] text-brand">{t("当前")}</span>}
        <button type="button" disabled={styleBusy} aria-label={t(`编辑 ${style.name}`)} onClick={() => setForm({ id: style.id, name: style.name, description: style.description, persona: style.persona })}
          className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><Pencil size={12} /></button>
        <button type="button" disabled={styleBusy} aria-label={t(`删除 ${style.name}`)} onClick={() => void deleteStyle(style)}
          className="grid size-6 place-items-center rounded text-fg-3 hover:bg-danger-soft hover:text-danger disabled:opacity-40"><Trash2 size={12} /></button>
      </div>)}
      <div className="grid gap-2 rounded-xl bg-sunken p-3">
        <div className="flex flex-wrap gap-2">
          <input aria-label={t("自定义风格名称")} value={form.name} onChange={(event) => setForm((current) => ({ ...current, name: event.target.value }))}
            placeholder={t("风格名称")} maxLength={80} className="h-8 min-w-40 flex-1 rounded-lg bg-surface px-2 text-[12px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
          <input aria-label={t("自定义风格说明")} value={form.description} onChange={(event) => setForm((current) => ({ ...current, description: event.target.value }))}
            placeholder={t("一句话说明（可选）")} maxLength={240} className="h-8 min-w-48 flex-[2] rounded-lg bg-surface px-2 text-[12px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
        </div>
        <textarea aria-label={t("自定义风格 persona")} value={form.persona} onChange={(event) => setForm((current) => ({ ...current, persona: event.target.value }))}
          placeholder={t("这个风格希望模型如何表达？")} rows={3} maxLength={maxChars}
          className="min-h-16 resize-y rounded-lg bg-surface px-2 py-1.5 text-[12px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" size="sm" variant="secondary" disabled={styleBusy} onClick={() => void submitStyle()}>
            {form.id ? <Save /> : <Plus />}{form.id ? t("保存风格文件") : t("新建风格文件")}
          </Button>
          {form.id && <Button type="button" size="sm" variant="ghost" onClick={() => setForm(EMPTY_FORM)}>{t("取消编辑")}</Button>}
          <span className="text-[11px] text-fg-3">{t("名称和 persona 必填；保存后可在上方选择并设为当前风格。")}</span>
        </div>
      </div>
    </section>}
  </section>;
}
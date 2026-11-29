import { useState } from 'react';
import { RotateCcw, Send, SlidersHorizontal } from 'lucide-react';
import type { GenUiTweakGroup } from './GenUiFrame';

export type GenUiTweakValues = Record<string, string | number | boolean>;

function originalValues(groups: GenUiTweakGroup[]): GenUiTweakValues {
  return Object.fromEntries(groups.flatMap((group) => group.controls.map((control) => [control.id, control.value])));
}

/** Editable design controls reported by the sandboxed page via `registerTweaks`. */
export default function TweakPanel({ groups, values, previewOriginal, busy, error, onChange, onPreviewOriginal, onSubmit }: {
  groups: GenUiTweakGroup[];
  values: GenUiTweakValues;
  previewOriginal: boolean;
  busy?: boolean;
  error?: string;
  onChange: (values: GenUiTweakValues) => void;
  onPreviewOriginal: (original: boolean) => void;
  onSubmit: (values: GenUiTweakValues) => void;
}) {
  const [localError, setLocalError] = useState('');
  if (!groups.length) return null;
  const change = (id: string, value: string | number | boolean) => onChange({ ...values, [id]: value });
  const submit = () => {
    setLocalError('');
    try { onSubmit(values); } catch (reason) { setLocalError(reason instanceof Error ? reason.message : String(reason)); }
  };
  return <div data-testid="gen-ui-tweaks" className="max-h-[40vh] space-y-3 overflow-y-auto border-t border-line p-3 text-[12px]">
    <div className="flex items-center gap-2 text-[12px] font-medium text-fg"><SlidersHorizontal size={13} className="text-brand" />{groups.length > 1 ? '设计调整' : groups[0].title}</div>
    {groups.map((group, groupIndex) => <fieldset key={`${groupIndex}:${group.title}`} className="m-0 min-w-0 space-y-2 border-0 p-0">
      {groups.length > 1 && <legend className="mb-1 p-0 text-[11.5px] font-medium text-fg-2">{group.title}</legend>}
      <div className="grid gap-2 sm:grid-cols-2">
        {group.controls.map((control) => <label key={control.id} className="flex min-w-0 items-center gap-2">
          <span className="min-w-16 shrink-0 text-[11.5px] text-fg-2">{control.label}</span>
          {control.type === 'select'
            ? <select aria-label={control.label} className="min-w-0 flex-1 rounded-md border border-line bg-surface px-2 py-1 text-[12px] text-fg" value={String(values[control.id] ?? control.value)} onChange={(event) => change(control.id, event.target.value)}>
              {(control.options ?? []).map((option) => {
                const value = typeof option === 'string' ? option : option.value;
                const label = typeof option === 'string' ? option : option.label;
                return <option key={value} value={value}>{label}</option>;
              })}
            </select>
            : control.type === 'toggle'
              ? <input aria-label={control.label} type="checkbox" checked={Boolean(values[control.id] ?? control.value)} onChange={(event) => change(control.id, event.target.checked)} />
              : <input
                aria-label={control.label}
                type={control.type === 'color' ? 'color' : 'range'}
                className="min-w-0 flex-1 accent-brand"
                value={String(values[control.id] ?? control.value)}
                {...(control.type === 'slider' ? { min: control.min, max: control.max, step: control.step ?? 1 } : {})}
                onChange={(event) => change(control.id, control.type === 'slider' ? Number(event.target.value) : event.target.value)}
              />}
          {control.type === 'slider' && <output className="w-10 shrink-0 text-right text-[11px] tabular-nums text-fg-3">{String(values[control.id] ?? control.value)}{control.unit ?? ''}</output>}
        </label>)}
      </div>
    </fieldset>)}
    <div className="flex flex-wrap items-center gap-2">
      <button type="button" onClick={() => onChange(originalValues(groups))} className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover"><RotateCcw size={12} />重置</button>
      <button type="button" aria-pressed={previewOriginal} onClick={() => onPreviewOriginal(!previewOriginal)} className="rounded-md px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover">{previewOriginal ? '预览调整后' : '预览原始'}</button>
      <button type="button" disabled={busy} onClick={submit} className="ml-auto inline-flex items-center gap-1 rounded-md bg-brand px-2.5 py-1 text-[11.5px] font-medium text-on-primary hover:brightness-110 disabled:opacity-50"><Send size={12} />提交设计变更</button>
    </div>
    {(error || localError) && <p role="alert" className="m-0 text-[11.5px] text-danger">{error || localError}</p>}
  </div>;
}

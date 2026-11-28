import { t } from '../services/i18n';
import { useEffect, useState, type FormEvent } from 'react';
import { ArrowDown, ArrowUp } from 'lucide-react';
import { api } from '../services/api';
import { Button } from '../ui/Button';
import { EditorDialog } from '../ui/EditorDialog';

interface FallbackPayload { models: string[]; chain: string[] }
const message = (error: unknown) => error instanceof Error ? error.message : String(error);

export default function FallbackModelsDialog({ apiBaseUrl, currentModel, onClose, onToast }: {
  apiBaseUrl: string; currentModel: string; onClose: () => void; onToast: (message: string) => void;
}) {
  const [config, setConfig] = useState<FallbackPayload | null>(null);
  const [chain, setChain] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [retry, setRetry] = useState(0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    let stale = false;
    setLoading(true);
    setError('');
    void api<FallbackPayload>(apiBaseUrl, '/api/models/fallback').then(result => {
      if (!stale) { setConfig(result); setChain(result.chain); }
    }).catch(cause => { if (!stale) setError(message(cause)); })
      .finally(() => { if (!stale) setLoading(false); });
    return () => { stale = true; };
  }, [apiBaseUrl, retry]);

  const toggle = (id: string) => setChain(items => items.includes(id) ? items.filter(item => item !== id) : [...items, id]);
  const move = (index: number, offset: number) => setChain(items => {
    const nextIndex = index + offset;
    if (nextIndex < 0 || nextIndex >= items.length) return items;
    const next = [...items];
    [next[index], next[nextIndex]] = [next[nextIndex], next[index]];
    return next;
  });

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!config || saving) return;
    setSaving(true);
    setError('');
    try {
      await api(apiBaseUrl, '/api/models/fallback', { method: 'PUT', json: { chain } });
      onToast(t("备用模型顺序已保存"));
      onClose();
    } catch (cause) { setError(message(cause)); }
    finally { setSaving(false); }
  };
  const visible = (config?.models ?? []).filter(id => id !== currentModel);
  const ordered = [...chain.filter(id => visible.includes(id)), ...visible.filter(id => !chain.includes(id))];

  return <EditorDialog title={t("备用模型链")} description={'主模型为 ' + (currentModel || '自动选择') + '。失败时会按下方顺序尝试已选模型。'}
    onClose={onClose} onSubmit={(event) => void save(event)} submitLabel={t("保存顺序")} busy={saving} submitDisabled={loading || !config} error={error}>
    {loading && <p role="status" className="m-0 text-[13px] text-fg-2">{t(`正在读取备用模型…`)}</p>}
    {!loading && !config && <Button size="sm" variant="secondary" onClick={() => setRetry(value => value + 1)}>{t(`重试读取`)}</Button>}
    {!loading && config && (ordered.length ? <ul className="m-0 grid list-none gap-2 p-0">
      {ordered.map(id => {
        const index = chain.indexOf(id);
        return <li key={id} className="flex min-w-0 flex-wrap items-center gap-2 rounded-lg bg-sunken px-3 py-2">
          <label className="flex min-w-0 flex-1 items-center gap-2 text-[13px] text-fg">
            <input type="checkbox" className="shrink-0 accent-brand" aria-label={'使用 ' + id + ' 作为备用模型'} checked={index >= 0} onChange={() => toggle(id)} />
            <span className="min-w-0 [overflow-wrap:anywhere]">{id}</span>
          </label>
          {index >= 0 && <div className="flex items-center gap-1">
            <span className="mr-1 text-[11.5px] tabular-nums text-fg-2">{t(`第 ${index + 1} 顺位`)}</span>
            <Button size="icon-sm" variant="ghost" aria-label={id + ' 上移'} disabled={index === 0} onClick={() => move(index, -1)}><ArrowUp /></Button>
            <Button size="icon-sm" variant="ghost" aria-label={id + ' 下移'} disabled={index === chain.length - 1} onClick={() => move(index, 1)}><ArrowDown /></Button>
          </div>}
        </li>;
      })}
    </ul> : <div className="rounded-lg bg-sunken p-3 text-[13px] text-fg-2">{t(`还没有可用的备用模型。配置其他模型后即可在这里选择。`)}</div>)}
  </EditorDialog>;
}
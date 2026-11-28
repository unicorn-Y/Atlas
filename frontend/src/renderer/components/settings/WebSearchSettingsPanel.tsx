import { localizeTable, t } from '../../services/i18n';
import { useEffect, useMemo, useState } from 'react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';

type ProviderRow = { id: string; label: string; available: boolean };
type SourceMap = Record<string, 'user-settings' | 'atlas.toml' | 'default'>;
interface Payload {
  search_provider: string;
  source: SourceMap;
  providers: ProviderRow[];
  deepseek: {
    base_url: string; search_base_url: string; model: string;
    max_uses: number; search_count: number; key_present: boolean;
  };
  defaults: { deepseek_base_url: string; deepseek_search_base_url: string };
  descriptions: Record<string, string>;
}

const DEEPSEEK_OFFICIAL = 'deepseek-official';
const DEEPSEEK_SEARCH_API = 'deepseek-search-api';

const SOURCE_LABEL: Record<string, string> = localizeTable({
  'user-settings': '界面设置', 'atlas.toml': 'atlas.toml', default: '默认值',
});

function Field(props: {
  label: string; hint?: string; value: string; placeholder?: string;
  onChange: (value: string) => void; type?: 'text' | 'number';
}) {
  return <label className="grid max-w-xl gap-1 text-[11px] text-fg-3">
    {props.label}
    <input type={props.type ?? 'text'} value={props.value} placeholder={props.placeholder}
      aria-label={props.label}
      onChange={(event) => props.onChange(event.target.value)}
      className="h-8 rounded-lg bg-sunken px-2 font-mono text-[12px] text-fg" />
    {props.hint && <span className="text-[10.5px] text-fg-3">{props.hint}</span>}
  </label>;
}

/** 设置 → 网页搜索：按模型路由自动选择，或手动固定一个提供方。 */
export default function WebSearchSettingsPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [state, setState] = useState<Payload | null>(null);
  const [provider, setProvider] = useState('');
  const [baseUrl, setBaseUrl] = useState('');
  const [searchBaseUrl, setSearchBaseUrl] = useState('');
  const [model, setModel] = useState('');
  const [maxUses, setMaxUses] = useState('5');
  const [searchCount, setSearchCount] = useState('10');
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);

  const apply = (value: Payload) => {
    setState(value);
    setProvider(value.search_provider);
    setBaseUrl(value.deepseek.base_url);
    setSearchBaseUrl(value.deepseek.search_base_url);
    setModel(value.deepseek.model);
    setMaxUses(String(value.deepseek.max_uses));
    setSearchCount(String(value.deepseek.search_count));
  };
  useEffect(() => {
    let active = true;
    void api<Payload>(apiBaseUrl, '/api/websearch/settings').then((value) => { if (active) apply(value); })
      .catch((error: unknown) => { if (active) setMessage(error instanceof Error ? error.message : String(error)); });
    return () => { active = false; };
  }, [apiBaseUrl]);

  const selected = useMemo(() => state?.providers.find((item) => item.id === provider), [state, provider]);
  const save = async () => {
    setBusy(true); setMessage('');
    try {
      const value = await api<Payload>(apiBaseUrl, '/api/websearch/settings', {
        method: 'PUT',
        json: {
          search_provider: provider,
          deepseek_base_url: baseUrl,
          deepseek_search_base_url: searchBaseUrl,
          deepseek_model: model,
          deepseek_max_uses: Number(maxUses) || 5,
          deepseek_search_count: Number(searchCount) || 10,
        },
      });
      apply(value);
      setMessage(t("已保存到本机界面设置；下一次搜索生效。"));
    } catch (error) { setMessage(error instanceof Error ? error.message : String(error)); }
    finally { setBusy(false); }
  };

  if (!state) {
    return <p className="m-0 text-[13px] text-fg-3">{message || t("加载中…")}</p>;
  }

  return <div className="grid gap-3">
    <section className="grid gap-2 rounded-xl border border-line bg-panel p-3" aria-label={t("网页搜索提供方")}>
      <div>
        <h4 className="m-0 text-[12.5px] font-semibold text-fg">{t(`网页搜索提供方`)}</h4>
        <p className="m-0 mt-1 text-[11px] text-fg-3">
          {t("自动选择时，由发起搜索的模型路由决定首选：DeepSeek 官方模型（含账户路由）首选\n          「DeepSeek 服务端搜索」，其它或未知模型首选「DeepSeek Search API」。\n          手动选择会固定使用该提供方；它不可用时搜索直接报错，Atlas 不会改投其它服务。")}
        </p>
      </div>
      <label className="grid max-w-xl gap-1 text-[11px] text-fg-3">{t("搜索提供方")}
        <select aria-label={t("网页搜索提供方")} value={provider} onChange={(event) => setProvider(event.target.value)}
          className="h-8 rounded-lg bg-sunken px-2 text-[12px] text-fg">
          <option value="">{t(`自动选择（按模型路由）`)}</option>
          {state.providers.map((item) => <option key={item.id} value={item.id}>
            {item.label}{item.available ? '' : t("（当前不可用）")}
          </option>)}
        </select>
      </label>
      <p className="m-0 text-[10.5px] text-fg-3">{t(`
 当前来源：${SOURCE_LABEL[state.source.search_provider] ?? state.source.search_provider}
 ${!provider && t(" · 自动选择不显示固定提供方面板；选中某个提供方后再改它的设置")}
 `)}</p>
      {selected && <p className="m-0 text-[10.5px] text-fg-3">{state.descriptions[selected.id] ?? ''}</p>}
    </section>

    {!provider && <section className="grid gap-1.5 rounded-xl border border-line bg-panel p-3" aria-label={t("自动选择的规则")}>
      <h4 className="m-0 text-[12.5px] font-semibold text-fg">{t(`自动选择怎么选`)}</h4>
      <ul className="m-0 grid list-disc gap-1 pl-5 text-[11.5px] text-fg-2">
        <li>{t(`官方 DeepSeek 路由：首选 DeepSeek 服务端搜索。它不按次收费，但每次搜索都会额外消耗模型 token。`)}</li>
        <li>{t(`其它或未知路由：首选 DeepSeek Search API。它按次收费，不启动模型回合。`)}</li>
        <li>{t(`首选提供方不可用或失败时，按 Atlas 已配置的搜索提供方顺序继续回退；没有任何可用提供方时返回明确错误。`)}</li>
      </ul>
      <p className="m-0 text-[10.5px] text-fg-3">{t(`
 DeepSeek 密钥：${state.deepseek.key_present ? t("已配置") : t("未配置")}（来自 [web.keys] deepseek、
 环境变量 DEEPSEEK_API_KEY，或模型设置里保存的 DeepSeek 密钥）。密钥原文不会显示在这里。
 `)}</p>
    </section>}

    {provider === DEEPSEEK_OFFICIAL && <section className="grid gap-2 rounded-xl border border-line bg-panel p-3" aria-label={t("DeepSeek 服务端搜索设置")}>
      <h4 className="m-0 text-[12.5px] font-semibold text-fg">{t(`DeepSeek 服务端搜索`)}</h4>
      <p className="m-0 text-[11px] text-fg-3">{t(`搜索不按次收费，但每次搜索都会额外消耗模型 token。搜索 endpoint 与对话模型分开配置。`)}</p>
      <Field label="Base URL" value={baseUrl} placeholder={state.defaults.deepseek_base_url}
        hint={t(`默认 ${state.defaults.deepseek_base_url}；请求时会追加 /messages`)} onChange={setBaseUrl} />
      <Field label={t("模型")} value={model} placeholder="deepseek-v4-flash" onChange={setModel} />
      <Field label={t("每次请求最多搜索次数")} value={maxUses} type="number" onChange={setMaxUses} />
    </section>}

    {provider === DEEPSEEK_SEARCH_API && <section className="grid gap-2 rounded-xl border border-line bg-panel p-3" aria-label={t("DeepSeek Search API 设置")}>
      <h4 className="m-0 text-[12.5px] font-semibold text-fg">DeepSeek Search API</h4>
      <p className="m-0 text-[11px] text-fg-3">{t(`按次收费，由 DeepSeek API Key 支付；不启动额外的模型回合。`)}</p>
      <Field label="Base URL" value={searchBaseUrl} placeholder={state.defaults.deepseek_search_base_url}
        hint={t(`默认 ${state.defaults.deepseek_search_base_url}；请求时会追加 /search`)} onChange={setSearchBaseUrl} />
      <Field label={t("每次结果数")} value={searchCount} type="number" onChange={setSearchCount} />
    </section>}

    <div className="flex items-center gap-2">
      <Button disabled={busy} onClick={() => void save()}>{busy ? t("保存中…") : t("保存网页搜索设置")}</Button>
      {message && <span role="status" className="text-[10.5px] text-fg-3">{message}</span>}
    </div>
  </div>;
}
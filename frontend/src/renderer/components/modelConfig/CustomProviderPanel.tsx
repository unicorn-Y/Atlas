import { t } from '../../services/i18n';
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import type { ProviderState } from '@atlas/backend-adapter';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';

export interface ProviderTemplate {
  id: string;
  label: string;
  api_mode: string;
  default_base_url: string;
  auth_type?: string;
}

export interface ProviderAccountState {
  provider_id: string;
  connected: boolean;
  entitlement?: string | null;
  label?: string | null;
  oauth_supported?: boolean;
  message?: string;
}

const API_MODES = ['openai', 'chat_completions', 'anthropic_messages', 'codex_responses', 'bedrock_converse', 'gemini_native'] as const;
const fieldClass = 'h-9 w-full rounded-lg border border-line bg-sunken px-2.5 text-[12.5px] text-fg outline-none focus:border-brand';

export interface CustomProviderDraft {
  id: string;
  label: string;
  api_mode: string;
  default_base_url: string;
  template: string;
}

export const EMPTY_PROVIDER_DRAFT: CustomProviderDraft = {
  id: '', label: '', api_mode: 'openai', default_base_url: '', template: 'custom',
};

/** Normalize a draft before POST /api/providers/custom; throws on missing required fields. */
export function providerDraftPayload(draft: CustomProviderDraft): CustomProviderDraft {
  const id = draft.id.trim().toLowerCase();
  const label = draft.label.trim();
  if (!/^[a-z0-9][a-z0-9._-]{0,63}$/.test(id)) throw new Error(t('服务商 ID 只能包含小写字母、数字、点、下划线和连字符'));
  if (!label) throw new Error(t('服务商名称不能为空'));
  return {
    id,
    label,
    api_mode: API_MODES.includes(draft.api_mode as (typeof API_MODES)[number]) ? draft.api_mode : 'openai',
    default_base_url: draft.default_base_url.trim().replace(/\/$/, ''),
    template: draft.template || 'custom',
  };
}

/**
 * Custom-provider lifecycle and account connection surface (provider-settings
 * parity). Built-in catalog rows stay read-only; a user-created provider is a
 * first-class row that model forms and the registry both understand.
 */
export default function CustomProviderPanel({
  apiBaseUrl,
  providers,
  onChanged,
}: {
  apiBaseUrl: string;
  providers: ProviderState[];
  onChanged: () => void;
}) {
  const [templates, setTemplates] = useState<ProviderTemplate[]>([]);
  const [draft, setDraft] = useState<CustomProviderDraft>(EMPTY_PROVIDER_DRAFT);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [accountProviderId, setAccountProviderId] = useState('');
  const [account, setAccount] = useState<ProviderAccountState | null>(null);
  const [accessToken, setAccessToken] = useState('');

  const customProviders = providers.filter((provider) => (provider as ProviderState & { custom?: boolean }).custom === true);

  useEffect(() => {
    let cancelled = false;
    void api<ProviderTemplate[]>(apiBaseUrl, '/api/provider-templates')
      .then((rows) => { if (!cancelled) setTemplates(rows); })
      .catch((cause) => { if (!cancelled) setError(cause instanceof Error ? cause.message : String(cause)); });
    return () => { cancelled = true; };
  }, [apiBaseUrl]);

  useEffect(() => {
    if (!accountProviderId && providers.length) setAccountProviderId(providers[0].id);
  }, [accountProviderId, providers]);

  const loadAccount = useCallback(async (providerId: string) => {
    if (!providerId) { setAccount(null); return; }
    try {
      setAccount(await api<ProviderAccountState>(apiBaseUrl, `/api/providers/${encodeURIComponent(providerId)}/account`));
    } catch (cause) {
      setAccount(null);
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  }, [apiBaseUrl]);
  useEffect(() => { void loadAccount(accountProviderId); }, [accountProviderId, loadAccount]);

  const createProvider = async (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const payload = providerDraftPayload(draft);
      await api(apiBaseUrl, '/api/providers/custom', { method: 'POST', json: payload });
      setDraft(EMPTY_PROVIDER_DRAFT);
      setNotice(t('自定义服务商已创建；现在可以为它添加密钥和模型。'));
      onChanged();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  };

  const deleteProvider = async (providerId: string) => {
    if (busy) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await api(apiBaseUrl, `/api/providers/custom/${encodeURIComponent(providerId)}`, { method: 'DELETE' });
      setNotice(t('自定义服务商已删除。'));
      onChanged();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  };

  const connectAccount = async (event: FormEvent) => {
    event.preventDefault();
    if (!accountProviderId || busy) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await api(apiBaseUrl, `/api/providers/${encodeURIComponent(accountProviderId)}/account/connect`, {
        method: 'POST',
        json: { access_token: accessToken.trim(), label: 'OAuth 访问令牌' },
      });
      setAccessToken('');
      setNotice(t('账号访问令牌已保存到系统凭据库。'));
      await loadAccount(accountProviderId);
      onChanged();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  };

  const disconnectAccount = async () => {
    if (!accountProviderId || busy) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await api(apiBaseUrl, `/api/providers/${encodeURIComponent(accountProviderId)}/account/disconnect`, { method: 'POST' });
      setNotice(t('账号连接状态已断开；已保存的密钥不会被删除。'));
      await loadAccount(accountProviderId);
      onChanged();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  };

  const chooseTemplate = (templateId: string) => {
    const template = templates.find((item) => item.id === templateId);
    setDraft((current) => ({
      ...current,
      template: templateId,
      api_mode: template?.api_mode || current.api_mode,
      default_base_url: template?.default_base_url || current.default_base_url,
    }));
  };

  return <div className="grid gap-4">
    <div>
      <h2 className="m-0">{t('自定义服务商')}</h2>
      <p className="m-0 mt-1 text-[12px] text-fg-2">{t('按模板创建服务商（名称、API 格式、服务地址），然后像内置服务商一样添加密钥和模型。')}</p>
    </div>
    {customProviders.length > 0 && <div className="set-list">
      {customProviders.map((provider) => <div className="set-row" key={provider.id}>
        <div className="min-w-0">
          <div className="truncate text-fg">{provider.label}</div>
          <small>{provider.id} · {provider.api_mode} · {provider.configured ? t('已配置') : t('未配置')}</small>
        </div>
        <Button type="button" variant="secondary" size="sm" disabled={busy} onClick={() => void deleteProvider(provider.id)}>{t('删除')}</Button>
      </div>)}
    </div>}
    <form className="grid gap-2 sm:grid-cols-2" onSubmit={createProvider}>
      <label className="grid gap-1 text-[12px] text-fg-3">{t('模板')}
        <select aria-label={t('服务商模板')} className={fieldClass} value={draft.template} onChange={(event) => chooseTemplate(event.target.value)}>
          {templates.map((template) => <option key={template.id} value={template.id}>{template.label}（{template.api_mode}）</option>)}
        </select>
      </label>
      <label className="grid gap-1 text-[12px] text-fg-3">{t('服务商 ID')}
        <input aria-label={t('自定义服务商 ID')} className={fieldClass} value={draft.id} onChange={(event) => setDraft({ ...draft, id: event.target.value })} placeholder="corp-gateway" />
      </label>
      <label className="grid gap-1 text-[12px] text-fg-3">{t('显示名称')}
        <input aria-label={t('自定义服务商名称')} className={fieldClass} value={draft.label} onChange={(event) => setDraft({ ...draft, label: event.target.value })} placeholder="公司网关" />
      </label>
      <label className="grid gap-1 text-[12px] text-fg-3">{t('API 格式')}
        <select aria-label={t('自定义服务商 API 格式')} className={fieldClass} value={draft.api_mode} onChange={(event) => setDraft({ ...draft, api_mode: event.target.value })}>
          {API_MODES.map((mode) => <option key={mode} value={mode}>{mode}</option>)}
        </select>
      </label>
      <label className="grid gap-1 text-[12px] text-fg-3 sm:col-span-2">{t('服务地址')}
        <input aria-label={t('自定义服务商地址')} className={fieldClass} value={draft.default_base_url} onChange={(event) => setDraft({ ...draft, default_base_url: event.target.value })} placeholder="https://llm.example.com/v1" />
      </label>
      <div className="sm:col-span-2"><Button type="submit" variant="primary" size="sm" disabled={busy}>{busy ? t('正在保存…') : t('创建服务商')}</Button></div>
    </form>
    <div className="border-t border-line pt-4">
      <h3 className="m-0 text-[13px] font-semibold text-heading">{t('账号连接')}</h3>
      <p className="mb-2 mt-1 text-[12px] text-fg-3">{t('OAuth/订阅访问令牌保存在系统凭据库，不写入设置文件。')}</p>
      <div className="grid gap-2 sm:grid-cols-[minmax(0,220px)_minmax(0,1fr)]">
        <select aria-label={t('选择账号服务商')} className={fieldClass} value={accountProviderId} onChange={(event) => setAccountProviderId(event.target.value)}>
          {providers.map((provider) => <option key={provider.id} value={provider.id}>{provider.label}</option>)}
        </select>
        <div className="flex items-center gap-2 text-[12px] text-fg-2">
          <span className={account?.connected ? 'text-ok' : 'text-fg-3'}>{account?.connected ? t('已连接') : t('未连接')}</span>
          {account?.connected && <Button type="button" variant="secondary" size="sm" disabled={busy} onClick={() => void disconnectAccount()}>{t('断开')}</Button>}
        </div>
      </div>
      <form className="mt-2 flex flex-wrap items-center gap-2" onSubmit={connectAccount}>
        <input aria-label={t('OAuth 访问令牌')} type="password" autoComplete="new-password" className={`${fieldClass} min-w-[240px] flex-1`}
          value={accessToken} onChange={(event) => setAccessToken(event.target.value)} placeholder={t('粘贴服务商签发的访问令牌')} />
        <Button type="submit" variant="secondary" size="sm" disabled={busy || !accessToken.trim()}>{t('连接账号')}</Button>
      </form>
      {account?.message && <p className="mb-0 mt-1 text-[11.5px] text-fg-3">{account.message}</p>}
    </div>
    {notice && <p role="status" className="m-0 text-[12.5px] text-ok">{notice}</p>}
    {error && <p role="alert" className="m-0 text-[12.5px] text-danger">{error}</p>}
  </div>;
}

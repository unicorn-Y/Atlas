import { t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { usePanelAlive } from '../settings/panelLifecycle';

export interface ModelConfigRulesPayload {
  version: number;
  rules: Record<string, unknown>;
  builtin_rule_count: number;
}

const EXAMPLE = `{
  "personalProviderModelRules": [
    {
      "id": "my-model-pdf",
      "provider": "deepseek",
      "modelMatch": "^deepseek-v4",
      "properties": {
        "inputFormat": ["text", "image", "pdf"],
        "supportsJsonSchemaOutput": true,
        "optionSpecs": {
          "reasoningLevel": {
            "values": ["low", "high"],
            "map": { "reasoning_effort": { "expr": "reasoningLevel" } }
          }
        }
      }
    }
  ]
}`;

export function rulesDocumentText(rules: Record<string, unknown>): string {
  const document = { ...rules };
  delete document.version;
  return Object.keys(document).length ? JSON.stringify(document, null, 2) : EXAMPLE;
}

/**
 * Advanced editor for user model config rules. The backend validates the
 * document and rejects unknown fields / malformed regex before saving, so a
 * bad rule can never reach request shaping.
 */
export default function ModelConfigRulesPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const alive = usePanelAlive();
  const [text, setText] = useState('');
  const [builtinCount, setBuiltinCount] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const payload = await api<ModelConfigRulesPayload>(apiBaseUrl, '/api/models/config-rules');
      if (!alive.current) return;
      setText(rulesDocumentText(payload.rules));
      setBuiltinCount(payload.builtin_rule_count);
    } catch (cause) {
      if (alive.current) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (alive.current) setLoading(false);
    }
  }, [alive, apiBaseUrl]);
  useEffect(() => { void load(); }, [load]);

  const save = async () => {
    if (busy) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const parsed: unknown = JSON.parse(text || '{}');
      const payload = await api<ModelConfigRulesPayload>(apiBaseUrl, '/api/models/config-rules', {
        method: 'PUT', json: parsed,
      });
      if (!alive.current) return;
      setText(rulesDocumentText(payload.rules));
      setBuiltinCount(payload.builtin_rule_count);
      setNotice(t('规则已保存'));
    } catch (cause) {
      if (alive.current) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (alive.current) setBusy(false);
    }
  };

  return <div className="grid gap-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 className="m-0">{t('模型配置规则')}</h2>
        <p className="m-0 mt-1 text-[11.5px] text-fg-3">{t(`按服务商/模型正则覆盖上下文、模态、结构化输出与选项映射。内置规则 ${builtinCount} 条。`)}</p>
      </div>
      <Button type="button" variant="secondary" size="sm" disabled={busy || loading} onClick={() => void load()}>{t('重新加载')}</Button>
    </div>
    <textarea aria-label={t('模型配置规则 JSON')} className="min-h-[220px] w-full rounded-lg border border-line bg-sunken p-3 font-mono text-[11.5px] text-fg outline-none focus:border-brand"
      spellCheck={false} value={text} disabled={loading || busy} onChange={(event) => setText(event.target.value)} placeholder={EXAMPLE} />
    <div className="flex flex-wrap items-center gap-3">
      <Button type="button" variant="primary" size="sm" disabled={busy || loading} onClick={() => void save()}>{busy ? t('正在保存…') : t('保存规则')}</Button>
      {notice && <span role="status" className="text-[12.5px] text-ok">{notice}</span>}
      {error && <span role="alert" className="text-[12.5px] text-danger">{error}</span>}
    </div>
    <details className="rounded-lg border border-line px-3 py-2 text-[12px] text-fg-2">
      <summary className="cursor-pointer">{t('规则字段说明')}</summary>
      <ul className="mt-2 mb-0 list-disc pl-5">
        <li>{t('匹配字段：provider、providerMatch、modelMatch、apiType、baseUrl、template。')}</li>
        <li>{t('属性字段：contextWindow、maxOutputTokens、inputFormat、outputFormat、supportsToolCall、supportsJsonSchemaOutput、optionSpecs。')}</li>
        <li>{t('manualProviderModelRules 优先级最高；clear 可清除继承值（"*" 表示全部）。')}</li>
      </ul>
    </details>
  </div>;
}

import { t } from '../services/i18n';
import { useEffect, useState } from 'react';
import { api } from '../services/api';

type ConversationMemory = { metadata?: { use_memories?: boolean; generate_memories?: boolean } };

export default function ConversationMemoryPanel({ apiBaseUrl, conversationId }: { apiBaseUrl: string; conversationId: string }) {
  const [settings, setSettings] = useState({ use_memories: true, generate_memories: true });
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    api<ConversationMemory>(apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}`)
      .then((value) => { if (active) setSettings({ use_memories: value.metadata?.use_memories !== false, generate_memories: value.metadata?.generate_memories !== false }); })
      .catch((exc) => { if (active) setError(exc instanceof Error ? exc.message : String(exc)); });
    return () => { active = false; };
  }, [apiBaseUrl, conversationId]);
  const update = async (key: keyof typeof settings, checked: boolean) => {
    const next = { ...settings, [key]: checked };
    setSettings(next); setError('');
    try { await api(apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}`, { method: 'PUT', json: next }); }
    catch (exc) { setSettings(settings); setError(exc instanceof Error ? exc.message : String(exc)); }
  };
  return <section>
    <h3 className="m-0 text-[17px] font-semibold text-heading">{t(`本对话记忆`)}</h3>
    <p className="mt-1 mb-5 text-[13px] text-fg-3">{t("分别控制")} <span translate="no">Atlas</span> {t("是否在本对话读取已有记忆，以及是否从后续对话生成记忆。")}</p>
    <div className="grid gap-1 rounded-xl bg-sunken p-2">
      <label className="flex min-w-0 items-center gap-2 rounded-lg px-2.5 py-2 text-[13px] text-fg hover:bg-hover"><input type="checkbox" className="shrink-0" checked={settings.use_memories} onChange={(event) => void update('use_memories', event.target.checked)} />{t("读取记忆")}</label>
      <label className="flex min-w-0 items-center gap-2 rounded-lg px-2.5 py-2 text-[13px] text-fg hover:bg-hover"><input type="checkbox" className="shrink-0" checked={settings.generate_memories} onChange={(event) => void update('generate_memories', event.target.checked)} />{t("生成记忆")}</label>
      {error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">{t(`设置保存失败：${error}`)}</p>}
    </div>
  </section>;
}

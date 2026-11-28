import { t } from '../../services/i18n';
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { Copy, Eye, EyeOff, KeyRound, Plus } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { EditorDialog } from '../../ui/EditorDialog';
import styles from '../../App.module.css';
import { usePanelAlive } from './panelLifecycle';

type Secret = { name: string; description: string; scope: string; backend: string; handle: string };
type Draft = { name: string; value: string; description: string; scope: 'global' | 'project'; projectId: string };
const emptyDraft: Draft = { name: '', value: '', description: '', scope: 'global', projectId: '' };
const message = (error: unknown) => error instanceof Error ? error.message : String(error);

export default function SecretsPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const alive = usePanelAlive();
  const [items, setItems] = useState<Secret[]>([]);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [show, setShow] = useState(false);
  const [revealed, setRevealed] = useState<{ name: string; value: string } | null>(null);
  const [confirmRemove, setConfirmRemove] = useState('');
  const [action, setAction] = useState('');
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [formError, setFormError] = useState('');
  const [notice, setNotice] = useState('');
  const update = (patch: Partial<Draft>) => setDraft(current => current ? { ...current, ...patch } : null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError('');
    try {
      const result = await api<{ secrets: Secret[] }>(apiBaseUrl, '/api/secrets');
      if (!alive.current) return;
      setItems(result.secrets);
    }
    catch (error) { if (alive.current) setLoadError(message(error)); }
    finally { if (alive.current) setLoading(false); }
  }, [alive, apiBaseUrl]);

  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    if (!revealed) return;
    const timer = window.setTimeout(() => setRevealed(null), 15000);
    return () => window.clearTimeout(timer);
  }, [revealed]);

  const openEditor = (item?: Secret) => {
    const projectId = item?.scope.startsWith('project:') ? item.scope.slice('project:'.length) : '';
    setDraft(item ? { ...emptyDraft, name: item.name, description: item.description, scope: projectId ? 'project' : 'global', projectId } : emptyDraft);
    setFormError('');
    setShow(false);
    setRevealed(null);
    setConfirmRemove('');
  };

  const save = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!draft || action) return;
    if (!draft.name.trim() || !draft.value || (draft.scope === 'project' && !draft.projectId.trim())) {
      setFormError('请填写密钥名称、密钥值和所选范围需要的项目 ID。');
      return;
    }
    setAction('save');
    setFormError('');
    try {
      const scope = draft.scope === 'project' ? 'project:' + draft.projectId.trim() : 'global';
      await api(apiBaseUrl, '/api/secrets', { method: 'PUT', json: { name: draft.name.trim(), value: draft.value, description: draft.description.trim(), scope } });
      if (!alive.current) return;
      setDraft(null);
      setShow(false);
      setNotice(t("密钥已保存"));
      await load();
    } catch (error) { if (alive.current) setFormError(message(error)); }
    finally { if (alive.current) setAction(''); }
  };

  const remove = async (name: string) => {
    if (action) return;
    setAction(name);
    setLoadError('');
    setNotice('');
    setRevealed(null);
    try {
      await api(apiBaseUrl, '/api/secrets/' + encodeURIComponent(name), { method: 'DELETE' });
      if (!alive.current) return;
      setConfirmRemove('');
      setNotice(t("密钥已删除"));
      await load();
    } catch (error) { if (alive.current) setLoadError(message(error)); }
    finally { if (alive.current) setAction(''); }
  };

  const reveal = async (name: string) => {
    if (action) return;
    if (revealed?.name === name) { setRevealed(null); return; }
    setAction(name);
    setLoadError('');
    setRevealed(null);
    try {
      const result = await api<{ value: string }>(apiBaseUrl, '/api/secrets/' + encodeURIComponent(name) + '/reveal', { method: 'POST' });
      if (alive.current) setRevealed({ name, value: result.value });
    } catch (error) { if (alive.current) setLoadError(message(error)); }
    finally { if (alive.current) setAction(''); }
  };

  const copyHandle = async (handle: string) => {
    setLoadError('');
    try {
      await navigator.clipboard.writeText(handle);
      if (alive.current) setNotice(t("已复制引用句柄"));
    } catch { if (alive.current) setLoadError('复制失败。可选中列表中的句柄手动复制。'); }
  };

  return <section className={styles.settingsCard} aria-label={t("已保存的密钥")}>
    <header className={styles.settingsCardHeading}>
      <div className="min-w-0"><h2>{t(`已保存的密钥`)}</h2><div className="mt-1 text-[12px] leading-relaxed text-fg-2">{t("在工具配置中使用")} <code>{'{{secret:NAME}}'}</code> {t("引用本机密钥。")}</div></div>
      <Button variant="primary" disabled={Boolean(action)} onClick={() => openEditor()}><Plus />{t("添加密钥")}</Button>
    </header>
    {notice && <div role="status" className="mb-3 rounded-lg bg-ok-soft px-3 py-2 text-[12px] text-ok">{notice}</div>}
    {loadError && <div role="alert" className="mb-3 flex flex-wrap items-center gap-2 rounded-lg bg-danger-soft px-3 py-2 text-[12px] text-danger">
      <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{loadError}</span>
      <Button size="sm" variant="ghost" disabled={loading || Boolean(action)} onClick={() => void load()}>{t(`刷新列表`)}</Button>
    </div>}
    {loading && !items.length && <div role="status" className="py-4 text-[13px] text-fg-2">{t(`正在读取密钥库…`)}</div>}
    {!loading && !items.length && !loadError && <div className="flex items-center gap-3 rounded-xl bg-sunken p-4 text-[13px] text-fg-2">
      <KeyRound size={16} className="shrink-0 text-brand" aria-hidden="true" />{t("还没有密钥。添加后可复制引用句柄。")}
    </div>}
    {items.length > 0 && <div className="set-list">
      {items.map(item => <article key={item.name} className="set-row settings-adaptive-row">
        <div className="grid min-w-0 gap-1">
          <strong className="text-[13px] font-medium text-heading [overflow-wrap:anywhere]">{item.name}</strong>
          <span className="text-[11.5px] text-fg-2 [overflow-wrap:anywhere]">{item.scope === 'global' ? t("全局") : item.scope}{item.backend && ' · ' + item.backend}</span>
          {item.description && <span className="text-[12px] text-fg-2 [overflow-wrap:anywhere]">{item.description}</span>}
          <code className="w-fit max-w-full select-all">{item.handle}</code>
        </div>
        <div className="flex flex-wrap items-center gap-1">
          <Button size="sm" variant="ghost" disabled={Boolean(action)} onClick={() => void copyHandle(item.handle)}><Copy />{t("复制句柄")}</Button>
          <Button size="sm" variant="ghost" disabled={Boolean(action)} onClick={() => void reveal(item.name)}>{revealed?.name === item.name ? <><EyeOff />{t("隐藏")}</> : <><Eye />{t("显示 15 秒")}</>}</Button>
          <Button size="sm" variant="ghost" disabled={Boolean(action)} onClick={() => openEditor(item)}>{t(`轮换`)}</Button>
          {confirmRemove !== item.name && <Button size="sm" variant="ghost" className="text-danger" disabled={Boolean(action)} onClick={() => { setRevealed(null); setConfirmRemove(item.name); }}>{t(`删除`)}</Button>}
        </div>
        {revealed?.name === item.name && <div className="col-span-full min-w-0 rounded-lg bg-sunken px-3 py-2 text-[12px] text-fg-2">
          {t("密钥值将在 15 秒后隐藏")} <code className="mt-1 block select-all [overflow-wrap:anywhere]">{revealed.value}</code>
        </div>}
        {confirmRemove === item.name && <div className="col-span-full flex flex-wrap items-center gap-2 border-t border-line pt-2 text-[12px]">
          <span className="min-w-0 flex-1 text-fg-2 [overflow-wrap:anywhere]">{t(`删除后，使用该句柄的任务将无法读取密钥。`)}</span>
          <Button size="sm" variant="ghost" disabled={Boolean(action)} onClick={() => setConfirmRemove('')}>{t(`取消`)}</Button>
          <Button size="sm" variant="danger" disabled={Boolean(action)} onClick={() => void remove(item.name)}>{t(`确认删除`)}</Button>
        </div>}
      </article>)}
    </div>}
    {draft && <EditorDialog title={t("保存密钥")} description={t("填写密钥值。使用相同名称会轮换已有密钥。")} onClose={() => { setDraft(null); setShow(false); }}
      onSubmit={(event) => void save(event)} submitLabel={t("保存密钥")} busy={action === 'save'} error={formError}>
      <div className={styles.settingsForm}>
        <label>{t("名称")}<input className="input" required value={draft.name} onChange={event => update({ name: event.target.value })} placeholder={t("例如 GITHUB_TOKEN")} /></label>
        <div className="grid gap-1.5">
          <label htmlFor="secret-editor-value">{t(`密钥值`)}</label>
          <div className="flex items-center gap-2">
            <input id="secret-editor-value" className="input min-w-0 flex-1" type={show ? 'text' : 'password'} required autoComplete="new-password" value={draft.value} onChange={event => update({ value: event.target.value })} />
            <Button type="button" variant="ghost" aria-pressed={show} onClick={() => setShow(!show)}>{show ? <EyeOff /> : <Eye />}{show ? t("隐藏") : t("显示")}</Button>
          </div>
        </div>
        <div className="grid gap-1.5"><label htmlFor="secret-editor-scope">{t(`使用范围`)}</label><select id="secret-editor-scope" className="input" value={draft.scope} onChange={event => update({ scope: event.target.value === 'project' ? 'project' : 'global' })}>
          <option value="global">{t(`全局`)}</option><option value="project">{t(`项目专属`)}</option>
        </select></div>
        {draft.scope === 'project' && <label>{t("项目 ID")}<input className="input" required value={draft.projectId} onChange={event => update({ projectId: event.target.value })} /></label>}
        <label>{t("说明（可选）")}<input className="input" value={draft.description} onChange={event => update({ description: event.target.value })} /></label>
      </div>
    </EditorDialog>}
  </section>;
}
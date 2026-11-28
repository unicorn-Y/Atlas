import { localizeTable, t } from '../../services/i18n';
import { useEffect, useState, type FormEvent } from 'react';
import { Check, CircleAlert, KeyRound, LoaderCircle, Trash2 } from 'lucide-react';
import {
  addVaultEntry, deleteVaultEntry, getBrowserSettings, listVaultEntries, normalizeEntries, rotateVaultPassword, saveBrowserSettings,
  importBrowserPasswords, listBrowserPasswordCandidates,
  previewBrowserPasswordCsv, importSelectedBrowserPasswordCsv,
  type BrowserControlMode, type BrowserPasswordCandidate, type BrowserSettings, type VaultEntry, type VaultNewEntry,
} from '../../services/x2Api';
import { cn } from '../../ui/cn';
import { Button } from '../../ui/Button';
import { api } from '../../services/api';

/** 四种浏览器接管方式；copied-profile / cdp / extension 需要本机配合，standalone 开箱即用。 */
export const BROWSER_MODES: Array<{ value: BrowserControlMode; label: string; hint: string }> = localizeTable([
  { value: 'auto', label: t("自动选择"), hint: t("按扩展 > 已打开的 Chrome > 复制配置 > 独立浏览器的顺序连接。") },
  { value: 'standalone', label: t("独立浏览器"), hint: t("Atlas 开一个干净的内置浏览器，不碰你平时的登录状态。") },
  { value: 'copied-profile', label: t("复制本机配置"), hint: t("复制日常浏览器的书签、扩展和设置在后台运行。注意：新版 Chrome/Edge 对 Cookie 做了应用绑定加密，副本里不会有网站登录状态；需要登录状态请用“连接正在使用的 Chrome”或“浏览器扩展”。") },
  { value: 'live_chrome', label: t("连接正在使用的 Chrome"), hint: t("在 chrome://inspect/#remote-debugging 启用发现后接管当前会话，能直接用你已登录的网站。") },
  { value: 'cdp', label: t("自定义 CDP 地址"), hint: t("连接手动配置的 Chromium DevTools 地址。") },
  { value: 'extension', label: t("浏览器扩展"), hint: t("在你自己的浏览器里装 Atlas 扩展，由扩展代为操作。") },
]);

/**
 * 凭据保险箱列表：只显示句柄信息（名称、用户名、网址），保存后永不回显密码。
 * 新增在下面的表单里，删除需点两次确认。
 */
export function VaultManager({ entries, busy, onAdd, onDelete, onRotate, className }: {
  entries: VaultEntry[];
  busy: boolean;
  onAdd: (entry: VaultNewEntry) => Promise<boolean>;
  onDelete: (id: string) => void;
  onRotate?: (id: string, password: string) => Promise<boolean>;
  className?: string;
}) {
  const [label, setLabel] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [url, setUrl] = useState('');
  const [adding, setAdding] = useState(false);
  const [armedId, setArmedId] = useState('');
  const [rotateId, setRotateId] = useState('');
  const [rotationPassword, setRotationPassword] = useState('');
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (adding || busy || !label.trim() || !password) return;
    setAdding(true);
    void onAdd({ label: label.trim(), username: username.trim() || undefined, password, url: url.trim() || undefined })
      .then((ok) => { if (ok) { setLabel(''); setUsername(''); setPassword(''); setUrl(''); } })
      .finally(() => setAdding(false));
  };
  return <div className={className}>
    <p className="m-0 mb-2 flex items-center gap-1.5 text-[13px] text-fg-2"><KeyRound size={14} className="shrink-0 text-brand" />{t("网站凭据保险箱")}</p>
    <p className="m-0 mb-2 text-[12.5px] text-fg-3">{t(`登录某网站需要账号密码时，Atlas 从这里取。密码保存后不会再显示，列表里只有名称和用户名。`)}</p>
    {entries.length
      ? <ul className="m-0 mb-3 grid list-none gap-1.5 p-0">
        {entries.map((entry) => <li key={entry.id} className="flex items-center gap-2.5 rounded-xl card-surface px-3 py-2 text-[13px]">
          <span className="min-w-0 flex-1">
            <span className="text-fg">{entry.label}</span>
            {entry.username && <span className="ml-2 text-[12px] text-fg-3">{entry.username}</span>}
            {entry.url && <small className="block truncate font-mono text-[11.5px] text-fg-3" title={entry.url}>{entry.url}</small>}
            {entry.login_method?.source && <small className="block text-[11.5px] text-fg-3">{t(`来源：${entry.login_method.source} · 填入前确认`)}</small>}
          </span>
          <button type="button" aria-label={t(`删除凭据 ${entry.label}`)} disabled={busy}
            onClick={() => { if (armedId === entry.id) { setArmedId(''); onDelete(entry.id); } else setArmedId(entry.id); }}
            className={cn('inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[12px] hover:bg-hover disabled:opacity-40',
              armedId === entry.id ? 'bg-danger-soft text-danger' : 'text-fg-3 hover:text-fg')}>
            <Trash2 size={13} />{armedId === entry.id ? t("再点一次确认") : t("删除")}
          </button>
          {onRotate && <button type="button" onClick={() => { setRotateId(rotateId === entry.id ? '' : entry.id); setRotationPassword(''); }} className="rounded-lg px-2 py-1 text-[12px] text-fg-3 hover:bg-hover hover:text-fg">{t(`轮换`)}</button>}
          {onRotate && rotateId === entry.id && <form className="flex w-full gap-2" onSubmit={(event) => { event.preventDefault(); if (rotationPassword) void onRotate(entry.id, rotationPassword).then((ok) => { if (ok) { setRotateId(''); setRotationPassword(''); } }); }}>
            <input type="password" autoComplete="new-password" aria-label={t(`凭据 ${entry.label} 的新密码`)} required value={rotationPassword} onChange={(event) => setRotationPassword(event.target.value)} placeholder={t("新密码")} className="h-8 min-w-0 flex-1 rounded-lg bg-sunken px-2 text-[12px] text-fg" />
            <Button size="sm" variant="secondary" type="submit" disabled={busy || !rotationPassword}>{t(`保存新密码`)}</Button>
          </form>}
        </li>)}
      </ul>
      : <p className="m-0 mb-3 text-[13px] text-fg-3">{t(`还没有存过网站凭据。`)}</p>}
    <form onSubmit={submit} className="grid gap-2">
      <div className="flex flex-wrap gap-2">
        <input value={label} onChange={(event) => setLabel(event.target.value)} placeholder={t("名称，例如：公司 OA")} aria-label={t("凭据名称")} required
          className="h-8 min-w-40 flex-1 rounded-[9px] bg-sunken px-3 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
        <input value={username} onChange={(event) => setUsername(event.target.value)} placeholder={t("用户名（可选）")} aria-label={t("用户名")} autoComplete="off"
          className="h-8 min-w-40 flex-1 rounded-[9px] bg-sunken px-3 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
      </div>
      <div className="flex flex-wrap gap-2">
        <input type="password" value={password} onChange={(event) => setPassword(event.target.value)} placeholder={t("密码")} aria-label={t("密码")} autoComplete="new-password" required
          className="h-8 min-w-40 flex-1 rounded-[9px] bg-sunken px-3 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
        <input value={url} onChange={(event) => setUrl(event.target.value)} placeholder={t("网站 Origin，例如 https://example.com")} aria-label={t("网站 Origin")} autoComplete="off" required
          className="h-8 min-w-40 flex-1 rounded-[9px] bg-sunken px-3 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
        <Button type="submit" variant="secondary" disabled={adding || busy || !label.trim() || !password}>
          {adding ? <LoaderCircle size={14} className="spin" /> : <Check size={14} />}{t("添加")}
        </Button>
      </div>
    </form>
  </div>;
}

/** 设置 → 浏览器：接管方式、CDP 地址、代理与凭据保险箱（GET/POST /api/browser/settings、/api/browser/vault/*）。 */
export default function BrowserSettingsSection({ apiBaseUrl, initialSettings, className }: {
  apiBaseUrl: string;
  /** 后端读取生效前的初始值（也便于宿主/测试直接给定模式）。 */
  initialSettings?: BrowserSettings;
  className?: string;
}) {
  const [settings, setSettings] = useState<BrowserSettings>(initialSettings ?? { mode: 'standalone', cdp_url: '', proxy: '' });
  const [entries, setEntries] = useState<VaultEntry[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);
  const [extension, setExtension] = useState<BrowserSettings['extension']>();
  const [extensionBrowser, setExtensionBrowser] = useState<'chrome' | 'edge'>('chrome');
  const [extensionCheck, setExtensionCheck] = useState('');
  const [connectionCheck, setConnectionCheck] = useState('');
  const [importBrowser, setImportBrowser] = useState<'chrome' | 'edge'>('chrome');
  const [candidates, setCandidates] = useState<BrowserPasswordCandidate[]>([]);
  const [selectedCandidates, setSelectedCandidates] = useState<string[]>([]);
  const [overwriteConfirmed, setOverwriteConfirmed] = useState(false);
  const [importMessage, setImportMessage] = useState('');
  const [importBusy, setImportBusy] = useState(false);
  const [csvImportToken, setCsvImportToken] = useState('');
  useEffect(() => {
    let stale = false;
    // 设置读取失败不阻塞：保留默认值，只在保险箱列表上给出中文错误。
    getBrowserSettings(apiBaseUrl)
      .then((body) => { if (!stale) { setSettings({ ...body, mode: body.mode ?? 'auto', cdp_url: body.cdp_url ?? '', proxy: body.proxy ?? '' }); setExtension(body.extension); } })
      .catch(() => undefined);
    listVaultEntries(apiBaseUrl)
      .then((body) => { if (!stale) { setEntries(normalizeEntries(body)); setError(''); } })
      .catch((exc) => { if (!stale) { setEntries([]); setError(exc instanceof Error ? exc.message : String(exc)); } });
    return () => { stale = true; };
  }, [apiBaseUrl, reloadKey]);
  const patch = (next: Partial<BrowserSettings>) => { setSettings((current) => ({ ...current, ...next })); setSaved(false); };
  const save = () => {
    if (busy) return;
    setBusy(true);
    setError('');
    saveBrowserSettings(apiBaseUrl, settings)
      .then(() => setSaved(true))
      .catch((exc) => setError(exc instanceof Error ? exc.message : String(exc)))
      .finally(() => setBusy(false));
  };
  const add = (entry: VaultNewEntry) => addVaultEntry(apiBaseUrl, entry)
    .then((created) => { setEntries((current) => [...current ?? [], created]); return true; })
    .catch((exc) => { setError(exc instanceof Error ? exc.message : String(exc)); return false; });
  const remove = (id: string) => {
    setBusy(true);
    deleteVaultEntry(apiBaseUrl, id)
      .then(() => setEntries((current) => (current ?? []).filter((entry) => entry.id !== id)))
      .catch((exc) => setError(exc instanceof Error ? exc.message : String(exc)))
      .finally(() => setBusy(false));
  };
  const rotate = (id: string, password: string) => rotateVaultPassword(apiBaseUrl, id, password)
    .then(() => true).catch((exc) => { setError(exc instanceof Error ? exc.message : String(exc)); return false; });
  const findBrowserPasswords = async () => {
    setImportBusy(true); setError(''); setImportMessage(''); setCsvImportToken(''); setCandidates([]); setSelectedCandidates([]);
    try {
      const result = await listBrowserPasswordCandidates(apiBaseUrl, importBrowser);
      setCandidates(result.candidates); setSelectedCandidates([]);
      setImportMessage(`发现 ${result.candidates.length} 条可导入记录；密码仅在你选择导入后写入本机保险箱。`);
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setImportBusy(false); }
  };
  const importSelectedPasswords = async () => {
    if (!selectedCandidates.length || importBusy) return;
    setImportBusy(true); setError('');
    try {
      const result = csvImportToken
        ? await importSelectedBrowserPasswordCsv(apiBaseUrl, csvImportToken, selectedCandidates, overwriteConfirmed)
        : await importBrowserPasswords(apiBaseUrl, importBrowser, selectedCandidates, overwriteConfirmed);
      setImportMessage(`已导入 ${result.imported.length} 条；跳过 ${result.skipped.length} 条（重复、空密码或浏览器加密方式不支持）。`);
      setSelectedCandidates([]); setCsvImportToken(''); setReloadKey((value) => value + 1);
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setImportBusy(false); }
  };
  const mode = settings.mode ?? 'standalone';
  const checkConnection = () => {
    setConnectionCheck('正在检测 Chrome…');
    api<{ connected: boolean; error?: string }>(apiBaseUrl, '/api/browser/connection-check', { method: 'POST', json: {} })
      .then((result) => setConnectionCheck(result.connected ? '已发现正在运行的 Chrome。保存选择后浏览器工具会连接该会话。' : (result.error || '未发现调试连接。')))
      .catch((exc) => setConnectionCheck(exc instanceof Error ? exc.message : String(exc)));
  };
  const refreshExtension = () => getBrowserSettings(apiBaseUrl).then((body) => {
    setExtension(body.extension);
    setExtensionCheck(body.extension?.installed
      ? `扩展包可用，版本 ${body.extension.version || '未知'}。如已安装旧版本，请在扩展管理页点击“重新加载”。`
      : '没有找到完整扩展包；请重新构建/安装 Atlas 浏览器扩展。');
  }).catch((exc) => { setExtensionCheck(exc instanceof Error ? exc.message : String(exc)); });
  const disconnectExtension = () => api(apiBaseUrl, '/api/browser/extension/disconnect', { method: 'POST', json: {} })
    .then(() => refreshExtension()).catch((exc) => setExtensionCheck(exc instanceof Error ? exc.message : String(exc)));
  return <section aria-label={t("浏览器")} className={className}>
    <div className="flex items-center gap-2">
      <h3 className="m-0 text-[15px] font-semibold text-heading">{t(`浏览器`)}</h3>
      <span className="flex-1" />
      <button aria-label={t("重新加载浏览器设置")} onClick={() => setReloadKey((value) => value + 1)} disabled={busy}
        className="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-[12.5px] text-fg-2 hover:bg-hover hover:text-fg disabled:opacity-40">
        <LoaderCircle size={13} className={cn(busy && 'spin')} />{t("重新加载")}
      </button>
    </div>
    <p className="m-0 mt-1 mb-3 text-[13px] text-fg-3">{t(`Atlas 替你操作网页时用哪种浏览器，以及要不要走代理。凭据存在本机，密码保存后不再显示。`)}</p>
    {entries === null && !error && <p className="m-0 text-[13px] text-fg-3">{t(`正在读取浏览器设置…`)}</p>}
    {error && <p role="alert" className="m-0 mb-2 rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger">{t(`读取失败：${error}`)}</p>}
    <fieldset className="m-0 grid list-none gap-1.5 border-0 p-0">
      <legend className="sr-only">{t(`浏览器接管方式`)}</legend>
      {BROWSER_MODES.map((option) => <label key={option.value} className="flex cursor-pointer items-start gap-2.5 rounded-xl px-2 py-1.5 text-[13px] hover:bg-hover">
        <input type="radio" name="browser-mode" className="mt-1" checked={mode === option.value} onChange={() => patch({ mode: option.value, ...(option.value !== 'standalone' ? { incognito: false } : {}) })} />
        <span className="min-w-0"><span className="text-fg">{option.label}</span><small className="block text-[12px] text-fg-3">{option.hint}</small></span>
      </label>)}
    </fieldset>
    <label className="mt-2 flex cursor-pointer items-start gap-2 rounded-xl card-surface p-3 text-[12.5px] text-fg-2">
      <input type="checkbox" checked={!!settings.incognito} onChange={(event) => patch({ incognito: event.target.checked, ...(event.target.checked ? { mode: 'standalone' } : {}) })} />
      <span>{t(`隐私浏览：使用 Atlas 独立浏览器的无痕窗口，不读取或保存任何浏览器登录状态。`)}</span>
    </label>
    {mode === 'cdp' && <label className="mt-2 block text-[13px] text-fg-2">{t("CDP 调试地址")}
      <input value={settings.cdp_url ?? ''} onChange={(event) => patch({ cdp_url: event.target.value })} placeholder={t("例如 http://127.0.0.1:9222")} aria-label={t("CDP 调试地址")}
        className="mt-1 block h-8 w-full rounded-[9px] bg-sunken px-3 font-mono text-[12.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
      <small className="mt-1 block text-[12px] text-fg-3">{t(`先用 --remote-debugging-port=9222 启动 Chrome / Edge，再把地址填到这里。`)}</small>
    </label>}
    {mode === 'live_chrome' && <div className="mt-2 rounded-xl card-surface p-3 text-[12.5px] text-fg-2">
      <p className="m-0 mb-2">{t("在用户自己的 Chrome 打开")} <code>chrome://inspect/#remote-debugging</code>{t("，启用远程调试发现，然后点击检测。Atlas 读取 DevToolsActivePort，不会修改 Chrome 配置文件。")}</p>
      <Button variant="secondary" onClick={checkConnection}>{t(`检测连接`)}</Button>{connectionCheck && <p role="status" className="m-0 mt-2">{connectionCheck}</p>}
    </div>}
    {mode === 'copied-profile' && <div className="mt-2 grid gap-2 sm:grid-cols-3">
      <label className="text-[12.5px] text-fg-2">{t("浏览器")}<select aria-label={t("复制配置浏览器")} value={settings.profile_browser ?? 'chrome'} onChange={(event) => patch({ profile_browser: event.target.value as 'chrome' | 'edge' })} className="mt-1 h-8 w-full rounded-lg bg-sunken px-2 text-fg"><option value="chrome">Chrome</option><option value="edge">Edge</option></select></label>
      <label className="text-[12.5px] text-fg-2">{t("Profile 名称")}<input aria-label={t("Profile 名称")} value={settings.profile ?? 'Default'} onChange={(event) => patch({ profile: event.target.value })} className="mt-1 h-8 w-full rounded-lg bg-sunken px-2 text-fg" /></label>
      <label className="text-[12.5px] text-fg-2">{t("同步间隔（分钟）")}<input aria-label={t("配置同步间隔")} type="number" min={1} max={1440} value={settings.profile_sync_interval_minutes ?? 30} onChange={(event) => patch({ profile_sync_interval_minutes: Number(event.target.value) })} className="mt-1 h-8 w-full rounded-lg bg-sunken px-2 text-fg" /></label>
    </div>}
    {mode === 'extension' && <div className="mt-2 rounded-xl card-surface p-3 text-[12.5px] text-fg-2">
      <label className="mb-2 block">{t("目标浏览器")}<select aria-label={t("扩展目标浏览器")} value={extensionBrowser} onChange={(event) => setExtensionBrowser(event.target.value as 'chrome' | 'edge')} className="ml-2 h-8 rounded-lg bg-sunken px-2 text-fg"><option value="chrome">Chrome</option><option value="edge">Microsoft Edge</option></select></label>
      <ol className="m-0 mb-2 list-decimal pl-5"><li>{t(`打开 ${extensionBrowser === 'chrome' ? 'Chrome' : 'Edge'} 扩展管理页并启用“开发人员模式”。`)}</li><li>{t(`选择“加载已解压的扩展程序”，选中下方 Atlas 扩展目录。`)}</li><li>{t(`复制本机连接地址到扩展弹窗，再输入配对码，选择要接管的标签页。`)}</li></ol>
      <p className="m-0 mb-2">{t("扩展目录：")}<code className="break-all">{extension?.extension_path ?? 'browser-extension'}</code></p>
      <p className="m-0 mb-2">{t("配对：")}<code className="text-[15px] font-semibold">{extension?.pairing_code ?? t("加载中…")}</code>　{extension?.connected ? <span className="text-ok">{t(`已连接`)}</span> : <span className="text-fg-3">{t(`未连接，可刷新或重新配对`)}</span>}</p>
      <p className="m-0 mb-2 break-all">{t("本机连接地址：")}<code>{extension?.url ?? t("加载中…")}</code></p>
      <p className="m-0 mb-2">{t(`本地扩展包：${extension?.installed ? `已找到 · v${extension.version || '未知'}` : '未找到'}。该扩展通过本机 WebSocket 配对，无需 Native Messaging Host。`)}</p>
      <div className="flex flex-wrap gap-2"><Button variant="secondary" onClick={() => void navigator.clipboard.writeText(extension?.url ?? '')}>{t(`复制本机连接地址`)}</Button><Button variant="secondary" onClick={() => void navigator.clipboard.writeText(extension?.extension_path ?? '')}>{t(`复制扩展目录`)}</Button><Button variant="secondary" onClick={() => extension?.extension_path && void window.atlasDesktop?.openPath(extension.extension_path)}>{t(`打开扩展目录`)}</Button><Button variant="secondary" onClick={() => void window.atlasDesktop?.openExternal?.(`${extensionBrowser}://extensions`)}>{t(`打开扩展管理页`)}</Button><Button variant="secondary" onClick={refreshExtension}>{t(`检查安装/更新`)}</Button>{extension?.connected && <Button variant="secondary" onClick={disconnectExtension}>{t(`断开并重新配对`)}</Button>}</div>
      {extensionCheck && <p role="status" className="m-0 mt-2 text-[12px] text-fg-3">{extensionCheck}</p>}
    </div>}
    <label className="mt-2 block text-[13px] text-fg-2">{t("代理（可选）")}
      <input value={settings.proxy ?? ''} onChange={(event) => patch({ proxy: event.target.value })} placeholder={t("例如 http://127.0.0.1:7890")} aria-label={t("代理")}
        className="mt-1 block h-8 w-full rounded-[9px] bg-sunken px-3 font-mono text-[12.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
    </label>
    <div className="mt-3 flex items-center gap-3">
      <Button variant="primary" onClick={save} disabled={busy}>{t(`${busy ? <LoaderCircle size={14} className="spin" /> : <Check size={14} />}保存设置`)}</Button>
      {saved && <span role="status" className="text-[12.5px] text-ok">{t(`已保存`)}</span>}
      {error && <span role="alert" className="flex items-center gap-1 text-[12.5px] text-danger"><CircleAlert size={13} />{error}</span>}
    </div>
    <div className="mt-4 border-t border-line pt-3">
      <div className="mb-3 rounded-xl card-surface p-3">
        <p className="m-0 mb-2 text-[13px] font-medium text-fg">{t(`从本机密码管理器导入`)}</p>
        <p className="m-0 mb-2 text-[12px] text-fg-3">{t(`逐条选择要导入的登录信息。CSV 预览会在本机内存暂存密码 15 分钟；只有你选中的条目会写入加密保险箱。密码不会进入前端条目列表、日志或模型上下文。`)}</p>
        <div className="flex flex-wrap gap-2">
          <select aria-label={t("密码来源浏览器")} value={importBrowser} onChange={(event) => { setImportBrowser(event.target.value as 'chrome' | 'edge'); setCsvImportToken(''); setCandidates([]); setSelectedCandidates([]); }} className="h-8 rounded-lg bg-sunken px-2 text-[12px] text-fg"><option value="chrome">Google Chrome</option><option value="edge">Microsoft Edge</option></select>
          <Button variant="secondary" disabled={importBusy} onClick={() => void findBrowserPasswords()}>{t(`${importBusy ? <LoaderCircle size={14} className="spin" /> : <KeyRound size={14} />}读取可用条目`)}</Button>
          <Button variant="primary" disabled={importBusy || !selectedCandidates.length} onClick={() => void importSelectedPasswords()}>{t(`导入所选（${selectedCandidates.length}）`)}</Button>
        </div>
        <label className="mt-2 block text-[12px] text-fg-3">{t("新版 Chrome/Edge 使用应用绑定加密时，请从浏览器密码管理器导出 CSV 后在此选择；文件内容只在本机导入会话内暂存，15 分钟后过期。")}
          <input aria-label={t("选择 Chrome 或 Edge 密码导出 CSV")} type="file" accept=".csv,text/csv" className="mt-1 block max-w-full text-[12px] text-fg-2" disabled={importBusy} onChange={(event) => {
            const file = event.currentTarget.files?.[0];
            if (!file) return;
            setImportBusy(true); setError(''); setImportMessage('正在读取 CSV 条目…'); setCsvImportToken(''); setCandidates([]); setSelectedCandidates([]);
            void file.text().then(async (csvText) => {
              const preview = await previewBrowserPasswordCsv(apiBaseUrl, file.name, csvText);
              setCsvImportToken(preview.import_token); setCandidates(preview.candidates); setSelectedCandidates([]);
              setImportMessage(`从 ${file.name} 发现 ${preview.candidates.length} 条可选记录。`);
            }).catch((exc) => setError(exc instanceof Error ? exc.message : String(exc))).finally(() => setImportBusy(false));
            event.currentTarget.value = '';
          }} />
        </label>
        <label className="mt-2 flex items-start gap-2 text-[12px] text-fg-2"><input type="checkbox" checked={overwriteConfirmed} onChange={(event) => setOverwriteConfirmed(event.target.checked)} /><span>{t(`确认覆盖保险箱中相同网站和用户名的密码`)}</span></label>
        {importMessage && <p role="status" className="m-0 mt-2 text-[12px] text-fg-3">{importMessage}</p>}
        {candidates.length > 0 && <ul className="m-0 mt-2 max-h-56 list-none space-y-1 overflow-auto p-0">
          {candidates.map((item) => <li key={item.id} className="flex items-start gap-2 rounded-lg bg-sunken px-2.5 py-2 text-[12px]">
            <input aria-label={t(`选择 ${item.origin} ${item.username}`)} type="checkbox" checked={selectedCandidates.includes(item.id)} onChange={(event) => setSelectedCandidates((ids) => event.target.checked ? [...ids, item.id] : ids.filter((id) => id !== item.id))} />
            <span className="min-w-0"><strong className="block break-all text-fg">{item.origin}</strong><span className="text-fg-3">{t(`${item.username || '无用户名'} · 来源：${item.source}`)}</span></span>
          </li>)}
        </ul>}
      </div>
      <VaultManager entries={entries ?? []} busy={busy} onAdd={add} onDelete={remove} onRotate={rotate} />
    </div>
  </section>;
}

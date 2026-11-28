import { t } from '../../services/i18n';
import { isSubmitEnter } from '../../ui/inputModality';
import { useEffect, useState } from 'react';
import { AppWindow, Keyboard, MonitorUp } from 'lucide-react';
import type { GlobalShortcutState, PlatformEditorId, PlatformSettingsState } from '../../../shared/ipc';

export interface PlatformSettingsPanelProps {
  workspacePath?: string | null;
}

const EDITORS: Array<[PlatformEditorId, string]> = [
  ['vscode', 'Visual Studio Code'],
  ['idea', 'IntelliJ IDEA'],
  ['pycharm', 'PyCharm'],
  ['webstorm', 'WebStorm'],
  ['goland', 'GoLand'],
  ['rider', 'Rider'],
  ['clion', 'CLion'],
  ['phpstorm', 'PhpStorm'],
  ['rubymine', 'RubyMine'],
  ['datagrip', 'DataGrip'],
];

const initialState: PlatformSettingsState = {
  alwaysOnTop: false,
  openAtLogin: true,
  globalShortcut: { accelerator: null, registered: false },
  screenshotShortcut: { accelerator: 'Control+Shift+X', registered: false },
  voiceShortcut: { accelerator: 'Control+Shift+V', registered: false },
};

export default function PlatformSettingsPanel({ workspacePath }: PlatformSettingsPanelProps) {
  const desktop = window.atlasDesktop;
  const [settings, setSettings] = useState(initialState);
  const [accelerator, setAccelerator] = useState('');
  const [screenshotAccelerator, setScreenshotAccelerator] = useState('Control+Shift+X');
  const [voiceAccelerator, setVoiceAccelerator] = useState('Control+Shift+V');
  const [editor, setEditor] = useState<PlatformEditorId>('vscode');
  const [folder, setFolder] = useState(workspacePath ?? '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [keepAwake, setKeepAwake] = useState(() => { try { return localStorage.getItem('atlas.preference.keep-awake') === 'true'; } catch { return false; } });

  useEffect(() => {
    if (workspacePath) setFolder(workspacePath);
  }, [workspacePath]);

  useEffect(() => {
    let active = true;
    void desktop?.getPlatformSettings?.().then((next) => {
      if (!active) return;
      setSettings(next);
      setAccelerator(next.globalShortcut.accelerator ?? '');
      setScreenshotAccelerator(next.screenshotShortcut.accelerator ?? '');
      setVoiceAccelerator(next.voiceShortcut.accelerator ?? '');
    }).catch((reason: unknown) => {
      if (active) setError(reason instanceof Error ? reason.message : String(reason));
    });
    return () => { active = false; };
  }, [desktop]);
  useEffect(() => {
    if (keepAwake) void desktop?.setKeepAwake?.(true).catch((reason: unknown) => setError(reason instanceof Error ? reason.message : String(reason)));
  }, [desktop, keepAwake]);

  const setShortcutResult = (next: GlobalShortcutState) => {
    setSettings((current) => ({ ...current, globalShortcut: next }));
    setAccelerator(next.accelerator ?? '');
    setError(null);
    setMessage(next.registered ? t("全局快捷键已注册。") : next.accelerator ? null : t("全局快捷键已清除。"));
  };

  const toggleAlwaysOnTop = async (enabled: boolean) => {
    if (!desktop?.setAlwaysOnTop) return;
    setBusy(true); setError(null); setMessage(null);
    try { setSettings(await desktop.setAlwaysOnTop(enabled)); setMessage(enabled ? t("窗口已置顶。") : t("窗口已取消置顶。")); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusy(false); }
  };

  const toggleOpenAtLogin = async (enabled: boolean) => {
    if (!desktop?.setOpenAtLogin) return;
    setBusy(true); setError(null); setMessage(null);
    try {
      setSettings(await desktop.setOpenAtLogin(enabled));
      setMessage(enabled ? t("已启用登录时启动 Atlas。") : t("已关闭登录时启动 Atlas。"));
    }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusy(false); }
  };

  const toggleKeepAwake = async (enabled: boolean) => {
    if (!desktop?.setKeepAwake) return;
    setBusy(true); setError(null); setMessage(null);
    try {
      await desktop.setKeepAwake(enabled);
      setKeepAwake(enabled);
      try { localStorage.setItem('atlas.preference.keep-awake', String(enabled)); } catch { /* preference remains active for this session */ }
      setMessage(enabled ? t("运行任务时将阻止系统自动休眠。") : t("运行任务时允许系统自动休眠。"));
    } catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusy(false); }
  };

  const saveShortcut = async (value: string | null) => {
    if (!desktop?.setGlobalShortcut) return;
    setBusy(true); setError(null); setMessage(null);
    try { setShortcutResult(await desktop.setGlobalShortcut(value)); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusy(false); }
  };

  const saveScreenshotShortcut = async (value: string | null) => {
    if (!desktop?.setScreenshotShortcut) return;
    setBusy(true); setError(null); setMessage(null);
    try {
      const result = await desktop.setScreenshotShortcut(value);
      setSettings((current) => ({ ...current, screenshotShortcut: result }));
      setScreenshotAccelerator(result.accelerator ?? '');
      setMessage(result.registered ? t("会话截图快捷键已注册。") : result.accelerator ? null : t("会话截图快捷键已清除。"));
    } catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusy(false); }
  };

  const saveVoiceShortcut = async (value: string | null) => {
    if (!desktop?.setVoiceShortcut) return;
    setBusy(true); setError(null); setMessage(null);
    try { const result = await desktop.setVoiceShortcut(value); setSettings((current) => ({ ...current, voiceShortcut: result })); setVoiceAccelerator(result.accelerator ?? ''); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusy(false); }
  };

  const selectWorkspace = async () => {
    try {
      const selected = await desktop?.selectDirectory(folder || undefined);
      if (selected) { setFolder(selected); setError(null); setMessage(null); }
    } catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
  };

  const openInEditor = async () => {
    if (!desktop?.openWorkspaceInEditor) return;
    if (!folder.trim()) { setError(t("请选择要打开的工作区目录。")); return; }
    setBusy(true); setError(null); setMessage(null);
    try {
      await desktop.openWorkspaceInEditor(editor, folder.trim());
      setMessage(t(`已使用 ${EDITORS.find(([id]) => id === editor)?.[1] ?? editor} 打开工作区。`));
    } catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setBusy(false); }
  };

  const available = Boolean(desktop?.getPlatformSettings);
  return <div className="grid max-w-[760px] gap-6 text-[13px] text-fg-2">
    <div>
      <h3 className="m-0 flex items-center gap-2 text-[16px] font-semibold text-heading"><AppWindow size={17} />{t("桌面平台")}</h3>
      <p className="mt-1 mb-0 text-[12.5px] text-fg-3">{t(`配置本机窗口行为、全局唤起快捷键和外部编辑器。`)}</p>
    </div>

    {!available && <p role="status" className="m-0 rounded-xl border border-line p-3 text-[12px] text-fg-3">{t(`这些平台功能需要在 Atlas 桌面应用中使用。`)}</p>}

    <section className="grid gap-3 rounded-xl border border-line p-4">
      <div><h4 className="m-0 flex items-center gap-2 text-[13.5px] font-medium text-heading"><Keyboard size={16} />{t("全局语音快捷键")}</h4><p className="mt-1 mb-0 text-[12px] text-fg-3">{t(`在屏幕右上角显示/隐藏独立语音 HUD；隐藏时自动停止录音。默认 Ctrl+Shift+V。`)}</p></div>
      <p className="mb-2 mt-1 text-[11.5px] text-fg-3">{t(`触发与输入框麦克风共用听写状态：开始识别或停止当前听写，不会另开麦克风。`)}</p>
      <div className="flex flex-wrap gap-2"><input aria-label={t("全局语音快捷键")} value={voiceAccelerator} maxLength={80} disabled={!available || busy} onChange={(event) => setVoiceAccelerator(event.target.value)} onKeyDown={(event) => { if (isSubmitEnter(event)) void saveVoiceShortcut(voiceAccelerator); }} placeholder="Control+Shift+V" className="h-9 min-w-[250px] flex-1 rounded-lg border border-line bg-surface px-2.5 font-mono text-[12px] text-fg" />
        <button disabled={!available || busy || !voiceAccelerator.trim()} onClick={() => void saveVoiceShortcut(voiceAccelerator)} className="h-9 rounded-lg bg-brand px-3 text-[12px] font-medium text-on-primary disabled:opacity-50">{t(`注册`)}</button>
        <button disabled={!available || busy || !settings.voiceShortcut.accelerator} onClick={() => void saveVoiceShortcut(null)} className="h-9 rounded-lg border border-line px-3 text-[12px] text-fg-2 hover:bg-hover disabled:opacity-50">{t(`清除`)}</button></div>
      <p role={settings.voiceShortcut.error ? 'alert' : 'status'} className={`m-0 text-[12px] ${settings.voiceShortcut.error ? 'text-danger' : 'text-fg-3'}`}>{settings.voiceShortcut.error ?? (settings.voiceShortcut.registered ? t(`已注册：${settings.voiceShortcut.accelerator}`) : settings.voiceShortcut.accelerator ? t(`未注册：${settings.voiceShortcut.accelerator}`) : t("尚未注册"))}</p>
    </section>

    <section className="grid gap-3 rounded-xl border border-line p-4">
      <h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`任务运行时防休眠`)}</h4>
      <label className="flex items-center gap-2.5 text-[12.5px] text-fg-2">
        <input type="checkbox" checked={keepAwake} disabled={!available || !desktop?.setKeepAwake || busy} onChange={(event) => void toggleKeepAwake(event.target.checked)} />
        {t("运行中的任务阻止系统自动休眠")}
      </label>
    </section>

    <section className="grid gap-3 rounded-xl border border-line p-4">
      <div><h4 className="m-0 flex items-center gap-2 text-[13.5px] font-medium text-heading"><Keyboard size={16} />{t("连续截图归入会话")}</h4>
        <p className="mt-1 mb-0 text-[12px] text-fg-3">{t(`最近操作过的会话在 60 秒内接收截图；连续截图会留在同一会话。默认 Ctrl+Shift+X。`)}</p></div>
      <div className="flex flex-wrap gap-2"><input aria-label={t("会话截图快捷键")} value={screenshotAccelerator} maxLength={80} disabled={!available || busy} onChange={(event) => setScreenshotAccelerator(event.target.value)} onKeyDown={(event) => { if (isSubmitEnter(event)) void saveScreenshotShortcut(screenshotAccelerator); }} placeholder="Control+Shift+X" className="h-9 min-w-[250px] flex-1 rounded-lg border border-line bg-surface px-2.5 font-mono text-[12px] text-fg" />
        <button disabled={!available || busy || !screenshotAccelerator.trim()} onClick={() => void saveScreenshotShortcut(screenshotAccelerator)} className="h-9 rounded-lg bg-brand px-3 text-[12px] font-medium text-on-primary disabled:opacity-50">{t(`注册`)}</button>
        <button disabled={!available || busy || !settings.screenshotShortcut.accelerator} onClick={() => void saveScreenshotShortcut(null)} className="h-9 rounded-lg border border-line px-3 text-[12px] text-fg-2 hover:bg-hover disabled:opacity-50">{t(`清除`)}</button></div>
      <p role={settings.screenshotShortcut.error ? 'alert' : 'status'} className={`m-0 text-[12px] ${settings.screenshotShortcut.error ? 'text-danger' : 'text-fg-3'}`}>{settings.screenshotShortcut.error ?? (settings.screenshotShortcut.registered ? t(`已注册：${settings.screenshotShortcut.accelerator}`) : settings.screenshotShortcut.accelerator ? t(`未注册：${settings.screenshotShortcut.accelerator}`) : t("尚未注册"))}</p>
    </section>

    <section className="grid gap-3 rounded-xl border border-line p-4">
      <h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`登录时启动`)}</h4>
      <label className="flex items-center gap-2.5 text-[12.5px] text-fg-2">
        <input type="checkbox" checked={settings.openAtLogin} disabled={!available || !desktop?.setOpenAtLogin || busy} onChange={(event) => void toggleOpenAtLogin(event.target.checked)} />
        {t("登录时启动 Atlas")}
      </label>
    </section>

    <section className="grid gap-3 rounded-xl border border-line p-4">
      <h4 className="m-0 flex items-center gap-2 text-[13.5px] font-medium text-heading"><MonitorUp size={16} />{t("窗口置顶")}</h4>
      <label className="flex items-center gap-2.5 text-[12.5px] text-fg-2">
        <input type="checkbox" checked={settings.alwaysOnTop} disabled={!available || busy} onChange={(event) => void toggleAlwaysOnTop(event.target.checked)} />
        {t("Atlas 窗口始终显示在其他窗口上方")}
      </label>
    </section>

    <section className="grid gap-3 rounded-xl border border-line p-4">
      <div>
        <h4 className="m-0 flex items-center gap-2 text-[13.5px] font-medium text-heading"><Keyboard size={16} />{t("全局快捷键")}</h4>
        <p className="mt-1 mb-0 text-[12px] text-fg-3">{t(`注册系统级快捷键呼出浮动输入条；提交后发送到当前对话，没有当前对话时会新建一条。示例：CommandOrControl+Shift+Space。`)}</p>
      </div>
      <div className="flex flex-wrap gap-2">
        <input aria-label={t("全局快捷键")} value={accelerator} maxLength={80} disabled={!available || busy} onChange={(event) => setAccelerator(event.target.value)} onKeyDown={(event) => { if (isSubmitEnter(event)) void saveShortcut(accelerator); }} placeholder="CommandOrControl+Shift+Space" className="h-9 min-w-[250px] flex-1 rounded-lg border border-line bg-surface px-2.5 font-mono text-[12px] text-fg" />
        <button disabled={!available || busy || !accelerator.trim()} onClick={() => void saveShortcut(accelerator)} className="h-9 rounded-lg bg-brand px-3 text-[12px] font-medium text-on-primary disabled:opacity-50">{t(`注册`)}</button>
        <button disabled={!available || busy || !settings.globalShortcut.accelerator} onClick={() => void saveShortcut(null)} className="h-9 rounded-lg border border-line px-3 text-[12px] text-fg-2 hover:bg-hover disabled:opacity-50">{t(`清除`)}</button>
      </div>
      <p role={settings.globalShortcut.error ? 'alert' : 'status'} className={`m-0 text-[12px] ${settings.globalShortcut.error ? 'text-danger' : 'text-fg-3'}`}>
        {settings.globalShortcut.error ?? (settings.globalShortcut.registered ? t(`已注册：${settings.globalShortcut.accelerator}`) : settings.globalShortcut.accelerator ? t(`未注册：${settings.globalShortcut.accelerator}`) : t("尚未注册"))}
      </p>
    </section>

    <section className="grid gap-3 rounded-xl border border-line p-4">
      <div>
        <h4 className="m-0 text-[13.5px] font-medium text-heading">{t(`在编辑器中打开工作区`)}</h4>
        <p className="mt-1 mb-0 text-[12px] text-fg-3">{t(`仅启动本机已安装且已加入 PATH 的编辑器命令。`)}</p>
      </div>
      <div className="grid gap-2 sm:grid-cols-[1fr_auto]">
        <input aria-label={t("工作区目录")} value={folder} onChange={(event) => setFolder(event.target.value)} placeholder={t("选择本地工作区目录")} className="h-9 min-w-0 rounded-lg border border-line bg-surface px-2.5 text-[12px] text-fg" />
        <button disabled={!available || busy} onClick={() => void selectWorkspace()} className="h-9 rounded-lg border border-line px-3 text-[12px] text-fg-2 hover:bg-hover disabled:opacity-50">{t(`选择目录`)}</button>
      </div>
      <div className="flex flex-wrap gap-2">
        <select aria-label={t("编辑器")} value={editor} onChange={(event) => setEditor(event.target.value as PlatformEditorId)} className="h-9 min-w-[190px] flex-1 rounded-lg border border-line bg-surface px-2.5 text-[12px] text-fg">
          {EDITORS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select>
        <button disabled={!available || busy || !folder.trim()} onClick={() => void openInEditor()} className="h-9 rounded-lg bg-brand px-3 text-[12px] font-medium text-on-primary disabled:opacity-50">{t(`打开工作区`)}</button>
      </div>
    </section>

    {error && <p role="alert" className="m-0 text-[12px] text-danger">{error}</p>}
    {message && !error && <p role="status" className="m-0 text-[12px] text-fg-3">{message}</p>}
  </div>;
}

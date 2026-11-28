import { localizeTable, loadLocaleMessages, readLocale, registerDeferredLocaleNamespace, registerLocaleNamespace, saveLocale, t, tn, type Locale } from '../../services/i18n';
import { useEffect, useMemo, useRef, useState, type ChangeEvent } from 'react';
import { Check, Moon, RotateCcw, Volume2 } from 'lucide-react';
import styles from '../../App.module.css';
import { THEMES, activateCustomTheme, applyCustomTheme, applyStoredTheme, clearCustomTheme, createCustomTheme, parseCustomTheme, parseThemeDirectoryFiles, readCustomTheme, type CustomTheme, type Theme } from '../../shell/themes';
import { readNotificationPreferences, saveNotificationPreferences, type NotificationKind, type NotificationPreferences } from '../../services/notificationsSettings';
import { cn } from '../../ui/cn';

import { useLocaleText } from '../../services/i18nLocaleResources';
import { usePanelAlive } from './panelLifecycle';

export interface AppearanceNotificationsPanelProps {
  theme: Theme;
  onThemeChange: (theme: Theme) => void;
  username: string;
  onSaveUsername: (username: string) => void;
  onToast?: (message: string) => void;
  section?: 'appearance' | 'notifications' | 'all';
  speechVoice?: string; speechVoices?: SpeechSynthesisVoice[]; speechRate?: number;
  onSpeechVoiceChange?: (value: string) => void; onSpeechRateChange?: (value: number) => void; onSpeechPreview?: () => void;
}

const CATEGORY_LABELS: Array<[NotificationKind, string, string]> = localizeTable([
  ['completion', '任务完成', '一轮工作结束时提醒'],
  ['failure', '任务失败', '运行报错或失败时提醒'],
  ['approval', '需要批准', '有需要你确认的操作时提醒'],
  ['question', '需要回复', 'Atlas 正在等你补充信息时提醒'],
  ['background', '后台活动', '后台运行状态变化时提醒'],
]);

const COLOR_LABELS: Array<[keyof CustomTheme['colors'], string]> = localizeTable([
  ['background', '背景'], ['foreground', '文字'], ['accent', '强调色'], ['surface', '面板'], ['codeBackground', '代码区'], ['promptBackground', 'Session prompt 背景'], ['promptForeground', 'Session prompt 文字'],
]);

const SETTINGS_NAMESPACE = 'settings';
const SETTINGS_LOCALE_TRIGGER = '界面语言';
const APPEARANCE_SETTINGS_COPY = localizeTable([...new Set([
  '外观与语音', '外观与通知', '桌面通知', '界面', '通知级别、专注模式与系统权限；仅保存在这台电脑。',
  '主题、界面字号、语音与桌面通知；仅保存在这台电脑的本地偏好里。',
  '切换 Atlas 界面语言；仅影响这台设备。', '简体中文', '界面字号', '调整应用界面文字大小。',
  '界面字体', '留空时使用系统默认字体。', '系统默认', '等宽字体', '用于代码和终端文字。',
  'Consolas', 'Vim 模式', '在消息输入框启用普通、插入和可视模式。',
  '普通模式：h/j/k/l 移动，w/b/e 按词移动，0/$ 到行首尾；i/a/A/I/o/O 进入插入模式；v 选择；d/y/c 配合移动或连按两次（dd/yy/cc）；x 删除，p/P 粘贴，u 撤销。Enter 仍发送消息。',
  '主题与代码配色', '主题', '跟随系统会同步 Windows 明暗；选择其他主题后会锁定当前主题。',
  '跟随系统', '明亮', '暗色', '晨光', '代码语法高亮', '自动会跟随明暗主题；也可以固定选择配色。',
  '代码语法高亮主题', '自动跟随外观', '浅色 · 柔和', '浅色 · 鲜明', '深色 · 柔和', '深色 · 鲜明',
  '内置主题', '语音', '朗读音色', '选择系统提供的中文语音。', '设置朗读音色', '朗读语速',
  '速度范围 0.8× 至 1.5×。', '设置朗读语速', '试听当前音色', '自定义主题',
  '导入 Atlas 的版本化 JSON，也可以调整颜色后预览。所有颜色会先验证为十六进制值。',
  '导入 JSON', '扫描主题目录', '目录主题预览', '主题名称', '基础配色', 'Session prompt 颜色预览',
  'Session prompt preview', '这是会话 prompt 气泡文字的颜色预览。', '预览', '应用并保存', '重置', '当前使用：',
  '桌面通知', '通知级别', '需要关注的事件、全部事件或关闭通知', '只在需要我时', '全部', '关闭',
  '启用桌面通知', '关闭后不再发送系统通知', '任务完成时', '选择 Atlas 在哪种情况下显示完成提醒',
  '任务完成通知时机', '从不', '仅在后台', '始终', '播放系统提示音', '由桌面通知使用系统声音设置',
  '专注与静默', '专注模式', '专注模式开启时，暂停所有 Atlas 桌面通知', '静默时段',
  '在此本地时间段内暂停通知', '静默时段（本地时间）', '从', '静默开始时间', '到', '静默结束时间',
  '系统权限', '系统权限：', 'Atlas 无法覆盖操作系统或浏览器的通知权限。', '请求权限', '测试系统通知',
  '确认系统是否允许 Atlas 显示通知', '发送测试通知', '当前环境不支持系统通知', '系统通知权限未开启',
  'Atlas 测试通知', '系统通知可以正常显示。', '已发送测试通知', '已允许', '已拒绝', '此环境不支持',
  '尚未允许', '已允许桌面通知', '系统已关闭桌面通知权限', '尚未允许桌面通知',
  '无法保存通知设置；已恢复原来的值', '未保存的修改', '界面偏好保存失败；已恢复原来的值',
  ...CATEGORY_LABELS.flatMap(([, label, hint]) => [label, hint]),
  ...COLOR_LABELS.map(([, label]) => label),
  ...THEMES.flatMap((theme) => [theme.label, theme.hint]),
])]);

// Resource registration is module-scoped: opening and closing this panel only
// adds/removes React subscriptions; it never registers another catalog.
registerLocaleNamespace(SETTINGS_NAMESPACE, 'zh-CN', Object.fromEntries(APPEARANCE_SETTINGS_COPY.map((source) => [source, source])));
registerDeferredLocaleNamespace(SETTINGS_NAMESPACE, 'en-US', async () => {
  await loadLocaleMessages('en-US');
  return { messages: Object.fromEntries(APPEARANCE_SETTINGS_COPY.map((source) => [source, t(source, 'en-US')])) };
});

export default function AppearanceNotificationsPanel({ theme, onThemeChange, onToast, section = 'appearance', speechVoice = '', speechVoices = [], speechRate = 1, onSpeechVoiceChange, onSpeechRateChange, onSpeechPreview }: AppearanceNotificationsPanelProps) {
  const alive = usePanelAlive();
  const [custom, setCustom] = useState<CustomTheme>(() => readCustomTheme() ?? createCustomTheme(theme));
  const [customActive, setCustomActive] = useState(() => {
    try { return localStorage.getItem('atlas.preference.appearance') === 'custom' && readCustomTheme() !== null; } catch { return false; }
  });
  const [previewActive, setPreviewActive] = useState(false);
  const [themeError, setThemeError] = useState<string | null>(null);
  const [themeMessage, setThemeMessage] = useState<string | null>(null);
  const [directoryThemes, setDirectoryThemes] = useState<CustomTheme[]>([]);
  const [directorySelection, setDirectorySelection] = useState(0);
  const [notifications, setNotifications] = useState<NotificationPreferences>(readNotificationPreferences);
  const [locale, setLocale] = useState(readLocale);
  const [vimEnabled, setVimEnabled] = useState(() => { try { return localStorage.getItem('atlas.preference.vim-mode') === 'true'; } catch { return false; } });
  const [typography, setTypography] = useState(() => {
    try { return JSON.parse(localStorage.getItem('atlas.preference.u4-appearance') ?? '{}') as { fontSize?: number; monoFont?: string; fontFamily?: string }; }
    catch { return {}; }
  });
  const localeLabel = useLocaleText(SETTINGS_NAMESPACE, SETTINGS_LOCALE_TRIGGER, locale);
  const tx = (source: string) => tn(SETTINGS_NAMESPACE, source, locale);
  const customDirty = useMemo(
    () => !sameCustomTheme(custom, readCustomTheme() ?? createCustomTheme(theme)),
    [custom, theme],
  );
  const [permission, setPermission] = useState(() => typeof Notification === 'undefined' ? 'unsupported' : Notification.permission);
  const [codeTheme, setCodeTheme] = useState(() => { try { return localStorage.getItem('atlas.code-theme') || 'auto'; } catch { return 'auto'; } });
  const previewState = useRef({ previewActive, customActive, theme });

  useEffect(() => {
    setCustom((current) => currentActiveBase(current, theme));
  }, [theme]);

  useEffect(() => {
    if (previewActive) applyCustomTheme(custom);
  }, [custom, previewActive]);

  useEffect(() => { previewState.current = { previewActive, customActive, theme }; }, [customActive, previewActive, theme]);
  useEffect(() => {
    const resolved = codeTheme === 'auto' ? (theme === 'dark' ? 'dark-vivid' : 'light-soft') : codeTheme;
    document.documentElement.dataset.codeTheme = resolved;
    try { localStorage.setItem('atlas.code-theme', codeTheme); } catch { /* storage unavailable */ }
  }, [codeTheme, theme]);
  useEffect(() => {
    const root = document.documentElement;
    applyTypographyVars(typography, root);
  }, []);
  useEffect(() => () => {
    const current = previewState.current;
    if (current.previewActive && !current.customActive) applyStoredTheme(current.theme);
  }, []);

  const notificationsRef = useRef(notifications);
  notificationsRef.current = notifications;
  const updateNotifications = (update: Partial<Omit<NotificationPreferences, 'categories' | 'quietHours'>> & { categories?: Partial<NotificationPreferences['categories']>; quietHours?: Partial<NotificationPreferences['quietHours']> }) => {
    const previous = notificationsRef.current;
    const next = { ...previous, ...update, categories: update.categories ? { ...previous.categories, ...update.categories } : previous.categories,
      quietHours: update.quietHours ? { ...previous.quietHours, ...update.quietHours } : previous.quietHours };
    // Optimistic write: the switch responds immediately. Storage failures are
    // only observable by reading the preference back (the service swallows the
    // quota error), so a mismatch restores the previous value instead of
    // leaving the UI ahead of what this machine will remember.
    setNotifications(next);
    notificationsRef.current = next;
    saveNotificationPreferences(next);
    const persisted = readNotificationPreferences();
    if (!sameNotificationPreferences(persisted, next)) {
      setNotifications(previous);
      notificationsRef.current = previous;
      onToast?.(tx('无法保存通知设置；已恢复原来的值'));
    }
  };
  const updateTypography = (patch: Partial<typeof typography>) => {
    const previous = typography;
    const next = { ...previous, ...patch };
    setTypography(next);
    applyTypographyVars(next);
    try {
      localStorage.setItem('atlas.preference.u4-appearance', JSON.stringify({ ...JSON.parse(localStorage.getItem('atlas.preference.u4-appearance') ?? '{}'), ...next }));
    } catch {
      // Roll the draft and the document variables back together.
      setTypography(previous);
      applyTypographyVars(previous);
      onToast?.(tx('界面偏好保存失败；已恢复原来的值'));
    }
  };
  const changeLocale = (value: Locale) => {
    setLocale(value); saveLocale(value);
  };
  const setNotificationLevel = (level: NotificationPreferences['level']) => {
    updateNotifications({ level, enabled: level !== 'off',
      completionMode: level === 'all' ? 'always' : level === 'off' ? 'never' : 'background',
      categories: level === 'all'
        ? { completion: true, failure: true, approval: true, question: true, background: true }
        : { completion: level === 'attention', failure: level === 'attention', approval: level === 'attention', question: level === 'attention', background: false } });
  };
  const sendTestNotification = async () => {
    if (typeof Notification === 'undefined') { onToast?.(tx('当前环境不支持系统通知')); return; }
    let currentPermission = Notification.permission;
    if (currentPermission === 'default') currentPermission = await Notification.requestPermission();
    if (!alive.current) return;
    setPermission(currentPermission);
    if (currentPermission !== 'granted') { onToast?.(tx('系统通知权限未开启')); return; }
    new Notification(tx('Atlas 测试通知'), { body: tx('系统通知可以正常显示。') });
    onToast?.(tx('已发送测试通知'));
  };

  const setColor = (key: keyof CustomTheme['colors'], value: string) => {
    setCustom((current) => ({ ...current, colors: { ...current.colors, [key]: value } }));
    setThemeMessage(null);
  };

  const importTheme = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    try {
      const text = await file.text();
      if (!alive.current) return;
      const parsed = parseCustomTheme(JSON.parse(text) as unknown);
      setCustom(parsed);
      setThemeError(null);
      setThemeMessage(tx(`已验证：${parsed.name}`));
    } catch (error) {
      if (!alive.current) return;
      setThemeError(tx(error instanceof Error ? error.message : '无法读取这个主题文件'));
      setThemeMessage(null);
    }
  };

  const scanThemeDirectory = async (event: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(event.target.files ?? []).filter((file) => file.name.toLowerCase().endsWith('.json'));
    event.target.value = '';
    let parsed: ReturnType<typeof parseThemeDirectoryFiles>;
    try {
      parsed = parseThemeDirectoryFiles(await Promise.all(files.map(async (file) => ({ name: file.webkitRelativePath || file.name, text: await file.text() }))));
    } catch (error) {
      if (!alive.current) return;
      setThemeError(tx(error instanceof Error ? error.message : '无法读取主题目录'));
      setThemeMessage(null);
      return;
    }
    if (!alive.current) return;
    const scanned = parsed.themes;
    setDirectoryThemes(scanned);
    setDirectorySelection(0);
    if (scanned.length) {
      setCustom(scanned[0]); applyCustomTheme(scanned[0]); setPreviewActive(true); setThemeError(null);
      setThemeMessage(tx(`扫描到 ${scanned.length} 个主题；当前预览「${scanned[0].name}」${parsed.rejected.length ? `，${parsed.rejected.length} 个 JSON 未通过校验` : ''}`));
    } else {
      setThemeError(tx(files.length ? `未发现有效主题 JSON：${parsed.rejected.slice(0, 3).join('、')}` : '所选目录中没有 JSON 主题文件'));
      setThemeMessage(null);
    }
  };

  const preview = () => {
    try {
      const normalized = parseCustomTheme(custom);
      setCustom(normalized);
      applyCustomTheme(normalized);
      setPreviewActive(true);
      setThemeError(null);
      setThemeMessage(tx('正在预览；关闭设置后会恢复已保存主题'));
    } catch (error) {
      setThemeError(tx(error instanceof Error ? error.message : '主题数据无效'));
    }
  };

  const activate = () => {
    try {
      const normalized = parseCustomTheme(custom);
      onThemeChange(normalized.base);
      activateCustomTheme(normalized);
      setCustom(normalized);
      setCustomActive(true);
      setPreviewActive(true);
      setThemeError(null);
      setThemeMessage(tx('自定义主题已保存在这台电脑'));
      onToast?.(tx('已应用自定义主题'));
    } catch (error) {
      setThemeError(tx(error instanceof Error ? error.message : '主题数据无效'));
    }
  };

  const resetTheme = () => {
    clearCustomTheme();
    setCustomActive(false);
    setPreviewActive(false);
    setCustom(createCustomTheme(theme));
    setDirectoryThemes([]);
    setDirectorySelection(0);
    setThemeError(null);
    setThemeMessage(tx('已重置为内置主题'));
    onThemeChange(theme);
    applyStoredTheme(theme);
    onToast?.(tx('已重置为内置主题'));
  };

  const changeBase = (base: Theme) => setCustom((current) => {
    const defaults = createCustomTheme(current.base).colors;
    const untouched = COLOR_LABELS.every(([key]) => current.colors[key] === defaults[key]);
    return { ...current, base, colors: untouched ? createCustomTheme(base).colors : current.colors };
  });

  const requestPermission = async () => {
    if (typeof Notification === 'undefined') { setPermission('unsupported'); return; }
    const next = await Notification.requestPermission().catch(() => Notification.permission);
    if (!alive.current) return;
    setPermission(next);
    onToast?.(tx(next === 'granted' ? '已允许桌面通知' : next === 'denied' ? '系统已关闭桌面通知权限' : '尚未允许桌面通知'));
  };

  const selectClass = 'h-9 max-w-[230px] rounded-lg border border-line bg-[var(--sunken)] px-2.5 text-[12px] text-fg outline-none focus:border-brand';
  const textFieldClass = 'h-9 max-w-[230px] rounded-lg border border-line bg-[var(--sunken)] px-2.5 text-[12px] text-fg placeholder:text-fg-3 outline-none focus:border-brand';
  const quietButtonClass = 'inline-flex h-8 items-center gap-1.5 rounded-lg bg-sunken px-2.5 text-[12px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)] pressable hover:bg-hover hover:text-fg';

  return <div data-no-i18n className={styles.settingsPage}>
    <header className={styles.settingsHeader}>
      <div>
        <h1>{section === 'notifications' ? tx('桌面通知') : section === 'all' ? tx('外观与通知') : tx('外观与语音')}</h1>
        <p>{section === 'notifications'
          ? tx('通知级别、专注模式与系统权限；仅保存在这台电脑。')
          : tx('主题、界面字号、语音与桌面通知；仅保存在这台电脑的本地偏好里。')}</p>
      </div>
    </header>

    {(section === 'appearance' || section === 'all') && <>
      <section aria-labelledby="appearance-interface-label" className="grid gap-2">
        <p id="appearance-interface-label" className="m-0 px-1 text-[11.5px] font-medium text-fg-3">{tx('界面')}</p>
        <div className="divide-y divide-line rounded-2xl bg-card ring-1 ring-line">
          <SettingRow label={localeLabel} hint={tx('切换 Atlas 界面语言；仅影响这台设备。')}>
            <select aria-label={localeLabel} value={locale} onChange={(event) => changeLocale(event.target.value as Locale)} className={selectClass}>
              <option value="zh-CN">{tx('简体中文')}</option><option value="en-US">English</option><option value="ja-JP">日本語</option><option value="ko-KR">한국어</option><option value="ru-RU">Русский</option>
            </select>
          </SettingRow>
          <SettingRow label={tx('界面字号')} hint={tx('调整应用界面文字大小。')}>
            <select aria-label={tx('界面字号')} value={typography.fontSize ?? 16} onChange={(event) => updateTypography({ fontSize: Number(event.target.value) })} className={selectClass}>
              {[14, 15, 16, 17, 18].map((size) => <option key={size} value={size}>{size}px</option>)}
            </select>
          </SettingRow>
          <SettingRow label={tx('界面字体')} hint={tx('留空时使用系统默认字体。')}>
            <input aria-label={tx('界面字体')} value={typography.fontFamily ?? ''} onChange={(event) => updateTypography({ fontFamily: event.target.value })} placeholder={tx('系统默认')} className={textFieldClass} />
          </SettingRow>
          <SettingRow label={tx('等宽字体')} hint={tx('用于代码和终端文字。')}>
            <input aria-label={tx('等宽字体')} value={typography.monoFont ?? ''} onChange={(event) => updateTypography({ monoFont: event.target.value })} placeholder={tx('Consolas')} className={textFieldClass} />
          </SettingRow>
          <SettingRow label={tx('Vim 模式')} hint={tx('在消息输入框启用普通、插入和可视模式。')}>
            <Switch checked={vimEnabled} label={tx('Vim 模式')} onChange={(enabled) => {
              setVimEnabled(enabled);
              try { localStorage.setItem('atlas.preference.vim-mode', String(enabled)); } catch { /* local preference */ }
              window.dispatchEvent(new Event('atlas:vim-toggle'));
            }} />
          </SettingRow>
        </div>
        {vimEnabled && <p className="m-0 px-1 text-[11.5px] leading-5 text-fg-3">{tx('普通模式：h/j/k/l 移动，w/b/e 按词移动，0/$ 到行首尾；i/a/A/I/o/O 进入插入模式；v 选择；d/y/c 配合移动或连按两次（dd/yy/cc）；x 删除，p/P 粘贴，u 撤销。Enter 仍发送消息。')}</p>}
      </section>

      <section aria-labelledby="appearance-theme-label" className="grid gap-2">
        <p id="appearance-theme-label" className="m-0 px-1 text-[11.5px] font-medium text-fg-3">{tx('主题与代码配色')}</p>
        <div className="divide-y divide-line rounded-2xl bg-card ring-1 ring-line">
          <SettingRow label={tx('主题')} hint={tx('跟随系统会同步 Windows 明暗；选择其他主题后会锁定当前主题。')}>
            <select aria-label={tx('主题')} value={readThemeMode() === 'system' ? 'system' : theme} onChange={(event) => {
              const value = event.target.value;
              if (value === 'system') {
                try { localStorage.setItem('atlas.preference.theme-mode', 'system'); } catch { /* local preference */ }
                const query = matchMedia('(prefers-color-scheme: dark)'); onThemeChange(query.matches ? 'dark' : 'light');
              } else {
                try { localStorage.setItem('atlas.preference.theme-mode', 'manual'); } catch { /* local preference */ }
                setCustomActive(false); setPreviewActive(false); onThemeChange(value as Theme); applyStoredTheme(value as Theme); setCustom(createCustomTheme(value as Theme));
              }
            }} className={selectClass}>
              <option value="system">{tx('跟随系统')}</option><option value="light">{tx('明亮')}</option><option value="dark">{tx('暗色')}</option><option value="aurora">{tx('晨光')}</option>
            </select>
          </SettingRow>
          <SettingRow label={tx('代码语法高亮')} hint={tx('自动会跟随明暗主题；也可以固定选择配色。')}>
            <select aria-label={tx('代码语法高亮主题')} value={codeTheme} onChange={(event) => setCodeTheme(event.target.value)} className={selectClass}>
              <option value="auto">{tx('自动跟随外观')}</option><option value="light-soft">{tx('浅色 · 柔和')}</option><option value="light-vivid">{tx('浅色 · 鲜明')}</option><option value="dark-soft">{tx('深色 · 柔和')}</option><option value="dark-vivid">{tx('深色 · 鲜明')}</option>
            </select>
          </SettingRow>
          <div className="grid gap-3 px-3.5 py-3">
            <pre className="m-0 overflow-auto rounded-lg bg-code p-3"><code className="hljs language-typescript"><span className="hljs-keyword">const</span> label = <span className="hljs-string">'Atlas'</span>;</code></pre>
            <div role="radiogroup" aria-label={tx('内置主题')} className="grid grid-cols-3 gap-2.5">
              {THEMES.map((item) => <button key={item.id} type="button" role="radio" aria-checked={!customActive && theme === item.id} onClick={() => {
                setCustomActive(false); setPreviewActive(false); onThemeChange(item.id); applyStoredTheme(item.id); setCustom(createCustomTheme(item.id));
              }} className={cn('pressable rounded-xl bg-sunken p-2 text-left ring-1 ring-line', !customActive && theme === item.id && 'bg-brand-soft ring-brand')}>
                <span className="block h-14 rounded-lg shadow-[inset_0_0_0_1px_var(--line)]" style={{ background: item.swatch }} />
                <b className="mt-1.5 flex items-center gap-1 px-0.5 text-[12.5px] font-medium text-fg">{tx(item.label)}{!customActive && theme === item.id && <Check size={13} className="text-brand" aria-hidden />}</b>
                <small className="block px-0.5 pb-0.5 text-[11px] text-fg-3">{tx(item.hint)}</small>
              </button>)}
            </div>
          </div>
        </div>
      </section>

      <section aria-labelledby="appearance-voice-label" className="grid gap-2">
        <p id="appearance-voice-label" className="m-0 px-1 text-[11.5px] font-medium text-fg-3">{tx('语音')}</p>
        <div className="divide-y divide-line rounded-2xl bg-card ring-1 ring-line">
          <SettingRow label={tx('朗读音色')} hint={tx('选择系统提供的中文语音。')}>
            <select aria-label={tx('设置朗读音色')} value={speechVoice} onChange={(event) => onSpeechVoiceChange?.(event.target.value)} className={cn(selectClass, 'max-w-[260px]')}>
              <option value="">{tx('系统默认')}</option>{speechVoices.filter((voice) => voice.lang.toLowerCase().startsWith('zh')).map((voice) => <option key={voice.name} value={voice.name}>{voice.name}</option>)}
            </select>
          </SettingRow>
          <SettingRow label={tx('朗读语速')} hint={tx('速度范围 0.8× 至 1.5×。')}>
            <select aria-label={tx('设置朗读语速')} value={speechRate} onChange={(event) => onSpeechRateChange?.(Number(event.target.value))} className={selectClass}>
              {[0.8, 1, 1.2, 1.5].map((rate) => <option key={rate} value={rate}>{rate}×</option>)}
            </select>
          </SettingRow>
          <div className="flex justify-end px-3.5 py-2">
            <button type="button" onClick={onSpeechPreview} className={quietButtonClass}>{tx('试听当前音色')}</button>
          </div>
        </div>
      </section>

      <section aria-labelledby="appearance-custom-label" className="grid gap-2">
        <p id="appearance-custom-label" className="m-0 px-1 text-[11.5px] font-medium text-fg-3">{tx('自定义主题')}</p>
        <div className="rounded-2xl bg-card ring-1 ring-line">
          <div className="flex flex-wrap items-start justify-between gap-3 px-3.5 pt-3.5">
            <p className="m-0 max-w-[400px] text-[12px] leading-[1.6] text-fg-3">{tx('导入 Atlas 的版本化 JSON，也可以调整颜色后预览。所有颜色会先验证为十六进制值。')}</p>
            <div className="flex flex-wrap gap-2">
              <label className={quietButtonClass}>
                <input type="file" accept="application/json,.json" className="sr-only" onChange={(event) => void importTheme(event)} />{tx('导入 JSON')}
              </label>
              <label className={quietButtonClass}>
                <input type="file" multiple className="sr-only" {...({ webkitdirectory: '', directory: '' } as Record<string, string>)} onChange={(event) => void scanThemeDirectory(event)} />{tx('扫描主题目录')}
              </label>
            </div>
          </div>
          {directoryThemes.length > 0 && <label className="mt-3 grid max-w-[380px] gap-1 px-3.5 text-[12px] text-fg-3">{tx('目录主题预览')}
            <select aria-label={tx('目录主题预览')} value={directorySelection} onChange={(event) => {
              const index = Number(event.target.value); const next = directoryThemes[index]; if (!next) return;
              setDirectorySelection(index);
              setCustom(next); applyCustomTheme(next); setPreviewActive(true); setThemeError(null); setThemeMessage(tx(`正在预览目录主题「${next.name}」；应用并保存后生效`));
            }} className={cn(selectClass, 'max-w-none w-full')}>{directoryThemes.map((item, index) => <option key={`${item.name}-${index}`} value={index}>{item.name}</option>)}</select>
          </label>}
          <div className="mt-3 divide-y divide-line border-t border-line">
            <label className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-4 px-3.5 py-2.5 text-[12px] text-fg-2">{tx('主题名称')}
              <input aria-label={tx('主题名称')} value={custom.name} maxLength={48} onChange={(event) => setCustom((current) => ({ ...current, name: event.target.value }))} className="h-9 w-[230px] rounded-lg border border-line bg-[var(--sunken)] px-2.5 text-[13px] text-fg outline-none focus:border-brand" />
            </label>
            <label className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-4 px-3.5 py-2.5 text-[12px] text-fg-2">{tx('基础配色')}
              <select value={custom.base} onChange={(event) => changeBase(event.target.value as Theme)} className={cn(selectClass, 'w-[230px] max-w-none')}>{THEMES.map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}</select>
            </label>
            {COLOR_LABELS.map(([key, label]) => <label key={key} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-4 px-3.5 py-2 text-[12px] text-fg-2">
              <span className="min-w-0">{tx(label)}</span>
              <span className="flex items-center gap-2">
                <code className="font-mono text-[11px] tabular-nums text-fg-3">{custom.colors[key]}</code>
                <input aria-label={`${tx('主题颜色：')}${tx(label)}`} type="color" value={custom.colors[key].slice(0, 7)} onChange={(event) => setColor(key, event.target.value)} className="size-7 cursor-pointer rounded-md border-0 bg-transparent p-0" />
              </span>
            </label>)}
          </div>
          <div aria-label={tx('Session prompt 颜色预览')} className="mx-3.5 mt-3 max-w-[520px] rounded-xl px-4 py-3 text-[13px]" style={{ backgroundColor: custom.colors.promptBackground, color: custom.colors.promptForeground }}>
            <small className="mb-1 block opacity-65">{tx('Session prompt preview')}</small>{tx('这是会话 prompt 气泡文字的颜色预览。')}
          </div>
          <div className="mt-3 flex flex-wrap items-center gap-2 px-3.5 pb-3.5">
            <button type="button" onClick={preview} className={quietButtonClass}>{tx('预览')}</button>
            <button type="button" onClick={activate} className="pressable inline-flex h-8 items-center gap-1.5 rounded-lg bg-brand px-3 text-[12px] font-medium text-on-primary"><Check size={14} />{tx('应用并保存')}</button>
            <button type="button" onClick={resetTheme} className={quietButtonClass}><RotateCcw size={13} />{tx('重置')}</button>
            {customDirty && <span role="status" data-theme-dirty="" className="text-[11px] text-fg-3">{tx('未保存的修改')}</span>}
            {customActive && <span className="text-[11px] text-brand">{tx('当前使用：')}{custom.name}</span>}
          </div>
          {themeError && <p role="alert" className="mx-3.5 mb-3 mt-0 text-[12px] text-danger">{tx(themeError)}</p>}
          {themeMessage && !themeError && <p role="status" className="mx-3.5 mb-3 mt-0 text-[12px] text-fg-3">{tx(themeMessage)}</p>}
        </div>
      </section>
    </>}

    {(section === 'notifications' || section === 'all') && <>
      <section aria-labelledby="notifications-level-label" className="grid gap-2">
        <p id="notifications-level-label" className="m-0 px-1 text-[11.5px] font-medium text-fg-3">{tx('桌面通知')}</p>
        <div className="divide-y divide-line rounded-2xl bg-card ring-1 ring-line">
          <SettingRow label={tx('通知级别')} hint={tx('需要关注的事件、全部事件或关闭通知')}>
            <select aria-label={tx('通知级别')} value={notifications.level} onChange={(event) => setNotificationLevel(event.target.value as NotificationPreferences['level'])} className={selectClass}>
              <option value="attention">{tx('只在需要我时')}</option><option value="all">{tx('全部')}</option><option value="off">{tx('关闭')}</option>
            </select>
          </SettingRow>
          <SettingRow label={tx('启用桌面通知')} hint={tx('关闭后不再发送系统通知')}>
            <Switch checked={notifications.enabled} label={tx('启用桌面通知')} onChange={(enabled) => updateNotifications({ enabled })} />
          </SettingRow>
          <SettingRow label={tx('任务完成时')} hint={tx('选择 Atlas 在哪种情况下显示完成提醒')}>
            <select aria-label={tx('任务完成通知时机')} value={notifications.completionMode} onChange={(event) => updateNotifications({ completionMode: event.target.value as NotificationPreferences['completionMode'] })} className={selectClass}>
              <option value="never">{tx('从不')}</option><option value="background">{tx('仅在后台')}</option><option value="always">{tx('始终')}</option>
            </select>
          </SettingRow>
          {CATEGORY_LABELS.map(([kind, label, hint]) => <SettingRow key={kind} label={tx(label)} hint={tx(hint)}>
            <Switch checked={notifications.categories[kind]} label={tx(label)} onChange={(checked) => updateNotifications({ categories: { ...notifications.categories, [kind]: checked } })} />
          </SettingRow>)}
          <SettingRow label={tx('播放系统提示音')} hint={tx('由桌面通知使用系统声音设置')}>
            <span className="flex items-center gap-2 text-[12px] text-fg-3"><Volume2 size={15} aria-hidden /><Switch checked={notifications.sound} label={tx('播放系统提示音')} onChange={(sound) => updateNotifications({ sound })} /></span>
          </SettingRow>
        </div>
      </section>

      <section aria-labelledby="notifications-focus-label" className="grid gap-2">
        <p id="notifications-focus-label" className="m-0 px-1 text-[11.5px] font-medium text-fg-3">{tx('专注与静默')}</p>
        <div className="divide-y divide-line rounded-2xl bg-card ring-1 ring-line">
          <SettingRow label={tx('专注模式')} hint={tx('专注模式开启时，暂停所有 Atlas 桌面通知')}>
            <span className="flex items-center gap-2"><Moon size={15} className="text-fg-3" aria-hidden /><Switch checked={notifications.focusMode} label={tx('专注模式')} onChange={(focusMode) => updateNotifications({ focusMode })} /></span>
          </SettingRow>
          <SettingRow label={tx('静默时段')} hint={tx('在此本地时间段内暂停通知')}>
            <Switch checked={notifications.quietHours.enabled} label={tx('静默时段')} onChange={(enabled) => updateNotifications({ quietHours: { enabled } })} />
          </SettingRow>
          {notifications.quietHours.enabled && <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-4 px-3.5 py-2.5 text-[12px] text-fg-3">
            <span>{tx('静默时段（本地时间）')}</span>
            <span className="flex flex-wrap items-center gap-2">
              <span>{tx('从')}</span>
              <input aria-label={tx('静默开始时间')} type="time" value={notifications.quietHours.start} onChange={(event) => updateNotifications({ quietHours: { start: event.target.value } })} className="h-9 rounded-lg border border-line bg-[var(--sunken)] px-2 text-fg outline-none focus:border-brand" />
              <span>{tx('到')}</span>
              <input aria-label={tx('静默结束时间')} type="time" value={notifications.quietHours.end} onChange={(event) => updateNotifications({ quietHours: { end: event.target.value } })} className="h-9 rounded-lg border border-line bg-[var(--sunken)] px-2 text-fg outline-none focus:border-brand" />
            </span>
          </div>}
        </div>
      </section>

      <section aria-labelledby="notifications-permission-label" className="grid gap-2">
        <p id="notifications-permission-label" className="m-0 px-1 text-[11.5px] font-medium text-fg-3">{tx('系统权限')}</p>
        <div className="divide-y divide-line rounded-2xl bg-card ring-1 ring-line">
          <SettingRow label={`${tx('系统权限：')}${tx(permissionLabel(permission))}`} hint={tx('Atlas 无法覆盖操作系统或浏览器的通知权限。')}>
            {permission !== 'granted' && permission !== 'unsupported' && <button type="button" onClick={() => void requestPermission()} className={quietButtonClass}>{tx('请求权限')}</button>}
          </SettingRow>
          <SettingRow label={tx('测试系统通知')} hint={tx('确认系统是否允许 Atlas 显示通知')}>
            <button type="button" onClick={() => void sendTestNotification()} className={quietButtonClass}>{tx('发送测试通知')}</button>
          </SettingRow>
        </div>
      </section>
    </>}
  </div>;
}

function currentActiveBase(custom: CustomTheme, theme: Theme): CustomTheme {
  return custom.base === theme ? custom : { ...custom, ...(!readCustomTheme() ? createCustomTheme(theme) : {}) };
}

interface TypographyPreference { fontSize?: number; monoFont?: string; fontFamily?: string }

function applyTypographyVars(value: TypographyPreference, root: HTMLElement = document.documentElement): void {
  root.style.setProperty('--atlas-font-size', `${value.fontSize ?? 16}px`);
  root.style.setProperty('--atlas-mono-font', value.monoFont?.trim() ? `${value.monoFont}, Consolas, monospace` : 'Consolas, monospace');
  root.style.setProperty('--atlas-font', value.fontFamily?.trim() || 'inherit');
}

function sameCustomTheme(left: CustomTheme, right: CustomTheme): boolean {
  if (left.version !== right.version || left.name !== right.name || left.base !== right.base) return false;
  return COLOR_LABELS.every(([key]) => left.colors[key] === right.colors[key]);
}

function sameNotificationPreferences(left: NotificationPreferences, right: NotificationPreferences): boolean {
  return left.enabled === right.enabled && left.level === right.level
    && left.completionMode === right.completionMode && left.sound === right.sound
    && left.focusMode === right.focusMode
    && CATEGORY_LABELS.every(([kind]) => left.categories[kind] === right.categories[kind])
    && left.quietHours.enabled === right.quietHours.enabled
    && left.quietHours.start === right.quietHours.start
    && left.quietHours.end === right.quietHours.end;
}

function permissionLabel(value: string): string {
  return value === 'granted' ? '已允许' : value === 'denied' ? '已拒绝' : value === 'unsupported' ? '此环境不支持' : '尚未允许';
}

function readThemeMode(): string {
  try { return localStorage.getItem('atlas.preference.theme-mode') === 'system' ? 'system' : 'manual'; }
  catch { return 'manual'; }
}

function SettingRow({ label, hint, children }: { label: string; hint: string; children: React.ReactNode }) {
  return <div data-setting-row data-setting-label={label} data-setting-terms={hint} className="set-row min-h-[56px]">
    <div className="min-w-0"><div className="text-[12.5px] text-fg">{label}</div><small className="mt-0.5 block text-[11.5px] leading-[1.5] text-fg-2">{hint}</small></div>
    <div className="flex min-w-0 items-center justify-end gap-2">{children}</div>
  </div>;
}

function Switch({ checked, onChange, label }: { checked: boolean; onChange: (checked: boolean) => void; label: string }) {
  return <button type="button" role="switch" aria-checked={checked} aria-label={label} className="switch" onClick={() => onChange(!checked)} />;
}

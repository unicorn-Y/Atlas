import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { messages as jaJP } from './locales/ja-JP';
import { messages as koKR } from './locales/ko-KR';
import { messages as ruRU } from './locales/ru-RU';

/**
 * Every copy key that App.tsx / Composer.tsx / UpdateBanner.tsx /
 * AppearanceNotificationsPanel.tsx / U4SettingsPanel.tsx resolves through
 * t()/tn()/tx()/useLocaleText(), including the labels those panels look up
 * from static tables (themes, notification categories, palette colors, parse
 * errors, permission states) and the U4 panel copy that is staged for wiring.
 */
const REQUIRED_KEYS: readonly string[] = [
  'Vim 模式',
  'Vim 模式已开启',
  'Vim 模式已关闭',
  '设置',
  '普通模式',
  '可视模式',
  '插入模式',
  '下载并重启安装',
  '立即更新源码',
  '收起',
  '查看说明',
  '跳过这个版本',
  '稍后提醒',
  '当前环境不支持系统通知',
  '系统通知权限未开启',
  'Atlas 测试通知',
  '系统通知可以正常显示。',
  '已发送测试通知',
  '已验证：__U26_SLOT_0__',
  '无法读取这个主题文件',
  '扫描到 __U26_SLOT_0__ 个主题；当前预览「__U26_SLOT_1__」__U26_SLOT_2__',
  '未发现有效主题 JSON：__U26_SLOT_0__',
  '所选目录中没有 JSON 主题文件',
  '正在预览；关闭设置后会恢复已保存主题',
  '主题数据无效',
  '自定义主题已保存在这台电脑',
  '已应用自定义主题',
  '已重置为内置主题',
  '已允许桌面通知',
  '系统已关闭桌面通知权限',
  '尚未允许桌面通知',
  '桌面通知',
  '外观与语音',
  '切换 Atlas 界面语言；仅影响这台设备。',
  '简体中文',
  '界面字号',
  '调整应用界面文字大小。',
  '界面字体',
  '留空时使用系统默认字体。',
  '系统默认',
  '等宽字体',
  '用于代码和终端文字。',
  '在消息输入框启用普通、插入和可视模式。',
  '普通模式：h/j/k/l 移动，w/b/e 按词移动，0/$ 到行首尾；i/a/A/I/o/O 进入插入模式；v 选择；d/y/c 配合移动或连按两次（dd/yy/cc）；x 删除，p/P 粘贴，u 撤销。Enter 仍发送消息。',
  '主题与代码配色',
  '主题',
  '跟随系统会同步 Windows 明暗；选择其他主题后会锁定当前主题。',
  '跟随系统',
  '明亮',
  '暗色',
  '晨光',
  '代码语法高亮',
  '自动会跟随明暗主题；也可以固定选择配色。',
  '代码语法高亮主题',
  '自动跟随外观',
  '浅色 · 柔和',
  '浅色 · 鲜明',
  '深色 · 柔和',
  '深色 · 鲜明',
  '内置主题',
  '语音',
  '朗读音色',
  '选择系统提供的中文语音。',
  '设置朗读音色',
  '朗读语速',
  '速度范围 0.8× 至 1.5×。',
  '设置朗读语速',
  '试听当前音色',
  '自定义主题',
  '导入 Atlas 的版本化 JSON，也可以调整颜色后预览。所有颜色会先验证为十六进制值。',
  '导入 JSON',
  '扫描主题目录',
  '目录主题预览',
  '正在预览目录主题「__U26_SLOT_0__」；应用并保存后生效',
  '主题名称',
  '基础配色',
  'Session prompt 颜色预览',
  '这是会话 prompt 气泡文字的颜色预览。',
  '预览',
  '应用并保存',
  '重置',
  '未保存的修改',
  '当前使用：',
  '通知级别',
  '需要关注的事件、全部事件或关闭通知',
  '只在需要我时',
  '全部',
  '关闭',
  '启用桌面通知',
  '关闭后不再发送系统通知',
  '任务完成时',
  '选择 Atlas 在哪种情况下显示完成提醒',
  '任务完成通知时机',
  '从不',
  '仅在后台',
  '始终',
  '播放系统提示音',
  '由桌面通知使用系统声音设置',
  '专注与静默',
  '专注模式',
  '专注模式开启时，暂停所有 Atlas 桌面通知',
  '静默时段',
  '在此本地时间段内暂停通知',
  '静默时段（本地时间）',
  '从',
  '静默开始时间',
  '到',
  '静默结束时间',
  '系统权限',
  '系统权限：',
  'Atlas 无法覆盖操作系统或浏览器的通知权限。',
  '请求权限',
  '测试系统通知',
  '确认系统是否允许 Atlas 显示通知',
  '发送测试通知',
  '必须更新 Atlas',
  '当前版本 __U26_SLOT_0__ 已停止支持。最低支持版本为 __U26_SLOT_1__，请安装 __U26_SLOT_2__ 后继续使用。',
  '下载并安装受支持版本',
  '取消下载',
  '该 Release 暂无 Windows 安装包，应用将保持锁定，直到发布包可用。',
  '无法保存通知设置；已恢复原来的值',
  '界面偏好保存失败；已恢复原来的值',
  '无法读取主题目录',
  '外观与通知',
  '通知级别、专注模式与系统权限；仅保存在这台电脑。',
  '主题、界面字号、语音与桌面通知；仅保存在这台电脑的本地偏好里。',
  '界面',
  '主题颜色：',
  '界面语言',
  '白瓷',
  '夜航',
  '白色纸面，暖灰底，几乎只用黑白',
  '柔和极光，半透明面板',
  '中性深灰，黄铜点缀',
  '背景',
  '文字',
  '强调色',
  '面板',
  '代码区',
  'Session prompt 背景',
  'Session prompt 文字',
  '任务完成',
  '任务失败',
  '需要批准',
  '需要回复',
  '后台活动',
  '一轮工作结束时提醒',
  '运行报错或失败时提醒',
  '有需要你确认的操作时提醒',
  'Atlas 正在等你补充信息时提醒',
  '后台运行状态变化时提醒',
  '已允许',
  '已拒绝',
  '此环境不支持',
  '尚未允许',
  '主题文件必须是 JSON 对象',
  '不支持这个主题版本（支持 1 和 2）',
  '主题底色必须是 light、aurora 或 dark',
  'background、foreground、accent、surface 和 codeBackground 都必须是 6 位或 8 位十六进制颜色',
  'promptBackground 和 promptForeground 必须是 6 位或 8 位十六进制颜色',
  '顾问模型',
  'Agent 可用「请教顾问」工具获取第二意见。',
  '不使用顾问',
  '会话预设',
  '默认工作区',
  '当前模型',
  '应用',
  '删除',
  '预设名称',
  '工作目录',
  '默认推理强度',
  '环境变量 JSON，如 {"NODE_ENV":"test"}',
  '默认技能，逗号分隔',
  '保存会话预设',
  '导入 ChatGPT 历史',
  '选择官方数据导出包内的 conversations.json。',
  '选择 conversations.json',
  '手机推送',
  '复用已配置的 Atlas 渠道和 chat ID。',
  '启用推送',
  '渠道 chat ID',
  '需要确认',
  '出错',
  '保存手机推送',
  '顾问模型已保存',
  '已清除顾问模型',
  '保存顾问模型失败：__U26_SLOT_0__',
  '环境变量必须是字符串键值对象',
  '会话预设已保存',
  '无法保存预设：__U26_SLOT_0__',
  'ChatGPT 历史已导入',
  '无法导入文件',
  '手机推送设置已保存',
  '保存推送设置失败：__U26_SLOT_0__',
  '导入 __U26_SLOT_0__ 个 ChatGPT 会话；共 __U26_SLOT_1__ 条消息__U26_SLOT_2__。',
  '；跳过 __U26_SLOT_0__ 个已导入过的会话',
];

const CATALOGS = { 'ja-JP': jaJP, 'ko-KR': koKR, 'ru-RU': ruRU } as const;
const LOCALES = ['ja-JP', 'ko-KR', 'ru-RU'] as const;
const VERSION_SOURCE = '当前版本 2.1.0 已停止支持。最低支持版本为 2.3.0，请安装 2.4.0 后继续使用。';
const VERSION_EXPECTED = {
  'ja-JP': 'バージョン 2.1.0 はサポート終了です。最小サポートバージョンは 2.3.0 です。続行するには 2.4.0 をインストールしてください。',
  'ko-KR': '버전 2.1.0은(는) 더 이상 지원되지 않습니다. 최소 지원 버전은 2.3.0입니다. 계속하려면 2.4.0을(를) 설치하세요.',
  'ru-RU': 'Версия 2.1.0 больше не поддерживается. Минимальная поддерживаемая версия — 2.3.0. Установите 2.4.0, чтобы продолжить.',
};

describe('bundled ja/ko/ru locale catalogs', () => {
  it('translate every key used by the wired renderer files', () => {
    for (const locale of LOCALES) {
      const messages = CATALOGS[locale];
      expect(Object.keys(messages).length, `${locale} catalog is too small`).toBeGreaterThanOrEqual(REQUIRED_KEYS.length);
      for (const key of REQUIRED_KEYS) {
        expect(messages[key], `${locale} is missing ${key}`).toBeTruthy();
        expect(messages[key], `${locale} left the source copy untranslated: ${key}`).not.toBe(key);
      }
    }
  });

  it('uses the expected script for each language', () => {
    expect(jaJP['通知级别']).toMatch(/[\u3040-\u30ff]/);
    expect(koKR['通知级别']).toMatch(/[\uac00-\ud7af]/);
    expect(ruRU['通知级别']).toMatch(/[\u0400-\u04ff]/);
    // Product names stay as-is rather than being transliterated.
    expect(ruRU['Vim 模式']).toContain('Vim');
    expect(jaJP['Vim 模式']).toContain('Vim');
  });
});

describe('locale loading, detection, and fallback', () => {
  const values = new Map<string, string>();
  const documentStub = { documentElement: { lang: '' }, body: { dataset: {} as Record<string, string> } };

  beforeEach(() => {
    values.clear();
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => values.set(key, value),
      removeItem: (key: string) => values.delete(key),
    });
    vi.stubGlobal('document', documentStub);
  });
  afterEach(() => vi.unstubAllGlobals());

  it('loads each new locale lazily and serves translated t()/tn() copy', async () => {
    vi.resetModules();
    const i18n = await import('./i18n');
    for (const locale of LOCALES) {
      expect(i18n.isLocaleMessagesLoaded(locale)).toBe(false);
      // Before the lazy catalog lands the Chinese source is the safe fallback.
      expect(i18n.t('通知级别', locale)).toBe('通知级别');

      i18n.setLocale(locale);
      await i18n.loadLocaleMessages(locale);

      expect(i18n.isLocaleMessagesLoaded(locale)).toBe(true);
      expect(i18n.t('通知级别', locale)).toBe(CATALOGS[locale]['通知级别']);
      expect(i18n.t('桌面通知', locale)).not.toBe('桌面通知');
      expect(i18n.tn('updates', '必须更新 Atlas', locale)).toBe(CATALOGS[locale]['必须更新 Atlas']);
      expect(i18n.tn('updates', VERSION_SOURCE, locale)).toBe(VERSION_EXPECTED[locale]);
    }
  });

  it('detects ja/ko/ru from navigator.language prefixes without persisting a choice', async () => {
    vi.resetModules();
    vi.stubGlobal('navigator', { language: 'ja-JP' });
    const i18n = await import('./i18n');
    expect(i18n.detectLocale()).toBe('ja-JP');
    expect(i18n.detectLocale('ja')).toBe('ja-JP');
    expect(i18n.detectLocale('ko-KR')).toBe('ko-KR');
    expect(i18n.detectLocale('ru-RU')).toBe('ru-RU');
    expect(i18n.detectLocale('en-GB')).toBe('en-US');
    expect(i18n.detectLocale('zh-TW')).toBe('zh-CN');
    expect(i18n.detectLocale('fr-FR')).toBe('zh-CN');

    // Detection only reads navigator; it never writes the user preference.
    expect(i18n.readLocale()).toBe('ja-JP');
    expect(values.size).toBe(0);

    // An unset preference keeps the historical Chinese default for en/zh
    // systems; only the newly bundled prefixes auto-select.
    vi.stubGlobal('navigator', { language: 'en-US' });
    expect(i18n.readLocale()).toBe('zh-CN');
  });

  it('keeps an explicit stored locale ahead of navigator detection', async () => {
    vi.resetModules();
    vi.stubGlobal('navigator', { language: 'ja-JP' });
    values.set('atlas.preference.locale', 'zh-CN');
    const i18n = await import('./i18n');
    expect(i18n.readLocale()).toBe('zh-CN');
  });

  it('falls back to en-US and then the Chinese source for missing keys', async () => {
    vi.resetModules();
    const i18n = await import('./i18n');
    await i18n.loadLocaleMessages('ja-JP');
    // Bundled keys are translated directly from the ja catalog.
    expect(i18n.t('模型与服务', 'ja-JP')).not.toBe('模型与服务');
    await i18n.loadLocaleMessages('en-US');
    // Keys in none of the catalogs stay readable Chinese instead of throwing.
    expect(i18n.t('未收录的自定义文案', 'ja-JP')).toBe('未收录的自定义文案');
    expect(i18n.t('通知级别', 'zh-CN')).toBe('通知级别');
  });

  it('setLocale persists the choice, updates document lang, and starts the loader', async () => {
    vi.resetModules();
    const i18n = await import('./i18n');
    i18n.setLocale('ko-KR');
    expect(values.get('atlas.preference.locale')).toBe('ko-KR');
    expect(documentStub.documentElement.lang).toBe('ko-KR');
    expect(documentStub.body.dataset.language).toBe('ko-KR');
    await i18n.loadLocaleMessages('ko-KR');
    expect(i18n.t('桌面通知', 'ko-KR')).toBe('데스크톱 알림');
  });
});
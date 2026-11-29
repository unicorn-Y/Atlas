import { localizeTable, t } from '../../services/i18n';
import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { CornerDownLeft, Search, X } from 'lucide-react';
import { cn } from '../../ui/cn';
import {
  searchSettings, settingsItemsForPlatform, detectSettingsPlatform,
  type SettingsSearchItem, type SettingsSearchPane, type SettingsSearchPlatform,
} from './settingsSearchIndex';

const PANE_LABELS: Record<SettingsSearchPane, string> = localizeTable({
  models: t('模型与服务'), secrets: t('密钥库'), teach: t('桌面教学'), mainConfig: t('主体配置'),
  expert: t('专家模式'), network: t('模型网络'), webSearch: t('网页搜索'), security: t('工作区安全'),
  channels: t('Gateway 与渠道账号'), localModels: t('本地模型'), advanced: t('高级'), u4: t('会话与顾问'), memories: t('会话记忆'),
  usage: t('账户与用量'), limits: t('运行限制'), profiles: t('角色'), hooks: t('Hooks'),
  commands: t('自定义命令'), tools: t('脚本工具'), telegram: t('手机远程'), devices: t('设备'),
  pets: t('桌宠与宠物'), shortcuts: t('快捷键'), appearance: t('外观、字号、语音与通知'),
  plugins: t('插件与导入'), pluginUi: t('插件页面'), skills: t('Skills'), mcp: t('MCP 服务'),
  recipes: t('配方'), extensions: t('扩展目录与来源'), transfer: t('配置导入导出'),
  diagnostics: t('诊断'), resources: t('资源管理器'), feedback: t('反馈工单'),
  developer: t('开发者工具'), introspection: t('运行时自省'), storage: t('存储与保留'),
  platform: t('平台集成'), integrations: t('任务与集成'),
});

export function settingsPaneLabel(pane: SettingsSearchPane): string {
  return PANE_LABELS[pane] ?? pane;
}

export interface SettingsSearchProps {
  /** Whether the search surface is visible. */
  open: boolean;
  onClose: () => void;
  /** Called with the chosen concrete setting; the host switches to `item.pane`. */
  onSelect: (item: SettingsSearchItem) => void;
  /** Host platform override; production detects `window.atlasDesktop`. */
  platform?: SettingsSearchPlatform;
  /** Optional pre-filled query (e.g. the settings rail input). */
  initialQuery?: string;
  /** Override the index for tests or a narrowed build. */
  items?: readonly SettingsSearchItem[];
}

/**
 * Global settings search: searches concrete settings across every category and
 * returns a pane + item anchor. Keyboard: ↑/↓ moves, Enter selects, Escape closes.
 */
export default function SettingsSearch({
  open, onClose, onSelect, platform, initialQuery = '', items,
}: SettingsSearchProps) {
  const [query, setQuery] = useState(initialQuery);
  const [active, setActive] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const host = platform ?? detectSettingsPlatform();
  const index = useMemo(() => items ?? settingsItemsForPlatform(undefined, host), [host, items]);
  const results = useMemo(
    () => searchSettings(query, { items: index, platform: host, limit: 20 }),
    [host, index, query],
  );

  useEffect(() => {
    if (!open) return;
    setQuery(initialQuery);
    setActive(0);
    const handle = window.setTimeout(() => inputRef.current?.focus(), 30);
    return () => { window.clearTimeout(handle); };
  }, [initialQuery, open]);

  useEffect(() => { setActive(0); }, [query]);

  if (!open) return null;

  const choose = (item: SettingsSearchItem | undefined): void => {
    if (!item) return;
    onSelect(item);
    onClose();
  };

  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>): void => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setActive((value) => (results.length === 0 ? 0 : (value + 1) % results.length));
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setActive((value) => (results.length === 0 ? 0 : (value - 1 + results.length) % results.length));
    } else if (event.key === 'Enter') {
      event.preventDefault();
      choose(results[active]);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      onClose();
    }
  };

  return <div className="fixed inset-0 z-[70] grid place-items-start justify-center bg-black/25 pt-[12vh]" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
    <section role="dialog" aria-modal="true" aria-label={t("搜索设置")} data-settings-search className="w-[min(680px,calc(100vw-32px))] overflow-hidden rounded-2xl bg-overlay text-[13px] text-fg shadow-2xl">
      <div className="flex h-12 items-center gap-2 border-b border-line px-4">
        <Search size={16} className="shrink-0 text-fg-3" aria-hidden="true" />
        <input
          ref={inputRef}
          aria-label={t("搜索全部设置")}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={onKeyDown}
          placeholder={t("搜索全部设置，例如：字体、API 密钥、通知…")}
          className="min-w-0 flex-1 bg-transparent text-[14px] text-fg outline-none placeholder:text-fg-3"
        />
        {query ? <button type="button" aria-label={t("清除设置搜索")} onClick={() => setQuery('')} className="rounded p-1 text-fg-3 hover:bg-hover hover:text-fg"><X size={14} /></button> : null}
        <kbd className="rounded border border-line px-1.5 py-0.5 text-[10px] text-fg-3">Esc</kbd>
      </div>
      {query.trim() === '' ? (
        <p className="m-0 px-4 py-6 text-center text-[12px] text-fg-3">{t("输入关键词，搜索所有分类里的具体设置项。")}</p>
      ) : results.length === 0 ? (
        <p role="status" className="m-0 px-4 py-6 text-center text-[12px] text-fg-3">{t("没有匹配的设置项。")}</p>
      ) : (
        <ul role="listbox" aria-label={t("设置搜索结果")} className="m-0 max-h-[52vh] list-none overflow-y-auto p-1.5">
          {results.map((item, index) => <li key={item.id} role="option" aria-selected={index === active}>
            <button
              type="button"
              data-settings-search-item={item.id}
              onMouseEnter={() => setActive(index)}
              onClick={() => choose(item)}
              className={cn('flex w-full items-start gap-2 rounded-lg px-2.5 py-2 text-left', index === active ? 'bg-brand-soft' : 'hover:bg-hover')}
            >
              <span className="min-w-0 flex-1">
                <span className="flex flex-wrap items-baseline gap-x-2">
                  <b className="font-medium text-fg">{item.title}</b>
                  <span className="rounded-full bg-sunken px-1.5 py-0.5 text-[10px] text-fg-3">{settingsPaneLabel(item.pane)}</span>
                </span>
                {item.description ? <span className="mt-0.5 block truncate text-[11.5px] text-fg-3">{item.description}</span> : null}
              </span>
              {index === active ? <CornerDownLeft size={13} className="mt-1 shrink-0 text-fg-3" aria-hidden="true" /> : null}
            </button>
          </li>)}
        </ul>
      )}
      <footer className="flex items-center justify-between border-t border-line px-3 py-1.5 text-[10.5px] text-fg-3">
        <span>{t("↑ ↓ 选择 · Enter 打开 · Esc 关闭")}</span>
        <span>{t(`${results.length} 项`)}</span>
      </footer>
    </section>
  </div>;
}

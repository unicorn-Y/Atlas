import { t } from '../services/i18n';
import { useDeferredValue, useRef, useState } from 'react';
import { Check, Eye, FileText, Pencil } from 'lucide-react';
import MarkdownContent from '../components/MarkdownContent';
import { Button } from '../ui/Button';
import './user-sidebar-page.css';

export type UserSidebarPageDefinition = { id: string; title: string; description: string; content: string };

export const USER_SIDEBAR_PAGES_KEY = 'atlas.sidebar.user-pages';
export function readUserSidebarPages(): UserSidebarPageDefinition[] {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(USER_SIDEBAR_PAGES_KEY) ?? '[]');
    if (!Array.isArray(raw)) return [];
    return raw.flatMap((item): UserSidebarPageDefinition[] => item && typeof item.id === 'string' && typeof item.title === 'string'
      ? [{ id: item.id, title: item.title.slice(0, 80), description: typeof item.description === 'string' ? item.description.slice(0, 240) : '', content: typeof item.content === 'string' ? item.content : '' }]
      : []);
  } catch { return []; }
}

export default function UserSidebarPage({ page, onChange }: { page: UserSidebarPageDefinition; onChange: (page: UserSidebarPageDefinition) => void }) {
  const [editing, setEditing] = useState(false);
  const [showPreview, setShowPreview] = useState(false);
  const [titleInput, setTitleInput] = useState<string | null>(null);
  const contentRef = useRef<HTMLTextAreaElement>(null);
  const editRef = useRef<HTMLButtonElement>(null);
  const preview = useDeferredValue(page.content);
  const title = page.title.trim() || '未命名页面';
  const fieldClass = 'w-full min-w-0 rounded-lg border border-line bg-surface px-3 py-2 text-[13px] text-fg placeholder:text-fg-2';
  const update = (patch: Partial<UserSidebarPageDefinition>) => onChange({ ...page, ...patch });

  const finish = () => {
    setTitleInput(null);
    setEditing(false);
    if (titleInput !== null && titleInput.trim() && titleInput.trim() !== page.title) update({ title: titleInput.trim() });
    editRef.current?.focus({ preventScroll: true });
  };

  return <section aria-label={title} className="user-page min-h-0 min-w-0 flex-1 overflow-auto overscroll-contain" onKeyDown={(event) => {
    if (!editing || event.nativeEvent.isComposing || event.key.toLowerCase() !== 's' || !(event.ctrlKey || event.metaKey)) return;
    event.preventDefault();
    finish();
  }}>
    <div className="user-page-shell">
      <header className="user-page-header">
        <div className="min-w-0 flex-1">
          <h1 className="m-0 text-[26px] font-semibold leading-tight tracking-tight text-heading [overflow-wrap:anywhere]">{title}</h1>
          {editing && <p className="mb-0 mt-1.5 text-[12px] text-fg-2">{t(`更改会自动保存到本机`)}</p>}
          {!editing && page.description.trim() && <p className="mb-0 mt-2 max-w-[65ch] whitespace-pre-wrap text-[14px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{page.description}</p>}
        </div>
        <Button ref={editRef} variant={editing ? 'primary' : 'secondary'} aria-keyshortcuts={editing ? 'Control+s Meta+s' : undefined} onClick={() => {
          if (editing) finish();
          else {
            setShowPreview(false);
            setEditing(true);
            requestAnimationFrame(() => contentRef.current?.focus());
          }
        }}>{editing ? <Check aria-hidden="true" /> : <Pencil aria-hidden="true" />}{editing ? t("完成编辑") : t("编辑页面")}</Button>
      </header>
      {editing ? <div className="grid min-w-0 gap-5">
        <div className="user-page-fields">
          <label className="grid min-w-0 gap-1.5 text-[12px] font-medium text-fg-2">{t("页面名称")}
            <input name="title" autoComplete="off" value={titleInput ?? page.title} maxLength={80} className={fieldClass} onChange={(event) => {
              const value = event.target.value;
              setTitleInput(value);
              if (value.trim()) update({ title: value.trim() });
            }} onBlur={() => setTitleInput(null)} />
          </label>
          <label className="grid min-w-0 gap-1.5 text-[12px] font-medium text-fg-2">{t("页面说明")}
            <input name="description" autoComplete="off" value={page.description} maxLength={240} onChange={(event) => update({ description: event.target.value })} placeholder={t("可选，写一句页面用途…")} className={fieldClass} />
          </label>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label htmlFor="user-page-content" className="text-[12px] font-medium text-fg-2">{t(`页面内容（Markdown）`)}</label>
          <Button size="sm" variant={showPreview ? 'secondary' : 'ghost'} aria-pressed={showPreview} aria-controls="user-page-preview" onClick={() => setShowPreview((value) => !value)}><Eye aria-hidden="true" />{t("预览")}</Button>
        </div>
        <div className="user-page-workspace" data-preview={showPreview}>
          <textarea id="user-page-content" ref={contentRef} name="content" value={page.content} onChange={(event) => update({ content: event.target.value })} placeholder={t('记下想法、链接或清单…')} className="user-page-source" />
          <article id="user-page-preview" aria-label={t("Markdown 预览")} hidden={!showPreview} className="user-page-preview">
            {preview.trim() ? <MarkdownContent content={preview} /> : <p className="m-0 text-[13px] text-fg-2">{t(`页面内容会在这里显示。`)}</p>}
          </article>
        </div>
      </div> : page.content.trim() ? <article aria-label={t("页面内容")} className="user-page-document"><MarkdownContent content={page.content} /></article> :
        <div className="flex min-w-0 items-start gap-3 py-5 text-fg-2">
          <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-sunken"><FileText size={17} aria-hidden="true" /></span>
          <div><h2 className="m-0 text-[14px] font-semibold text-heading">{t(`这页还是空白`)}</h2><p className="mb-0 mt-1 text-[13px] leading-relaxed">{t(`选择“编辑页面”，添加笔记、链接或清单。`)}</p></div>
        </div>}
    </div>
  </section>;
}

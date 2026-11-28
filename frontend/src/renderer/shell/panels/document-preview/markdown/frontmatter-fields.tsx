/** frontmatter 字段面板；解析失败时逐字展示原始 YAML。 */
import { t } from '../../../../services/i18n';
import { useMemo, type ReactNode } from 'react';
import { cn } from '../../../../ui/cn';
import { parseFrontmatter } from './frontmatter';

export interface FrontmatterFieldsProps {
  /** 两个分隔符之间的原始 YAML。 */
  readonly source: string;
}

/**
 * 渲染 frontmatter 的顶层字段。
 * @param props - frontmatter 源。
 * @returns 字段表、非法 YAML 的回退，或空内容时的 null。
 */
export function FrontmatterFields({ source }: FrontmatterFieldsProps): ReactNode {
  const parsed = useMemo(() => parseFrontmatter(source), [source]);
  if (!parsed.ok) {
    return <div data-document-frontmatter-invalid className="grid gap-1.5">
      <p className="m-0 text-[11px] text-warn">{t(`frontmatter 无法按 YAML 子集解析：${parsed.reason}；以下是原始内容。`)}</p>
      <pre className="m-0 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] leading-[1.6] text-fg-3">{source}</pre>
    </div>;
  }
  if (parsed.fields.length === 0) return null;
  return <dl data-document-frontmatter className="m-0 grid gap-1.5">
    {parsed.fields.map((field, index) => <div key={`${field.key}:${index}`} className="grid grid-cols-[minmax(4.5rem,auto)_1fr] items-baseline gap-2 text-[11.5px] leading-relaxed">
      <dt className="truncate font-medium text-fg-3" title={field.key}>{field.key}</dt>
      <dd className="m-0 min-w-0 text-fg-2">
        {field.value.kind === 'scalar' && (field.value.value.length === 0
          ? <span className="text-fg-3">—</span>
          : <span className="whitespace-pre-wrap break-words">{field.value.value}</span>)}
        {field.value.kind === 'list' && (field.value.items.length === 0
          ? <span className="text-fg-3">—</span>
          : <ul className="m-0 flex list-none flex-wrap gap-1 p-0">
            {field.value.items.map((item, itemIndex) => <li key={itemIndex}
              className="rounded bg-sunken px-1.5 py-0.5 font-mono text-[10.5px]">{item.length === 0 ? '—' : item}</li>)}
          </ul>)}
        {field.value.kind === 'map' && <div className="grid gap-0.5">
          {field.value.entries.map((entry, entryIndex) => <div key={`${entry.key}:${entryIndex}`} className="flex min-w-0 gap-1.5">
            <span className="shrink-0 text-fg-3">{entry.key}:</span>
            <span className={cn('min-w-0 break-words', entry.value.length === 0 && 'text-fg-3')}>{entry.value.length === 0 ? '—' : entry.value}</span>
          </div>)}
        </div>}
      </dd>
    </div>)}
  </dl>;
}
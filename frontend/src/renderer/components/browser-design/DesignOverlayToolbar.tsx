import { useMemo, useState } from 'react';
import { Download, Send, X } from 'lucide-react';
import type { DesignToken, DesignTokenPatch } from './designInspector';

const CATEGORY_LABELS = { color: '颜色', font: '字体', spacing: '间距', radius: '圆角', other: '其他' } as const;

export default function DesignOverlayToolbar({ tokens, patches, onChange, onSend, onExport, onClose }: {
  tokens: DesignToken[];
  patches: DesignTokenPatch[];
  onChange: (name: string, value: string) => void;
  onSend: () => void;
  onExport: () => void;
  onClose: () => void;
}) {
  const [filter, setFilter] = useState<'all' | DesignToken['category']>('all');
  const visibleTokens = useMemo(() => tokens.filter((token) => filter === 'all' || token.category === filter), [tokens, filter]);
  return <section aria-label="Design 样式检查器" className="shrink-0 rounded-xl border border-line bg-panel p-3 shadow-lg">
    <div className="flex items-center gap-2">
      <div className="min-w-0 flex-1">
        <p className="m-0 text-[12.5px] font-medium text-fg">Design · :root CSS 变量</p>
        <p className="m-0 text-[10.5px] text-fg-3">实时预览保存在临时覆盖层，不改页面样式表。</p>
      </div>
      <label className="sr-only" htmlFor="browser-design-category">筛选变量类别</label>
      <select id="browser-design-category" value={filter} onChange={(event) => setFilter(event.target.value as typeof filter)} className="h-7 rounded-md bg-sunken px-2 text-[11px] text-fg">
        <option value="all">全部类别</option>
        {Object.entries(CATEGORY_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select>
      <button type="button" aria-label="关闭 Design 检查器" onClick={onClose} className="grid size-7 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={14} /></button>
    </div>
    <div className="mt-2 max-h-44 space-y-1 overflow-auto pr-1">
      {visibleTokens.length ? visibleTokens.map((token) => <label key={token.name} className="grid grid-cols-[minmax(0,1fr)_minmax(8rem,0.8fr)] items-center gap-2 text-[10.5px]">
        <span className="min-w-0 truncate font-mono text-fg-2" title={`${token.name} · ${CATEGORY_LABELS[token.category]}`}>{token.name}</span>
        <input aria-label={`编辑 ${token.name}`} value={token.value} onChange={(event) => onChange(token.name, event.target.value)} className="h-7 min-w-0 rounded-md bg-sunken px-2 font-mono text-[10.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
      </label>) : <p className="m-0 py-3 text-center text-[11px] text-fg-3">此页面没有可读取的 :root 自定义属性</p>}
    </div>
    <div className="mt-2 flex items-center gap-2 border-t border-line pt-2">
      <span className="min-w-0 flex-1 text-[10.5px] text-fg-3" aria-live="polite">{patches.length ? `${patches.length} 项待写回` : '尚未修改变量'}</span>
      <button type="button" disabled={!patches.length} onClick={onExport} className="inline-flex h-7 items-center gap-1 rounded-lg px-2 text-[11px] text-fg-2 hover:bg-hover disabled:opacity-40"><Download size={12} />导出补丁</button>
      <button type="button" disabled={!patches.length} onClick={onSend} className="inline-flex h-7 items-center gap-1 rounded-lg bg-brand-soft px-2 text-[11px] text-fg hover:bg-hover disabled:opacity-40"><Send size={12} />发给 Agent</button>
    </div>
  </section>;
}

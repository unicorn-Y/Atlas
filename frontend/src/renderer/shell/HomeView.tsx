import { localizeTable, t } from '../services/i18n';
import { useMemo, useState, type ReactNode } from 'react';
import { ChevronDown, ChevronLeft, ChevronRight, Lightbulb, MessageSquare } from 'lucide-react';
import type { ConversationSummary } from '@atlas/backend-adapter';
import { relativeTime } from '../services/api';
import Mark from '../components/Mark';
import { RecommendationList } from '../components/recommendations';
import { RecommendationPreferencesStore, type Recommendation } from '../components/recommendations/model';

export interface Suggestion { label: string; text: string; mode?: string }

export const SUGGESTIONS: Suggestion[] = localizeTable([
  { label: t("理一理今天要做的事"), text: t("帮我把今天要做的事理一理，按轻重缓急排个顺序：") },
  { label: t("把桌面截图按日期归档"), text: t("把桌面上的截图按拍摄日期归档到「图片/截图/年-月」文件夹里") },
  { label: t("写个脚本批量改文件名"), text: t("写一个脚本，把这个文件夹里的文件按「日期_序号」批量重命名：") },
  { label: t("画一张产品海报"), text: t("一张极简风格的产品海报，深色背景，产品居中，柔和的顶光"), mode: 'image' },
]);

export function greeting() {
  const hour = new Date().getHours();
  return hour < 5 ? '夜深了' : hour < 11 ? '早上好' : hour < 13 ? '中午好' : hour < 18 ? '下午好' : '晚上好';
}

export function stepHomeTip(index: number, offset: number, total = SUGGESTIONS.length): number {
  return total > 0 ? (index + offset + total) % total : 0;
}

export default function HomeView({ username, composer, notice, recent, onOpen, onSuggest, suggestions = SUGGESTIONS }: {
  username: string;
  composer: ReactNode;
  notice?: ReactNode;
  recent: ConversationSummary[];
  onOpen: (conversation: ConversationSummary) => void;
  onSuggest: (suggestion: Suggestion) => void;
  suggestions?: Suggestion[];
}) {
  const [tipIndex, setTipIndex] = useState(0);
  const [recommendationPreferences] = useState(() => new RecommendationPreferencesStore());
  const tip = suggestions.length > 0 ? suggestions[tipIndex % suggestions.length] : null;
  const recommendations: Recommendation[] = useMemo(() => suggestions.map((suggestion) => ({
    id: recommendationId(suggestion),
    capabilityId: `home:${suggestion.mode ?? 'chat'}`,
    title: suggestion.label,
    description: '',
    prompt: suggestion.text,
  })), [suggestions]);
  const suggestionById = useMemo(() => new Map(suggestions.map((suggestion) => [recommendationId(suggestion), suggestion])), [suggestions]);

  return <div className="scroll-contain relative min-h-0 flex-1 overflow-x-hidden overflow-y-auto">
    <div className="@container mx-auto w-full max-w-[936px] px-[clamp(16px,4vw,44px)] pt-[clamp(28px,8vh,72px)] pb-10">
      <header className="mb-6 flex min-w-0 items-center gap-3.5">
        <Mark className="size-9 shrink-0" />
        <h1 className="m-0 min-w-0 font-[family-name:var(--font-serif)] text-[36px] leading-[1.22] font-medium text-heading [overflow-wrap:anywhere] [text-wrap:balance]">
          {greeting()}{username !== 'User' ? `，${username}` : ''}
        </h1>
      </header>

      {composer}
      {notice && <div className="mt-3">{notice}</div>}

      <div className={`mt-8 grid min-w-0 gap-7 ${recent.length && suggestions.length ? '@min-[640px]:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]' : ''}`}>
        {recent.length > 0 && <section aria-labelledby="atlas-home-recent">
          <h2 id="atlas-home-recent" className="m-0 border-b border-line px-2 pb-2.5 text-[13px] font-semibold text-heading">{t(`继续任务`)}</h2>
          <div className="divide-y divide-line">
            {recent.map((conversation) => <button key={conversation.id} type="button" onClick={() => onOpen(conversation)}
              className="pressable flex min-h-11 w-full items-center gap-2.5 rounded-md px-2 py-2 text-left hover:bg-hover">
              <MessageSquare size={15} aria-hidden="true" className="shrink-0 text-fg-2" />
              <span className="min-w-0 flex-1 truncate text-[13px] font-medium text-fg" title={conversation.title}>{conversation.title}</span>
              <span className="shrink-0 text-[11.5px] tabular-nums text-fg-2">{conversation.updated_at ? relativeTime(conversation.updated_at) : t("对话")}</span>
              <ChevronRight size={14} aria-hidden="true" className="shrink-0 text-fg-2" />
            </button>)}
          </div>
        </section>}

        {suggestions.length > 0 && <RecommendationList items={recommendations} preferences={recommendationPreferences}
          onChoose={(choice) => {
            const selected = suggestionById.get(choice.recommendationId);
            if (selected) onSuggest(selected);
          }} />}
      </div>

      {tip && <details className="group mt-5 max-w-full border-t border-line text-[12px] text-fg-2">
        <summary className="flex min-h-9 w-fit max-w-full cursor-pointer list-none items-center gap-2 rounded-md px-2 text-fg-2 hover:bg-hover [&::-webkit-details-marker]:hidden">
          <Lightbulb size={14} aria-hidden="true" className="shrink-0" />
          {t("固定提示示例")}
          <ChevronDown size={13} aria-hidden="true" className="shrink-0 group-open:rotate-180" />
        </summary>
        <div className="mt-1.5 grid gap-3 rounded-xl bg-sunken/45 px-3 py-3">
          <p className="m-0 text-[13px] leading-relaxed text-fg [overflow-wrap:anywhere]" aria-live="polite" aria-atomic="true">{tip.text}</p>
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" aria-label={t("上一条首页示例")} onClick={() => setTipIndex((index) => stepHomeTip(index, -1, suggestions.length))}
              className="pressable grid size-7 place-items-center rounded-md text-fg-2 hover:bg-hover hover:text-fg"><ChevronLeft size={14} aria-hidden="true" /></button>
            <span className="text-[11.5px] tabular-nums text-fg-2">{tipIndex % suggestions.length + 1} / {suggestions.length}</span>
            <button type="button" aria-label={t("下一条首页示例")} onClick={() => setTipIndex((index) => stepHomeTip(index, 1, suggestions.length))}
              className="pressable grid size-7 place-items-center rounded-md text-fg-2 hover:bg-hover hover:text-fg"><ChevronRight size={14} aria-hidden="true" /></button>
            <button type="button" onClick={() => onSuggest(tip)}
              className="pressable ml-auto min-h-8 rounded-lg bg-surface px-2.5 text-[12px] font-medium text-fg ring-1 ring-line-strong hover:bg-hover">{t("填入完整示例")}</button>
          </div>
        </div>
      </details>}
    </div>
  </div>;
}

function recommendationId(suggestion: Suggestion): string {
  let hash = 2166136261;
  const value = `${suggestion.label}\u0000${suggestion.text}\u0000${suggestion.mode ?? 'chat'}`;
  for (let index = 0; index < value.length; index += 1) hash = Math.imul(hash ^ value.charCodeAt(index), 16777619);
  return `home-suggestion-${(hash >>> 0).toString(16)}`;
}

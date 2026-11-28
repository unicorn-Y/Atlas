import { t } from '../../services/i18n';
import { useEffect, useRef, useState } from 'react';
import {
  ThoughtTranslationController,
  type StreamSelectedThought,
  type ThoughtTranslationSelection,
  type ThoughtTranslationState,
  type TranslateSelectedThought,
} from './controller.js';

/**
 * Explicit translation affordance for text the caller has already shown and the user has selected.
 * The component owns no reasoning source: it only sends the selected plain text.
 */
export function ThoughtTranslation({ selectedText, selection, translate, stream, throttleMs }: {
  selectedText: string;
  selection: ThoughtTranslationSelection;
  translate: TranslateSelectedThought;
  /** Optional incremental provider. When present, a "实时翻译" toggle appears. */
  stream?: StreamSelectedThought;
  throttleMs?: number;
}) {
  const [state, setState] = useState<ThoughtTranslationState>({ status: 'idle' });
  const [showTranslation, setShowTranslation] = useState(false);
  const [live, setLive] = useState(stream !== undefined);
  const controller = useRef<ThoughtTranslationController>();
  const liveRef = useRef(live);
  liveRef.current = live;

  useEffect(() => {
    const instance = new ThoughtTranslationController(setState, translate, { ...(stream ? { stream } : {}), ...(throttleMs === undefined ? {} : { throttleMs }) });
    instance.setStreaming(liveRef.current);
    controller.current = instance;
    return () => {
      instance.dispose();
      if (controller.current === instance) controller.current = undefined;
    };
    // The provider callbacks identify the request. Live toggles go through setStreaming.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [translate, stream, throttleMs]);

  const busy = state.status === 'waiting' || state.status === 'translating';
  const translated = state.translated !== undefined && state.translated !== '' ? state.translated : undefined;
  const showingTranslation = showTranslation && translated !== undefined && state.status !== 'failed';
  const text = showingTranslation ? translated : selectedText;
  const liveAvailable = stream !== undefined;

  const start = (): void => {
    setShowTranslation(liveAvailable && live);
    controller.current?.request(selectedText, selection);
  };
  const toggleLive = (): void => {
    const next = !live;
    setLive(next);
    controller.current?.setStreaming(next);
  };

  return <section className="my-2 rounded-lg border border-line bg-surface px-3 py-2" aria-label={t("思考摘要翻译")}
    data-translation-state={state.status} data-translation-streaming={state.streaming === true ? 'true' : 'false'}>
    <div className="mb-2 flex flex-wrap items-center gap-2">
      <button type="button" disabled={busy || !selectedText.trim()} onClick={start}
        className="rounded-md border border-line px-2.5 py-1 text-[11.5px] text-fg hover:bg-hover disabled:cursor-not-allowed disabled:opacity-50">{t("翻译已选摘要")}</button>
      {busy && <button type="button" onClick={() => controller.current?.cancel()}
        className="rounded-md px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover">{t("取消翻译")}</button>}
      {!busy && (state.status === 'failed' || state.status === 'cancelled') && selectedText.trim() && <button type="button" onClick={start}
        className="rounded-md border border-line px-2 py-1 text-[11.5px] text-fg hover:bg-hover">{t("重试翻译")}</button>}
      {translated !== undefined && state.status === 'ready' && <button type="button" aria-pressed={showTranslation}
        onClick={() => setShowTranslation(value => !value)}
        className="rounded-md px-2 py-1 text-[11.5px] text-brand hover:bg-brand-soft">{showingTranslation ? t("显示原文") : t("显示译文")}</button>}
      {liveAvailable && <button type="button" aria-pressed={live} onClick={toggleLive}
        className="ml-auto rounded-md border border-line px-2 py-1 text-[11px] text-fg-3 hover:bg-hover"
        title={live ? '流式增量显示译文' : '完成后一次性显示译文'}>{t(`实时翻译：${live ? '开' : '关'}`)}</button>}
      <span className="text-[11px] text-fg-3" role="status" aria-live="polite">
        {state.status === 'waiting' ? t("等待翻译请求…")
          : state.status === 'translating' ? (state.streaming ? t("正在实时翻译…") : t("正在翻译…"))
            : state.status === 'failed' ? t(`翻译失败，仍显示原文${state.error ? `：${state.error}` : ''}`)
              : state.status === 'cancelled' ? t("已取消，仍显示原文") : ''}
      </span>
    </div>
    <p className="m-0 whitespace-pre-wrap break-words text-[12px] text-fg-2" aria-live={state.streaming ? 'polite' : 'off'}>{text}</p>
  </section>;
}
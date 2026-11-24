import { useEffect, useRef, useState } from 'react';
import { ThoughtTranslationController, type ThoughtTranslationSelection, type ThoughtTranslationState, type TranslateSelectedThought } from './controller.js';

/** Explicit translation affordance for text the caller has already shown and the user has selected. */
export function ThoughtTranslation({ selectedText, selection, translate }: {
  selectedText: string;
  selection: ThoughtTranslationSelection;
  translate: TranslateSelectedThought;
}) {
  const [state, setState] = useState<ThoughtTranslationState>({ status: 'idle' });
  const [showTranslation, setShowTranslation] = useState(false);
  const controller = useRef<ThoughtTranslationController>();
  useEffect(() => {
    const instance = new ThoughtTranslationController(setState, translate);
    controller.current = instance;
    return () => { instance.dispose(); if (controller.current === instance) controller.current = undefined; };
  }, [translate]);
  const busy = state.status === 'waiting' || state.status === 'translating';
  const text = showTranslation && state.status === 'ready' ? state.translated ?? selectedText : selectedText;
  return <section className="my-2 rounded-lg border border-line bg-surface px-3 py-2" aria-label="思考摘要翻译" data-translation-state={state.status}>
    <div className="mb-2 flex flex-wrap items-center gap-2">
      <button type="button" disabled={busy || !selectedText.trim()} onClick={() => { setShowTranslation(false); controller.current?.request(selectedText, selection); }}
        className="rounded-md border border-line px-2.5 py-1 text-[11.5px] text-fg hover:bg-hover disabled:cursor-not-allowed disabled:opacity-50">翻译已选摘要</button>
      {busy && <button type="button" onClick={() => controller.current?.cancel()} className="rounded-md px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover">取消翻译</button>}
      {state.status === 'ready' && <button type="button" aria-pressed={showTranslation} onClick={() => setShowTranslation(value => !value)}
        className="rounded-md px-2 py-1 text-[11.5px] text-brand hover:bg-brand-soft">{showTranslation ? '显示原文' : '显示译文'}</button>}
      <span className="text-[11px] text-fg-3" role="status" aria-live="polite">
        {state.status === 'waiting' ? '等待翻译请求…' : state.status === 'translating' ? '正在翻译…' : state.status === 'failed' ? `翻译失败，仍显示原文${state.error ? `：${state.error}` : ''}` : state.status === 'cancelled' ? '已取消，仍显示原文' : ''}
      </span>
    </div>
    <p className="m-0 whitespace-pre-wrap break-words text-[12px] text-fg-2">{text}</p>
  </section>;
}

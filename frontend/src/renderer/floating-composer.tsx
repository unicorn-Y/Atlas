import { localizeTable, t } from './services/i18n';
import { isImeComposing, isSubmitEnter } from './ui/inputModality';
import { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { ArrowUp, ArrowUpRight, Copy, LoaderCircle, PenLine, Sparkles, X } from 'lucide-react';
import { api } from './services/api';
import { Button } from './ui/Button';
import './desktop-surface';
import './floating-composer.css';

const ACTIONS = localizeTable([['write', '起草'], ['rewrite', '改写'], ['polish', '润色']] as const);
type Action = typeof ACTIONS[number][0];
type Context = { selectedText: string; conversationId?: string };
const submitShortcut = /Mac/i.test(navigator.platform) ? '⌘ Enter' : 'Ctrl + Enter';
const TEXT_LIMIT = 20_000;

function FloatingComposer() {
  const [mode, setMode] = useState<'ask' | 'write'>('ask');
  const [text, setText] = useState('');
  const [context, setContext] = useState<Context>({ selectedText: '' });
  const [action, setAction] = useState<Action>('rewrite');
  const [instruction, setInstruction] = useState('');
  const [result, setResult] = useState<{ text: string; model: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const requestRef = useRef<AbortController | null>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const instructionRef = useRef<HTMLInputElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);
  const resultRef = useRef<HTMLTextAreaElement>(null);
  const errorRef = useRef<HTMLParagraphElement>(null);
  const desktop = window.atlasDesktop;
  const hide = () => desktop?.hideFloatingComposer?.();

  useEffect(() => {
    let active = true;
    let received = false;
    const applyContext = (next: Context) => {
      requestRef.current?.abort();
      requestRef.current = null;
      setContext(next);
      setMode(next.selectedText ? 'write' : 'ask');
      setAction(next.selectedText ? 'rewrite' : 'write');
      setInstruction('');
      setResult(null);
      setBusy(false);
      setError('');
      setNotice('');
      requestAnimationFrame(() => {
        if (!active) return;
        bodyRef.current?.querySelector('.floating-writer-scroller')?.scrollTo({ top: 0 });
        (next.selectedText ? instructionRef : inputRef).current?.focus();
      });
    };
    const off = desktop?.onFloatingComposerContext?.((next) => {
      received = true;
      applyContext(next);
    });
    const load = desktop?.getFloatingComposerContext?.();
    if (load) void load.then((next) => { if (active && !received) applyContext(next); }).catch(() => undefined);
    else inputRef.current?.focus();
    return () => { active = false; off?.(); requestRef.current?.abort(); };
  }, [desktop]);

  const submit = () => {
    if (!text.trim() || !desktop?.submitFloatingComposer) return;
    desktop.submitFloatingComposer(text.trim());
    setText('');
  };

  const generate = async () => {
    if (requestRef.current || (!context.selectedText.trim() && !instruction.trim())) return;
    const controller = new AbortController();
    requestRef.current = controller;
    setBusy(true);
    setError('');
    setNotice('');
    setResult(null);
    try {
      const response = await api<{ text: string; model: string }>(
        desktop?.apiBaseUrl ?? 'http://127.0.0.1:8765', '/api/quick-write', {
          method: 'POST', signal: controller.signal, json: {
            action, selected_text: context.selectedText, instruction, conversation_id: context.conversationId,
          },
        },
      );
      if (controller.signal.aborted) return;
      if (!response.text.trim()) throw new Error(t("模型返回了空白内容。请调整素材或要求后重试。"));
      setResult(response);
      requestAnimationFrame(() => {
        resultRef.current?.focus({ preventScroll: true });
        resultRef.current?.scrollIntoView({ block: 'nearest' });
      });
    } catch (cause) {
      if (!controller.signal.aborted) {
        setError(cause instanceof Error ? cause.message : String(cause));
        requestAnimationFrame(() => errorRef.current?.scrollIntoView({ block: 'nearest' }));
      }
    } finally {
      if (requestRef.current === controller) { requestRef.current = null; setBusy(false); }
    }
  };

  const copyResult = async () => {
    if (!result) return;
    try { await navigator.clipboard.writeText(result.text); setNotice(t("已复制到剪贴板")); }
    catch { setNotice(t("复制失败，可选中预览文字手动复制。")); }
  };

  return <main className="floating-composer desktop-float" onKeyDown={(event) => {
    if (event.defaultPrevented || event.key !== 'Escape' || isImeComposing(event)) return;
    event.preventDefault();
    hide();
  }}>
    <header className="floating-composer-header">
      <Sparkles size={17} className="text-brand" aria-hidden="true" />
      <h1>{t(`快捷输入`)}</h1>
      <Button size="icon" variant="ghost" aria-label={t("关闭快捷输入")} title={t("关闭（Esc）")} onClick={hide}><X aria-hidden="true" /></Button>
    </header>
    <nav className="floating-composer-modes" aria-label={t("快捷输入模式")}>
      <Button size="sm" variant={mode === 'ask' ? 'secondary' : 'ghost'} aria-pressed={mode === 'ask'} onClick={() => setMode('ask')}>{t(`提问`)}</Button>
      <Button size="sm" variant={mode === 'write' ? 'secondary' : 'ghost'} aria-pressed={mode === 'write'} onClick={() => setMode('write')}><PenLine aria-hidden="true" />{t("写作")}</Button>
    </nav>
    <div ref={bodyRef} className="floating-composer-body">
      {mode === 'ask' ? <form className="floating-ask" onSubmit={(event) => { event.preventDefault(); submit(); }}>
        <textarea ref={inputRef} name="question" aria-label={t("快速输入")} placeholder={t("写下想问的问题或要交给 Atlas 的任务…")} value={text} maxLength={TEXT_LIMIT}
          onChange={(event) => setText(event.target.value)} onKeyDown={(event) => {
            if (!isSubmitEnter(event) || !(event.ctrlKey || event.metaKey)) return;
            event.preventDefault();
            submit();
          }} />
        <div className="floating-ask-footer">
          <kbd>{submitShortcut}</kbd>
          <Button type="submit" variant="primary" aria-keyshortcuts="Control+Enter Meta+Enter" disabled={!text.trim() || !desktop?.submitFloatingComposer}><ArrowUp aria-hidden="true" />{t("发送提问")}</Button>
        </div>
      </form> : <form className="floating-writer" onSubmit={(event) => { event.preventDefault(); void generate(); }} aria-busy={busy}>
        <div className="floating-writer-scroller">
          <fieldset disabled={busy} className="floating-writer-fields">
            <fieldset className="floating-actions" aria-label={t("写作操作")}>
              {ACTIONS.map(([key, label]) => <Button key={key} size="sm" aria-pressed={action === key} variant={action === key ? 'secondary' : 'ghost'} onClick={() => setAction(key)}>{label}</Button>)}
            </fieldset>
            <label>{t("素材")}<textarea name="source" aria-label={t("素材")} value={context.selectedText} maxLength={12000}
              placeholder={t("粘贴要改写或作为参考的文字…")} onChange={(event) => setContext({ ...context, selectedText: event.target.value })} /></label>
            <label>{t("补充要求")}<input ref={instructionRef} name="instruction" autoComplete="off" value={instruction} maxLength={2000}
              onChange={(event) => setInstruction(event.target.value)} placeholder={t("例如，改成发给同事的三句摘要…")} /></label>
          </fieldset>
          {error && <p ref={errorRef} role="alert" className="floating-error">{error}</p>}
          {result && <div className="floating-output">
            <label>{t("写作预览")}<textarea ref={resultRef} name="result" aria-label={t("写作预览")} className="floating-result" value={result.text} onChange={(event) => setResult({ ...result, text: event.target.value })} /></label>
            {result.model && <small title={result.model} className="floating-model">{result.model}</small>}

            {result.text.length > TEXT_LIMIT && <p className="floating-error">{t(`草稿最多 20,000 字符，可以先缩短预览或直接复制。`)}</p>}
            <span role="status" className="floating-notice">{notice}</span>
          </div>}
        </div>
        <div className="floating-writer-footer">
          <Button type="submit" size={result ? 'sm' : 'md'} variant={result ? 'ghost' : 'primary'} className={result ? 'mr-auto' : undefined} disabled={busy || (!context.selectedText.trim() && !instruction.trim())}>
            {busy && <LoaderCircle className="motion-safe:animate-spin" aria-hidden="true" />}{busy ? t("正在生成…") : result ? t("重新生成") : t("生成预览")}
          </Button>
          {result && <>
            <Button size="sm" variant="ghost" disabled={!result.text.trim()} onClick={() => void copyResult()}><Copy aria-hidden="true" />{t("复制")}</Button>
            <Button size="sm" variant="primary" disabled={!result.text.trim() || result.text.length > TEXT_LIMIT || !desktop?.returnFloatingDraft} onClick={() => desktop?.returnFloatingDraft?.(result.text, context.conversationId)}>
              <ArrowUpRight aria-hidden="true" />{context.conversationId ? t("回填会话草稿") : t("写入 Atlas 草稿")}
            </Button>
          </>}
        </div>
      </form>}
    </div>
  </main>;
}

createRoot(document.getElementById('root')!).render(<FloatingComposer />);

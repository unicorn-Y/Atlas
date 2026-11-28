import { t } from '../services/i18n';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { MessagesSquare, Send, Square, Plus, MessageSquareQuote, X } from 'lucide-react';
import { backend, useAtlasStore } from '../store/useAtlasStore';
import { api } from '../services/api';
import { Dialog } from '../ui/Dialog';
import { Button } from '../ui/Button';
import ConversationMessage from './ConversationMessage';
import { reduceAttemptText } from '../services/runtimeEvents';

interface Turn { question: string; answer: string; state: 'running' | 'done' | 'failed'; attemptChunks?: Record<string, string> }
interface ChatTab { id: string; title: string; turns: Turn[]; minimized: boolean }
interface Annotation { id: string; text: string; comment: string; start: number; end: number }

/**
 * Ask something about the conversation without steering it: the backend runs these read-only and
 * never saves them, so the main task and its history stay untouched.
 */
export default function SideChat({ open, onClose, conversationId, model, initialQuestion, blank = false, sourceContext = '' }: {
  open: boolean; onClose: () => void; conversationId?: string; model: string; initialQuestion?: string; blank?: boolean; sourceContext?: string;
}) {
  const [question, setQuestion] = useState('');
  const [tabs, setTabs] = useState<ChatTab[]>([{ id: 'initial', title: t("旁聊 1"), turns: [], minimized: false }]);
  const [activeTabId, setActiveTabId] = useState('initial');
  const [annotations, setAnnotations] = useState<Annotation[]>([]);
  const [annotationText, setAnnotationText] = useState('');
  const [annotationComment, setAnnotationComment] = useState('');
  const [annotationRange, setAnnotationRange] = useState('0:0');
  const [commandError, setCommandError] = useState('');
  const runRef = useRef<string | null>(null);
  const askedInitial = useRef('');
  const activeTab = tabs.find((tab) => tab.id === activeTabId) ?? tabs[0];
  const turns = activeTab?.turns ?? [];
  const setTurns = (update: Turn[] | ((current: Turn[]) => Turn[])) => setTabs((current) => current.map((tab) => tab.id !== activeTabId ? tab : {
    ...tab, turns: typeof update === 'function' ? update(tab.turns) : update,
  }));

  const ask = (text: string) => {
    const content = text.trim();
    if (!content || runRef.current) return;
    const runId = crypto.randomUUID();
    runRef.current = runId;
    setQuestion('');
    setTurns((current) => [...current, { question: content, answer: '', state: 'running' }]);
    const tabId = activeTabId;
    const update = (patch: Partial<Turn> | ((turn: Turn) => Partial<Turn>)) => setTabs((current) => current.map((tab) => tab.id !== tabId ? tab : ({
      ...tab, turns: tab.turns.map((turn, index) => index === tab.turns.length - 1
        ? { ...turn, ...(typeof patch === 'function' ? patch(turn) : patch) } : turn),
    })));
    const runEphemeral = () => {
      const priorContext = turns.filter((turn) => turn.state === 'done' && turn.answer).map((turn) => `用户：${turn.question}\n旁聊助手：${turn.answer}`).join('\n\n');
      const runContent = priorContext ? `临时聊天此前内容（仅用于本次回答）：\n${priorContext}\n\n当前问题：${content}` : content;
      const conversationSnapshot = blank ? '' : sourceContext;
      void backend.startRun({ type: 'run.start', run_id: runId, content: runContent,
        conversation_id: conversationId || crypto.randomUUID(), model, ephemeral: true, ephemeral_blank: true,
        ...(conversationSnapshot ? { ephemeral_context: conversationSnapshot } : {}) }, (envelope) => {
        if (envelope.event === 'message.delta' || envelope.event === 'message.rollback' || envelope.event === 'message.completed') {
          update((turn) => {
            const next = reduceAttemptText(
              { text: turn.answer, attemptChunks: turn.attemptChunks }, envelope.event, envelope.data ?? {},
            );
            return { answer: next.text, attemptChunks: next.attemptChunks };
          });
        }
        else if (envelope.event === 'run.completed') update({ state: 'done' });
        else if (envelope.event === 'run.failed') update((turn) => ({ state: 'failed', answer: turn.answer || String(envelope.data?.detail ?? '没能回答') }));
        else if (envelope.event === 'run.cancelled') update({ state: 'done' });
      }).catch((error) => update({ state: 'failed', answer: error instanceof Error ? error.message : '没能回答' }))
        .finally(() => { if (runRef.current === runId) runRef.current = null; });
    };
    // A single question on an existing conversation uses the detached
    // side-question endpoint (read-only snapshot, isolated model call). Prior
    // turns or annotation context still need the richer ephemeral run.
    const detached = Boolean(conversationId) && !blank && !sourceContext && turns.length === 0;
    if (!detached) { runEphemeral(); return; }
    void api<{ answer?: string }>(backend.apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId!)}/side-question`, {
      method: 'POST', json: { question: content, model },
    }).then((result) => {
      update({ answer: result.answer ?? '', state: 'done' });
    }).catch(() => {
      runEphemeral();
    }).finally(() => {
      if (!runRef.current || runRef.current === runId) runRef.current = null;
    });
  };

  useEffect(() => {
    if (open && initialQuestion && askedInitial.current !== initialQuestion) { askedInitial.current = initialQuestion; ask(initialQuestion); }
    if (!open) { askedInitial.current = ''; }
  }, [open, initialQuestion]);
  const stop = () => {
    try { if (runRef.current) backend.cancelRun(runRef.current); }
    catch (error) { useAtlasStore.setState({ error: error instanceof Error ? error.message : '停止请求失败' }); }
  };
  const SIDE_COMMANDS = ['/copy', '/diff', '/status'] as const;
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const trimmed = question.trim();
    setCommandError('');
    if (trimmed.startsWith('/')) {
      const [command, ...rest] = trimmed.split(/\s+/);
      const argument = rest.join(' ');
      if (!SIDE_COMMANDS.includes(command as typeof SIDE_COMMANDS[number])) { setCommandError('旁聊只支持 /copy、/diff、/status。'); return; }
      if (command === '/copy') {
        const answer = turns.at(-1)?.answer;
        if (!answer) { setCommandError('还没有可复制的旁聊回复。'); return; }
        void navigator.clipboard.writeText(answer).then(() => setCommandError('已复制最近一条旁聊回复。')).catch(() => setCommandError('复制失败，请检查剪贴板权限。'));
        setQuestion(''); return;
      }
      if (command === '/status') {
        setTurns((current) => [...current, { question: trimmed, answer: `模型：${model}\n会话：${conversationId || '空白临时会话'}\n模式：临时聊天（不写入主对话）`, state: 'done' }]);
        setQuestion(''); return;
      }
      ask(`请只读检查当前工作区的 Git diff${argument ? `（范围：${argument}）` : ''}，归纳改动与需要注意的问题；不要修改文件或调用有副作用的操作。`);
      return;
    }
    ask(trimmed);
  };
  const running = turns.at(-1)?.state === 'running';
  const newTab = () => {
    const id = crypto.randomUUID();
    setTabs((current) => [...current, { id, title: t(`旁聊 ${current.length + 1}`), turns: [], minimized: false }]);
    setActiveTabId(id); setQuestion('');
  };
  const addAnnotation = () => {
    const text = annotationText.trim();
    const [start, end] = annotationRange.split(':').map(Number);
    if (!text || !Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end <= start) return;
    setAnnotations((current) => [...current, { id: crypto.randomUUID(), text, comment: annotationComment.trim(), start, end }]);
    setAnnotationText(''); setAnnotationComment('');
  };
  const sendAnnotations = () => {
    if (!annotations.length) return;
    const formatted = `[正文批注汇总，请一次性处理]\n${annotations.map((item, index) => `${index + 1}. 原文（字符 ${item.start}-${item.end}）：${item.text}\n评论：${item.comment || '（未填写）'}`).join('\n\n')}`;
    window.dispatchEvent(new CustomEvent('atlas:add-selection-to-draft', { detail: { text: formatted } }));
    setAnnotations([]);
  };

  return <Dialog open={open} onOpenChange={(next) => { if (!next) { if (!window.confirm(t('关闭临时聊天？未保存的内容将清除。'))) return; stop(); setTabs([{ id: 'initial', title: t("旁聊 1"), turns: [], minimized: false }]); setActiveTabId('initial'); setAnnotations([]); onClose(); } }} label={blank ? t('空白临时聊天') : t('临时旁聊')} className="flex h-[min(720px,calc(100vh-48px))] w-[min(760px,calc(100vw-32px))] flex-col">
    <header className="flex items-center gap-2 px-5 pt-4 pb-3 shadow-[inset_0_-1px_0_var(--line)]">
      <MessagesSquare size={17} className="text-brand" />
      <b className="text-[15px] font-semibold text-heading">{blank ? t("空白临时聊天") : t("临时旁聊")}</b>
      <span className="text-[12.5px] text-fg-3">{blank ? t("不使用任何会话作为来源；内容仅保留在内存中") : t("内容仅保留在此窗口；关闭后清除，不进入历史、搜索或同步")}</span>
    </header>
    <div role="tablist" aria-label={t("旁聊标签")} className="flex shrink-0 items-center gap-1 overflow-x-auto px-3 py-2 shadow-[inset_0_-1px_0_var(--line)]">
      {tabs.map((tab) => <div key={tab.id} role="presentation" className="flex items-center">
        <button role="tab" aria-selected={tab.id === activeTabId} onClick={() => setActiveTabId(tab.id)} className={`rounded-lg px-3 py-1.5 text-[12px] ${tab.id === activeTabId ? 'bg-brand-soft text-brand' : 'text-fg-3 hover:bg-hover'}`}>{tab.title}</button>
        {tabs.length > 1 && <button aria-label={t(`关闭${tab.title}`)} onClick={() => { const next = tabs.filter((item) => item.id !== tab.id); setTabs(next); if (activeTabId === tab.id) setActiveTabId(next.at(-1)?.id ?? 'initial'); }} className="grid size-5 place-items-center text-fg-3"><X size={12} /></button>}
      </div>)}
      <button type="button" onClick={newTab} aria-label={t("新建旁聊标签")} className="grid size-7 shrink-0 place-items-center rounded-md text-fg-3 hover:bg-hover"><Plus size={15} /></button>
      <button type="button" onClick={() => setTabs((current) => current.map((tab) => tab.id === activeTabId ? { ...tab, minimized: !tab.minimized } : tab))} className="ml-auto rounded-md px-2 py-1 text-[11px] text-fg-3">{activeTab?.minimized ? t("展开回复") : t("收起回复")}</button>
    </div>
    {!activeTab?.minimized && <div className="min-h-0 flex-1 overflow-auto px-5">
      {turns.map((turn, index) => <div key={index}>
        <ConversationMessage role="user" content={turn.question} username="你" />
        <ConversationMessage role="assistant" content={turn.answer || (turn.state === 'running' ? '…' : '')} username="你" status={turn.state === 'running' ? '正在回答' : undefined} working={turn.state === 'running'} />
        {turn.answer && <button type="button" onClick={() => window.dispatchEvent(new CustomEvent('atlas:add-selection-to-draft', { detail: { text: t(`引用旁聊回复：\n> ${turn.answer}`) } }))} className="mb-2 inline-flex items-center gap-1 text-[11px] text-brand"><MessageSquareQuote size={13} />{t("引用发回主会话")}</button>}
      </div>)}
      {!turns.length && <p className="pt-16 text-center text-[13px] text-fg-3">{t(`比如「刚才那个报错是什么意思？」「这个方案还有别的做法吗？」`)}</p>}
    </div>}
    <section aria-label={t("正文批注")} className="shrink-0 px-4 py-2 shadow-[inset_0_1px_0_var(--line)]">
      <div className="mb-1 flex items-center justify-between"><b className="text-[12px] text-fg-2">{t(`多段正文批注（${annotations.length}）`)}</b><button type="button" disabled={!annotations.length} onClick={sendAnnotations} className="text-[11px] text-brand disabled:opacity-40">{t(`汇总发回主会话`)}</button></div>
      <div className="flex flex-wrap gap-2"><input value={annotationText} onChange={(event) => setAnnotationText(event.target.value)} placeholder={t("选中文本或粘贴原文")} aria-label={t("批注原文")} className="h-8 min-w-0 flex-1 rounded-md bg-sunken px-2 text-[12px]" />
        <input value={annotationRange} onChange={(event) => setAnnotationRange(event.target.value)} aria-label={t("选区范围")} title={t("字符范围，格式：起点:终点")} className="h-8 w-20 rounded-md bg-sunken px-2 text-[12px]" />
        <input value={annotationComment} onChange={(event) => setAnnotationComment(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter') addAnnotation(); }} placeholder={t("评论")} aria-label={t("批注评论")} className="h-8 min-w-24 flex-1 rounded-md bg-sunken px-2 text-[12px]" />
        <button type="button" onClick={addAnnotation} disabled={!annotationText.trim()} className="rounded-md bg-brand-soft px-2 text-[11px] text-brand disabled:opacity-40">{t(`添加`)}</button></div>
      {annotations.length > 0 && <div className="mt-1 flex gap-1 overflow-auto">{annotations.map((item, index) => <button key={item.id} type="button" onClick={() => setAnnotations((current) => current.filter((entry) => entry.id !== item.id))} title={`${item.text} — ${item.comment}`} className="max-w-40 truncate rounded bg-hover px-2 py-1 text-[10px] text-fg-3">{index + 1}. {item.text} ×</button>)}</div>}
    </section>
    <form onSubmit={submit} className="flex gap-2 p-4 shadow-[inset_0_1px_0_var(--line)]">
      <input autoFocus value={question} onChange={(event) => setQuestion(event.target.value)} placeholder={t("问一个旁支问题")} aria-label={t("旁问内容")}
        className="h-10 min-w-0 flex-1 rounded-[11px] bg-sunken px-3.5 text-[14px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
      {running ? <Button size="lg" onClick={stop}><Square />{t("停止")}</Button> : <Button size="lg" type="submit" variant="primary" disabled={!question.trim()}><Send />问</Button>}
    </form>
    {commandError && <p role="status" className="m-0 px-5 pb-3 text-[12px] text-fg-3">{commandError}</p>}
    {question.startsWith('/') && <div className="flex gap-1.5 px-5 pb-3" aria-label={t("旁聊可用命令")}>{SIDE_COMMANDS.filter((command) => command.startsWith(question.split(/\s/)[0])).map((command) => <button key={command} type="button" onClick={() => setQuestion(`${command} `)} className="rounded-md bg-brand-soft px-2 py-1 font-mono text-[11px] text-brand">{command}</button>)}</div>}
  </Dialog>;
}

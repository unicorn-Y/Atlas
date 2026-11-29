import { t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { AgentEvent } from '../../../types/runtime';
import MermaidBlock from '../../components/MermaidBlock';
import VisualizeCard from '../../components/gen-ui/VisualizeCard';
import { visualizeReferenceFromCanvas } from '../../components/gen-ui/references';
import { Empty } from './Empty';

type CanvasWidget = { id: string; title: string; format: 'mermaid' | 'html' | 'table' | 'gen-ui'; content: string };
type WidgetState = { modelContent?: unknown; privateContent?: unknown };
type FollowUpMessage = (message: string, widgetId: string, modelContent?: unknown) => void;
const MAX_WIDGET_STATE_CHARS = 32_000;
const MAX_FOLLOW_UP_CHARS = 4_000;

function boundedJson(value: unknown): unknown {
  try {
    const encoded = JSON.stringify(value);
    return encoded.length <= MAX_WIDGET_STATE_CHARS ? JSON.parse(encoded) as unknown : undefined;
  } catch { return undefined; }
}

function widgetBridgeHtml(content: string): string {
  const bridge = `<script>(function(){
    const parentOrigin = '*';
    let state = { modelContent: null, privateContent: null };
    const send = (type, payload) => parent.postMessage({ source: 'atlas-widget', type, payload }, parentOrigin);
    window.atlasWidget = Object.freeze({
      getWidgetState: () => state,
      setWidgetState: (next) => { state = next || {}; send('state', state); },
      sendFollowUpMessage: (message) => send('followup', { message: String(message ?? '') })
    });
    window.addEventListener('message', (event) => {
      if (event.source !== parent || !event.data || event.data.source !== 'atlas-host') return;
      if (event.data.type === 'state') { state = event.data.payload || state; window.dispatchEvent(new CustomEvent('atlas-widget-state', { detail: state })); }
    });
    send('ready', {});
  })();</script>`;
  const bodyClose = /<\/body\s*>/i;
  return bodyClose.test(content) ? content.replace(bodyClose, `${bridge}</body>`) : `${content}${bridge}`;
}

function widgetsFrom(events: AgentEvent[]): CanvasWidget[] {
  const widgets = new Map<string, CanvasWidget>();
  for (const event of events) {
    if (event.type !== 'canvas.update') continue;
    const data = event.data as Record<string, unknown>;
    const id = String(data.widget_id || 'default');
    const format = data.format;
    if (format !== 'mermaid' && format !== 'html' && format !== 'table' && format !== 'gen-ui') continue;
    const content = String(data.content || '').slice(0, 100000);
    const prior = widgets.get(id);
    widgets.set(id, {
      id, title: String(data.title || t("共享画布")).slice(0, 120), format,
      content: data.mode === 'append' && prior?.format === format ? `${prior.content}${content}`.slice(-100000) : content,
    });
  }
  return [...widgets.values()];
}

function TableView({ content }: { content: string }) {
  const table = useMemo(() => {
    try {
      const value = JSON.parse(content) as { columns?: unknown[]; rows?: unknown[] };
      if (!Array.isArray(value.columns) || !Array.isArray(value.rows)) return null;
      return { columns: value.columns.slice(0, 40).map(String), rows: value.rows.slice(0, 500) };
    } catch { return null; }
  }, [content]);
  if (!table) return <p role="alert" className="text-danger">{t(`表格数据格式错误；需要包含 columns 和 rows 数组的 JSON。`)}</p>;
  return <div className="overflow-auto"><table className="w-full border-collapse text-left text-[12px]"><thead><tr>{table.columns.map((column, index) => <th key={`${index}:${column}`} className="border-b border-line bg-sunken px-2 py-1.5 font-medium text-fg">{column}</th>)}</tr></thead><tbody>{table.rows.map((row, rowIndex) => {
    const values = Array.isArray(row) ? row : table.columns.map((column) => row && typeof row === 'object' ? (row as Record<string, unknown>)[column] : '');
    return <tr key={rowIndex}>{table.columns.map((_column, columnIndex) => <td key={columnIndex} className="border-b border-line px-2 py-1.5 text-fg-2">{String(values[columnIndex] ?? '')}</td>)}</tr>;
  })}</tbody></table></div>;
}

export default function AgentCanvasPanel({ events, onSendFollowUpMessage }: { events: AgentEvent[]; onSendFollowUpMessage?: FollowUpMessage }) {
  const widgets = useMemo(() => widgetsFrom(events), [events]);
  const [activeId, setActiveId] = useState('');
  const [widgetStates, setWidgetStates] = useState<Record<string, WidgetState>>({});
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const current = widgets.find((widget) => widget.id === activeId) ?? widgets.at(-1);
  const onFrameMessage = useCallback((event: MessageEvent): void => {
    const frame = iframeRef.current?.contentWindow;
    if (frame === null || frame === undefined || event.source !== frame || !event.data || event.data.source !== 'atlas-widget') return;
    if (event.data.type === 'ready') {
      frame.postMessage({ source: 'atlas-host', type: 'state', payload: widgetStates[current?.id ?? ''] ?? {} }, '*');
      return;
    }
    if (event.data.type === 'state' && current !== undefined) {
      const next = event.data.payload;
      if (next === null || typeof next !== 'object' || Array.isArray(next)) return;
      const modelContent = boundedJson((next as WidgetState).modelContent);
      const privateContent = boundedJson((next as WidgetState).privateContent);
      setWidgetStates((prior) => ({ ...prior, [current.id]: {
        ...(modelContent === undefined ? {} : { modelContent }),
        ...(privateContent === undefined ? {} : { privateContent }),
      } }));
    }
    if (event.data.type === 'followup' && current !== undefined && typeof event.data.payload?.message === 'string') {
      const message = event.data.payload.message.trim().slice(0, MAX_FOLLOW_UP_CHARS);
      if (message) {
        const state = widgetStates[current.id] ?? {};
        onSendFollowUpMessage?.(message, current.id, state.modelContent);
        if (onSendFollowUpMessage === undefined) {
          window.dispatchEvent(new CustomEvent('atlas:widget-followup', { detail: { message, widgetId: current.id, modelContent: state.modelContent } }));
        }
      }
    }
  }, [current, onSendFollowUpMessage, widgetStates]);

  useEffect(() => {
    window.addEventListener('message', onFrameMessage);
    return () => window.removeEventListener('message', onFrameMessage);
  }, [onFrameMessage]);
  if (!current) return <Empty title={t("等待 Agent 推送画布")} body={t("Agent 可以在任务执行时创建 Mermaid 图表、HTML 视图、数据表和可视化页面，并持续更新内容。")} />;
  const visualizeReference = current.format === 'gen-ui' ? visualizeReferenceFromCanvas(current.content) : null;
  return <section className="flex h-full min-h-0 flex-col gap-3" aria-label={t("Agent 共享画布")}>
    <header className="flex min-w-0 items-center gap-2"><div className="flex min-w-0 flex-1 gap-1 overflow-x-auto" role="tablist" aria-label={t("共享画布列表")}>
      {widgets.map((widget) => <button key={widget.id} role="tab" aria-selected={widget.id === current.id} onClick={() => setActiveId(widget.id)} className={`shrink-0 rounded-md px-2.5 py-1.5 text-[12px] ${widget.id === current.id ? 'bg-brand-soft text-brand' : 'text-fg-3 hover:bg-hover'}`}>{widget.title}</button>)}
    </div><span className="shrink-0 text-[10.5px] text-fg-3">{current.format === 'mermaid' ? t("图表") : current.format === 'gen-ui' ? t("可视化") : current.format === 'html' ? 'HTML' : t("表格")}</span></header>
    <div className="min-h-0 flex-1 overflow-auto rounded-xl border border-line bg-surface p-3" aria-live="polite" key={`${current.id}:${current.format}`}>
      {current.format === 'mermaid' ? <MermaidBlock source={current.content} />
        : current.format === 'table' ? <TableView content={current.content} />
          : current.format === 'gen-ui' ? (visualizeReference
            ? <VisualizeCard reference={visualizeReference} onSendFollowUpMessage={(message) => {
              if (onSendFollowUpMessage) onSendFollowUpMessage(message, current.id);
              else window.dispatchEvent(new CustomEvent('atlas:widget-followup', { detail: { message, widgetId: current.id } }));
            }} />
            : <p role="alert" className="text-danger">{t("可视化引用无效；需要绝对 html 路径或包含 path 的 JSON。")}</p>)
          : <iframe ref={iframeRef} title={t(`共享画布：${current.title}`)} sandbox="allow-scripts" srcDoc={widgetBridgeHtml(current.content)} onLoad={() => {
            iframeRef.current?.contentWindow?.postMessage({ source: 'atlas-host', type: 'state', payload: widgetStates[current.id] ?? {} }, '*');
          }} className="h-full min-h-80 w-full border-0 bg-white" />}
    </div>
    <details className="shrink-0 text-[11px] text-fg-3"><summary className="cursor-pointer">{t(`查看画布源内容`)}</summary><pre className="max-h-48 overflow-auto whitespace-pre-wrap rounded-lg bg-sunken p-2 font-mono">{current.content}</pre></details>
  </section>;
}

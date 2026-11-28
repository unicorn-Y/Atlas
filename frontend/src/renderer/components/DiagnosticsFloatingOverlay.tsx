import { t } from '../services/i18n';
import { useEffect, useState } from 'react';
import { api } from '../services/api';

export default function DiagnosticsFloatingOverlay({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [open, setOpen] = useState(false);
  const [state, setState] = useState<{ tasks: Array<{ id: string; kind: string; name: string; status: string; model?: string; duration_ms?: number; input_tokens?: number; output_tokens?: number; cached_tokens?: number; recent_tools?: Array<{ name: string; duration_ms: number; running?: boolean }> }>; event_queue_length: number }>({ tasks: [], event_queue_length: 0 });
  const [traces, setTraces] = useState<Array<{ request_id: string; model: string; provider: string; status: string; ttft_ms: number | null; total_duration_ms: number | null; retry_count: number }>>([]);
  useEffect(() => {
    const key = (event: KeyboardEvent) => { if (event.ctrlKey && event.shiftKey && event.key.toLowerCase() === 'd') { event.preventDefault(); setOpen((value) => !value); } };
    const toggle = () => setOpen((value) => !value);
    window.addEventListener('keydown', key); window.addEventListener('atlas:toggle-debug-overlay', toggle);
    return () => { window.removeEventListener('keydown', key); window.removeEventListener('atlas:toggle-debug-overlay', toggle); };
  }, []);
  useEffect(() => {
    if (!open) return;
    const refresh = () => {
      void api<typeof state>(apiBaseUrl, '/api/diagnostics/tasks').then(setState).catch(() => undefined);
      void api<{ traces: typeof traces }>(apiBaseUrl, '/api/diagnostics/model-traces?limit=5').then((result) => setTraces(result.traces)).catch(() => undefined);
    };
    refresh(); const timer = window.setInterval(refresh, 1000); return () => window.clearInterval(timer);
  }, [apiBaseUrl, open]);
  if (!open) return null;
  return <aside role="status" aria-label={t("实时调试浮层")} className="fixed bottom-4 right-4 z-[120] w-[340px] rounded-xl border border-brand/40 bg-panel p-3 text-[11.5px] text-fg shadow-2xl">
    <div className="flex items-center justify-between"><strong>{t(`Atlas 实时调试`)}</strong><button type="button" onClick={() => setOpen(false)} className="text-fg-3">{t(`关闭 · Ctrl+Shift+D`)}</button></div>
    <div className="mt-2 grid gap-1 font-mono"><div>{t(`阶段：${state.tasks.some((task) => task.status === 'running') ? '运行中' : '空闲'}`)}</div><div>{t(`活跃任务：${state.tasks.length}`)}</div><div>{t(`事件队列：${state.event_queue_length}`)}</div>{state.tasks.filter((task) => task.model).map((task) => <div key={task.id}>{t(`模型 ${task.model} · ${task.duration_ms ?? '未知'} ms · input/output ${task.input_tokens ?? '未知'}/${task.output_tokens ?? '未知'} token · cache ${task.cached_tokens ?? '未知'}`)}</div>)}{traces.slice(0, 3).map((trace) => <div key={trace.request_id}>{t(`请求 ${trace.model}/${trace.provider} · TTFT ${trace.ttft_ms ?? '未知'} ms · ${trace.total_duration_ms ?? '进行中'} ms · 重试 ${trace.retry_count}`)}</div>)}{state.tasks.flatMap((task) => task.recent_tools ?? []).slice(-5).map((tool, index) => <div key={`${tool.name}:${index}`}>{t(`工具 ${tool.name} · ${tool.duration_ms} ms${tool.running ? ' · 运行中' : ''}`)}</div>)}</div>
    <ul className="mb-0 mt-2 max-h-40 overflow-auto">{state.tasks.map((task) => <li key={task.id}>{task.kind} · {task.status} · {task.name}</li>)}</ul>
  </aside>;
}

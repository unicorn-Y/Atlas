import { t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { Check, Download, LoaderCircle, RefreshCw, Server } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import styles from '../../App.module.css';
import { usePanelAlive } from './panelLifecycle';

interface OllamaModel {
  name: string;
  size?: number | null;
  modified_at?: string;
  details?: {
    family?: string;
    parameter_size?: string;
    quantization_level?: string;
  };
}

interface OllamaPullJob {
  job_id: string;
  name: string;
  status: string;
  detail?: string;
  percent?: number | null;
  completed?: number | null;
  total?: number | null;
}
interface LlamaStatus { binary_path: string; model_path: string; port: number; running: boolean; healthy: boolean; managed: boolean; base_url: string }

interface LocalModelsPanelProps {
  apiBaseUrl: string;
}

const bytes = (value?: number | null) => {
  if (!value || value <= 0) return '';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit += 1; }
  return `${size.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
};

export default function LocalModelsPanel({ apiBaseUrl }: LocalModelsPanelProps) {
  const alive = usePanelAlive();
  const [models, setModels] = useState<OllamaModel[]>([]);
  const [modelName, setModelName] = useState('');
  const [job, setJob] = useState<OllamaPullJob | null>(null);
  const [loading, setLoading] = useState(false);
  const [starting, setStarting] = useState(false);
  const [registering, setRegistering] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [llama, setLlama] = useState<LlamaStatus | null>(null);
  const [llamaBinary, setLlamaBinary] = useState('');
  const [llamaModel, setLlamaModel] = useState('');
  const [llamaPort, setLlamaPort] = useState('8080');

  const refresh = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [ollama, llamaResult] = await Promise.allSettled([
        api<{ models: OllamaModel[] }>(apiBaseUrl, '/api/local/models/ollama/tags'),
        api<LlamaStatus>(apiBaseUrl, '/api/local/models/llama/status'),
      ]);
      if (!alive.current) return;
      if (ollama.status === 'fulfilled') setModels(ollama.value.models);
      else setError(ollama.reason instanceof Error ? ollama.reason.message : String(ollama.reason));
      if (llamaResult.status === 'fulfilled') {
        const llamaState = llamaResult.value;
        setLlama(llamaState); setLlamaBinary(llamaState.binary_path); setLlamaModel(llamaState.model_path); setLlamaPort(String(llamaState.port));
      }
    } catch (exc) {
      if (alive.current) setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (alive.current) setLoading(false);
    }
  }, [alive, apiBaseUrl]);

  useEffect(() => { void refresh(); }, [refresh]);

  useEffect(() => {
    if (!job || !['pending', 'connecting', 'downloading'].includes(job.status)) return;
    let cancelled = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const latest = await api<OllamaPullJob>(apiBaseUrl, `/api/local/models/ollama/jobs/${encodeURIComponent(job.job_id)}`);
        if (cancelled) return;
        setJob(latest);
        if (latest.status === 'completed') {
          setNotice(t(`已下载 ${latest.name}。`));
          void refresh();
          return;
        }
        if (latest.status === 'failed') return;
        timer = window.setTimeout(() => { void poll(); }, 1000);
      } catch (exc) {
        if (cancelled) return;
        setError(exc instanceof Error ? exc.message : String(exc));
        timer = window.setTimeout(() => { void poll(); }, 2000);
      }
    };
    timer = window.setTimeout(() => { void poll(); }, 500);
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [apiBaseUrl, job?.job_id, job?.status, refresh]);

  const pull = async () => {
    const name = modelName.trim();
    if (!name || starting) return;
    setStarting(true);
    setError('');
    setNotice('');
    try {
      const started = await api<{ job_id: string; name: string }>(apiBaseUrl, '/api/local/models/ollama/pull', {
        method: 'POST', json: { name },
      });
      setJob({ job_id: started.job_id, name: started.name, status: 'pending', detail: t("等待连接 Ollama…") });
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setStarting(false);
    }
  };

  const register = async (name: string) => {
    if (registering) return;
    setRegistering(name);
    setError('');
    setNotice('');
    try {
      const result = await api<{ id: string; name: string; added: boolean }>(apiBaseUrl, '/api/local/models/ollama/activate', {
        method: 'POST', json: { name },
      });
      setNotice(result.added
        ? t(`${result.name} 已加入 Atlas 本机模型路由；到“模型与服务”选择它即可设为当前模型。`)
        : t(`${result.name} 已在 Atlas 本机模型路由中。`));
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setRegistering('');
    }
  };

  const pulling = starting || Boolean(job && ['pending', 'connecting', 'downloading'].includes(job.status));

  const saveLlama = async () => {
    try {
      const state = await api<LlamaStatus>(apiBaseUrl, '/api/local/models/llama/config', { method: 'PUT', json: { binary_path: llamaBinary, model_path: llamaModel, port: Number(llamaPort) } });
      setLlama(state); setNotice(t("llama.cpp 设置已保存。"));
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
  };
  const llamaAction = async (action: 'start' | 'stop' | 'activate') => {
    try {
      if (action === 'activate') {
        const model = await api<{ id: string; added: boolean }>(apiBaseUrl, '/api/local/models/llama/activate', { method: 'POST', json: {} });
        setNotice(`${model.id} ${model.added ? t("已加入 Atlas 模型路由") : t("已在 Atlas 模型路由中")}。`); return;
      }
      const state = await api<LlamaStatus>(apiBaseUrl, `/api/local/models/llama/${action}`, { method: 'POST', json: {} });
      setLlama(state); setNotice(action === 'start' ? (state.healthy ? t(`llama.cpp 服务已就绪：${state.base_url}`) : t("llama.cpp 已启动，服务仍在加载；可稍后刷新状态。")) : t("已停止 Atlas 启动的 llama.cpp 服务。"));
    } catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
  };

  return (
    <div className={styles.settingsPage}>
    <section className={styles.settingsCard} aria-label={t("Ollama 本地模型")}>
      <div className={styles.settingsCardHeading}>
        <h2 className="flex items-center gap-2"><Server size={15} className="text-brand" aria-hidden />{t("Ollama 本地模型")}</h2>
        <Button type="button" variant="secondary" disabled={loading} onClick={() => void refresh()}>
          {loading ? <LoaderCircle size={14} className="animate-spin" aria-hidden /> : <RefreshCw size={14} aria-hidden />}{t("刷新")}
        </Button>
      </div>

      <div className="text-xs leading-5 text-fg-3">
        {t("只连接本机 127.0.0.1:11434，不扫描局域网。下载只会在你按“下载”后请求本机 Ollama；Ollama 随后从其模型库拉取。\n        添加到 Atlas 只登记 OpenAI-compatible 本机路由，不修改 provider 密钥，也不会自动切换当前模型。")}
      </div>

      {error && <p className="m-0 mt-3 rounded-lg bg-danger-soft px-3 py-2 text-xs text-danger [overflow-wrap:anywhere]" role="alert">{error}</p>}
      {notice && <p className="m-0 mt-3 rounded-lg bg-ok-soft px-3 py-2 text-xs text-fg [overflow-wrap:anywhere]" role="status">{notice}</p>}

      <form className="mt-3 flex flex-wrap gap-2" onSubmit={(event) => { event.preventDefault(); void pull(); }}>
        <input
          aria-label={t("Ollama 模型名称")}
          className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-sunken px-3 text-[12.5px] text-fg placeholder:text-fg-3 outline-none focus:border-brand"
          value={modelName}
          maxLength={256}
          onChange={(event) => setModelName(event.target.value)}
          placeholder={t("例如 qwen3.5:latest")}
        />
        <Button type="submit" variant="secondary" disabled={pulling || !modelName.trim()}>
          {pulling ? <LoaderCircle size={14} className="animate-spin" aria-hidden /> : <Download size={14} aria-hidden />}{t("下载模型")}
        </Button>
      </form>

      {job && <div className="mt-3 grid gap-1 rounded-xl bg-sunken px-3 py-2.5" role="status">
        <div className="flex min-w-0 items-center gap-2 text-xs">
          <span className="min-w-0 flex-1 truncate font-mono font-medium text-fg">{job.name}</span>
          <span className={cn('min-w-0 [overflow-wrap:anywhere]', job.status === 'failed' ? 'text-danger' : 'text-fg-3')}>{job.detail || job.status}</span>
          {job.status === 'completed' && <Check size={14} className="text-ok" aria-hidden />}
          {typeof job.percent === 'number' && <span className="tabular-nums text-fg-3">{job.percent}%</span>}
        </div>
        {typeof job.percent === 'number' && <div className="h-1 overflow-hidden rounded-full bg-ok-soft">
          <i className="block h-full rounded-full bg-ok" style={{ width: `${job.percent}%` }} />
        </div>}
        {job.total && <p className="m-0 text-[10.5px] tabular-nums text-fg-3">{bytes(job.completed)} / {bytes(job.total)}</p>}
      </div>}

      <div className="mt-4 grid gap-2">
        <b className="text-xs font-medium text-fg">{t("已安装模型（")}<span className="tabular-nums">{models.length}</span>）</b>
        {!models.length && !loading && !error && <p className="m-0 text-xs text-fg-3">{t(`本机 Ollama 尚未安装模型。`)}</p>}
        {models.length > 0 && <div className="set-list">
          {models.map((model) => {
            const details = [model.details?.family, model.details?.parameter_size, model.details?.quantization_level].filter(Boolean).join(' · ');
            return <div key={model.name} className="set-row">
              <div className="min-w-0">
                <div className="truncate font-mono text-[12.5px] font-medium text-fg">{model.name}</div>
                <small className="tabular-nums">{[details, bytes(model.size)].filter(Boolean).join(' · ') || t("本机已安装")}</small>
              </div>
              <Button type="button" variant="secondary" disabled={Boolean(registering)} onClick={() => void register(model.name)}>
                {registering === model.name ? <LoaderCircle size={13} className="animate-spin" aria-hidden /> : null}{t("添加到 Atlas")}
              </Button>
            </div>;
          })}
        </div>}
      </div>
    </section>
    <section className={styles.settingsCard} aria-label={t("llama.cpp 服务管理")}>
      <div className={styles.settingsCardHeading}>
        <h2 className="flex items-center gap-2"><Server size={15} className="text-brand" aria-hidden />{t("llama.cpp 服务")}</h2>
        <span className={cn('inline-flex items-center gap-1.5 text-[12px]', llama?.healthy ? 'text-ok' : llama?.running ? 'text-warn' : 'text-fg-3')}>
          <i className={cn('size-1.5 rounded-full', llama?.healthy ? 'bg-ok' : llama?.running ? 'bg-warn' : 'bg-fg-3')} aria-hidden />
          {llama?.healthy ? t("健康") : llama?.running ? t("启动中 / 外部实例") : t("已停止")}
        </span>
      </div>
      <div className="text-xs leading-5 text-fg-3">{t(`使用本机已安装的 llama-server 和 GGUF 文件；Atlas 仅绑定 127.0.0.1，不下载二进制或模型。启动后可将模型注册到模型列表。`)}</div>
      <div className={cn(styles.settingsForm, 'mt-3')}>
        <label>{t("llama-server 可执行文件路径")}<input value={llamaBinary} onChange={(event) => setLlamaBinary(event.target.value)} placeholder={t("llama-server.exe 的完整路径")} /></label>
        <label>{t("GGUF 模型路径")}<input value={llamaModel} onChange={(event) => setLlamaModel(event.target.value)} placeholder={t("本机模型 .gguf 完整路径")} /></label>
        <label className="max-w-40">{t("端口")}<input type="number" min={1} max={65535} value={llamaPort} onChange={(event) => setLlamaPort(event.target.value)} /></label>
      </div>
      <div className="mt-3 flex flex-wrap gap-2"><Button type="button" variant="secondary" onClick={() => void saveLlama()}>{t(`保存设置`)}</Button><Button type="button" variant="secondary" disabled={llama?.running} onClick={() => void llamaAction('start')}>{t(`启动`)}</Button><Button type="button" variant="ghost" disabled={!llama?.managed} onClick={() => void llamaAction('stop')}>{t(`停止`)}</Button><Button type="button" variant="secondary" disabled={!llama?.healthy} onClick={() => void llamaAction('activate')}>{t(`加入 Atlas 模型列表`)}</Button></div>
      {llama?.running && <p className="m-0 mt-2 text-xs text-fg-3">{t("服务地址：")}<code className="font-mono [overflow-wrap:anywhere]">{llama.base_url}</code></p>}
    </section>
    </div>
  );
}

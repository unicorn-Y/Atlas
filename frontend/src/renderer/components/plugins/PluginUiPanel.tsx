import { t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Puzzle, RefreshCw } from 'lucide-react';
import PluginUiPage from './PluginUiPage';
import { Empty } from '../../shell/panels/Empty';

type PluginUiSurface = {
  plugin: string;
  plugin_title: string;
  enabled: boolean;
  id: string;
  title: string;
  entry: string;
  resourceUri: string;
  /** Per-surface MCP server binding from the manifest; absent/empty when none. */
  server?: string | string[];
  available: boolean;
  reason: string;
  size: number | null;
  url: string;
};

/**
 * Plugin UI surface browser: lists manifest ``ui.surfaces`` from the backend
 * and renders the selected page through :component:`PluginUiPage`.
 */
export default function PluginUiPanel({ apiBaseUrl, sessionId }: { apiBaseUrl: string; sessionId?: string }) {
  const [surfaces, setSurfaces] = useState<PluginUiSurface[]>([]);
  const [selected, setSelected] = useState<string>('');
  const [html, setHtml] = useState('');
  const [loading, setLoading] = useState(true);
  const [pageLoading, setPageLoading] = useState(false);
  const [error, setError] = useState('');

  const loadList = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const response = await fetch(`${apiBaseUrl}/api/plugins/ui-surfaces`);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const body = await response.json() as { surfaces?: PluginUiSurface[] };
      const rows = body.surfaces ?? [];
      setSurfaces(rows);
      setSelected((current) => (
        rows.some((row) => `${row.plugin}/${row.id}` === current)
          ? current
          : rows.find((row) => row.available) ? `${rows.find((row) => row.available)!.plugin}/${rows.find((row) => row.available)!.id}` : ''
      ));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setLoading(false);
    }
  }, [apiBaseUrl]);

  useEffect(() => { void loadList(); }, [loadList]);

  const active = useMemo(
    () => surfaces.find((row) => `${row.plugin}/${row.id}` === selected) ?? null,
    [selected, surfaces],
  );

  const loadPage = useCallback(async (surface: PluginUiSurface | null) => {
    if (!surface) { setHtml(''); return; }
    setPageLoading(true);
    setError('');
    try {
      const response = await fetch(`${apiBaseUrl}${surface.url}`);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      setHtml(await response.text());
    } catch (cause) {
      setHtml('');
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setPageLoading(false);
    }
  }, [apiBaseUrl]);

  useEffect(() => { void loadPage(active); }, [active, loadPage]);

  const groups = useMemo(() => {
    const byPlugin = new Map<string, PluginUiSurface[]>();
    for (const row of surfaces) {
      const key = row.plugin_title || row.plugin;
      byPlugin.set(key, [...(byPlugin.get(key) ?? []), row]);
    }
    return [...byPlugin.entries()];
  }, [surfaces]);

  if (loading) return <p className="m-0 text-[12px] text-fg-3">{t(`正在读取插件页面…`)}</p>;

  return <div className="grid gap-4">
    <div className="flex items-center justify-between gap-3">
      <p className="m-0 text-[12px] text-fg-3">
        {t("插件 manifest 声明的")} <code>ui.surfaces</code> {t("页面；页面在沙箱中运行，可通过受控桥接发送消息、\n        更新模型上下文，或调用插件自己声明的 MCP 工具。")}
      </p>
      <button type="button" onClick={() => void loadList()}
        className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-line px-2.5 py-1.5 text-[12px] text-fg-3 hover:bg-hover">
        <RefreshCw size={13} />{t("刷新")}
      </button>
    </div>
    {error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-3 py-2 text-danger [overflow-wrap:anywhere]">{error}</p>}
    {!surfaces.length ? <Empty title={t("没有插件页面")} body={t("安装带 ui.surfaces 的插件后，页面会出现在这里。")} /> : <div className="grid gap-4 xl:grid-cols-[220px_minmax(0,1fr)]">
      <nav aria-label={t("插件页面")} className="grid content-start gap-3">
        {groups.map(([plugin, rows]) => <section key={plugin}>
          <h4 className="m-0 mb-1 truncate text-[11px] font-medium uppercase tracking-wide text-fg-3" title={plugin}>{plugin}</h4>
          <ul className="m-0 grid list-none gap-1 p-0">
            {rows.map((row) => {
              const key = `${row.plugin}/${row.id}`;
              return <li key={key}>
                <button type="button" disabled={!row.available} onClick={() => setSelected(key)}
                  aria-pressed={selected === key} title={row.reason || row.title}
                  className={`flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-[12px] ${selected === key ? 'bg-selected text-fg' : 'text-fg-2 hover:bg-hover'} ${row.available ? '' : 'cursor-not-allowed opacity-50'}`}>
                  <Puzzle size={13} className="shrink-0" />
                  <span className="min-w-0 flex-1 truncate">{row.title}</span>
                </button>
              </li>;
            })}
          </ul>
        </section>)}
      </nav>
      <div className="min-w-0">
        {!active ? <Empty title={t("没有可用页面")} body={t("插件已停用或其 entry 文件不可用。")} /> : pageLoading
          ? <p className="m-0 text-[12px] text-fg-3">{t(`正在加载页面…`)}</p>
          : html ? <PluginUiPage
            title={active.title}
            html={html}
            plugin={active.plugin}
            surfaceId={active.id}
            server={active.server}
            sessionId={sessionId}
            apiBaseUrl={apiBaseUrl}
            onRefresh={() => void loadPage(active)}
            onClose={() => setSelected('')}
          />
            : <Empty title={t("页面为空")} body={active.reason || '页面 HTML 为空或读取失败。'} />}
      </div>
    </div>}
  </div>;
}
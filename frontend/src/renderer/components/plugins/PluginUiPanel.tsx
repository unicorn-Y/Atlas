import { t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Puzzle, RefreshCw, X } from 'lucide-react';
import PluginUiPage from './PluginUiPage';
import { Empty } from '../../shell/panels/Empty';

export type PluginUiSurface = {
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
  /** ZCode `ui.surfaces[].availability`; `session` pages live per conversation. */
  availability?: string;
  icon?: string;
  source?: string;
};

export type PluginUiSurfaceTab = {
  key: string;
  plugin: string;
  id: string;
};

export function pluginUiSurfaceKey(surface: Pick<PluginUiSurface, 'plugin' | 'id'>): string {
  return `${surface.plugin}/${surface.id}`;
}

/**
 * Add the clicked surface to the open tabs.
 *
 * `availability: "session"` pages accumulate (the same surface can be opened
 * by several tool calls / document instances in one conversation). Ordinary
 * manifest pages keep the historical settings-panel behavior: selecting one
 * replaces the previous page instead of stacking tabs.
 */
export function nextPluginUiSurfaceTabs(
  tabs: readonly PluginUiSurfaceTab[],
  surface: PluginUiSurface,
  sessionScoped: boolean,
): PluginUiSurfaceTab[] {
  const tab = { key: pluginUiSurfaceKey(surface), plugin: surface.plugin, id: surface.id };
  if (!sessionScoped) return [tab];
  return tabs.some((item) => item.key === tab.key) ? [...tabs] : [...tabs, tab];
}

/**
 * Plugin UI surface browser: lists manifest ``ui.surfaces`` from the backend
 * and renders the selected page through :component:`PluginUiPage`.
 *
 * Session-scoped surfaces (`availability: "session"`) open as tabs so a
 * conversation can keep several live pages (one per document/tool call).
 * Each tab mounts its own `PluginUiPage` with a stable `instanceId`, keeping
 * widgetState isolated per instance while the settings path keeps its
 * single-page behavior.
 */
export default function PluginUiPanel({ apiBaseUrl, sessionId }: { apiBaseUrl: string; sessionId?: string }) {
  const [surfaces, setSurfaces] = useState<PluginUiSurface[]>([]);
  const [selected, setSelected] = useState<string>('');
  const [tabs, setTabs] = useState<PluginUiSurfaceTab[]>([]);
  const [htmlByTab, setHtmlByTab] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [pageLoadingTab, setPageLoadingTab] = useState('');
  const [error, setError] = useState('');
  const [pageErrors, setPageErrors] = useState<Record<string, string>>({});
  const [serverInstances, setServerInstances] = useState<Record<string, string>>({});

  const loadList = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const response = await fetch(`${apiBaseUrl}/api/plugins/ui-surfaces`);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const body = await response.json() as { surfaces?: PluginUiSurface[] };
      const rows = body.surfaces ?? [];
      const available = new Map(rows.filter((row) => row.available).map((row) => [pluginUiSurfaceKey(row), row]));
      setSurfaces(rows);
      setTabs((current) => {
        const kept = current.filter((tab) => available.has(tab.key));
        if (kept.length) return kept;
        const first = rows.find((row) => row.available);
        return first
          ? nextPluginUiSurfaceTabs([], first, Boolean(sessionId) && first.availability === 'session')
          : [];
      });
      setSelected((current) => {
        if (current && available.has(current)) return current;
        return [...available.keys()][0] ?? '';
      });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setLoading(false);
    }
  }, [apiBaseUrl, sessionId]);

  useEffect(() => { void loadList(); }, [loadList]);

  const byKey = useMemo(
    () => new Map(surfaces.map((row) => [pluginUiSurfaceKey(row), row])),
    [surfaces],
  );
  const active = byKey.get(selected) ?? null;

  const loadPage = useCallback(async (surface: PluginUiSurface) => {
    const key = pluginUiSurfaceKey(surface);
    setPageLoadingTab(key);
    setPageErrors((current) => ({ ...current, [key]: '' }));
    try {
      const response = await fetch(`${apiBaseUrl}${surface.url}`);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const html = await response.text();
      setHtmlByTab((current) => ({ ...current, [key]: html }));
    } catch (cause) {
      setHtmlByTab((current) => ({ ...current, [key]: '' }));
      setPageErrors((current) => ({
        ...current,
        [key]: cause instanceof Error ? cause.message : String(cause),
      }));
    } finally {
      setPageLoadingTab((current) => (current === key ? '' : current));
    }
  }, [apiBaseUrl]);

  const registerSessionInstance = useCallback((surface: PluginUiSurface) => {
    if (!sessionId || surface.availability !== 'session') return;
    const key = pluginUiSurfaceKey(surface);
    if (serverInstances[key]) return;
    const base = apiBaseUrl.replace(/\/+$/, '');
    void fetch(`${base}/api/plugins/${encodeURIComponent(surface.plugin)}/ui/${encodeURIComponent(surface.id)}/instances`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id: sessionId,
        tool_call_id: key,
        resource_uri: surface.resourceUri,
      }),
    }).then(async (response) => {
      if (!response.ok) return;
      const body = await response.json() as { instance?: { instance_id?: unknown } };
      const id = body.instance?.instance_id;
      if (typeof id === 'string' && id) {
        setServerInstances((current) => ({ ...current, [key]: id }));
      }
    }).catch(() => undefined);
  }, [apiBaseUrl, serverInstances, sessionId]);

  const openSurface = useCallback((surface: PluginUiSurface) => {
    if (!surface.available) return;
    const key = pluginUiSurfaceKey(surface);
    setSelected(key);
    setTabs((current) => nextPluginUiSurfaceTabs(
      current, surface, Boolean(sessionId) && surface.availability === 'session',
    ));
    if (!htmlByTab[key]) void loadPage(surface);
    registerSessionInstance(surface);
  }, [htmlByTab, loadPage, registerSessionInstance, sessionId]);

  const closeTab = useCallback((key: string) => {
    const index = tabs.findIndex((tab) => tab.key === key);
    const next = tabs.filter((tab) => tab.key !== key);
    setTabs(next);
    if (selected === key) {
      setSelected(next[Math.max(0, index - 1)]?.key ?? next[0]?.key ?? '');
    }
    setHtmlByTab((current) => {
      const updated = { ...current };
      delete updated[key];
      return updated;
    });
    const instanceId = serverInstances[key];
    if (instanceId && sessionId) {
      const base = apiBaseUrl.replace(/\/+$/, '');
      void fetch(
        `${base}/api/plugins/ui-surface-instances/${encodeURIComponent(instanceId)}?session_id=${encodeURIComponent(sessionId)}`,
        { method: 'DELETE' },
      ).catch(() => undefined);
    }
    setServerInstances((current) => {
      const updated = { ...current };
      delete updated[key];
      return updated;
    });
  }, [apiBaseUrl, selected, serverInstances, sessionId, tabs]);

  useEffect(() => {
    if (active) registerSessionInstance(active);
  }, [active, registerSessionInstance]);

  useEffect(() => {
    if (tabs.length && !tabs.some((tab) => tab.key === selected)) setSelected(tabs[0].key);
  }, [selected, tabs]);

  useEffect(() => {
    if (!active || htmlByTab[selected] || pageLoadingTab === selected) return;
    void loadPage(active);
  }, [active, htmlByTab, pageLoadingTab, selected, loadPage]);

  const groups = useMemo(() => {
    const byPlugin = new Map<string, PluginUiSurface[]>();
    for (const row of surfaces) {
      const key = row.plugin_title || row.plugin;
      byPlugin.set(key, [...(byPlugin.get(key) ?? []), row]);
    }
    return [...byPlugin.entries()];
  }, [surfaces]);

  if (loading) return <p className="m-0 text-[12px] text-fg-3">{t(`正在读取插件页面…`)}</p>;

  const openTabs = tabs
    .map((tab) => ({ tab, surface: byKey.get(tab.key) }))
    .filter((entry): entry is { tab: PluginUiSurfaceTab; surface: PluginUiSurface } => Boolean(entry.surface));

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
              const key = pluginUiSurfaceKey(row);
              return <li key={key}>
                <button type="button" disabled={!row.available} onClick={() => openSurface(row)}
                  aria-pressed={selected === key} title={row.reason || row.title}
                  className={`flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-[12px] ${selected === key ? 'bg-selected text-fg' : 'text-fg-2 hover:bg-hover'} ${row.available ? '' : 'cursor-not-allowed opacity-50'}`}>
                  <Puzzle size={13} className="shrink-0" />
                  <span className="min-w-0 flex-1 truncate">{row.title}</span>
                  {row.availability === 'session' ? <span className="shrink-0 rounded bg-sunken px-1 py-0.5 text-[9.5px] text-fg-3">{t("会话")}</span> : null}
                </button>
              </li>;
            })}
          </ul>
        </section>)}
      </nav>
      <div className="min-w-0">
        {openTabs.length > 0 ? <div role="tablist" aria-label={t("打开的插件页面")} className="mb-2 flex flex-wrap items-center gap-1">
          {openTabs.map(({ tab, surface }) => <span key={tab.key}
            className={`inline-flex items-center gap-1 rounded-t-lg px-2 py-1 text-[11.5px] ${selected === tab.key ? 'bg-sunken text-fg' : 'text-fg-3 hover:bg-hover'}`}>
            <button type="button" role="tab" aria-selected={selected === tab.key}
              onClick={() => setSelected(tab.key)} className="max-w-40 truncate">
              {surface.title}
            </button>
            <button type="button" aria-label={t(`关闭插件页面 ${surface.title}`)} onClick={() => closeTab(tab.key)}
              className="rounded p-0.5 text-fg-3 hover:bg-hover hover:text-fg"><X size={11} /></button>
          </span>)}
        </div> : null}
        {!active ? <Empty title={t("没有可用页面")} body={t("插件已停用或其 entry 文件不可用。")} /> : null}
        {openTabs.map(({ tab, surface }) => {
          const html = htmlByTab[tab.key] ?? '';
          const pageError = pageErrors[tab.key] ?? '';
          const pageLoading = pageLoadingTab === tab.key;
          return <div key={tab.key} className={selected === tab.key ? '' : 'hidden'}>
            {pageLoading && !html
              ? <p className="m-0 text-[12px] text-fg-3">{t(`正在加载页面…`)}</p>
              : html ? <PluginUiPage
                title={surface.title}
                html={html}
                plugin={surface.plugin}
                surfaceId={surface.id}
                server={surface.server}
                sessionId={sessionId}
                instanceId={tab.key}
                apiBaseUrl={apiBaseUrl}
                onRefresh={() => void loadPage(surface)}
                onClose={() => closeTab(tab.key)}
              />
                : <Empty title={t("页面为空")} body={pageError || surface.reason || '页面 HTML 为空或读取失败。'} />}
          </div>;
        })}
      </div>
    </div>}
  </div>;
}

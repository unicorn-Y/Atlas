import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AppBridge, type McpAppDispatch, type McpAppMethod, type McpAppPermissions } from './appBridge';
import { mcpAppRetentionPool } from './retentionPool';

export type McpAppHostProps = {
  id: string;
  title: string;
  html: string;
  csp?: { connectDomains?: string[]; resourceDomains?: string[] };
  permissions?: McpAppPermissions;
  onRequest: McpAppDispatch;
  onClose: () => void;
  visible?: boolean;
};

function origin(value: string): string | null {
  try {
    const url = new URL(value);
    if (url.protocol !== 'https:' && !(url.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(url.hostname))) return null;
    return url.origin;
  } catch { return null; }
}

function constrainHtml(html: string, csp: McpAppHostProps['csp']): string {
  const connect = [...new Set((csp?.connectDomains ?? []).map(origin).filter((item): item is string => Boolean(item)))];
  const resources = [...new Set((csp?.resourceDomains ?? []).map(origin).filter((item): item is string => Boolean(item)))];
  const policy = `default-src 'none'; script-src 'unsafe-inline' blob: ${resources.join(' ')}; style-src 'unsafe-inline' ${resources.join(' ')}; img-src data: blob: ${resources.join(' ')}; font-src data: ${resources.join(' ')}; connect-src ${connect.join(' ') || "'none'"}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`;
  const meta = `<meta http-equiv="Content-Security-Policy" content="${policy.replaceAll('"', '&quot;')}">`;
  return /<head(?:\s[^>]*)?>/i.test(html) ? html.replace(/<head(?:\s[^>]*)?>/i, (head) => `${head}${meta}`) : `${meta}${html}`;
}

export function McpAppHost({ id, title, html, csp, permissions = {}, onRequest, onClose, visible = true }: McpAppHostProps) {
  const frameRef = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState(420);
  const [grants, setGrants] = useState<McpAppPermissions>(permissions);
  const bridge = useMemo(() => new AppBridge(
    () => frameRef.current, onRequest, grants, 10_000,
    (busy) => mcpAppRetentionPool.touch(id, undefined, busy),
  ), [id, onRequest, grants]);
  const srcDoc = useMemo(() => constrainHtml(html, csp), [html, csp]);
  const close = useCallback(() => { bridge.dispose(); mcpAppRetentionPool.unregister(id); onClose(); }, [bridge, id, onClose]);

  useEffect(() => {
    const handleMessage = (event: MessageEvent<unknown>) => {
      if (event.source !== frameRef.current?.contentWindow || !event.data || typeof event.data !== 'object') return;
      const data = event.data as { method?: unknown; params?: { height?: unknown } };
      if (data.method === 'ui/size-changed' && typeof data.params?.height === 'number') {
        setHeight(Math.max(180, Math.min(1200, Math.round(data.params.height))));
        return;
      }
      void bridge.receive(event);
    };
    window.addEventListener('message', handleMessage);
    mcpAppRetentionPool.register({ id, visible, busy: false, lastActiveAt: Date.now(), release: close });
    return () => { window.removeEventListener('message', handleMessage); bridge.dispose(); mcpAppRetentionPool.unregister(id); };
  }, [bridge, close, id]);

  useEffect(() => { mcpAppRetentionPool.touch(id, visible); }, [id, visible]);

  return <section hidden={!visible} className="grid gap-2 rounded-xl bg-sunken p-3 shadow-[inset_0_0_0_1px_var(--line)]" aria-label={`${title} MCP App`}>
    <header className="flex flex-wrap items-center justify-between gap-2"><strong className="truncate text-[12px]">{title}</strong><button type="button" className="rounded px-2 py-1 text-xs" onClick={close}>关闭 App</button></header>
    <fieldset className="flex flex-wrap gap-x-3 gap-y-1 border-0 p-0 text-[10px] text-fg-3"><legend className="mb-1">允许此 App 请求：</legend>{(['tools/call', 'resources/read', 'ui/update-model-context', 'ui/message', 'ui/download-file'] as McpAppMethod[]).map((method) => <label key={method} className="inline-flex items-center gap-1"><input type="checkbox" checked={Boolean(grants[method])} onChange={(event) => setGrants((value) => ({ ...value, [method]: event.target.checked }))} />{method}</label>)}</fieldset>
    <iframe ref={frameRef} title={title} srcDoc={srcDoc} sandbox="allow-scripts" referrerPolicy="no-referrer" style={{ height }} className="w-full rounded-lg border-0 bg-white" />
    <p className="m-0 text-[10px] text-fg-3">该页面在隔离沙箱中运行；宿主请求受权限与超时约束。</p>
  </section>;
}

export default McpAppHost;

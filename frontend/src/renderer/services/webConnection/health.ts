import { t } from '../i18n';
export interface BackendHealth {
  readonly healthy: boolean;
  readonly components: readonly { name: string; status: string }[];
}

const HEALTHY_STATES = new Set(['ok', 'ready', 'loaded', 'healthy', 'disabled']);

/** Probe only the host-provided Atlas API origin; no provider/model endpoints are contacted. */
export function isReadyComponent(status: string): boolean { return HEALTHY_STATES.has(status); }

export async function probeBackendHealth(
  apiBaseUrl: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch,
): Promise<BackendHealth> {
  let base: URL;
  try { base = new URL(apiBaseUrl); } catch { throw new Error(t("后端地址无效。")); }
  if (!['http:', 'https:'].includes(base.protocol) || base.username || base.password) throw new Error(t("后端地址不受支持。"));
  const prefix = base.pathname.replace(/\/$/, '');
  const url = new URL(`${prefix}/api/health`, base.origin);
  const response = await fetcher(url, { signal, redirect: 'error', headers: { Accept: 'application/json' } });
  if (!response.ok) throw new Error(t(`后端健康检查返回 HTTP ${response.status}`));
  const body: unknown = await response.json();
  if (!isRecord(body)) throw new Error(t("后端健康检查响应格式无效。"));
  const components: Array<{ name: string; status: string }> = [];
  const values = isRecord(body.components) ? Object.entries(body.components) : [];
  for (const [name, value] of values) {
    const status = isRecord(value) ? String(value.status ?? '').toLowerCase() : String(value).toLowerCase();
    if (status) components.push({ name, status });
  }
  const unhealthy = components.filter(component => !HEALTHY_STATES.has(component.status));
  const overall = typeof body.status === 'string' ? body.status.toLowerCase() : '';
  const healthy = response.ok && !unhealthy.length && (!overall || HEALTHY_STATES.has(overall));
  return { healthy, components };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

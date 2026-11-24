/**
 * Plugin version/upgrade entry used by the extension settings.
 *
 * Every call goes through the product BackendAdapter to the Atlas HTTP routes;
 * the renderer never reads a package registry itself. The backend keeps the
 * T6-6 registry authorisation rules: only the configured primary or explicit
 * fallbacks may be asked, installs stay cancellable, and failures are redacted.
 */
import { BackendAdapter } from '@atlas/backend-adapter';
import type { PluginInstallSnapshot, PluginRegistryVersions } from '@atlas/backend-adapter';

const clients = new Map<string, BackendAdapter>();

/** One adapter per API base URL; requests carry their own error copy (no initialize probe). */
export function pluginVersionClient(apiBaseUrl: string): BackendAdapter {
  const key = apiBaseUrl.replace(/\/$/, '');
  let client = clients.get(key);
  if (!client) {
    client = new BackendAdapter({ baseUrl: key });
    clients.set(key, client);
  }
  return client;
}

export type PluginVersionQuery = {
  name: string;
  registry: string;
  installed: string;
  version?: string;
  fallbackRegistries?: string[];
};

export function checkPluginVersions(apiBaseUrl: string, query: PluginVersionQuery): Promise<PluginRegistryVersions> {
  return pluginVersionClient(apiBaseUrl).getPluginRegistryVersions(query.name, query.registry, query.installed, {
    version: query.version,
    fallbackRegistries: query.fallbackRegistries,
  });
}

export type PluginVersionInstall = {
  name: string;
  version: string;
  registry?: string;
  fallbackRegistries?: string[];
  requestId?: string;
};

export function installPluginVersion(apiBaseUrl: string, options: PluginVersionInstall): Promise<PluginInstallSnapshot> {
  return pluginVersionClient(apiBaseUrl).installPluginVersion(options.name, options.version, {
    registry: options.registry,
    fallbackRegistries: options.fallbackRegistries,
    requestId: options.requestId ?? newInstallRequestId(),
  });
}

export function waitPluginInstall(apiBaseUrl: string, requestId: string, waitMs = 1000, signal?: AbortSignal): Promise<PluginInstallSnapshot> {
  return pluginVersionClient(apiBaseUrl).waitPluginInstall(requestId, waitMs, signal);
}

/** Read one install snapshot without waiting (e.g. after polling timed out). */
export function queryPluginInstall(apiBaseUrl: string, requestId: string): Promise<PluginInstallSnapshot> {
  return pluginVersionClient(apiBaseUrl).getPluginInstall(requestId);
}

export function cancelPluginInstall(apiBaseUrl: string, requestId: string): Promise<PluginInstallSnapshot> {
  return pluginVersionClient(apiBaseUrl).cancelPluginInstall(requestId);
}

export function grantPluginBuildApproval(apiBaseUrl: string, requestId: string, packageName: string): Promise<{ status: string }> {
  return pluginVersionClient(apiBaseUrl).grantPluginScriptApproval(requestId, packageName);
}

/** Newline/comma-separated registry URLs, trimmed, deduplicated, order kept. */
export function parseRegistryList(text: string): string[] {
  return [...new Set(text.split(/[\n,，\s]+/).map((item) => item.trim()).filter(Boolean))];
}

const SEMVER = /^[v=]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$/;

/** Whether a manifest version can be compared by the registry route (npm SemVer subset). */
export function isSemverVersion(value: string): boolean {
  return SEMVER.test(value.trim());
}

/** Whether a SemVer string carries a prerelease suffix. */
export function isPrereleaseVersion(value: string): boolean {
  const match = SEMVER.exec(value.trim());
  return Boolean(match?.[4]);
}

export function newInstallRequestId(): string {
  const random = globalThis.crypto?.randomUUID?.();
  if (random) return random;
  return `t6-14-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}
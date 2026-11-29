/** Thin frontend client for the Gen UI HTTP surface. */
import { api } from '../../services/api';
import type { GenUiReference } from './references';

export interface GenUiWidgetState {
  modelContent?: unknown;
  privateContent?: unknown;
}

export interface GenUiResolveResponse {
  reference: GenUiReference;
  path: string;
  title: string;
  /** Raw HTML fragment, kept for standalone export. */
  html: string;
  /** Full CSP-wrapped document for the sandboxed iframe. */
  sandboxHtml: string;
  state: GenUiWidgetState;
  size: number;
  height: { default: number; max: number };
}

export interface GenUiScope {
  workspacePath: string;
  sessionId: string;
  workspaceIdentity?: string;
}

function scopeBody(scope: GenUiScope): Record<string, unknown> {
  return {
    workspace_path: scope.workspacePath,
    session_id: scope.sessionId,
    ...(scope.workspaceIdentity ? { workspace_identity: scope.workspaceIdentity } : {}),
  };
}

export async function resolveGenUiDocument(
  apiBaseUrl: string,
  scope: GenUiScope,
  reference: GenUiReference,
  signal?: AbortSignal,
): Promise<GenUiResolveResponse> {
  return api<GenUiResolveResponse>(apiBaseUrl, '/api/gen-ui/resolve', {
    method: 'POST',
    json: {
      ...scopeBody(scope),
      reference,
    },
    signal,
  });
}

export async function getGenUiState(
  apiBaseUrl: string,
  scope: GenUiScope,
  path: string,
): Promise<{ path: string; state: GenUiWidgetState }> {
  const params = new URLSearchParams({
    workspace_path: scope.workspacePath,
    session_id: scope.sessionId,
    path,
    ...(scope.workspaceIdentity ? { workspace_identity: scope.workspaceIdentity } : {}),
  });
  return api<{ path: string; state: GenUiWidgetState }>(apiBaseUrl, `/api/gen-ui/state?${params.toString()}`);
}

export async function putGenUiState(
  apiBaseUrl: string,
  scope: GenUiScope,
  path: string,
  state: GenUiWidgetState,
): Promise<{ path: string; state: GenUiWidgetState }> {
  return api<{ path: string; state: GenUiWidgetState }>(apiBaseUrl, '/api/gen-ui/state', {
    method: 'PUT',
    json: { ...scopeBody(scope), path, state },
  });
}

export async function getGenUiModelContext(
  apiBaseUrl: string,
  scope: GenUiScope,
): Promise<{ entries: Array<{ path: string; state: unknown }> }> {
  return api<{ entries: Array<{ path: string; state: unknown }> }>(apiBaseUrl, '/api/gen-ui/context', {
    method: 'POST',
    json: scopeBody(scope),
  });
}

export async function exportGenUiDocument(
  apiBaseUrl: string,
  workspacePath: string,
  reference: GenUiReference,
): Promise<{ filename: string; title: string; html: string }> {
  return api<{ filename: string; title: string; html: string }>(apiBaseUrl, '/api/gen-ui/export', {
    method: 'POST',
    json: {
      workspace_path: workspacePath,
      path: reference.path,
      ...(reference.title ? { title: reference.title } : {}),
    },
  });
}

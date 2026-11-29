/** Client for the in-page design runtime (`GET /api/forge/design/runtime`). */

import { api } from '../../services/api';

export interface DesignRuntimeDescriptor {
  version: number;
  messageTypes: string[];
  maxTokens: number;
  maxValueChars: number;
  script: string;
}

export const DESIGN_RUNTIME_READY = 'atlas.design.ready';
export const DESIGN_RUNTIME_TOKENS = 'atlas.design.tokens';
export const DESIGN_RUNTIME_TWEAK = 'atlas.design.tweak';
export const DESIGN_RUNTIME_RESET = 'atlas.design.reset';
export const DESIGN_RUNTIME_ACK = 'atlas.design.ack';

export function normalizeDesignRuntimeDescriptor(value: unknown): DesignRuntimeDescriptor | null {
  if (!value || typeof value !== 'object') return null;
  const record = value as Record<string, unknown>;
  if (typeof record.script !== 'string' || !record.script.trim()) return null;
  const version = typeof record.version === 'number' && Number.isFinite(record.version) ? record.version : 1;
  const messageTypes = Array.isArray(record.messageTypes)
    ? record.messageTypes.filter((item): item is string => typeof item === 'string').slice(0, 32)
    : [];
  return {
    version,
    messageTypes,
    maxTokens: typeof record.maxTokens === 'number' ? record.maxTokens : 500,
    maxValueChars: typeof record.maxValueChars === 'number' ? record.maxValueChars : 400,
    script: record.script,
  };
}

export async function fetchDesignRuntime(apiBaseUrl: string): Promise<DesignRuntimeDescriptor | null> {
  if (!apiBaseUrl) return null;
  const response = await api<unknown>(apiBaseUrl, '/api/forge/design/runtime');
  return normalizeDesignRuntimeDescriptor(response);
}

/** Send token/tweak messages to a design frame without touching its stylesheet. */
export function postDesignMessage(target: Window | null, message: Record<string, unknown>): boolean {
  if (!target) return false;
  try {
    target.postMessage(message, '*');
    return true;
  } catch {
    return false;
  }
}

export function postDesignTokens(target: Window | null, tokens: Record<string, string>): boolean {
  return postDesignMessage(target, { type: DESIGN_RUNTIME_TOKENS, tokens });
}
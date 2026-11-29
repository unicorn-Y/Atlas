/** Design starter templates served by `GET /api/forge/design/templates`. */

import { api } from '../../services/api';

export interface DesignTemplate {
  id: string;
  name: string;
  category: string;
  description: string;
  deliverables: string[];
}

function text(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value.trim() : fallback;
}

export function normalizeDesignTemplates(value: unknown): DesignTemplate[] {
  const rows = value && typeof value === 'object' && Array.isArray((value as { templates?: unknown }).templates)
    ? (value as { templates: unknown[] }).templates : [];
  return rows.flatMap((row) => {
    if (!row || typeof row !== 'object') return [];
    const record = row as Record<string, unknown>;
    const id = text(record.id);
    const name = text(record.name);
    if (!id || !name) return [];
    const deliverables = Array.isArray(record.deliverables)
      ? record.deliverables.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())).slice(0, 8)
      : [];
    return [{
      id, name, category: text(record.category, 'general'),
      description: text(record.description), deliverables,
    }];
  });
}

export async function fetchDesignTemplates(apiBaseUrl: string): Promise<DesignTemplate[]> {
  if (!apiBaseUrl) return [];
  const response = await api<unknown>(apiBaseUrl, '/api/forge/design/templates');
  return normalizeDesignTemplates(response);
}

/** Human-readable request handed to the agent when a template is chosen. */
export function templateRequest(template: DesignTemplate): string {
  const deliverables = template.deliverables.length ? `交付物：${template.deliverables.join('、')}。` : '';
  return `请以「${template.name}」设计模板为起点实现当前页面。${template.description}${deliverables}`
    + ' 先说明会复用哪些现有组件与设计 token，再动手修改源码。';
}
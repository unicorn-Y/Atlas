// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import OutputStyleSettingsPanel from './OutputStyleSettingsPanel';
import { outputStylePayload } from './outputStyles';

function response(body: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => body } as Response;
}

function nodeText(node: unknown): string {
  if (node === null || node === undefined || node === false) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (typeof node === 'object' && 'children' in node) return nodeText((node as { children: unknown }).children);
  return '';
}

afterEach(() => { vi.unstubAllGlobals(); });

describe('OutputStyleSettingsPanel', () => {
  it('loads the persisted preset and saves the selected built-in style', async () => {
    const calls: Array<{ method: string; body: unknown }> = [];
    vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      if (method === 'GET') {
        return response({ preset: 'balanced', custom_persona: '', max_custom_persona_chars: 2000, applies_to: 'new_runs' });
      }
      const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
      calls.push({ method, body });
      return response({ preset: body.preset, custom_persona: body.custom_persona, max_custom_persona_chars: 2000, applies_to: 'new_runs' });
    }));

    let view!: ReactTestRenderer;
    await act(async () => { view = create(<OutputStyleSettingsPanel apiBaseUrl="http://backend" />); });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    const learning = view.root.findByProps({ 'data-output-style': 'learning' }).findByType('input');
    await act(async () => { learning.props.onChange(); });
    const form = view.root.findByType('form');
    await act(async () => { form.props.onSubmit({ preventDefault() {} }); });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    expect(calls).toHaveLength(1);
    expect(calls[0].body).toEqual(outputStylePayload('learning'));
    expect(nodeText(view.toJSON())).toContain('已保存');
  });
});

describe('OutputStyleSettingsPanel multi-style selection', () => {
  it('saves enabled styles in click order with the first as the active style', async () => {
    const calls: Array<{ method: string; body: unknown }> = [];
    vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      if (method === 'GET') {
        return response({ preset: 'balanced', custom_persona: '', active_style: '', enabled_styles: [], max_custom_persona_chars: 2000, applies_to: 'new_runs' });
      }
      const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
      calls.push({ method, body });
      return response({ preset: body.preset, custom_persona: body.custom_persona, active_style: body.style_id, enabled_styles: body.enabled_styles, max_custom_persona_chars: 2000, applies_to: 'new_runs' });
    }));

    let view!: ReactTestRenderer;
    await act(async () => { view = create(<OutputStyleSettingsPanel apiBaseUrl="http://backend" />); });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    const toggle = (id: string) => view.root.findByProps({ 'data-output-style-toggle': id }).findByType('input');
    await act(async () => { toggle('learning').props.onChange(); });
    await act(async () => { toggle('concise').props.onChange(); });

    const form = view.root.findByType('form');
    await act(async () => { form.props.onSubmit({ preventDefault() {} }); });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    expect(calls).toHaveLength(1);
    expect(calls[0].body).toMatchObject({
      enabled_styles: ['learning', 'concise'],
      style_id: 'learning',
    });
    expect(nodeText(view.toJSON())).toContain('优先级 1');
    expect(nodeText(view.toJSON())).toContain('优先级 2');
  });
});

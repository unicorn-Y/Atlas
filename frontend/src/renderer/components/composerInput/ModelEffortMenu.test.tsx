// @vitest-environment happy-dom
import { act, type ComponentProps } from 'react';
import { Simulate } from 'react-dom/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ModelInfo } from '@atlas/backend-adapter';
import ModelEffortMenu from './ModelEffortMenu';
import { cleanup, click, mount, press } from '../primitives/testUtils';

afterEach(cleanup);

const deepseek: ModelInfo = {
  id: 'deepseek/deepseek-v4', name: 'DeepSeek V4', provider: 'deepseek', litellm_model: 'deepseek/deepseek-v4',
  supports_reasoning_effort: true, reasoning_efforts: ['low', 'medium', 'high'],
  capabilities: { supports_tools: true, supports_reasoning: true },
};
const gpt: ModelInfo = {
  id: 'openai/gpt-5', name: 'GPT-5', provider: 'openai',
  capabilities: { supports_vision: true, supports_tools: true, supports_reasoning: true },
};
const claude: ModelInfo = {
  id: 'anthropic/claude', name: 'Claude', provider: 'anthropic',
  capabilities: { supports_vision: true },
};
const models = [deepseek, gpt, claude];

const dialog = () => document.body.querySelector<HTMLElement>('[role="dialog"]');
const searchInput = () => dialog()!.querySelector<HTMLInputElement>('input[aria-label="搜索模型"]')!;
const modelRows = () => Array.from(dialog()?.querySelectorAll<HTMLButtonElement>('[data-model-effort-item="model"]') ?? []);
const effortRows = () => Array.from(dialog()?.querySelectorAll<HTMLButtonElement>('[data-model-effort-item="effort"]') ?? []);
const modelNames = () => modelRows().map((row) => row.textContent?.trim() ?? '');
const rowNamed = (name: string) => modelRows().find((row) => row.textContent?.trim() === name)!;
const rowLabel = (row: HTMLElement) => row.querySelector('span.flex-1')?.textContent ?? '';
const effortLabels = () => effortRows().map(rowLabel);
const effortRow = (label: string) => effortRows().find((row) => rowLabel(row) === label)!;

function renderMenu(overrides: Partial<ComponentProps<typeof ModelEffortMenu>> = {}) {
  const onSelectModel = vi.fn();
  const onSelectReasoningEffort = vi.fn();
  const onManageModels = vi.fn();
  const { container } = mount(<ModelEffortMenu models={models} model={deepseek.id} onSelectModel={onSelectModel}
    onSelectReasoningEffort={onSelectReasoningEffort} onManageModels={onManageModels} {...overrides} />);
  return { trigger: container.querySelector('button')!, onSelectModel, onSelectReasoningEffort, onManageModels };
}

function openMenu(trigger: Element) {
  click(trigger);
  expect(dialog()).not.toBeNull();
}

function typeInto(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  setter.call(input, value);
  act(() => { Simulate.change(input, { target: { value } as unknown as EventTarget }); });
}

const flush = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 25)); });

describe('ModelEffortMenu', () => {
  it('filters by model name, id or provider with trimmed, case-insensitive matching', () => {
    const { trigger } = renderMenu();
    openMenu(trigger);
    expect(modelNames()).toEqual(['DeepSeek V4', 'GPT-5', 'Claude']);

    typeInto(searchInput(), '  gPt  ');
    expect(modelNames()).toEqual(['GPT-5']);

    typeInto(searchInput(), 'ANTHROPIC');
    expect(modelNames()).toEqual(['Claude']);

    typeInto(searchInput(), 'deepseek/deepseek');
    expect(modelNames()).toEqual(['DeepSeek V4']);

    typeInto(searchInput(), 'zzz');
    expect(modelRows()).toHaveLength(0);
    expect(dialog()!.textContent).toContain('没有匹配的模型');
  });

  it('groups rows under provider headings in catalog order', () => {
    const { trigger } = renderMenu();
    openMenu(trigger);
    const groups = Array.from(dialog()!.querySelectorAll('section[role="radiogroup"][aria-label$="模型"]')).map((section) => section.getAttribute('aria-label'));
    expect(groups).toEqual(['DeepSeek 模型', 'OpenAI 模型', 'Anthropic 模型']);
    const firstGroup = dialog()!.querySelector<HTMLElement>('section[aria-label="DeepSeek 模型"]')!;
    expect(firstGroup.querySelectorAll('[data-model-effort-item="model"]')).toHaveLength(1);
    expect(firstGroup.textContent).toContain('DeepSeek V4');
    expect(firstGroup.textContent).not.toContain('GPT-5');
  });

  it('marks the selected model and calls onSelectModel, then closes', () => {
    const { trigger, onSelectModel } = renderMenu();
    openMenu(trigger);
    expect(rowNamed('DeepSeek V4').getAttribute('aria-checked')).toBe('true');
    expect(rowNamed('GPT-5').getAttribute('aria-checked')).toBe('false');

    click(rowNamed('GPT-5'));
    expect(onSelectModel).toHaveBeenCalledWith('openai/gpt-5');
    expect(dialog()).toBeNull();
  });

  it('lists thinking levels for the current model and calls onSelectReasoningEffort', () => {
    const { trigger, onSelectReasoningEffort } = renderMenu({ reasoningEffort: '' });
    openMenu(trigger);
    expect(effortLabels()).toEqual(['模型默认', '低', '中', '高']);
    expect(effortRow('模型默认').getAttribute('aria-checked')).toBe('true');

    click(effortRow('高'));
    expect(onSelectReasoningEffort).toHaveBeenLastCalledWith('high');
    expect(dialog()).not.toBeNull();

    click(effortRow('模型默认'));
    expect(onSelectReasoningEffort).toHaveBeenLastCalledWith('');
  });

  it('honours a host allow-list and the current level when marking the selection', () => {
    const { trigger } = renderMenu({ reasoningEffort: 'medium', reasoningEfforts: ['medium', 'high'] });
    openMenu(trigger);
    expect(effortRows()).toHaveLength(3);
    expect(effortRow('中').getAttribute('aria-checked')).toBe('true');
    expect(effortRow('低'), 'low is outside the host allow-list').toBeUndefined();
  });

  it('hides the thinking section when the current model has no reasoning capability', () => {
    const { trigger, onSelectReasoningEffort } = renderMenu({ models: [claude], model: claude.id, reasoningEffort: 'high' });
    openMenu(trigger);
    expect(dialog()!.querySelector('[aria-label="思考档"]')).toBeNull();
    expect(effortRows()).toHaveLength(0);
    expect(dialog()!.textContent).not.toContain('思考档');
    expect(onSelectReasoningEffort).not.toHaveBeenCalled();
  });

  it('closes on Escape and returns focus to the trigger', async () => {
    const { trigger } = renderMenu();
    openMenu(trigger);
    await flush();
    const input = searchInput();
    expect(document.activeElement).toBe(input);

    press(input, 'Escape');
    expect(dialog()).toBeNull();
    await flush();
    expect(document.activeElement).toBe(trigger);
  });

  it('shows capability badges for vision, tools and reasoning', () => {
    const { trigger } = renderMenu();
    openMenu(trigger);
    const gptRow = rowNamed('GPT-5');
    expect(gptRow.querySelector('[aria-label="支持视觉输入"]')).not.toBeNull();
    expect(gptRow.querySelector('[aria-label="支持工具调用"]')).not.toBeNull();
    expect(gptRow.querySelector('[aria-label="支持思考档"]')).not.toBeNull();
    expect(rowNamed('Claude').querySelector('[aria-label="支持工具调用"]')).toBeNull();
  });
});
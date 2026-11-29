// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import {
  BUILT_IN_OUTPUT_STYLES, outputStyleFromSettings, outputStyleNeedsPersona, outputStylePayload,
  readStoredOutputStyles, writeStoredOutputStyles,
} from './outputStyles';
import OutputStyleSelector from './OutputStyleSelector';

describe('output style catalog', () => {
  it('ships default, concise, detailed, explanatory and learning styles', () => {
    expect(BUILT_IN_OUTPUT_STYLES.map((style) => style.id)).toEqual(['default', 'concise', 'detailed', 'explanatory', 'learning', 'custom']);
  });

  it('maps explanatory/learning onto the custom backend preset with a built-in persona', () => {
    const explanatory = outputStylePayload('explanatory');
    expect(explanatory.preset).toBe('custom');
    expect(explanatory.custom_persona).toContain('解释');
    expect(outputStylePayload('learning').custom_persona).toContain('教学');
    expect(outputStylePayload('concise')).toEqual({ preset: 'concise', custom_persona: '' });
  });

  it('round-trips persisted settings back to a selector value', () => {
    expect(outputStyleFromSettings('balanced')).toBe('default');
    expect(outputStyleFromSettings('detailed')).toBe('detailed');
    expect(outputStyleFromSettings('custom', outputStylePayload('learning').custom_persona)).toBe('learning');
    expect(outputStyleFromSettings('custom', '我的语气')).toBe('custom');
    expect(outputStyleNeedsPersona('custom')).toBe(true);
    expect(outputStyleNeedsPersona('learning')).toBe(false);
  });

  it('reads and writes local custom styles defensively', () => {
    const storage = new Map<string, string>();
    const adapter = { getItem: (key: string) => storage.get(key) ?? null, setItem: (key: string, value: string) => { storage.set(key, value); } };
    writeStoredOutputStyles(adapter, [{ id: 'mine', label: '我的风格', persona: '语气轻松' }]);
    expect(readStoredOutputStyles(adapter)).toEqual([{ id: 'mine', label: '我的风格', persona: '语气轻松' }]);
    storage.set('atlas.output-styles.custom.v1', '{broken');
    expect(readStoredOutputStyles(adapter)).toEqual([]);
  });
});

describe('OutputStyleSelector', () => {
  it('renders the built-in styles and reports a selection', async () => {
    const onChange = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<OutputStyleSelector value="default" onChange={onChange} />);
    });
    expect(view.root.findAll((node) => Boolean(node.props['data-output-style']))).toHaveLength(6);
    const learning = view.root.findByProps({ 'data-output-style': 'learning' }).findByType('input');
    await act(async () => { learning.props.onChange(); });
    expect(onChange).toHaveBeenCalledWith('learning');
  });
});

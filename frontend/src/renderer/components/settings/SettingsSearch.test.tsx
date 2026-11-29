// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import SettingsSearch from './SettingsSearch';
import { SETTINGS_SEARCH_ITEMS } from './settingsSearchIndex';

function nodeText(node: unknown): string {
  if (node === null || node === undefined || node === false) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (typeof node === 'object' && 'children' in node) return nodeText((node as { children: unknown }).children);
  return '';
}

describe('SettingsSearch', () => {
  it('renders matching concrete settings and selects one', async () => {
    const onSelect = vi.fn();
    const onClose = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<SettingsSearch open onClose={onClose} onSelect={onSelect} platform="desktop" initialQuery="字体" items={SETTINGS_SEARCH_ITEMS} />);
    });
    expect(view.root.findByProps({ 'aria-label': '搜索全部设置' }).props.value).toBe('字体');
    const hit = view.root.findAll((node) => node.type === 'button' && Boolean(node.props['data-settings-search-item']))[0];
    expect(hit.props['data-settings-search-item']).toBe('appearance.font');
    await act(async () => { hit.props.onClick(); });
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ id: 'appearance.font', pane: 'appearance' }));
    expect(onClose).toHaveBeenCalled();
  });

  it('supports keyboard selection with arrow keys and enter', async () => {
    const onSelect = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<SettingsSearch open onClose={() => {}} onSelect={onSelect} platform="web" initialQuery="模型" items={SETTINGS_SEARCH_ITEMS} />);
    });
    const input = view.root.findByProps({ 'aria-label': '搜索全部设置' });
    await act(async () => { input.props.onKeyDown({ key: 'ArrowDown', preventDefault() {} }); });
    await act(async () => { input.props.onKeyDown({ key: 'Enter', preventDefault() {} }); });
    expect(onSelect).toHaveBeenCalledTimes(1);
  });

  it('renders nothing when closed and an empty state when nothing matches', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<SettingsSearch open={false} onClose={() => {}} onSelect={() => {}} />);
    });
    expect(view.toJSON()).toBeNull();

    await act(async () => {
      view = create(<SettingsSearch open onClose={() => {}} onSelect={() => {}} initialQuery="没有这个设置" items={SETTINGS_SEARCH_ITEMS} />);
    });
    expect(nodeText(view.toJSON())).toContain('没有匹配的设置项');
  });
});

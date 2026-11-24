// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { Checkbox } from './Checkbox';
import { Switch } from './Switch';
import { SegmentedControl } from './SegmentedControl';
import { SegmentedTabs } from './SegmentedTabs';
import { Pill } from './Pill';
import { IconButton } from './IconButton';
import { DisclosureRow } from './DisclosureRow';
import { InlineEditor } from './InlineEditor';
import { Input } from './Input';
import { TooltipProvider } from './Tooltip';
import { cleanup, mount } from './testUtils';

afterEach(cleanup);

const FOCUS = 'focus-visible:ring-2';

describe('primitives a11y audit', () => {
  it('every keyboard-reachable control carries the shared focus ring', () => {
    const { container } = mount(<TooltipProvider>
      <Checkbox checked={false} onChange={() => undefined} label="勾选" />
      <Switch checked={false} onChange={() => undefined} label="开关" />
      <SegmentedControl value="a" options={[{ value: 'a', label: 'A' }, { value: 'b', label: 'B' }]} onChange={() => undefined} label="分段" />
      <SegmentedTabs value="a" items={[{ value: 'a', label: 'A', id: 'ta', panelId: 'pa' }, { value: 'b', label: 'B', id: 'tb', panelId: 'pb' }]} onChange={() => undefined} label="标签" />
      <Pill onClick={() => undefined}>过滤</Pill>
      <IconButton label="图标操作" icon={<span aria-hidden>★</span>} />
      <DisclosureRow title="详情" open={false} onToggle={() => undefined} expandOnRowClick />
      <InlineEditor value="" onChange={() => undefined} onSave={() => undefined} onCancel={() => undefined} label="编辑" />
      <Input aria-label="搜索框" />
    </TooltipProvider>);
    const focusable = container.querySelectorAll<HTMLElement>(
      'input, button, [role="button"], textarea, [role="tab"]',
    );
    expect(focusable.length).toBeGreaterThanOrEqual(10);
    for (const node of focusable) {
      let carrier: HTMLElement | null = node;
      while (carrier && !carrier.className.includes(FOCUS)) carrier = carrier.parentElement;
      expect(carrier, `${node.tagName}:${node.getAttribute('aria-label') ?? node.textContent}`).not.toBeNull();
    }
  });

  it('every control exposes an accessible name through a label or aria-label', () => {
    const { container } = mount(<TooltipProvider>
      <Checkbox checked={false} onChange={() => undefined} label="启用" />
      <Switch checked={false} onChange={() => undefined} label="自动保存" />
      <SegmentedControl value="a" options={[{ value: 'a', label: 'A' }]} onChange={() => undefined} label="视图" />
      <SegmentedTabs value="a" items={[{ value: 'a', label: 'A', id: 'ta', panelId: 'pa' }]} onChange={() => undefined} label="页签" />
      <Pill onClick={() => undefined}>筛选</Pill>
      <Input aria-label="搜索" />
      <InlineEditor value="" onChange={() => undefined} onSave={() => undefined} onCancel={() => undefined} label="名称" />
    </TooltipProvider>);
    const input = container.querySelector('input[type="checkbox"]')!;
    expect(container.querySelector(`label[for="${input.id}"]`)).not.toBeNull();
    const named = [...container.querySelectorAll<HTMLElement>('button, input, textarea, [role="tablist"]')];
    for (const node of named) {
      const hasName = Boolean(node.getAttribute('aria-label') || node.textContent?.trim() || node.closest('label'));
      expect(hasName, `${node.tagName}:${node.textContent}`).toBe(true);
    }
  });
});
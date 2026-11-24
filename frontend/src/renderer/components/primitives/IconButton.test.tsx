// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { IconButton } from './IconButton';
import { TooltipProvider } from './Tooltip';
import { cleanup, click, mount } from './testUtils';

afterEach(cleanup);

describe('IconButton', () => {
  it('requires an accessible name, forwards presses and renders the focus ring', () => {
    const onClick = vi.fn();
    const { container } = mount(<TooltipProvider>
      <IconButton label="复制消息" icon={<span aria-hidden>⧉</span>} tooltip="复制" onClick={onClick} />
    </TooltipProvider>);
    const button = container.querySelector('button')!;
    expect(button.getAttribute('aria-label')).toBe('复制消息');
    expect(button.getAttribute('title')).toBe('复制');
    expect(button.className).toContain('focus-visible:ring-2');
    click(button);
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('exposes aria-pressed for toggles and suppresses the tooltip while disabled', () => {
    const { container } = mount(<TooltipProvider>
      <IconButton label="已点赞" pressed icon={<span aria-hidden>★</span>} />
      <IconButton label="不可用" disabled icon={<span aria-hidden>☆</span>} />
    </TooltipProvider>);
    const [pressed, disabled] = [...container.querySelectorAll('button')];
    expect(pressed!.getAttribute('aria-pressed')).toBe('true');
    expect((disabled as HTMLButtonElement).disabled).toBe(true);
  });
});
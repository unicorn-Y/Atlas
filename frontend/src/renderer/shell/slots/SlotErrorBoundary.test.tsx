// @vitest-environment happy-dom
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SlotErrorBoundary } from './SlotErrorBoundary';
import { cleanup, click, mount } from '../../components/primitives/testUtils';

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

function Explodes({ when }: { when: boolean }) {
  if (when) throw new Error('panel render failed');
  return <p>面板恢复</p>;
}

describe('SlotErrorBoundary', () => {
  it('isolates a crashing slot and keeps the rest of the page alive', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const { container } = mount(<div>
      <SlotErrorBoundary slotName="轨迹面板" owner="ext.trajectory">
        <Explodes when />
      </SlotErrorBoundary>
      <p>旁边的内容还在</p>
    </div>);
    const alert = container.querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain('轨迹面板');
    expect(alert.textContent).toContain('ext.trajectory');
    expect(alert.textContent).toContain('panel render failed');
    expect(alert.textContent).toContain('重载插槽');
    expect(alert.getAttribute('data-slot-error')).toBe('轨迹面板');
    expect(container.textContent).toContain('旁边的内容还在');
  });

  it('recovers when 重载插槽 remounts a now-healthy subtree and reports the reset', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const onReset = vi.fn();
    function Harness() {
      const [broken, setBroken] = useState(true);
      return <SlotErrorBoundary slotName="评审面板" onReset={() => { onReset(); setBroken(false); }}>
        <Explodes when={broken} />
      </SlotErrorBoundary>;
    }
    const { container } = mount(<Harness />);
    expect(container.textContent).toContain('插槽「评审面板」加载失败');
    click([...container.querySelectorAll('button')].find((button) => button.textContent?.includes('重载插槽'))!);
    expect(onReset).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain('面板恢复');
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it('reports the caught error to the host without letting the reporter throw', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const onError = vi.fn((_error: Error, _info: unknown) => { throw new Error('reporter failed'); });
    mount(<SlotErrorBoundary slotName="坏插槽" onError={onError}><Explodes when /></SlotErrorBoundary>);
    expect(onError).toHaveBeenCalledTimes(1);
    expect(onError.mock.calls[0]?.[0].message).toBe('panel render failed');
  });
});
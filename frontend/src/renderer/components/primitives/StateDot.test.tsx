// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { StateDot } from './StateDot';
import { cleanup, mount } from './testUtils';

afterEach(cleanup);

describe('StateDot', () => {
  it('is decorative unless a label is supplied', () => {
    const plain = mount(<StateDot state="done" />);
    const dot = plain.container.firstElementChild!;
    expect(dot.getAttribute('aria-hidden')).toBe('true');
    cleanup();

    const labelled = mount(<StateDot state="error" label="运行失败" />);
    expect(labelled.container.firstElementChild!.getAttribute('role')).toBe('img');
    expect(labelled.container.firstElementChild!.getAttribute('aria-label')).toBe('运行失败');
  });

  it('renders a spinner for ongoing and a colored disc for the other states', () => {
    const ongoing = mount(<StateDot state="ongoing" />);
    const svg = ongoing.container.querySelector('svg')!;
    expect(svg.getAttribute('data-state')).toBe('ongoing');
    expect(svg.getAttribute('width')).toBe('14');
    cleanup();

    const done = mount(<StateDot state="done" size={16} />);
    const disc = done.container.firstElementChild as HTMLElement;
    expect(disc.dataset.state).toBe('done');
    expect(disc.style.width).toBe('16px');
    expect(disc.className).toContain('bg-ok');
  });
});
// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { PathLabel, shortenPath } from './PathLabel';
import { cleanup, mount } from './testUtils';

afterEach(cleanup);

describe('PathLabel', () => {
  it('keeps a short path intact and exposes the full text as the accessible name', () => {
    const { container } = mount(<PathLabel path="D:/Atlas/core/atlas/main.py" />);
    const node = container.firstElementChild!;
    expect(node.textContent).toBe('D:/Atlas/core/atlas/main.py');
    expect(node.getAttribute('aria-label')).toBe('D:/Atlas/core/atlas/main.py');
    expect(node.getAttribute('title')).toBe('D:/Atlas/core/atlas/main.py');
  });

  it('elides the middle for long paths while keeping the file name', () => {
    const path = 'D:/Atlas/frontend/src/renderer/components/primitives/very-long-file-name.tsx';
    const shortened = shortenPath(path, 40);
    expect(shortened.length).toBeLessThanOrEqual(40);
    expect(shortened.startsWith('D:/…/')).toBe(true);
    expect(shortened.endsWith('very-long-file-name.tsx')).toBe(true);
    expect(shortenPath('a/b.ts', 40)).toBe('a/b.ts');
  });

  it('clips an extremely long single file name from the left', () => {
    const shortened = shortenPath(`C:/x/${'n'.repeat(80)}.ts`, 30);
    expect(shortened.startsWith('…/')).toBe(true);
    expect(shortened.length).toBeLessThanOrEqual(30);
  });
});
// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it } from 'vitest';
import type { Step } from '../timeline';
import { groupToolSteps } from './toolGrouping';
import ToolGroupSection from './ToolGroupSection';

function step(id: string, category: Step['category'], target: string): Step {
  return { id, toolName: category, category, verb: '编辑', state: 'done', startedAt: '2026-11-29T10:00:00Z', target, output: '' };
}

function nodeText(node: unknown): string {
  if (node === null || node === undefined || node === false) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (typeof node === 'object' && 'children' in node) return nodeText((node as { children: unknown }).children);
  return '';
}

describe('ToolGroupSection', () => {
  it('renders a collapsed summary and expands to render each step', async () => {
    const group = groupToolSteps([step('1', 'file-edit', 'a.ts'), step('2', 'file-write', 'b.ts')])[0];
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ToolGroupSection group={group} renderStep={(item) => <span data-step>{item.target}</span>} />);
    });
    expect(view.root.findByProps({ 'data-tool-group': 'changes' })).toBeTruthy();
    expect(nodeText(view.toJSON())).toContain('修改了 2 个文件');
    expect(view.root.findAll((node) => Boolean(node.props['data-tool-group-step']))).toHaveLength(0);

    const button = view.root.findByProps({ 'aria-expanded': false });
    await act(async () => { button.props.onClick(); });
    expect(view.root.findAll((node) => Boolean(node.props['data-tool-group-step']))).toHaveLength(2);
    expect(nodeText(view.toJSON())).toContain('a.ts');
  });
});

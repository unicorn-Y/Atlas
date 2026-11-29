// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import ComposerEditBar from './ComposerEditBar';

function nodeText(node: unknown): string {
  if (node === null || node === undefined || node === false) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (typeof node === 'object' && 'children' in node) return nodeText((node as { children: unknown }).children);
  return '';
}

describe('ComposerEditBar', () => {
  it('renders the original text, summary and cancel action', async () => {
    const onCancel = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ComposerEditBar open originalText="旧的用户消息" summary="1 个文件" onCancel={onCancel} />);
    });
    const text = nodeText(view.toJSON());
    expect(text).toContain('正在编辑消息');
    expect(text).toContain('旧的用户消息');
    expect(text).toContain('1 个文件');
    const cancel = view.root.findAll((node) => node.type === 'button' && nodeText(node.children).includes('取消编辑'))[0];
    await act(async () => { cancel.props.onClick(); });
    expect(onCancel).toHaveBeenCalled();
  });

  it('exposes the workspace rewind checkbox only when available', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ComposerEditBar open originalText="x" onCancel={() => {}} rewindAvailable rewindFiles={false} onRewindFilesChange={() => {}} />);
    });
    expect(view.root.findAll((node) => node.type === 'input').length).toBe(1);
    await act(async () => {
      view = create(<ComposerEditBar open originalText="x" onCancel={() => {}} />);
    });
    expect(view.root.findAll((node) => node.type === 'input').length).toBe(0);
  });

  it('renders nothing when closed', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ComposerEditBar open={false} originalText="x" onCancel={() => {}} />);
    });
    expect(view.toJSON()).toBeNull();
  });
});

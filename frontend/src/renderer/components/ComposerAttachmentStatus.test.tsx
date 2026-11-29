import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { ComposerAttachmentStatus } from './Composer';

describe('ComposerAttachmentStatus', () => {
  it('shows staging progress with a cancel action', () => {
    const html = renderToStaticMarkup(<ComposerAttachmentStatus progress="暂存 report.pdf（42%）" onCancel={vi.fn()} />);
    expect(html).toContain('暂存 report.pdf（42%）');
    expect(html).toContain('取消');
    expect(html).toContain('role="status"');
  });

  it('shows attachment read failures with a retry action', () => {
    const html = renderToStaticMarkup(<ComposerAttachmentStatus failedCount={2} onRetry={vi.fn()} />);
    expect(html).toContain('2 个附件读取失败');
    expect(html).toContain('重试');
  });

  it('renders one independent state row per attachment in a large batch', () => {
    const html = renderToStaticMarkup(<ComposerAttachmentStatus
      items={[
        { id: 't1', name: 'a.pdf', state: 'waiting' },
        { id: 't2', name: 'b.pdf', state: 'reading', loaded: 50, total: 100 },
        { id: 't3', name: 'c.pdf', state: 'uploading', loaded: 100, total: 100 },
        { id: 't4', name: 'd.pdf', state: 'submitting' },
        { id: 't5', name: 'e.pdf', state: 'done', loaded: 4, total: 4 },
        { id: 't6', name: 'f.pdf', state: 'error', error: 'disk' },
      ]}
      onRetryItem={vi.fn()} onCancelItem={vi.fn()} />);
    expect(html).toContain('a.pdf');
    expect(html).toContain('等待');
    expect(html).toContain('读取 50%');
    expect(html).toContain('上传 100%');
    expect(html).toContain('提交');
    expect(html).toContain('完成');
    expect(html).toContain('失败');
    expect(html.match(/data-attachment-state="error"/g)).toHaveLength(1);
    expect(html).toContain('重试 f.pdf');
    expect(html).toContain('取消 f.pdf');
  });

  it('offers per-item cancel for every unfinished item and retry only for failures', () => {
    const html = renderToStaticMarkup(<ComposerAttachmentStatus
      items={[{ id: 't1', name: 'done.pdf', state: 'done' }, { id: 't2', name: 'reading.pdf', state: 'reading', loaded: 1, total: 2 }]}
      onRetryItem={vi.fn()} onCancelItem={vi.fn()} />);
    expect(html).not.toContain('取消 done.pdf');
    expect(html).toContain('取消 reading.pdf');
    expect(html).not.toContain('重试 done.pdf');
  });
});

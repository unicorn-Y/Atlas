// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import FeedbackAttachments from './FeedbackAttachments';
import FeedbackSubmissionProgress from './FeedbackSubmissionProgress';
import FeedbackTicketTimeline from './FeedbackTicketTimeline';
import { createFeedbackSubmissionJob, submissionReducer } from './feedbackSubmission';

function nodeText(node: unknown): string {
  if (node === null || node === undefined || node === false) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (typeof node === 'object' && 'children' in node) return nodeText((node as { children: unknown }).children);
  return '';
}

describe('feedback UI components', () => {
  it('renders the status timeline including local status moves', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<FeedbackTicketTimeline
        ticket={{ id: 'ft_1', title: '导出失败', status: 'resolved', created_at: '2026-11-29T10:00:00Z', updated_at: '2026-11-29T11:00:00Z', attachment_paths: [] }}
        events={[{ id: 'e1', kind: 'status', at: '2026-11-29T10:30:00Z', title: '状态：待处理 → 处理中', toStatus: 'in_progress' }]}
      />);
    });
    const text = nodeText(view.toJSON());
    expect(text).toContain('状态时间线');
    expect(text).toContain('状态：待处理 → 处理中');
    expect(text).toContain('当前状态：已解决');
  });

  it('renders attachment paths with upload progress and errors', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<FeedbackAttachments
        paths={['data/a.log', 'data/b.log']}
        statuses={{ 'data/a.log': { status: 'uploading', progress: 60 }, 'data/b.log': { status: 'error', error: '路径不在 DATA_ROOT' } }}
      />);
    });
    const text = nodeText(view.toJSON());
    expect(view.root.findByProps({ 'data-attachment-status': 'uploading' })).toBeTruthy();
    expect(text).toContain('60%');
    expect(text).toContain('路径不在 DATA_ROOT');
    expect(text).toContain('不会上传或复制文件内容');
  });

  it('shows submission progress and exposes cancel while running', async () => {
    const onCancel = vi.fn();
    const running = submissionReducer(createFeedbackSubmissionJob('job-1'), { type: 'progress', progress: 45, phase: 'uploading' });
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<FeedbackSubmissionProgress state={running} onCancel={onCancel} />);
    });
    expect(view.root.findByProps({ role: 'status' })).toBeTruthy();
    expect(view.root.findByProps({ 'data-submission-phase': 'uploading' })).toBeTruthy();
    const cancel = view.root.findAll((node) => node.type === 'button' && nodeText(node.children).includes('取消提交'))[0];
    await act(async () => { cancel.props.onClick(); });
    expect(onCancel).toHaveBeenCalled();
  });
});

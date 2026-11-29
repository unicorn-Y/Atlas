import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import WorkflowConfirmation, { isWorkflowPreview, type WorkflowPreview } from './WorkflowConfirmation';
import { ApprovalPanel } from '../approval';

const PREVIEW: WorkflowPreview = {
  kind: 'workflow',
  name: 'Nightly audit',
  language: 'typescript',
  phaseCount: 2,
  phases: [{ title: 'Inspect', nodes: ['agent-1'] }, { title: 'Verify' }],
  script: 'const a = agent("Auditor");\nawait a.ask<string>("check");',
  maxConcurrency: 4,
  subagentModel: 'openai/gpt-5',
  saved: { name: 'nightly-audit', scope: 'project', path: 'C:/w/.atlas/workflows/nightly-audit.dwf.ts' },
};

describe('WorkflowConfirmation', () => {
  it('recognises only a workflow payload', () => {
    expect(isWorkflowPreview(PREVIEW)).toBe(true);
    expect(isWorkflowPreview({ kind: 'save' })).toBe(false);
    expect(isWorkflowPreview(null)).toBe(false);
  });

  it('draws the name, phase timeline, settings, saved badge and collapsed script', () => {
    const html = renderToStaticMarkup(<WorkflowConfirmation preview={PREVIEW} />);
    expect(html).toContain('运行此工作流');
    expect(html).toContain('Nightly audit');
    expect(html).toContain('2 个阶段');
    expect(html).toContain('workflow-phase-timeline');
    expect(html).toContain('Inspect');
    expect(html).toContain('Verify');
    expect(html).toContain('openai/gpt-5');
    expect(html).toContain('4 个子代理同时运行');
    expect(html).toContain('workflow-saved-badge');
    expect(html).toContain('nightly-audit');
    expect(html).toContain('显示完整脚本');
    expect(html).toContain('const a = agent');
    // Closed by default.
    expect(html).toContain('<details data-testid="workflow-script"');
    expect(html).not.toContain('<details open');
  });

  it('renders predecessor lineage for amend', () => {
    const html = renderToStaticMarkup(<WorkflowConfirmation amend preview={{
      ...PREVIEW,
      predecessor: { run_id: 'run-old-123456789', status: 'running', script_inherited: true, will_stop: true },
    }} />);
    expect(html).toContain('调整此工作流');
    expect(html).toContain('run-old-1234567');
    expect(html).toContain('脚本不变');
    expect(html).toContain('仍在运行，将被停止');
  });
});

describe('workflow approval answers', () => {
  it('offers Allow / Always / Deny / Refine with the preview in the card', () => {
    const html = renderToStaticMarkup(<ApprovalPanel
      title="待审批操作"
      approvals={[{
        requestKey: 'approval:workflow-1',
        toolName: 'CreateWorkflow',
        title: '运行此工作流：Nightly audit',
        status: 'pending',
        workflow: PREVIEW,
        allowLabel: '允许',
        rejectLabel: '拒绝',
        allowAlwaysLabel: '本会话内始终允许',
        allowAlwaysAvailable: true,
      }]}
      onAllow={vi.fn()}
      onReject={vi.fn()}
      onAlways={vi.fn()}
      onRefine={vi.fn()}
    />);
    expect(html).toContain('workflow-confirmation');
    expect(html).toContain('>允许<');
    expect(html).toContain('本会话内始终允许');
    expect(html).toContain('>拒绝<');
    expect(html).toContain('工作流改进建议');
    expect(html).toContain('描述这个工作流应该怎么改');
    expect(html).toContain('>改进…<');
  });
});
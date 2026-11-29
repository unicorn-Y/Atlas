// @vitest-environment happy-dom
import type { ReactElement } from 'react';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';

const apiMock = vi.fn();
vi.mock('../services/api', () => ({ api: (...args: unknown[]) => apiMock(...args) }));

import WorkflowRunPanel, {
  buildRunSpine,
  canCancel,
  canPause,
  canResume,
  nodeSessionId,
  nodeVisual,
  splitWorkflowEpilogue,
  type WorkflowRunSnapshot,
} from './WorkflowRunPanel';

const flush = () => new Promise((resolve) => { setTimeout(resolve, 0); });

function render(element: ReactElement): ReactTestRenderer {
  let tree: ReactTestRenderer | undefined;
  act(() => { tree = create(element); });
  return tree!;
}

afterEach(() => {
  apiMock.mockReset();
});

describe('workflow run panel helpers', () => {
  it('marks committed nodes and maps statuses to a spine', () => {
    const run: WorkflowRunSnapshot = {
      workflow_id: 'run-1',
      status: 'running',
      graph: { nodes: [
        { id: 'a', title: 'Inspect', status: 'completed' },
        { id: 'b', title: 'Build', status: 'active', attempts: 2 },
        { id: 'c', title: 'Verify', status: 'failed', error: 'boom' },
      ] },
      node_commits: { a: { output: 'ok' } },
    };
    const spine = buildRunSpine(run);
    expect(spine.map((node) => node.visual.icon)).toEqual(['done', 'active', 'failed']);
    expect(spine[0].committed).toBe(true);
    expect(spine[1].committed).toBe(false);
    expect(spine[1].visual.label).toBeTruthy();
    expect(nodeVisual('pending').icon).toBe('pending');
  });

  it('reads a child session id and folds the engine epilogue', () => {
    expect(nodeSessionId({ id: 'a', status: 'completed', metadata: { session_id: 'child-1' } })).toBe('child-1');
    expect(nodeSessionId({ id: 'a', status: 'completed' })).toBe('');
    const parts = splitWorkflowEpilogue({
      role: 'user', content: 'Check the file\n---\nStandard for this result:\nbe honest', epilogue_start: 15,
    });
    expect(parts.body).toBe('Check the file\n');
    expect(parts.epilogue).toContain('Standard for this result');
  });

  it('gates resume/pause/cancel on run state', () => {
    expect(canResume('paused')).toBe(true);
    expect(canResume('stopped')).toBe(true);
    expect(canResume('running')).toBe(false);
    expect(canPause('running')).toBe(true);
    expect(canPause('paused')).toBe(false);
    expect(canCancel('running')).toBe(true);
    expect(canCancel('completed')).toBe(false);
    expect(canCancel('cancelled')).toBe(false);
  });
});

describe('workflow run panel', () => {
  it('renders node spine, four projections and recovery actions', async () => {
    apiMock.mockImplementation((_base: string, path: string) => {
      if (path.endsWith('/analysis')) {
        return Promise.resolve({
          sites: { sites: [], phases: [{ id: 'phase-1', title: 'Inspect', sites: ['a'] }] },
          causality: { edges: [{ from: 'a', to: 'b', kind: 'dependency', cross_phase: true }] },
          controlFlow: { collections: [{ collection_id: 'explore', frontier: 1, frontier_target: 3, members: ['b'] }], terminal_nodes: ['b'] },
          handOff: { edges: [{ from: 'b', to: 'c', subtask_id: 'sub-1' }] },
        });
      }
      return Promise.resolve({
        workflow_id: 'run-1', status: 'paused',
        graph: { goal: 'ship it', nodes: [{ id: 'a', title: 'Inspect', status: 'completed' }] },
        node_commits: { a: {} },
        events: [{ sequence: 1, type: 'workflow_paused' }],
      });
    });
    const tree = render(<WorkflowRunPanel apiBaseUrl="http://api" workflowId="run-1" />);
    await act(async () => { await flush(); });
    const text = JSON.stringify(tree.toJSON());
    expect(text).toContain('workflow-run-spine');
    expect(text).toContain('workflow-run-status');
    expect(text).toContain('paused');
    expect(text).toContain('因果边');
    expect(text).toContain('explore');
    expect(text).toContain('sub-1');
    expect(text).toContain('恢复');
    expect(apiMock).toHaveBeenCalledWith('http://api', '/api/workflows/runs/run-1');
    expect(apiMock).toHaveBeenCalledWith('http://api', '/api/workflows/runs/run-1/analysis');
  });

  it('loads one subagent transcript and folds the engine epilogue', async () => {
    apiMock.mockImplementation((_base: string, path: string) => {
      if (path.includes('/transcript')) {
        return Promise.resolve({
          workflow_id: 'run-1', node_id: 'agent-1', session_id: 'child-1', available: true,
          output: 'all good',
          messages: [
            { role: 'user', content: 'Check the file\n---\nStandard for this result:\nbe honest', epilogue_start: 15 },
            { role: 'assistant', content: 'all good', epilogue_start: null },
          ],
        });
      }
      if (path.endsWith('/analysis')) return Promise.resolve({});
      return Promise.resolve({
        workflow_id: 'run-1', status: 'completed',
        graph: { goal: 'ship it', nodes: [{ id: 'agent-1', title: 'Audit', status: 'completed', metadata: { session_id: 'child-1' } }] },
        node_commits: { 'agent-1': { output: 'all good' } },
        events: [],
      });
    });
    const tree = render(<WorkflowRunPanel apiBaseUrl="http://api" workflowId="run-1" />);
    await act(async () => { await flush(); });
    const toggle = tree.root.findAllByProps({ 'data-testid': 'workflow-node-transcript-toggle' })[0];
    await act(async () => {
      toggle.props.onClick();
      await flush();
    });
    const text = JSON.stringify(tree.toJSON());
    expect(text).toContain('workflow-node-transcript');
    expect(text).toContain('任务指令');
    expect(text).toContain('Check the file');
    expect(text).toContain('工作流引擎附加说明');
    expect(text).toContain('all good');
    expect(apiMock).toHaveBeenCalledWith(
      'http://api', '/api/workflows/runs/run-1/transcript?node_id=agent-1',
    );
  });

  it('offers amend from the run pane', async () => {
    apiMock.mockImplementation((_base: string, path: string) => {
      if (path.endsWith('/amend')) return Promise.resolve({ accepted: true });
      if (path.endsWith('/analysis')) return Promise.resolve({});
      return Promise.resolve({
        workflow_id: 'run-1', status: 'completed',
        graph: { goal: 'ship it', nodes: [{ id: 'a', title: 'Inspect', status: 'completed' }] },
        node_commits: {}, events: [],
      });
    });
    const tree = render(<WorkflowRunPanel apiBaseUrl="http://api" workflowId="run-1" />);
    await act(async () => { await flush(); });
    const amend = tree.root.findAllByProps({ 'data-testid': 'workflow-run-amend' })[0];
    await act(async () => {
      amend.props.onClick();
      await flush();
    });
    expect(apiMock).toHaveBeenCalledWith('http://api', '/api/workflows/runs/run-1/amend', { method: 'POST', json: {} });
  });
});
import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import DesignOverlayToolbar from './DesignOverlayToolbar';
import type { ElementInspection } from './elementInspector';
import type { DesignApplyPlan } from './sourceEdit';

const inspection: ElementInspection = {
  selector: '[data-testid="cta"]',
  selectorStrategy: 'data-testid',
  selectorStable: true,
  selectorAlternatives: ['#cta'],
  element: { tag: 'button', id: '', classes: ['cta'], text: 'Buy', html: '<button/>', pageUrl: 'https://example.test', pageTitle: 'Example' },
  boxModel: {
    x: 0, y: 0, width: 120, height: 40,
    padding: { top: '8px', right: '8px', bottom: '8px', left: '8px' },
    margin: { top: '0', right: '0', bottom: '0', left: '0' },
    border: {
      top: { width: '1px', style: 'solid', color: '#000' },
      right: { width: '1px', style: 'solid', color: '#000' },
      bottom: { width: '1px', style: 'solid', color: '#000' },
      left: { width: '1px', style: 'solid', color: '#000' },
    },
    content: { width: 102, height: 22 },
  },
  tokens: {
    count: 1,
    sources: ['src/theme.css'],
    matched: [{
      property: 'background-color', value: 'rgb(18, 52, 86)', token: '--brand', tokenValue: '#123456',
      source: 'src/theme.css', line: 1, category: 'color', confidence: 'equivalent', canUseAsVar: true,
    }],
  },
  sourceCandidates: [{ path: 'src/theme.css', line: 1, column: 2, kind: 'token', term: '--brand', snippet: ':root { --brand: #123456; }' }],
  suggestions: [{
    kind: 'replace-hardcoded-color', property: 'background-color', current: 'rgb(18, 52, 86)',
    suggested: 'var(--brand)', declaration: 'background-color: var(--brand);', token: '--brand',
    tokenValue: '#123456', source: 'src/theme.css', line: 1, reason: 'match',
  }],
  readOnly: true,
  projectPath: 'C:/project',
};

describe('DesignOverlayToolbar element inspection card', () => {
  const applyPlan: DesignApplyPlan = {
    dryRun: true,
    changed: true,
    confirmToken: 'confirm-token',
    planDigest: 'digest',
    editCount: 1,
    files: [{
      path: 'src/theme.css',
      line: 12,
      originalSha256: 'aaa',
      newSha256: 'bbb',
      originalText: '.card { color: #123456; }',
      patch: '--- a/src/theme.css\n+++ b/src/theme.css\n-.card { color: #123456; }\n+.card { color: var(--brand); }',
      changed: true,
      edits: [{ line: 12, property: 'color', before: '#123456', after: 'var(--brand)' }],
    }],
    filesWritten: [],
    projectPath: 'C:/project',
  };

  it('offers the read-only inspection entry point in Design mode', () => {
    const html = renderToStaticMarkup(<DesignOverlayToolbar tokens={[]} patches={[]} onChange={() => undefined}
      onSend={() => undefined} onExport={() => undefined} onClose={() => undefined} onInspect={() => undefined} />);
    expect(html).toContain('元素检查 · 只读');
    expect(html).toContain('检查页面元素');
    expect(html).toContain('不写文件');
  });

  it('renders selector, tokens, source candidates and copyable suggestions', () => {
    const html = renderToStaticMarkup(<DesignOverlayToolbar tokens={[]} patches={[]} onChange={() => undefined}
      onSend={() => undefined} onExport={() => undefined} onClose={() => undefined}
      inspection={inspection} onInspect={() => undefined} onClearInspection={() => undefined} />);
    expect(html).toContain('[data-testid=&quot;cta&quot;]');
    expect(html).toContain('var(--brand)');
    expect(html).toContain('src/theme.css:1');
    expect(html).toContain('background-color: var(--brand);');
    expect(html).toContain('复制全部 CSS');
    expect(html).toContain('只读建议：不会自动修改文件');
  });

  it('shows backend authorization/connection failures without crashing', () => {
    const html = renderToStaticMarkup(<DesignOverlayToolbar tokens={[]} patches={[]} onChange={() => undefined}
      onSend={() => undefined} onExport={() => undefined} onClose={() => undefined}
      inspectError="元素检查失败：HTTP 403" />);
    expect(html).toContain('role="alert"');
    expect(html).toContain('HTTP 403');
  });

  it('offers confirmed source apply with a dry-run patch preview', () => {
    const html = renderToStaticMarkup(<DesignOverlayToolbar tokens={[]} patches={[]} onChange={() => undefined}
      onSend={() => undefined} onExport={() => undefined} onClose={() => undefined}
      inspection={inspection} onInspect={() => undefined} onClearInspection={() => undefined}
      applyPlan={applyPlan} applyStatus="dry run：1 个文件待确认，尚未写入"
      onApplySuggestion={() => undefined} onApplyAllSuggestions={() => undefined}
      onConfirmApply={() => undefined} onCancelApply={() => undefined} canRollback onRollback={() => undefined} />);
    expect(html).toContain('应用建议（需确认）');
    expect(html).toContain('待确认写入');
    expect(html).toContain('dry run，尚未写入');
    expect(html).toContain('.card { color: var(--brand); }');
    expect(html).toContain('确认应用');
    expect(html).toContain('取消');
    expect(html).toContain('按 sha256 校验并原子写入');
    expect(html).not.toContain('回滚上次应用');
  });

  it('shows apply and rollback failures', () => {
    const html = renderToStaticMarkup(<DesignOverlayToolbar tokens={[]} patches={[]} onChange={() => undefined}
      onSend={() => undefined} onExport={() => undefined} onClose={() => undefined}
      applyError="应用失败：HTTP 409：confirm token does not match" canRollback onRollback={() => undefined} />);
    expect(html).toContain('应用失败：HTTP 409');
    expect(html).toContain('回滚上次应用');
  });

  it('renders the page signal toggle, summary and timeline', () => {
    const summary = {
      total: 7,
      counts: { dom_mutation: 2, layout_shift: 1, long_task: 1, click: 2, input: 1, performance: 0 },
      layoutShiftTotal: 0.25,
      layoutShiftMax: 0.25,
      longTaskCount: 1,
      longTaskTotalMs: 120,
      longTaskMaxMs: 120,
      mutations: 2,
      attributeMutations: 1,
      addedNodes: 3,
      removedNodes: 0,
      clicks: 2,
      inputs: 1,
      performance: {},
      window: { firstTs: 1000, lastTs: 2000, durationMs: 1000 },
      redactedInputs: true,
    };
    const html = renderToStaticMarkup(<DesignOverlayToolbar tokens={[]} patches={[]} onChange={() => undefined}
      onSend={() => undefined} onExport={() => undefined} onClose={() => undefined}
      signalsOn signalSummary={summary} signalTimeline={[
        { type: 'click', ts: 1000, text: 'Pay [number]', target: '#cta' },
        { type: 'long_task', ts: 1500, durationMs: 120 },
        { type: 'input', ts: 2000, field: 'email', valueLength: 11 },
      ]}
      onToggleSignals={() => undefined} onClearSignals={() => undefined} />);
    expect(html).toContain('页面信号 · 采集中');
    expect(html).toContain('停止采集');
    expect(html).toContain('DOM 变更 2');
    expect(html).toContain('布局偏移 0.25');
    expect(html).toContain('长任务 1（最长 120ms）');
    expect(html).toContain('页面信号时间线');
    expect(html).toContain('已脱敏');
    expect(html).toContain('+0.5s');
  });

  it('shows signal collection errors', () => {
    const html = renderToStaticMarkup(<DesignOverlayToolbar tokens={[]} patches={[]} onChange={() => undefined}
      onSend={() => undefined} onExport={() => undefined} onClose={() => undefined}
      signalError="页面信号采集失败：HTTP 422" onToggleSignals={() => undefined} />);
    expect(html).toContain('页面信号采集失败：HTTP 422');
    expect(html).toContain('开始采集');
  });
});
describe('DesignOverlayToolbar starter templates', () => {
  it('renders the template picker and requests the selected starter', () => {
    const templates = [{
      id: 'product-dashboard', name: 'Product dashboard', category: 'product',
      description: 'A clear data dashboard.', deliverables: ['web-app'],
    }];
    const html = renderToStaticMarkup(<DesignOverlayToolbar tokens={[]} patches={[]} onChange={() => undefined}
      onSend={() => undefined} onExport={() => undefined} onClose={() => undefined}
      templates={templates} onUseTemplate={() => undefined} />);
    expect(html).toContain('设计起点模板');
    expect(html).toContain('Product dashboard');
    expect(html).toContain('按模板实现');
  });
});

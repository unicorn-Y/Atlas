import { describe, expect, it } from 'vitest';
import {
  ELEMENT_INSPECTOR_CLEANUP,
  ELEMENT_INSPECTOR_SCRIPT,
  compactEdges,
  createInspectRequestBody,
  formatBoxModel,
  formatInspectionReport,
  normalizeInspectedElement,
  sourceLocation,
  suggestionManifest,
  toDesignInspection,
  type DesignBoxModel,
  type ElementInspection,
  type PageElementSnapshot,
} from './elementInspector';

function snapshot(overrides: Partial<PageElementSnapshot> = {}): PageElementSnapshot {
  return {
    tag: 'button',
    id: 'cta',
    classes: ['cta', 'brand'],
    attributes: { 'data-testid': 'cta', class: 'cta brand' },
    text: 'Buy',
    computedStyles: { 'background-color': 'rgb(18, 52, 86)' },
    boundingBox: { x: 1, y: 2, width: 120, height: 40 },
    path: [{ tag: 'body', id: '', classes: [], testId: '', index: 1, siblingCount: 1 }],
    classMatchCount: 1,
    html: '<button id="cta">Buy</button>',
    pageUrl: 'https://example.test/',
    pageTitle: 'Example',
    ...overrides,
  };
}

describe('browser element inspector payloads', () => {
  it('normalizes and bounds a guest snapshot', () => {
    const element = normalizeInspectedElement({
      tag: 'INPUT',
      id: 'email',
      classes: ['field', 'field', 'x'.repeat(100)],
      attributes: { value: 'secret', checked: 'checked', placeholder: 'Email', onclick: 'alert(1)' },
      computedStyles: { color: '#123456', bad: '  ' },
      boundingBox: { x: '2', y: -1, width: '80', height: '20' },
      classMatchCount: 2,
      text: '  hello   world  ',
    });
    expect(element).not.toBeNull();
    expect(element!.tag).toBe('input');
    expect(element!.classes).toEqual(['field']);
    expect(element!.attributes).toEqual({ placeholder: 'Email', onclick: 'alert(1)' });
    expect(element!.computedStyles).toEqual({ color: '#123456' });
    expect(element!.boundingBox).toEqual({ x: 2, y: -1, width: 80, height: 20 });
    expect(element!.classMatchCount).toBe(2);
    expect(element!.text).toBe('hello world');
    expect(normalizeInspectedElement({ classes: ['x'] })).toBeNull();
  });

  it('sends the snake_case contract the inspect route accepts', () => {
    const body = createInspectRequestBody(snapshot(), 'C:/project');
    expect(body.project_path).toBe('C:/project');
    expect(body.element).toMatchObject({
      tag: 'button',
      class_match_count: 1,
      computed_styles: { 'background-color': 'rgb(18, 52, 86)' },
      bounding_box: { x: 1, y: 2, width: 120, height: 40 },
      page_url: 'https://example.test/',
      page_title: 'Example',
      path: [{ tag: 'body', test_id: '', sibling_count: 1 }],
    });
  });

  it('maps the backend response to camelCase with tolerant defaults', () => {
    const inspection = toDesignInspection({
      selector: '[data-testid="cta"]',
      selector_strategy: 'data-testid',
      selector_stable: true,
      selector_alternatives: ['#cta', '[data-testid="cta"]'],
      element: { tag: 'button', id: '', classes: ['cta'], text: 'Buy', html: '<button/>' },
      box_model: { x: 0, y: 0, width: 120, height: 40, padding: { top: '8px', right: '8px', bottom: '8px', left: '8px' } },
      tokens: {
        count: 1,
        sources: ['src/theme.css'],
        matched: [{
          property: 'background-color', value: 'rgb(18, 52, 86)', token: '--brand',
          token_value: '#123456', source: 'src/theme.css', line: 1, category: 'color',
          confidence: 'equivalent', can_use_as_var: true,
        }],
      },
      source_candidates: [{ path: 'src/theme.css', line: 1, column: 2, kind: 'token', term: '--brand', snippet: ':root' }],
      suggestions: [{
        kind: 'replace-hardcoded-color', property: 'background-color', current: 'rgb(18, 52, 86)',
        suggested: 'var(--brand)', declaration: 'background-color: var(--brand);',
        token: '--brand', token_value: '#123456', source: 'src/theme.css', line: 1, reason: 'match',
      }],
      read_only: true,
    }, 'C:/project');

    expect(inspection.selectorStable).toBe(true);
    expect(inspection.tokens.matched[0]).toMatchObject({ tokenValue: '#123456', canUseAsVar: true });
    expect(inspection.sourceCandidates[0]).toMatchObject({ path: 'src/theme.css', line: 1 });
    expect(inspection.suggestions[0].declaration).toBe('background-color: var(--brand);');
    expect(inspection.readOnly).toBe(true);
    expect(inspection.projectPath).toBe('C:/project');
    expect(toDesignInspection({}, 'C:/project').tokens.count).toBe(0);
  });

  it('formats boxes, locations, suggestions and reports for copying', () => {
    const box: DesignBoxModel = {
      x: 0, y: 0, width: 320, height: 120,
      padding: { top: '8px', right: '8px', bottom: '8px', left: '8px' },
      margin: { top: '0', right: '0', bottom: '0', left: '0' },
      border: { top: { width: '1px', style: 'solid', color: '#000' }, right: { width: '1px', style: 'solid', color: '#000' }, bottom: { width: '1px', style: 'solid', color: '#000' }, left: { width: '1px', style: 'solid', color: '#000' } },
      content: { width: 302, height: 102 },
    };
    expect(compactEdges(['8px', '16px', '8px', '16px'])).toBe('8px 16px');
    expect(compactEdges(['1px', '2px', '3px', '2px'])).toBe('1px 2px 3px');
    expect(formatBoxModel(box)).toBe('320 × 120 · padding 8px');
    expect(sourceLocation({ path: 'src/a.css', line: 7, column: 2, kind: 'class', term: 'a', snippet: '' })).toBe('src/a.css:7');
    expect(suggestionManifest([{ kind: 'x', property: 'color', current: '#000', suggested: 'var(--fg)', declaration: 'color: var(--fg);', token: '--fg', tokenValue: '#111', source: 'a.css', line: 1, reason: '' }], '.card'))
      .toBe('.card {\n  color: var(--fg);\n}');

    const inspection = toDesignInspection({
      selector: '.card',
      selector_strategy: 'class',
      selector_stable: true,
      tokens: { count: 1, sources: ['a.css'], matched: [{ property: 'color', value: '#111', token: '--fg', token_value: '#111', source: 'a.css', line: 1, category: 'color', confidence: 'exact', can_use_as_var: true }] },
      suggestions: [{ property: 'color', declaration: 'color: var(--fg);' }],
      source_candidates: [{ path: 'a.css', line: 1, kind: 'token', term: '--fg' }],
    }, 'C:/p') as ElementInspection;
    expect(formatInspectionReport(inspection)).toContain('color: var(--fg);');
    expect(formatInspectionReport(inspection)).toContain('a.css:1');
  });

  it('ships guest scripts that only inspect and cancel; they never write files', () => {
    expect(ELEMENT_INSPECTOR_SCRIPT).toContain('__atlas_design_element_box__');
    expect(ELEMENT_INSPECTOR_SCRIPT).toContain('getComputedStyle');
    expect(ELEMENT_INSPECTOR_SCRIPT).toContain('classMatchCount');
    expect(ELEMENT_INSPECTOR_SCRIPT).toContain('stopImmediatePropagation');
    expect(ELEMENT_INSPECTOR_CLEANUP).toContain('cancel');
    for (const script of [ELEMENT_INSPECTOR_SCRIPT, ELEMENT_INSPECTOR_CLEANUP]) {
      expect(script).not.toMatch(/writeFile|writeText|\.write\(|fetch\(/);
    }
  });
});
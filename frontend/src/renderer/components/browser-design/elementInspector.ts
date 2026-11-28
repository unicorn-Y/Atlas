/**
 * Browser Design element inspection (read-only).
 *
 * The guest-page script only highlights/selects elements and reads layout data.
 * The renderer POSTs that snapshot to `/api/forge/design/inspect`; the backend
 * maps it to a selector, project design tokens and candidate source locations.
 * Nothing here writes project files.
 */

export interface BoxRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface PageElementPathSegment {
  tag: string;
  id: string;
  classes: string[];
  testId: string;
  index: number | null;
  siblingCount: number | null;
}

export interface PageElementSnapshot {
  tag: string;
  id: string;
  classes: string[];
  attributes: Record<string, string>;
  text: string;
  computedStyles: Record<string, string>;
  boundingBox: BoxRect;
  path: PageElementPathSegment[];
  classMatchCount: number | null;
  html: string;
  pageUrl: string;
  pageTitle: string;
}

export interface DesignTokenMatch {
  property: string;
  value: string;
  token: string;
  tokenValue: string;
  source: string;
  line: number;
  category: string;
  confidence: string;
  canUseAsVar: boolean;
}

export interface SourceCandidate {
  path: string;
  line: number;
  column: number;
  kind: string;
  term: string;
  snippet: string;
}

export interface DesignSuggestion {
  kind: string;
  property: string;
  current: string;
  suggested: string;
  declaration: string;
  token: string;
  tokenValue: string;
  source: string;
  line: number;
  reason: string;
}

export interface DesignBoxModel extends BoxRect {
  padding: Record<string, string>;
  margin: Record<string, string>;
  border: Record<string, { width: string; style: string; color: string }>;
  content: { width: number; height: number } | null;
}

export interface ElementInspection {
  selector: string;
  selectorStrategy: string;
  selectorStable: boolean;
  selectorAlternatives: string[];
  element: {
    tag: string;
    id: string;
    classes: string[];
    text: string;
    html: string;
    pageUrl: string;
    pageTitle: string;
  };
  boxModel: DesignBoxModel;
  tokens: {
    matched: DesignTokenMatch[];
    count: number;
    sources: string[];
  };
  sourceCandidates: SourceCandidate[];
  suggestions: DesignSuggestion[];
  readOnly: boolean;
  projectPath: string;
}

export interface DesignInspectRequestBody {
  project_path: string;
  element: Record<string, unknown>;
}

const SENSITIVE_ATTRIBUTES = new Set(['value', 'checked', 'selected']);
const SIDE_ORDER = ['top', 'right', 'bottom', 'left'] as const;

function asString(value: unknown, limit: number): string {
  return String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, limit);
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function classToken(value: unknown): string {
  const raw = asString(value, 200);
  return raw.length <= 80 ? raw : '';
}

function finiteNumber(value: unknown, fallback = 0): number {
  const number = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(number) ? number : fallback;
}

function nonNegativeInteger(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) return null;
  return value;
}

/** Normalize the guest snapshot; every field is bounded before it is POSTed. */
export function normalizeInspectedElement(raw: unknown): PageElementSnapshot | null {
  const source = asRecord(raw);
  const tag = asString(source.tag, 64).toLowerCase().replace(/[^a-z0-9-]/g, '');
  if (!tag) return null;

  const attributes: Record<string, string> = {};
  const rawAttributes = asRecord(source.attributes);
  for (const [key, value] of Object.entries(rawAttributes).slice(0, 40)) {
    const name = asString(key, 80).toLowerCase();
    if (!name || SENSITIVE_ATTRIBUTES.has(name)) continue;
    attributes[name] = asString(value, 240);
  }

  const classes = Array.from(new Set([
    ...asArray(source.classes).map(classToken),
    ...(attributes.class ?? '').split(/\s+/).map(classToken),
  ])).filter(Boolean).slice(0, 24);

  const computedStyles: Record<string, string> = {};
  const rawStyles = asRecord(source.computedStyles ?? source.computed_styles);
  for (const [key, value] of Object.entries(rawStyles).slice(0, 160)) {
    const property = asString(key, 80);
    const styleValue = asString(value, 200);
    if (property && styleValue) computedStyles[property] = styleValue;
  }

  const rawBox = asRecord(source.boundingBox ?? source.bounding_box);
  const boundingBox: BoxRect = {
    x: finiteNumber(rawBox.x),
    y: finiteNumber(rawBox.y),
    width: Math.max(0, finiteNumber(rawBox.width)),
    height: Math.max(0, finiteNumber(rawBox.height)),
  };

  const path: PageElementPathSegment[] = [];
  for (const item of asArray(source.path).slice(0, 32)) {
    const segment = asRecord(item);
    const segmentTag = asString(segment.tag, 64).toLowerCase().replace(/[^a-z0-9-]/g, '');
    if (!segmentTag) continue;
    const rawIndex = finiteNumber(segment.index);
    const rawSiblings = finiteNumber(segment.siblingCount ?? segment.sibling_count);
    path.push({
      tag: segmentTag,
      id: asString(segment.id, 200),
      classes: asArray(segment.classes).map(classToken).filter(Boolean).slice(0, 8),
      testId: asString(segment.testId ?? segment.test_id, 200),
      index: rawIndex > 0 ? Math.floor(rawIndex) : null,
      siblingCount: rawSiblings > 0 ? Math.floor(rawSiblings) : null,
    });
  }

  return {
    tag,
    id: asString(source.id, 200),
    classes,
    attributes,
    text: asString(source.text, 300),
    computedStyles,
    boundingBox,
    path,
    classMatchCount: nonNegativeInteger(source.classMatchCount ?? source.class_match_count),
    html: asString(source.html, 2000),
    pageUrl: asString(source.pageUrl ?? source.page_url, 4096),
    pageTitle: asString(source.pageTitle ?? source.page_title, 512),
  };
}

/** Build the exact snake_case body accepted by POST /api/forge/design/inspect. */
export function createInspectRequestBody(
  element: PageElementSnapshot,
  projectPath: string,
): DesignInspectRequestBody {
  return {
    project_path: projectPath,
    element: {
      tag: element.tag,
      id: element.id,
      classes: element.classes,
      attributes: element.attributes,
      text: element.text,
      computed_styles: element.computedStyles,
      bounding_box: element.boundingBox,
      path: element.path.map((segment) => ({
        tag: segment.tag,
        id: segment.id,
        classes: segment.classes,
        test_id: segment.testId,
        index: segment.index,
        sibling_count: segment.siblingCount,
      })),
      class_match_count: element.classMatchCount,
      html: element.html,
      page_url: element.pageUrl,
      page_title: element.pageTitle,
    },
  };
}

function normalizeBoxModel(raw: unknown): DesignBoxModel {
  const source = asRecord(raw);
  const edges = (value: unknown): Record<string, string> => {
    const record = asRecord(value);
    return Object.fromEntries(SIDE_ORDER.map((side) => [side, asString(record[side], 60)]));
  };
  const rawBorder = asRecord(source.border);
  const border = Object.fromEntries(SIDE_ORDER.map((side) => {
    const edge = asRecord(rawBorder[side]);
    return [side, {
      width: asString(edge.width, 60),
      style: asString(edge.style, 60),
      color: asString(edge.color, 120),
    }];
  }));
  const content = asRecord(source.content);
  const hasContent = Object.keys(content).length > 0;
  return {
    x: finiteNumber(source.x),
    y: finiteNumber(source.y),
    width: Math.max(0, finiteNumber(source.width)),
    height: Math.max(0, finiteNumber(source.height)),
    padding: edges(source.padding),
    margin: edges(source.margin),
    border,
    content: hasContent
      ? { width: finiteNumber(content.width), height: finiteNumber(content.height) }
      : null,
  };
}

/** Map the backend response onto camelCase UI state, tolerating missing fields. */
export function toDesignInspection(raw: unknown, projectPath: string): ElementInspection {
  const source = asRecord(raw);
  const element = asRecord(source.element);
  const tokens = asRecord(source.tokens);
  const matched = asArray(tokens.matched).map((item): DesignTokenMatch => {
    const row = asRecord(item);
    return {
      property: asString(row.property, 120),
      value: asString(row.value, 200),
      token: asString(row.token, 160),
      tokenValue: asString(row.token_value ?? row.tokenValue, 200),
      source: asString(row.source, 4096),
      line: Math.max(0, Math.floor(finiteNumber(row.line))),
      category: asString(row.category, 40),
      confidence: asString(row.confidence, 40),
      canUseAsVar: row.can_use_as_var === true || row.canUseAsVar === true,
    };
  }).filter((item) => item.property && item.token);

  const sourceCandidates = asArray(source.source_candidates ?? source.sourceCandidates)
    .map((item): SourceCandidate => {
      const row = asRecord(item);
      return {
        path: asString(row.path, 4096),
        line: Math.max(0, Math.floor(finiteNumber(row.line))),
        column: Math.max(0, Math.floor(finiteNumber(row.column))),
        kind: asString(row.kind, 40),
        term: asString(row.term, 160),
        snippet: asString(row.snippet, 200),
      };
    }).filter((item) => item.path && item.line > 0);

  const suggestions = asArray(source.suggestions).map((item): DesignSuggestion => {
    const row = asRecord(item);
    return {
      kind: asString(row.kind, 60),
      property: asString(row.property, 120),
      current: asString(row.current, 200),
      suggested: asString(row.suggested, 240),
      declaration: asString(row.declaration, 300),
      token: asString(row.token, 160),
      tokenValue: asString(row.token_value ?? row.tokenValue, 200),
      source: asString(row.source, 4096),
      line: Math.max(0, Math.floor(finiteNumber(row.line))),
      reason: asString(row.reason, 300),
    };
  }).filter((item) => item.property && item.declaration);

  return {
    selector: asString(source.selector, 1000),
    selectorStrategy: asString(source.selector_strategy ?? source.selectorStrategy, 40),
    selectorStable: source.selector_stable === true || source.selectorStable === true,
    selectorAlternatives: asArray(source.selector_alternatives ?? source.selectorAlternatives)
      .map((value) => asString(value, 1000)).filter(Boolean).slice(0, 4),
    element: {
      tag: asString(element.tag, 64),
      id: asString(element.id, 200),
      classes: asArray(element.classes).map((value) => asString(value, 80)).filter(Boolean).slice(0, 24),
      text: asString(element.text, 300),
      html: asString(element.html, 2000),
      pageUrl: asString(element.page_url ?? element.pageUrl, 4096),
      pageTitle: asString(element.page_title ?? element.pageTitle, 512),
    },
    boxModel: normalizeBoxModel(source.box_model ?? source.boxModel),
    tokens: {
      matched,
      count: Math.max(0, Math.floor(finiteNumber(tokens.count, matched.length))),
      sources: asArray(tokens.sources).map((value) => asString(value, 4096)).filter(Boolean),
    },
    sourceCandidates,
    suggestions,
    readOnly: source.read_only === true || source.readOnly === true,
    projectPath,
  };
}

/** CSS shorthand collapse for the four padding/margin edges. */
export function compactEdges(values: string[]): string {
  const cleaned = SIDE_ORDER.map((_side, index) => values[index]?.trim() || '0');
  if (cleaned.every((value) => value === cleaned[0])) return cleaned[0];
  if (cleaned[0] === cleaned[2] && cleaned[1] === cleaned[3]) return `${cleaned[0]} ${cleaned[1]}`;
  if (cleaned[1] === cleaned[3]) return `${cleaned[0]} ${cleaned[1]} ${cleaned[2]}`;
  return cleaned.join(' ');
}

function hasNonZeroEdge(values: string[]): boolean {
  return values.some((value) => Boolean(value) && !/^0(?:px|rem|em|%)?$/i.test(value));
}

/** Short human-readable box summary used by the inspection card. */
export function formatBoxModel(box: DesignBoxModel): string {
  const width = Math.round(box.width);
  const height = Math.round(box.height);
  const paddingValues = SIDE_ORDER.map((side) => box.padding[side] || '');
  const marginValues = SIDE_ORDER.map((side) => box.margin[side] || '');
  const extras: string[] = [];
  if (hasNonZeroEdge(paddingValues)) extras.push(`padding ${compactEdges(paddingValues)}`);
  if (hasNonZeroEdge(marginValues)) extras.push(`margin ${compactEdges(marginValues)}`);
  return `${width} × ${height}${extras.length ? ` · ${extras.join(' · ')}` : ''}`;
}

export function sourceLocation(candidate: SourceCandidate): string {
  return `${candidate.path}:${candidate.line}`;
}

/** Copyable CSS block for all token-replacement suggestions. */
export function suggestionManifest(suggestions: DesignSuggestion[], selector = ''): string {
  const declarations = suggestions.map((item) => `  ${item.declaration}`).filter(Boolean);
  if (!declarations.length) return '';
  return selector ? `${selector} {\n${declarations.join('\n')}\n}` : declarations.join('\n');
}

/** Full read-only report for "copy all" in the inspection card. */
export function formatInspectionReport(inspection: ElementInspection): string {
  const lines = [
    `selector: ${inspection.selector}`,
    `strategy: ${inspection.selectorStrategy}${inspection.selectorStable ? ' (stable)' : ' (may not be unique)'}`,
  ];
  if (inspection.tokens.matched.length) {
    lines.push('tokens:');
    for (const match of inspection.tokens.matched) {
      lines.push(`- ${match.property}: ${match.value} -> ${match.token} (${match.source || 'unknown'})`);
    }
  }
  if (inspection.suggestions.length) {
    lines.push('suggestions:');
    for (const suggestion of inspection.suggestions) lines.push(`- ${suggestion.declaration}`);
  }
  if (inspection.sourceCandidates.length) {
    lines.push('sources:');
    for (const candidate of inspection.sourceCandidates.slice(0, 20)) {
      lines.push(`- ${sourceLocation(candidate)} [${candidate.kind}] ${candidate.term}`);
    }
  }
  return lines.join('\n');
}

/** Guest script: hover highlight, click select, Escape cancel. Resolves a snapshot or null. */
export const ELEMENT_INSPECTOR_SCRIPT = String.raw`(() => {
  const previous = window.__atlasDesignInspector;
  if (previous && typeof previous.cancel === 'function') previous.cancel();
  return new Promise((resolve) => {
    const BOX_ID = '__atlas_design_element_box__';
    const LABEL_ID = '__atlas_design_element_label__';
    const STYLE_PROPS = [
      'display', 'position', 'box-sizing', 'color', 'background-color', 'outline-color',
      'font-family', 'font-size', 'font-weight', 'font-style', 'line-height', 'letter-spacing',
      'padding-top', 'padding-right', 'padding-bottom', 'padding-left',
      'margin-top', 'margin-right', 'margin-bottom', 'margin-left',
      'gap', 'row-gap', 'column-gap', 'border-radius',
      'border-top-width', 'border-right-width', 'border-bottom-width', 'border-left-width',
      'border-top-style', 'border-right-style', 'border-bottom-style', 'border-left-style',
      'border-top-color', 'border-right-color', 'border-bottom-color', 'border-left-color',
      'width', 'height', 'opacity', 'overflow', 'z-index', 'text-align',
      'flex-direction', 'align-items', 'justify-content', 'grid-template-columns', 'box-shadow'
    ];
    const SENSITIVE = { value: true, checked: true, selected: true };
    const box = document.createElement('div');
    box.id = BOX_ID;
    box.style.cssText = 'position:fixed;z-index:2147483647;pointer-events:none;border:2px solid #c8963e;background:rgba(200,150,62,.14);border-radius:3px;transition:all .05s';
    const label = document.createElement('div');
    label.id = LABEL_ID;
    label.style.cssText = 'position:fixed;z-index:2147483647;pointer-events:none;font:11px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;color:#fff;background:rgba(24,24,24,.88);padding:2px 6px;border-radius:3px;white-space:nowrap;max-width:70vw;overflow:hidden;text-overflow:ellipsis';
    document.documentElement.appendChild(box);
    document.documentElement.appendChild(label);
    let hovered = null;
    let finished = false;

    const normalizeText = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
    const pathFor = (el) => {
      const segments = [];
      for (let node = el; node && node.nodeType === 1 && segments.length < 32; node = node.parentElement) {
        const siblings = node.parentElement ? [...node.parentElement.children].filter((item) => item.tagName === node.tagName) : [];
        segments.unshift({
          tag: node.tagName.toLowerCase(),
          id: node.id || '',
          classes: [...node.classList].slice(0, 8),
          testId: node.getAttribute('data-testid') || '',
          index: siblings.length > 1 ? siblings.indexOf(node) + 1 : 1,
          siblingCount: Math.max(1, siblings.length)
        });
      }
      return segments;
    };
    const safeHtml = (el) => {
      const copy = el.cloneNode(true);
      for (const field of [copy, ...copy.querySelectorAll('input,textarea,select')]) {
        if (field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement || field instanceof HTMLSelectElement) {
          field.removeAttribute('value');
          field.removeAttribute('checked');
          field.removeAttribute('selected');
          if (field instanceof HTMLTextAreaElement) field.textContent = '';
        }
      }
      for (const node of copy.querySelectorAll('script,style')) node.remove();
      return String(copy.outerHTML || '').slice(0, 2000);
    };
    const describe = (el) => {
      const rect = el.getBoundingClientRect();
      const style = getComputedStyle(el);
      const computedStyles = {};
      for (const property of STYLE_PROPS) {
        const value = style.getPropertyValue(property);
        if (value) computedStyles[property] = value;
      }
      const classes = [...el.classList].slice(0, 24);
      let classMatchCount = null;
      if (classes.length) {
        try {
          classMatchCount = document.querySelectorAll(classes.map((name) => '.' + CSS.escape(name)).join('')).length;
        } catch (error) { classMatchCount = null; }
      }
      const isFormControl = /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName);
      const attributes = Object.fromEntries([...el.attributes]
        .filter((attribute) => !SENSITIVE[attribute.name] && !(isFormControl && SENSITIVE[attribute.name]))
        .filter((attribute) => !attribute.name.toLowerCase().startsWith('on'))
        .slice(0, 40)
        .map((attribute) => [attribute.name, attribute.value.slice(0, 240)]));
      return {
        tag: el.tagName.toLowerCase(),
        id: el.id || '',
        classes,
        attributes,
        text: normalizeText(el.innerText || el.textContent || '').slice(0, 300),
        computedStyles,
        boundingBox: { x: rect.left, y: rect.top, width: Math.max(0, rect.width), height: Math.max(0, rect.height) },
        path: pathFor(el),
        classMatchCount,
        html: safeHtml(el),
        pageUrl: location.href,
        pageTitle: document.title
      };
    };
    const labelFor = (el) => {
      const classes = [...el.classList].slice(0, 2).map((name) => '.' + name).join('');
      return el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + classes;
    };
    const position = (el) => {
      if (!el) return;
      const rect = el.getBoundingClientRect();
      Object.assign(box.style, {
        left: rect.left + 'px', top: rect.top + 'px',
        width: rect.width + 'px', height: rect.height + 'px'
      });
      const top = rect.top > 22 ? rect.top - 20 : Math.min(innerHeight - 20, rect.bottom + 4);
      Object.assign(label.style, { left: Math.max(4, rect.left) + 'px', top: top + 'px' });
      label.textContent = labelFor(el);
    };
    const move = (event) => {
      const target = event.target;
      if (!(target instanceof Element)) return;
      hovered = target;
      position(target);
    };
    const reposition = () => position(hovered);
    const cancel = () => finish(null);
    const cleanup = () => {
      window.removeEventListener('mousemove', move, true);
      window.removeEventListener('click', click, true);
      window.removeEventListener('keydown', key, true);
      window.removeEventListener('scroll', reposition, true);
      window.removeEventListener('resize', reposition, true);
      box.remove();
      label.remove();
      if (window.__atlasDesignInspector === api) delete window.__atlasDesignInspector;
    };
    const finish = (value) => {
      if (finished) return;
      finished = true;
      cleanup();
      resolve(value);
    };
    const click = (event) => {
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      const target = event.target;
      finish(target instanceof Element ? describe(target) : null);
    };
    const key = (event) => {
      if (event.key === 'Escape') { event.preventDefault(); cancel(); }
    };
    const api = { cancel };
    window.__atlasDesignInspector = api;
    window.addEventListener('mousemove', move, true);
    window.addEventListener('click', click, true);
    window.addEventListener('keydown', key, true);
    window.addEventListener('scroll', reposition, true);
    window.addEventListener('resize', reposition, true);
  });
})()`;

/** Cancel a pending element picker and remove its highlight from the guest page. */
export const ELEMENT_INSPECTOR_CLEANUP = String.raw`(() => {
  const api = window.__atlasDesignInspector;
  if (api && typeof api.cancel === 'function') { try { api.cancel(); } catch (error) { /* picker already gone */ } }
  const box = document.getElementById('__atlas_design_element_box__');
  if (box) box.remove();
  const label = document.getElementById('__atlas_design_element_label__');
  if (label) label.remove();
  return true;
})()`;
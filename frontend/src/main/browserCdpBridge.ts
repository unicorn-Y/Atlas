/**
 * CDP bridge for the embedded browser host.
 *
 * The bridge speaks the Chrome DevTools Protocol through an Electron
 * `webContents.debugger`-shaped target. It is deliberately Electron-free so the
 * protocol logic can be exercised with a fake target, and it only ever attaches
 * to a WebContents that `browserHostElectron.ts` created for a host tab.
 *
 * Command surface (bounded, no arbitrary JavaScript):
 *  - attach/detach
 *  - accessibility snapshot with stable `[ref=eN]` markers plus URL/title
 *  - ref-based click (DOM -> Input.dispatchMouseEvent)
 *  - ref-based type (focus + select + Input.insertText, optional Enter)
 *  - Emulation viewport override / reset
 *  - page state (URL/title/readyState/scroll/viewport/history)
 */

import {
  BROWSER_CDP_DEFAULT_SNAPSHOT_NODES,
  BROWSER_CDP_MAX_SNAPSHOT_NODES,
  BROWSER_CDP_MAX_TEXT_LENGTH,
  BROWSER_CDP_MAX_VIEWPORT,
  BROWSER_CDP_MIN_VIEWPORT,
  BROWSER_CDP_PROTOCOL_VERSION,
  type BrowserCdpActionResult,
  type BrowserCdpAttachResult,
  type BrowserCdpPageState,
  type BrowserCdpSnapshot,
  type BrowserCdpSnapshotNode,
  type BrowserCdpSnapshotOptions,
  type BrowserCdpStateResult,
  type BrowserCdpTypeOptions,
  type BrowserCdpViewport,
  type BrowserCdpViewportResult,
  type BrowserHostFailure,
  type BrowserHostFailureCode,
} from '../shared/ipc.js';

/** The slice of `Electron.Debugger` the bridge needs; a fake implements this in tests. */
export interface BrowserCdpTarget {
  attach(protocolVersion?: string): void;
  detach(): void;
  isAttached(): boolean;
  sendCommand(method: string, params?: Record<string, unknown>): Promise<unknown>;
  on(event: 'detach', listener: () => void): void;
  off(event: 'detach', listener: () => void): void;
}

/** Page-side data the bridge reads with fixed, non-user-supplied expressions. */
const PAGE_INFO_EXPRESSION = '(() => ({ url: location.href, title: document.title }))()';
const PAGE_STATE_EXPRESSION = `(() => ({
  url: location.href,
  title: document.title,
  readyState: document.readyState,
  viewportWidth: window.innerWidth,
  viewportHeight: window.innerHeight,
  scrollX: window.scrollX,
  scrollY: window.scrollY
}))()`;

const FOCUS_AND_SELECT_FUNCTION = `function () {
  if (typeof this.focus === 'function') this.focus();
  if (typeof this.select === 'function') { this.select(); return true; }
  if (this.isContentEditable) {
    const range = document.createRange();
    range.selectNodeContents(this);
    const selection = window.getSelection();
    if (selection) { selection.removeAllRanges(); selection.addRange(range); }
  }
  return true;
}`;

const SCROLL_INTO_VIEW_FUNCTION = `function () {
  if (typeof this.scrollIntoView === 'function') {
    this.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
  }
  return true;
}`;

const DOM_CLICK_FUNCTION = 'function () { if (typeof this.click === "function") this.click(); return true; }';

const REF_PATTERN = /^e[1-9][0-9]{0,5}$/;

function failure(code: BrowserHostFailureCode, message: string): BrowserHostFailure {
  return { ok: false, code, message };
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function asString(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function asNumber(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

function clip(value: string, max: number): string {
  return value.length > max ? `${value.slice(0, max)}…` : value;
}

/** Clamp an untrusted snapshot bound into the documented range. */
export function normalizeCdpSnapshotOptions(value: unknown): BrowserCdpSnapshotOptions {
  const raw = asRecord(value) ?? {};
  const requested = asNumber(raw.maxNodes, BROWSER_CDP_DEFAULT_SNAPSHOT_NODES);
  return {
    maxNodes: Math.max(1, Math.min(BROWSER_CDP_MAX_SNAPSHOT_NODES, Math.trunc(requested))),
    includeHidden: raw.includeHidden === true,
  };
}

/** Validate a viewport override: finite integers in the bounded CSS-pixel range. */
export function normalizeCdpViewport(width: unknown, height: unknown): BrowserCdpViewport | null {
  if (typeof width !== 'number' || typeof height !== 'number') return null;
  if (!Number.isFinite(width) || !Number.isFinite(height)) return null;
  const normalizedWidth = Math.round(width);
  const normalizedHeight = Math.round(height);
  if (normalizedWidth < BROWSER_CDP_MIN_VIEWPORT || normalizedWidth > BROWSER_CDP_MAX_VIEWPORT) return null;
  if (normalizedHeight < BROWSER_CDP_MIN_VIEWPORT || normalizedHeight > BROWSER_CDP_MAX_VIEWPORT) return null;
  return { width: normalizedWidth, height: normalizedHeight };
}

interface AxNode {
  nodeId?: unknown;
  ignored?: unknown;
  role?: unknown;
  name?: unknown;
  description?: unknown;
  value?: unknown;
  properties?: unknown;
  childIds?: unknown;
  backendDOMNodeId?: unknown;
}

interface TabCdpState {
  target: BrowserCdpTarget;
  /** ref -> backendDOMNodeId; rebuilt on every snapshot and cleared on navigation/detach. */
  refs: Map<string, number>;
  viewport: BrowserCdpViewport | null;
  viewportApplied: boolean;
  axEnabled: boolean;
  domEnabled: boolean;
  pageEnabled: boolean;
  detachListener: () => void;
}

function axValue(value: unknown): string {
  const record = asRecord(value);
  const inner = record?.value;
  if (typeof inner === 'string') return inner;
  if (typeof inner === 'number' || typeof inner === 'boolean') return String(inner);
  return '';
}

function axRole(node: AxNode): string {
  return axValue(node.role);
}

function axProperty(node: AxNode, name: string): unknown {
  const list = Array.isArray(node.properties) ? node.properties : [];
  for (const item of list) {
    const record = asRecord(item);
    if (!record || record.name !== name) continue;
    const value = asRecord(record.value);
    return value?.value;
  }
  return undefined;
}

function formatSnapshotNode(node: BrowserCdpSnapshotNode): string {
  const indent = '  '.repeat(node.depth);
  let line = `${indent}- ${node.role}`;
  if (node.name) line += ` "${node.name}"`;
  if (node.value) line += ` value="${node.value}"`;
  if (node.description) line += ` description="${node.description}"`;
  const flags: string[] = [];
  if (node.disabled) flags.push('disabled');
  if (node.checked === 'mixed') flags.push('checked=mixed');
  else if (node.checked === true) flags.push('checked');
  else if (node.checked === false) flags.push('unchecked');
  if (node.expanded === true) flags.push('expanded');
  else if (node.expanded === false) flags.push('collapsed');
  if (node.selected) flags.push('selected');
  if (typeof node.level === 'number') flags.push(`level=${node.level}`);
  if (flags.length) line += ` [${flags.join(', ')}]`;
  if (node.ref) line += ` [ref=${node.ref}]`;
  return line;
}

function buildSnapshot(
  rawNodes: AxNode[],
  options: BrowserCdpSnapshotOptions,
): { nodes: BrowserCdpSnapshotNode[]; text: string; refCount: number; truncated: boolean; refs: Map<string, number> } {
  const maxNodes = Math.max(1, Math.min(BROWSER_CDP_MAX_SNAPSHOT_NODES, options.maxNodes ?? BROWSER_CDP_DEFAULT_SNAPSHOT_NODES));
  const includeHidden = options.includeHidden === true;
  const byId = new Map<string, AxNode>();
  for (const node of rawNodes) {
    const id = asString(node.nodeId);
    if (id) byId.set(id, node);
  }
  const root = rawNodes.find((node) => !node.ignored && axRole(node) === 'RootWebArea')
    ?? rawNodes.find((node) => !node.ignored)
    ?? rawNodes[0];

  const nodes: BrowserCdpSnapshotNode[] = [];
  const lines: string[] = [];
  const refs = new Map<string, number>();
  let nextRef = 1;
  let truncated = false;

  const visit = (node: AxNode, depth: number, visiting: Set<AxNode>): void => {
    if (nodes.length >= maxNodes) { truncated = true; return; }
    if (visiting.has(node)) return;
    visiting.add(node);
    const ignored = node.ignored === true;
    const role = axRole(node) || 'unknown';
    const included = (includeHidden || !ignored) && role !== 'none' && role !== 'generic';
    let childDepth = depth;
    if (included) {
      const name = clip(axValue(node.name), 300);
      const description = clip(axValue(node.description), 200);
      const value = clip(axValue(node.value), 300);
      const backendNodeId = node.backendDOMNodeId;
      let ref: string | undefined;
      if (typeof backendNodeId === 'number' && Number.isInteger(backendNodeId) && backendNodeId > 0) {
        ref = `e${nextRef}`;
        nextRef += 1;
        refs.set(ref, backendNodeId);
      }
      const property = (nameValue: string) => axProperty(node, nameValue);
      const checkedRaw = property('checked');
      const selectedRaw = property('selected');
      const expandedRaw = property('expanded');
      const levelRaw = property('level');
      nodes.push({
        ...(ref ? { ref } : {}),
        role,
        name,
        ...(value ? { value } : {}),
        ...(description ? { description } : {}),
        ...(property('disabled') === true ? { disabled: true } : {}),
        ...(checkedRaw === 'mixed' ? { checked: 'mixed' as const } : typeof checkedRaw === 'boolean' ? { checked: checkedRaw } : {}),
        ...(typeof selectedRaw === 'boolean' ? { selected: selectedRaw } : {}),
        ...(typeof expandedRaw === 'boolean' ? { expanded: expandedRaw } : {}),
        ...(typeof levelRaw === 'number' && Number.isFinite(levelRaw) ? { level: levelRaw } : {}),
        depth,
      });
      lines.push(formatSnapshotNode(nodes[nodes.length - 1]));
      childDepth = depth + 1;
    }
    const children = Array.isArray(node.childIds) ? node.childIds : [];
    for (const childId of children) {
      const child = typeof childId === 'string' ? byId.get(childId) : undefined;
      if (child) visit(child, childDepth, visiting);
    }
    visiting.delete(node);
  };

  if (root) visit(root, 0, new Set());
  return { nodes, text: lines.join('\n'), refCount: refs.size, truncated, refs };
}

/**
 * Per-tab (and per-WebContents) CDP state. `BrowserHost` registers each view's
 * debugger when the view is created and releases it when the view is destroyed.
 */
export class BrowserCdpBridge {
  private readonly tabs = new Map<string, TabCdpState>();

  registerTab(tabId: string, target: BrowserCdpTarget): void {
    const existing = this.tabs.get(tabId);
    if (existing?.target === target) return;
    if (existing) this.releaseTab(tabId);
    const state: TabCdpState = {
      target,
      refs: new Map(),
      viewport: null,
      viewportApplied: false,
      axEnabled: false,
      domEnabled: false,
      pageEnabled: false,
      detachListener: () => undefined,
    };
    state.detachListener = () => this.resetAttachedState(state);
    try { target.on('detach', state.detachListener); } catch { /* target may already be detached */ }
    this.tabs.set(tabId, state);
  }

  /** Detach and forget one tab (view destroyed, evicted, or host disposed). */
  releaseTab(tabId: string): void {
    const state = this.tabs.get(tabId);
    if (!state) return;
    this.tabs.delete(tabId);
    try { state.target.off('detach', state.detachListener); } catch { /* already gone */ }
    this.resetAttachedState(state);
    try { if (state.target.isAttached()) state.target.detach(); } catch { /* WebContents already closed */ }
  }

  /**
   * Navigation invalidates every DOM node reference. Detaching also releases
   * Chromium's debugger on the old document; the next command re-attaches to the
   * new one lazily.
   */
  noteNavigation(tabId: string): void {
    const state = this.tabs.get(tabId);
    if (!state) return;
    this.resetAttachedState(state);
    try { if (state.target.isAttached()) state.target.detach(); } catch { /* page may be mid-teardown */ }
  }

  async attach(tabId: string): Promise<BrowserCdpAttachResult> {
    const state = this.tabs.get(tabId);
    if (!state) return failure('cdp-unavailable', '浏览器标签当前没有可调试的活动视图。');
    const alreadyAttached = this.safeIsAttached(state.target);
    const attached = await this.ensureAttached(tabId);
    if (!attached.ok) return attached;
    return { ok: true, attached: true, alreadyAttached };
  }

  async detach(tabId: string): Promise<{ ok: true } | BrowserHostFailure> {
    const state = this.tabs.get(tabId);
    if (!state) return failure('cdp-unavailable', '浏览器标签当前没有可调试的活动视图。');
    this.resetAttachedState(state);
    if (this.safeIsAttached(state.target)) {
      try { state.target.detach(); } catch (error) {
        return failure('internal', `无法断开 CDP 调试器：${errorMessage(error)}`);
      }
    }
    return { ok: true };
  }

  async snapshot(tabId: string, options: BrowserCdpSnapshotOptions = {}): Promise<{ ok: true; snapshot: BrowserCdpSnapshot } | BrowserHostFailure> {
    const attached = await this.ensureAttached(tabId);
    if (!attached.ok) return attached;
    const { state, target } = attached;
    try {
      if (!state.axEnabled) {
        await target.sendCommand('Accessibility.enable');
        state.axEnabled = true;
      }
      const [treeResult, pageInfo] = await Promise.all([
        target.sendCommand('Accessibility.getFullAXTree'),
        this.readPageInfo(target),
      ]);
      const tree = asRecord(treeResult);
      const rawNodes = Array.isArray(tree?.nodes) ? tree.nodes.filter((node): node is AxNode => Boolean(asRecord(node))) : [];
      const normalizedOptions = normalizeCdpSnapshotOptions(options);
      const built = buildSnapshot(rawNodes, normalizedOptions);
      state.refs = built.refs;
      const header = `URL: ${pageInfo.url}\nTitle: ${pageInfo.title}`;
      const text = built.text ? `${header}\n${built.text}` : `${header}\n(empty accessibility tree)`;
      return {
        ok: true,
        snapshot: {
          url: pageInfo.url,
          title: pageInfo.title,
          text,
          nodes: built.nodes,
          refCount: built.refCount,
          truncated: built.truncated,
        },
      };
    } catch (error) {
      return failure('internal', `无法读取无障碍快照：${errorMessage(error)}`);
    }
  }

  async click(tabId: string, rawRef: string): Promise<BrowserCdpActionResult> {
    const resolved = this.resolveRef(tabId, rawRef);
    if (!resolved.ok) return resolved;
    const attached = await this.ensureAttached(tabId);
    if (!attached.ok) return attached;
    const { state, target } = attached;
    try {
      await this.ensureDomEnabled(state);
      const objectId = await this.resolveObjectId(target, resolved.backendNodeId);
      try {
        await target.sendCommand('Runtime.callFunctionOn', {
          objectId,
          functionDeclaration: SCROLL_INTO_VIEW_FUNCTION,
          returnByValue: true,
        });
        let quad: number[] | null = null;
        try {
          const box = asRecord(await target.sendCommand('DOM.getBoxModel', { backendNodeId: resolved.backendNodeId }));
          const model = asRecord(box?.model);
          const border = Array.isArray(model?.border) ? model.border : null;
          const content = Array.isArray(model?.content) ? model.content : null;
          const candidate = border ?? content;
          if (candidate && candidate.length >= 8 && candidate.every((item) => typeof item === 'number' && Number.isFinite(item))) {
            quad = candidate as number[];
          }
        } catch { /* fall back to a DOM click below */ }
        if (quad) {
          const x = (quad[0] + quad[4]) / 2;
          const y = (quad[1] + quad[5]) / 2;
          await target.sendCommand('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y, button: 'none', clickCount: 0 });
          await target.sendCommand('Input.dispatchMouseEvent', { type: 'mousePressed', x, y, button: 'left', clickCount: 1 });
          await target.sendCommand('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y, button: 'left', clickCount: 1 });
        } else {
          await target.sendCommand('Runtime.callFunctionOn', {
            objectId,
            functionDeclaration: DOM_CLICK_FUNCTION,
            returnByValue: true,
          });
        }
        return { ok: true, action: 'click', ref: resolved.ref };
      } finally {
        try { await target.sendCommand('Runtime.releaseObject', { objectId }); } catch { /* released with document */ }
      }
    } catch (error) {
      return failure('internal', `点击 ${resolved.ref} 失败：${errorMessage(error)}`);
    }
  }

  async type(tabId: string, rawRef: string, text: string, options: BrowserCdpTypeOptions = {}): Promise<BrowserCdpActionResult> {
    if (typeof text !== 'string' || text.length > BROWSER_CDP_MAX_TEXT_LENGTH || text.includes('\u0000')) {
      return failure('invalid-request', `输入文本无效（最多 ${BROWSER_CDP_MAX_TEXT_LENGTH} 个字符）。`);
    }
    const resolved = this.resolveRef(tabId, rawRef);
    if (!resolved.ok) return resolved;
    const attached = await this.ensureAttached(tabId);
    if (!attached.ok) return attached;
    const { state, target } = attached;
    try {
      await this.ensureDomEnabled(state);
      const objectId = await this.resolveObjectId(target, resolved.backendNodeId);
      try {
        await target.sendCommand('Runtime.callFunctionOn', {
          objectId,
          functionDeclaration: FOCUS_AND_SELECT_FUNCTION,
          returnByValue: true,
        });
        await target.sendCommand('Input.insertText', { text });
        if (options.submit === true) {
          for (const type of ['keyDown', 'keyUp'] as const) {
            await target.sendCommand('Input.dispatchKeyEvent', {
              type,
              key: 'Enter',
              code: 'Enter',
              windowsVirtualKeyCode: 13,
              nativeVirtualKeyCode: 13,
              ...(type === 'keyDown' ? { text: '\r', unmodifiedText: '\r' } : {}),
            });
          }
        }
        return { ok: true, action: 'type', ref: resolved.ref, textLength: text.length };
      } finally {
        try { await target.sendCommand('Runtime.releaseObject', { objectId }); } catch { /* released with document */ }
      }
    } catch (error) {
      return failure('internal', `在 ${resolved.ref} 输入文本失败：${errorMessage(error)}`);
    }
  }

  async setViewport(tabId: string, width: unknown, height: unknown): Promise<BrowserCdpViewportResult> {
    const viewport = normalizeCdpViewport(width, height);
    if (!viewport) {
      return failure('invalid-viewport', `视口尺寸必须在 ${BROWSER_CDP_MIN_VIEWPORT}-${BROWSER_CDP_MAX_VIEWPORT} 像素之间。`);
    }
    const attached = await this.ensureAttached(tabId);
    if (!attached.ok) return attached;
    const { state, target } = attached;
    try {
      await this.applyViewport(target, viewport);
      state.viewport = viewport;
      state.viewportApplied = true;
      return { ok: true, viewport };
    } catch (error) {
      return failure('internal', `无法设置视口：${errorMessage(error)}`);
    }
  }

  async resetViewport(tabId: string): Promise<BrowserCdpViewportResult> {
    const attached = await this.ensureAttached(tabId);
    if (!attached.ok) return attached;
    const { state, target } = attached;
    try {
      if (state.viewportApplied) await target.sendCommand('Emulation.clearDeviceMetricsOverride');
      state.viewport = null;
      state.viewportApplied = false;
      return { ok: true, viewport: null };
    } catch (error) {
      return failure('internal', `无法重置视口：${errorMessage(error)}`);
    }
  }

  async state(tabId: string): Promise<BrowserCdpStateResult> {
    const attached = await this.ensureAttached(tabId);
    if (!attached.ok) return attached;
    const { state, target } = attached;
    try {
      const evaluation = asRecord(await target.sendCommand('Runtime.evaluate', {
        expression: PAGE_STATE_EXPRESSION,
        returnByValue: true,
        awaitPromise: false,
      }));
      const value = asRecord(asRecord(evaluation?.result)?.value) ?? {};
      let canGoBack = false;
      let canGoForward = false;
      try {
        await this.ensurePageEnabled(state);
        const history = asRecord(await target.sendCommand('Page.getNavigationHistory'));
        const currentIndex = asNumber(history?.currentIndex, -1);
        const entries = Array.isArray(history?.entries) ? history.entries : [];
        canGoBack = currentIndex > 0;
        canGoForward = currentIndex >= 0 && currentIndex < entries.length - 1;
      } catch { /* history is best-effort metadata */ }
      const readyState = asString(value.readyState) || 'unknown';
      const pageState: BrowserCdpPageState = {
        url: asString(value.url),
        title: asString(value.title),
        readyState,
        loading: readyState !== 'complete',
        canGoBack,
        canGoForward,
        viewportWidth: Math.max(0, Math.round(asNumber(value.viewportWidth, 0))),
        viewportHeight: Math.max(0, Math.round(asNumber(value.viewportHeight, 0))),
        scrollX: asNumber(value.scrollX, 0),
        scrollY: asNumber(value.scrollY, 0),
        attached: this.safeIsAttached(target),
        viewport: state.viewport ? { ...state.viewport } : null,
      };
      return { ok: true, state: pageState };
    } catch (error) {
      return failure('internal', `无法读取页面状态：${errorMessage(error)}`);
    }
  }

  private resolveRef(tabId: string, rawRef: string): { ok: true; ref: string; backendNodeId: number } | BrowserHostFailure {
    const state = this.tabs.get(tabId);
    if (!state) return failure('cdp-unavailable', '浏览器标签当前没有可调试的活动视图。');
    const ref = typeof rawRef === 'string' ? rawRef.trim().replace(/^@/, '') : '';
    if (!REF_PATTERN.test(ref)) {
      return failure('invalid-request', '无效的元素引用；请先调用 browser_cdp_snapshot 获取 ref。');
    }
    const backendNodeId = state.refs.get(ref);
    if (backendNodeId === undefined) {
      return failure('unknown-ref', `快照引用 ${ref} 已失效；请重新获取快照。`);
    }
    return { ok: true, ref, backendNodeId };
  }

  private async ensureAttached(tabId: string): Promise<{ ok: true; state: TabCdpState; target: BrowserCdpTarget } | BrowserHostFailure> {
    const state = this.tabs.get(tabId);
    if (!state) return failure('cdp-unavailable', '浏览器标签当前没有可调试的活动视图。');
    if (!this.safeIsAttached(state.target)) {
      try {
        state.target.attach(BROWSER_CDP_PROTOCOL_VERSION);
      } catch (error) {
        return failure('cdp-attach-failed', `无法附加 CDP 调试器：${errorMessage(error)}`);
      }
      state.axEnabled = false;
      state.domEnabled = false;
      state.pageEnabled = false;
      state.viewportApplied = false;
      if (state.viewport) {
        try {
          await this.applyViewport(state.target, state.viewport);
          state.viewportApplied = true;
        } catch { /* the next explicit setViewport call reports the error */ }
      }
    }
    return { ok: true, state, target: state.target };
  }

  private safeIsAttached(target: BrowserCdpTarget): boolean {
    try { return target.isAttached(); } catch { return false; }
  }

  private resetAttachedState(state: TabCdpState): void {
    state.refs.clear();
    state.axEnabled = false;
    state.domEnabled = false;
    state.pageEnabled = false;
    state.viewportApplied = false;
  }

  private async ensureDomEnabled(state: TabCdpState): Promise<void> {
    if (state.domEnabled) return;
    try {
      await state.target.sendCommand('DOM.enable');
      state.domEnabled = true;
    } catch { /* DOM commands used here do not require the domain */ }
  }

  private async ensurePageEnabled(state: TabCdpState): Promise<void> {
    if (state.pageEnabled) return;
    await state.target.sendCommand('Page.enable');
    state.pageEnabled = true;
  }

  private async applyViewport(target: BrowserCdpTarget, viewport: BrowserCdpViewport): Promise<void> {
    await target.sendCommand('Emulation.setDeviceMetricsOverride', {
      width: viewport.width,
      height: viewport.height,
      deviceScaleFactor: 1,
      mobile: false,
      screenWidth: viewport.width,
      screenHeight: viewport.height,
    });
  }

  private async readPageInfo(target: BrowserCdpTarget): Promise<{ url: string; title: string }> {
    try {
      const evaluation = asRecord(await target.sendCommand('Runtime.evaluate', {
        expression: PAGE_INFO_EXPRESSION,
        returnByValue: true,
        awaitPromise: false,
      }));
      const value = asRecord(asRecord(evaluation?.result)?.value) ?? {};
      return { url: asString(value.url), title: asString(value.title) };
    } catch {
      return { url: '', title: '' };
    }
  }

  private async resolveObjectId(target: BrowserCdpTarget, backendNodeId: number): Promise<string> {
    const result = asRecord(await target.sendCommand('DOM.resolveNode', {
      backendNodeId,
      objectGroup: 'atlas-cdp',
    }));
    const object = asRecord(result?.object);
    const objectId = asString(object?.objectId);
    if (!objectId) throw new Error('DOM.resolveNode 未返回对象');
    return objectId;
  }
}

/**
 * Turn-level tool activity for the activity treemap (ZCode Treemapping parity).
 *
 * Atlas already had a repository treemap whose area is file *size*. ZCode's
 * Treemapping pane is different: the area is how much the agent touched a path
 * during one turn (reads/searches weigh less than writes/creates/deletes), and
 * the pane switches between Live and Snapshot plus current-turn/all-turn scope.
 *
 * This module is the pure data model for that view. It reads the durable
 * assistant `metadata.tool_calls` entries the transcript already stores, so no
 * new backend sampling or event stream is needed.
 */

export type ActivityOperation = 'read' | 'search' | 'write' | 'create' | 'delete';
export type ActivityScope = 'current-turn' | 'all';

export interface ToolActivityEvent {
  readonly id: string;
  readonly tool: string;
  readonly operation: ActivityOperation;
  readonly path: string;
  readonly detail: string;
  readonly weight: number;
  readonly turnIndex: number;
  readonly timestamp: string;
}

export interface ActivityTreeNode {
  path: string;
  name: string;
  kind: 'directory' | 'file';
  weight: number;
  events: number;
  children: ActivityTreeNode[];
}

export interface ActivitySummary {
  readonly files: number;
  readonly diff: number;
  readonly views: number;
  readonly weight: number;
  readonly reads: number;
  readonly searches: number;
  readonly writes: number;
  readonly creates: number;
  readonly deletes: number;
  readonly turns: number;
}

export const OPERATION_WEIGHTS: Record<ActivityOperation, number> = {
  read: 1,
  search: 1,
  write: 3,
  create: 4,
  delete: 5,
};

export const OPERATION_LABELS: Record<ActivityOperation, string> = {
  read: '读取',
  search: '搜索',
  write: '修改',
  create: '新建',
  delete: '删除',
};

export const OPERATION_COLORS: Record<ActivityOperation, string> = {
  read: 'hsl(208 48% 42%)',
  search: 'hsl(188 40% 40%)',
  write: 'hsl(32 65% 45%)',
  create: 'hsl(145 42% 38%)',
  delete: 'hsl(0 52% 46%)',
};

const READ_TOOLS = new Set([
  'read', 'read_file', 'filesystem__read_text_file', 'local_file', 'view_image',
  'read_text_file', 'read_multiple_files',
]);
const SEARCH_TOOLS = new Set([
  'search', 'search_files', 'grep', 'glob', 'list_directory', 'list_dir',
  'codebase_search', 'find_files', 'directory_tree',
]);
const WRITE_TOOLS = new Set([
  'edit', 'edit_file', 'write', 'write_file', 'apply_patch', 'applypatch', 'patch',
  'multi_edit', 'local_edit', 'local_edit_batch', 'notebook_edit', 'str_replace_editor',
]);
const CREATE_TOOLS = new Set(['create_file', 'new_file', 'create_directory', 'mkdir', 'make_directory']);
const DELETE_TOOLS = new Set(['delete_file', 'remove_file', 'rm', 'rmdir', 'delete_directory']);

const PATH_KEYS = [
  'file_path', 'filePath', 'path', 'target_file', 'targetFile', 'notebook_path',
  'absolute_path', 'absolutePath', 'dir_path', 'directory', 'filename', 'file',
];

type LooseRecord = Record<string, unknown>;

function record(value: unknown): LooseRecord {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as LooseRecord : {};
}

function text(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function callParts(call: unknown): { name: string; args: LooseRecord; id: string } | null {
  const raw = record(call);
  const fn = record(raw.function ?? raw);
  const name = text(fn.name) || text(raw.name);
  if (!name) return null;
  let args: unknown = fn.arguments ?? raw.arguments ?? raw.input ?? raw.parameters;
  if (typeof args === 'string') {
    try { args = JSON.parse(args); } catch { args = {}; }
  }
  return { name, args: record(args), id: text(raw.id) || text(raw.call_id) };
}

export function classifyActivityOperation(tool: string, args: LooseRecord = {}): ActivityOperation | null {
  const name = tool.toLocaleLowerCase().replace(/^mcp__[^_]+__/, '');
  const explicit = text(args.operation).toLocaleLowerCase();
  if (['read', 'search', 'write', 'create', 'delete'].includes(explicit)) return explicit as ActivityOperation;
  if (DELETE_TOOLS.has(name) || /(^|_)(delete|remove|rmdir)(_|$)/.test(name)) return 'delete';
  if (CREATE_TOOLS.has(name) || /^(create|new)_/.test(name)) return 'create';
  if (WRITE_TOOLS.has(name) || /(^|_)(write|edit|patch)(_|$)/.test(name)) return 'write';
  if (SEARCH_TOOLS.has(name) || /^(search|grep|glob|find)/.test(name)) return 'search';
  if (READ_TOOLS.has(name) || /(^|_)read(_|$)/.test(name)) return 'read';
  return null;
}

export function activityPath(args: LooseRecord, workspace?: string | null): string {
  let value = '';
  for (const key of PATH_KEYS) {
    const candidate = text(args[key]);
    if (candidate) { value = candidate; break; }
  }
  if (!value) value = text(args.pattern);
  value = value.replace(/\\/g, '/').replace(/^\.\//, '').trim();
  const root = text(workspace).replace(/\\/g, '/').replace(/\/+$/, '');
  if (root && value.toLocaleLowerCase().startsWith(root.toLocaleLowerCase() + '/')) {
    value = value.slice(root.length + 1);
  }
  if (/^[A-Za-z]:\//.test(value)) {
    const parts = value.split('/').filter(Boolean);
    // Keep absolute paths bounded: the drive plus the last four segments is
    // enough to identify the file in the tree and stays readable.
    value = parts.length > 5 ? parts.slice(-4).join('/') : parts.join('/');
  }
  return value.replace(/^\/+/, '');
}

export interface ExtractActivityOptions {
  readonly workspace?: string | null;
  readonly scope?: ActivityScope;
}

/**
 * Extract one event per file-touching tool call.
 *
 * The turn index increments on every real user message; tool calls made before
 * the first user message belong to turn 0. ``scope='current-turn'`` keeps only
 * the highest turn index present in the transcript.
 */
export function extractToolActivity(
  messages: readonly unknown[],
  options: ExtractActivityOptions = {},
): ToolActivityEvent[] {
  let turn = -1;
  const events: ToolActivityEvent[] = [];
  for (const message of messages) {
    const row = record(message);
    if (row.role === 'user' && !row.synthetic) turn += 1;
    if (row.role !== 'assistant') continue;
    const metadata = record(row.metadata);
    const calls = Array.isArray(metadata.tool_calls) ? metadata.tool_calls : [];
    const timestamp = text(row.created_at) || text(metadata.created_at);
    calls.forEach((call, index) => {
      const parts = callParts(call);
      if (!parts) return;
      const operation = classifyActivityOperation(parts.name, parts.args);
      if (!operation) return;
      const path = activityPath(parts.args, options.workspace);
      const detail = path || text(parts.args.pattern) || text(parts.args.query) || parts.name;
      events.push({
        id: parts.id || `${timestamp || 'call'}-${turn}-${index}-${parts.name}`,
        tool: parts.name,
        operation,
        path,
        detail,
        weight: OPERATION_WEIGHTS[operation],
        turnIndex: Math.max(0, turn),
        timestamp,
      });
    });
  }
  if (options.scope === 'current-turn' && events.length) {
    const current = Math.max(...events.map((event) => event.turnIndex));
    return events.filter((event) => event.turnIndex === current);
  }
  return events;
}

/**
 * Live variant: read the in-flight run's ``tool.started``/``tool.completed``
 * events before they are persisted into an assistant message. One event per
 * call id; a completed event without a started event is still usable.
 */
export function extractLiveToolActivity(
  events: readonly unknown[],
  options: { readonly workspace?: string | null; readonly turnIndex?: number } = {},
): ToolActivityEvent[] {
  const turnIndex = Math.max(0, options.turnIndex ?? 0);
  const seen = new Set<string>();
  const result: ToolActivityEvent[] = [];
  for (const event of events) {
    const row = record(event);
    const type = text(row.type);
    if (type !== 'tool.started' && type !== 'tool.completed') continue;
    const data = record(row.data);
    const name = text(data.name) || text(data.tool_name);
    if (!name) continue;
    const callId = text(data.tool_call_id) || text(data.call_id) || text(row.id);
    if (callId && seen.has(callId)) continue;
    const rawArgs = data.arguments ?? data.input;
    let args: LooseRecord = {};
    if (typeof rawArgs === 'string') {
      try { args = record(JSON.parse(rawArgs)); } catch { args = {}; }
    } else {
      args = record(rawArgs);
    }
    const operation = classifyActivityOperation(name, args);
    if (!operation) continue;
    if (callId) seen.add(callId);
    const path = activityPath(args, options.workspace);
    result.push({
      id: callId || `live-${turnIndex}-${result.length}`,
      tool: name,
      operation,
      path,
      detail: path || text(args.pattern) || text(args.query) || name,
      weight: OPERATION_WEIGHTS[operation],
      turnIndex,
      timestamp: text(row.timestamp),
    });
  }
  return result;
}

export function summarizeActivity(events: readonly ToolActivityEvent[]): ActivitySummary {
  const files = new Set(events.map((event) => event.path).filter(Boolean));
  const summary = {
    files: files.size,
    diff: 0,
    views: 0,
    weight: 0,
    reads: 0,
    searches: 0,
    writes: 0,
    creates: 0,
    deletes: 0,
    turns: events.length ? new Set(events.map((event) => event.turnIndex)).size : 0,
  };
  for (const event of events) {
    summary.weight += event.weight;
    if (event.operation === 'read') { summary.reads += 1; summary.views += 1; }
    else if (event.operation === 'search') { summary.searches += 1; summary.views += 1; }
    else if (event.operation === 'write') { summary.writes += 1; summary.diff += 1; }
    else if (event.operation === 'create') { summary.creates += 1; summary.diff += 1; }
    else if (event.operation === 'delete') { summary.deletes += 1; summary.diff += 1; }
  }
  return summary;
}

export function buildActivityTree(events: readonly ToolActivityEvent[], rootLabel = '活动根目录'): ActivityTreeNode {
  const root: ActivityTreeNode = {
    path: '', name: rootLabel, kind: 'directory', weight: 0, events: 0, children: [],
  };
  const directories = new Map<string, ActivityTreeNode>([['', root]]);
  for (const event of events) {
    if (!event.path) continue;
    const parts = event.path.split('/').filter(Boolean);
    if (!parts.length) continue;
    let current = root;
    let path = '';
    parts.slice(0, -1).forEach((part) => {
      path = path ? `${path}/${part}` : part;
      let child = directories.get(path);
      if (!child) {
        child = { path, name: part, kind: 'directory', weight: 0, events: 0, children: [] };
        directories.set(path, child);
        current.children.push(child);
      }
      current = child;
    });
    const name = parts[parts.length - 1];
    let leaf = directories.get(event.path);
    if (!leaf) {
      leaf = { path: event.path, name, kind: 'file', weight: 0, events: 0, children: [] };
      directories.set(event.path, leaf);
      current.children.push(leaf);
    }
    leaf.weight += event.weight;
    leaf.events += 1;
  }
  const rollup = (node: ActivityTreeNode): { weight: number; events: number } => {
    if (node.kind === 'file') return { weight: node.weight, events: node.events };
    const totals = node.children.reduce((sum, child) => {
      const result = rollup(child);
      return { weight: sum.weight + result.weight, events: sum.events + result.events };
    }, { weight: 0, events: 0 });
    node.weight = totals.weight;
    node.events = totals.events;
    return totals;
  };
  rollup(root);
  return root;
}

export interface ActivityTile {
  readonly node: ActivityTreeNode;
  readonly rect: { x: number; y: number; width: number; height: number };
}

/** Squarified layout over activity weight; same algorithm as the size treemap. */
export function layoutActivityTiles(
  nodes: readonly ActivityTreeNode[],
  bounds: { x: number; y: number; width: number; height: number },
): ActivityTile[] {
  if (!nodes.length || bounds.width <= 0 || bounds.height <= 0) return [];
  const pending = nodes
    .filter((node) => node.weight > 0)
    .slice()
    .sort((left, right) => right.weight - left.weight || left.name.localeCompare(right.name));
  if (!pending.length) return [];
  const total = pending.reduce((sum, node) => sum + node.weight, 0);
  const unitArea = bounds.width * bounds.height / total;
  const worst = (row: readonly ActivityTreeNode[], shortSide: number): number => {
    if (!row.length || shortSide <= 0) return Number.POSITIVE_INFINITY;
    const areas = row.map((node) => node.weight * unitArea);
    const sum = areas.reduce((item, area) => item + area, 0);
    const min = Math.min(...areas);
    const max = Math.max(...areas);
    return Math.max((shortSide * shortSide * max) / (sum * sum), (sum * sum) / (shortSide * shortSide * min));
  };
  let remaining = { ...bounds };
  const tiles: ActivityTile[] = [];
  while (pending.length) {
    const row: ActivityTreeNode[] = [];
    const shortSide = Math.min(remaining.width, remaining.height);
    while (pending.length) {
      const next = pending[0];
      if (row.length && worst([...row, next], shortSide) > worst(row, shortSide)) break;
      row.push(pending.shift()!);
    }
    const rowArea = row.reduce((sum, node) => sum + node.weight * unitArea, 0);
    if (remaining.width >= remaining.height) {
      const stripWidth = Math.min(remaining.width, rowArea / remaining.height);
      let y = remaining.y;
      for (const node of row) {
        const height = Math.max(0, Math.min(remaining.y + remaining.height - y, node.weight * unitArea / Math.max(stripWidth, 1)));
        tiles.push({ node, rect: { x: remaining.x, y, width: stripWidth, height } });
        y += height;
      }
      remaining = { ...remaining, x: remaining.x + stripWidth, width: Math.max(0, remaining.width - stripWidth) };
    } else {
      const stripHeight = Math.min(remaining.height, rowArea / remaining.width);
      let x = remaining.x;
      for (const node of row) {
        const width = Math.max(0, Math.min(remaining.x + remaining.width - x, node.weight * unitArea / Math.max(stripHeight, 1)));
        tiles.push({ node, rect: { x, y: remaining.y, width, height: stripHeight } });
        x += width;
      }
      remaining = { ...remaining, y: remaining.y + stripHeight, height: Math.max(0, remaining.height - stripHeight) };
    }
  }
  return tiles;
}

/** Operation mix for one leaf (or subtree) so the tile can tint by activity. */
export function dominantOperation(events: readonly ToolActivityEvent[], path: string): ActivityOperation | null {
  let best: ActivityOperation | null = null;
  let score = 0;
  for (const event of events) {
    if (path && event.path !== path && !event.path.startsWith(path + '/')) continue;
    if (event.weight > score) { score = event.weight; best = event.operation; }
  }
  return best;
}
/** Conversation candidates for the composer `#` / `@` picker, grouped by project and workspace. */

export interface ConversationMentionCandidate {
  id: string;
  title: string;
  updated_at?: string | null;
  workspace?: string | null;
  archived?: boolean;
}

export interface MentionProjectSummary {
  project_id: string;
  name: string;
  workspace_path?: string | null;
  status?: string | null;
  updated_at?: string | null;
  conversation_ids?: string[];
}

export interface ConversationMentionGroup {
  /** Stable identity for expand/collapse state. */
  id: string;
  label: string;
  /** The active conversation's project/workspace comes first. */
  current: boolean;
  items: ConversationMentionCandidate[];
}

export interface ConversationMentionOptions {
  activeConversationId?: string;
  activeWorkspace?: string;
  query?: string;
  perGroupLimit?: number;
  totalLimit?: number;
}

const timeOf = (conversation: ConversationMentionCandidate) => {
  const value = Date.parse(String(conversation.updated_at ?? ''));
  return Number.isFinite(value) ? value : 0;
};
const byRecent = (left: ConversationMentionCandidate, right: ConversationMentionCandidate) => timeOf(right) - timeOf(left) || left.title.localeCompare(right.title);
const workspaceName = (workspace: string) => {
  const trimmed = workspace.trim();
  return trimmed.split(/[\\/]/).filter(Boolean).pop() || trimmed;
};

/**
 * Build ordered mention groups: the active conversation's project (or workspace)
 * first, then other projects, then unprojected workspaces. Each group carries up
 * to `perGroupLimit` matching conversations so old fixed 8/6 caps no longer hide
 * valid candidates; `totalLimit` only guards rendering a huge workspace.
 */
export function groupConversationMentions(
  conversations: readonly ConversationMentionCandidate[],
  projects: readonly MentionProjectSummary[],
  options: ConversationMentionOptions = {},
): ConversationMentionGroup[] {
  const query = (options.query ?? '').trim().toLocaleLowerCase();
  const perGroupLimit = options.perGroupLimit ?? 25;
  const totalLimit = options.totalLimit ?? 80;
  const eligible = conversations.filter((conversation) => conversation.id !== options.activeConversationId
    && !conversation.archived
    && (!query || conversation.title.toLocaleLowerCase().includes(query)));
  const active = conversations.find((conversation) => conversation.id === options.activeConversationId);

  const projectOf = new Map<string, MentionProjectSummary>();
  for (const project of projects) {
    if (project.status === 'archived') continue;
    for (const conversationId of project.conversation_ids ?? []) projectOf.set(conversationId, project);
  }
  const activeProject = active
    ? projectOf.get(active.id) ?? projects.find((project) => project.status !== 'archived'
      && Boolean(options.activeWorkspace) && project.workspace_path === options.activeWorkspace)
    : undefined;

  const groups: ConversationMentionGroup[] = [];
  const consumed = new Set<string>();
  const pushGroup = (group: Omit<ConversationMentionGroup, 'items'> & { items: ConversationMentionCandidate[] }) => {
    const sorted = group.items.sort(byRecent);
    const items = sorted.slice(0, perGroupLimit);
    if (items.length) groups.push({ ...group, items });
    // All eligible rows belong to this group even when the per-group cap hides
    // some; otherwise they would resurface as an "other conversations" group.
    for (const item of sorted) consumed.add(item.id);
  };

  const projectGroups = new Map<string, ConversationMentionCandidate[]>();
  for (const conversation of eligible) {
    const project = projectOf.get(conversation.id);
    if (!project) continue;
    const bucket = projectGroups.get(project.project_id) ?? [];
    bucket.push(conversation);
    projectGroups.set(project.project_id, bucket);
  }
  if (activeProject) {
    pushGroup({
      id: `project:${activeProject.project_id}`,
      label: activeProject.name || '当前项目',
      current: true,
      items: projectGroups.get(activeProject.project_id) ?? [],
    });
    projectGroups.delete(activeProject.project_id);
  }
  const otherProjects = projects
    .filter((project) => project.status !== 'archived' && project.project_id !== activeProject?.project_id)
    .map((project) => ({ project, items: projectGroups.get(project.project_id) ?? [] }))
    .filter(({ items }) => items.length)
    .sort((left, right) => Math.max(...right.items.map(timeOf)) - Math.max(...left.items.map(timeOf)) || left.project.name.localeCompare(right.project.name));
  for (const { project, items } of otherProjects) {
    pushGroup({ id: `project:${project.project_id}`, label: project.name || '未命名项目', current: false, items });
    projectGroups.delete(project.project_id);
  }

  // Conversations without a project keep their workspace grouping; the active
  // conversation's workspace becomes the "current" group even outside a project.
  const workspaceBuckets = new Map<string, ConversationMentionCandidate[]>();
  for (const conversation of eligible) {
    if (consumed.has(conversation.id) || projectOf.has(conversation.id)) continue;
    const workspace = String(conversation.workspace ?? '').trim();
    const bucket = workspaceBuckets.get(workspace) ?? [];
    bucket.push(conversation);
    workspaceBuckets.set(workspace, bucket);
  }
  const workspaceGroups = [...workspaceBuckets.entries()]
    .filter(([, items]) => items.length)
    .sort(([left, leftItems], [right, rightItems]) => Math.max(...rightItems.map(timeOf)) - Math.max(...leftItems.map(timeOf)) || left.localeCompare(right));
  const activeWorkspace = (options.activeWorkspace ?? String(active?.workspace ?? '')).trim();
  if (activeWorkspace && !activeProject && workspaceBuckets.has(activeWorkspace)) {
    pushGroup({ id: `workspace:${activeWorkspace}`, label: `当前工作区 · ${workspaceName(activeWorkspace)}`, current: true, items: workspaceBuckets.get(activeWorkspace)! });
    workspaceBuckets.delete(activeWorkspace);
  }
  for (const [workspace, items] of workspaceGroups) {
    if (!workspaceBuckets.has(workspace)) continue;
    pushGroup({ id: `workspace:${workspace || 'unscoped'}`, label: workspace ? `工作区 · ${workspaceName(workspace)}` : '其他会话', current: false, items });
    workspaceBuckets.delete(workspace);
  }
  // Any conversation whose project list changed while the picker was open still
  // appears under its own id rather than silently disappearing.
  const leftovers = eligible.filter((conversation) => !consumed.has(conversation.id));
  if (leftovers.length) pushGroup({ id: 'workspace:leftovers', label: '其他会话', current: false, items: leftovers });

  let remaining = totalLimit;
  return groups.flatMap((group) => {
    if (remaining <= 0) return [];
    const items = group.items.slice(0, remaining);
    remaining -= items.length;
    return items.length ? [{ ...group, items }] : [];
  });
}

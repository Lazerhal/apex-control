// The Tasks page's data and the pure helpers it uses (tested in tests/tasks.test.mjs).

export type TaskProject = {
  id: string;
  apex_id: string;
  key: string | null;
  name: string;
};

export type BoardTask = {
  id: string;
  project_id: string;
  apex_task_id: string | null;
  title: string;
  description: string | null;
  priority: string;
  type: string;
  estimated_effort: string | null;
  assigned_to: string | null;
  status: string | null; // null counts as unfinished
  created_at: string;
  parent_task_id: string | null;
  blocked_by: string[] | null;
  completed_at: string | null;
  updated_at: string | null;
  project: TaskProject;
};

// Same order the API sorts by; any other priority comes after these
export const PRIORITY_ORDER = ['critical', 'high', 'medium', 'low'];
export const FINISHED_STATUSES = ['done', 'cancelled'];

export const PRIORITY_COLORS: Record<string, string> = {
  critical: '#EF4444',
  high: '#F59E0B',
  medium: '#3B82F6',
  low: '#6B7280',
  backlog: '#4B5563',
};

export function priorityRank(priority: string): number {
  const n = PRIORITY_ORDER.indexOf(priority);
  return n === -1 ? PRIORITY_ORDER.length : n;
}

export function isFinished(task: Pick<BoardTask, 'status'>): boolean {
  return task.status !== null && FINISHED_STATUSES.includes(task.status);
}

// Blocked by status, or still waiting on something it names, while not finished
export function isBlocked(task: Pick<BoardTask, 'status' | 'blocked_by'>): boolean {
  if (isFinished(task)) return false;
  return task.status === 'blocked' || (task.blocked_by?.length ?? 0) > 0;
}

// The short label for a task's project: its key, or its APEX id when it has no key
export function projectLabel(project: TaskProject): string {
  return project.key || project.apex_id;
}

// Most urgent first, then newest first; the id settles ties so the order never jumps
export function sortTasks<T extends Pick<BoardTask, 'priority' | 'created_at' | 'id'>>(tasks: T[]): T[] {
  return [...tasks].sort((a, b) =>
    priorityRank(a.priority) - priorityRank(b.priority)
    || Date.parse(b.created_at) - Date.parse(a.created_at)
    || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
}

export type TaskFilter = {
  project?: string; // a project label from projectLabel, or 'all'
  priority?: string; // a priority, or 'all'
  search?: string; // words to find in the title, task id or description
};

export function filterTasks(tasks: BoardTask[], filter: TaskFilter): BoardTask[] {
  const words = (filter.search ?? '').toLowerCase().split(/\s+/).filter(Boolean);
  return tasks.filter(t => {
    if (filter.project && filter.project !== 'all' && projectLabel(t.project) !== filter.project) return false;
    if (filter.priority && filter.priority !== 'all' && t.priority !== filter.priority) return false;
    if (words.length) {
      const text = [t.title, t.apex_task_id ?? '', t.description ?? ''].join(' ').toLowerCase();
      if (!words.every(w => text.includes(w))) return false;
    }
    return true;
  });
}

export type TaskCounts = {
  total: number;
  open: number;
  blocked: number;
  critical: number;
  finished: number;
};

export function countTasks(tasks: BoardTask[]): TaskCounts {
  const counts: TaskCounts = { total: tasks.length, open: 0, blocked: 0, critical: 0, finished: 0 };
  for (const t of tasks) {
    if (isFinished(t)) {
      counts.finished += 1;
      continue;
    }
    counts.open += 1;
    if (isBlocked(t)) counts.blocked += 1;
    if (t.priority === 'critical') counts.critical += 1;
  }
  return counts;
}

// The project labels to offer as filters, in a stable order
export function projectOptions(tasks: BoardTask[]): string[] {
  return Array.from(new Set(tasks.map(t => projectLabel(t.project)))).sort();
}

export type ProjectChoice = { label: string; key: string | null; parked?: boolean };

// One filter chip per live project, from the projects list, so a project shows even when
// none of its tasks is loaded. Only a project with a key can be filtered by the API. A parked
// one is marked: the page offers it only with Show parked on
export function projectChoices(projects: { key?: string | null; apex_id: string; stage?: string }[]): ProjectChoice[] {
  const seen = new Map<string, ProjectChoice>();
  for (const p of projects) {
    const label = p.key || p.apex_id;
    if (!seen.has(label)) {
      seen.set(label, { label, key: p.key || null, ...(p.stage === 'parked' && { parked: true }) });
    }
  }
  return Array.from(seen.values()).sort((a, b) => a.label.localeCompare(b.label));
}

// The priorities present, most urgent first
export function priorityOptions(tasks: BoardTask[]): string[] {
  return Array.from(new Set(tasks.map(t => t.priority)))
    .sort((a, b) => priorityRank(a) - priorityRank(b) || a.localeCompare(b));
}

// The query string for GET /api/tasks. project is a project key such as APX; 'all' or
// nothing leaves that filter off.
export function taskQuery(params: {
  includeFinished?: boolean;
  includeParked?: boolean;
  limit?: number;
  project?: string | null;
  priority?: string;
}): string {
  const q = new URLSearchParams();
  if (params.includeFinished) q.set('include_finished', 'true');
  if (params.includeParked) q.set('include_parked', 'true');
  if (params.project && params.project !== 'all') q.set('project', params.project);
  if (params.priority && params.priority !== 'all') q.set('priority', params.priority);
  if (params.limit) q.set('limit', String(params.limit));
  const s = q.toString();
  return s ? `?${s}` : '';
}

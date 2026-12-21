const API_BASE = '/api/proxy';

export class ApiError extends Error {
  status: number;
  // Seconds the server asked the client to wait (Retry-After), if it said
  retryAfter: number | null;
  // The API's own explanation (its "detail"), when it gave one as text
  detail: string | null;
  constructor(status: number, retryAfter: number | null = null, detail: string | null = null) {
    super(`API error: ${status}`);
    this.name = 'ApiError';
    this.status = status;
    this.retryAfter = retryAfter;
    this.detail = detail;
  }
}

export async function apiFetch(path: string, options: RequestInit = {}) {
  const token = typeof window !== 'undefined' ? localStorage.getItem('apex_token') : null;
  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...options.headers,
    },
    credentials: 'include',
  });
  if (!res.ok) {
    if (res.status === 401) {
      if (typeof window !== 'undefined') {
        localStorage.removeItem('apex_token');
        window.location.href = '/login';
      }
    }
    const header = Number(res.headers.get('retry-after'));
    let detail: string | null = null;
    try {
      const body = await res.json();
      if (typeof body?.detail === 'string') detail = body.detail;
    } catch {
      // not JSON: no detail
    }
    throw new ApiError(res.status, Number.isFinite(header) && header > 0 ? header : null, detail);
  }
  return res.json();
}

export const api = {
  login: (username: string, password: string) =>
    apiFetch('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  me: () => apiFetch('/auth/me'),
  logout: () => apiFetch('/auth/logout', { method: 'POST' }),
  getProjects: (params?: { stage?: string; type?: string }) => {
    const q = params ? '?' + new URLSearchParams(params as Record<string, string>).toString() : '';
    return apiFetch(`/api/projects${q}`);
  },
  getProject: (id: string) => apiFetch(`/api/projects/${id}`),
  getDashboardSummary: () => apiFetch('/api/dashboard/summary'),
  createIdea: (data: { title: string; raw_description: string }) =>
    apiFetch('/api/ideas', { method: 'POST', body: JSON.stringify({ ...data, source: 'dashboard' }) }),
  getIdeas: () => apiFetch('/api/ideas'),
  getEvents: (limit = 20) => apiFetch(`/api/events?limit=${limit}`),
  // Every live project's tasks, most urgent first (see lib/tasks.ts for the query)
  getAllTasks: (query = '') => apiFetch(`/api/tasks${query}`),
  updateTask: (projectId: string, taskId: string, data: { status?: string; priority?: string }) =>
    apiFetch(`/api/projects/${projectId}/tasks/${taskId}`, { method: 'PATCH', body: JSON.stringify(data) }),
};

export type Project = {
  id: string;
  apex_id: string;
  key: string | null;
  name: string;
  type: string;
  stage: string;
  owner: string;
  short_description: string | null;
  goal: string | null;
  status_note: string | null;
  live_url: string | null;
  github_repo: string | null;
  monthly_cost_usd: number;
  monthly_revenue_usd: number;
  cost_efficiency_flag: string;
  completeness_score: number;
  created_at: string;
  updated_at: string;
};

export type DashboardSummary = {
  projects: { total: number; by_stage: Record<string, number> };
  tasks: { open: number; critical: number };
  ideas: { new: number };
  recommendations: { new: number };
  financials: { monthly_cost_usd: number; monthly_revenue_usd: number; monthly_profit_usd: number };
};

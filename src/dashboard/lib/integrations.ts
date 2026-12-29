// The Integrations page's data and the pure helpers it uses (tested in tests/integrations.test.mjs).
// The data is GET /api/integrations (src/api/routers/integrations.py): each live project's
// services from its docs, its GitHub repo as Sentinel's GitHub ingestor last read it
// (src/github_ingest.py), and its feeds: Railway, Render, Supabase, Search Console and GA4 as the
// service ingestors last read them (src/service_ingest), and Stripe and Gumroad from Ledger.

export type IntegrationProjectRef = { id: string; apex_id: string; key: string | null; name: string };

export type GithubCommit = { sha: string; message: string | null; author: string | null; at: string | null; url: string };

// The same states as CI_STATES in src/github_ingest.py (checked in the tests). partial: more
// check runs than were read, none of the read ones failed; unknown: GitHub has no checks for the commit
export type CiState = 'success' | 'failure' | 'pending' | 'none' | 'partial' | 'unknown';

export type GithubPullRequest = {
  number: number;
  title: string;
  author: string | null;
  draft: boolean;
  updated_at: string | null;
  ci: CiState | null; // null: not read (only the newest PRs are)
  ci_carried?: boolean; // ci is from an earlier read of the same commit (a time limit skipped it)
  url: string;
};

// The same states as GithubStatus in src/api/schemas.py (checked in the tests)
export const GITHUB_STATES = ['not_set', 'unsupported', 'waiting', 'ok', 'stale', 'error'] as const;
export type GithubState = typeof GITHUB_STATES[number];

export type GithubStatus = {
  state: GithubState;
  repo: string | null;
  url: string | null;
  default_branch: string | null;
  visibility: string | null;
  pushed_at: string | null;
  last_commit: GithubCommit | null;
  commits_7d: number | null;
  commits_7d_capped: boolean;
  ci: CiState | null;
  open_pr_count: number | null;
  open_pr_count_capped: boolean; // at least open_pr_count, maybe more
  open_prs: GithubPullRequest[];
  checked_at: string | null;
  ok_at: string | null;
  error: string | null;
};

export type IntegrationService = {
  id: string;
  name: string;
  purpose: string;
  tier: string | null;
  status: string | null;
  criticality: string | null;
  dashboard_url: string | null;
};

// The same lists as FeedStatus in src/api/schemas.py (checked in the tests)
export const FEED_SOURCES = ['railway', 'render', 'supabase', 'search_console', 'ga4', 'anthropic', 'stripe', 'gumroad'] as const;
export type FeedSource = typeof FEED_SOURCES[number];
export const FEED_STATES = ['waiting', 'ok', 'stale', 'error'] as const;
export type FeedState = typeof FEED_STATES[number];
export const FEED_HEALTHS = ['good', 'warn', 'bad', 'unknown'] as const;
export type FeedHealth = typeof FEED_HEALTHS[number];

export type FeedFact = { label: string; value: string; url: string | null; at: string | null };

export type FeedStatus = {
  source: FeedSource;
  source_name: string;
  target: string;
  name: string | null;
  state: FeedState;
  health: FeedHealth;
  status: string | null;
  url: string | null;
  facts: FeedFact[];
  note: string | null;
  checked_at: string | null;
  ok_at: string | null;
  error: string | null;
};

export type IntegrationProject = {
  project: IntegrationProjectRef;
  github: GithubStatus;
  services: IntegrationService[];
  feeds?: FeedStatus[]; // older APIs send none
};

export type IntegrationsData = {
  github_ingest: { enabled: boolean; interval_minutes: number; last_checked_at: string | null };
  service_ingest?: { enabled: boolean; interval_minutes: number; last_checked_at: string | null; sources: string[] };
  projects: IntegrationProject[];
};

export const FEED_STATE_LABELS: Record<FeedState, string> = {
  ok: 'Read',
  error: 'Read failed',
  stale: 'Not read lately',
  waiting: 'Not read yet',
};

export const HEALTH_LABELS: Record<FeedHealth, string> = {
  good: 'Healthy',
  warn: 'Needs a look',
  bad: 'Down',
  unknown: 'No health',
};

export const HEALTH_COLORS: Record<FeedHealth, string> = {
  good: '#10B981',
  warn: '#F59E0B',
  bad: '#EF4444',
  unknown: '#6B7280',
};

// The colour of a feed's dot: its read's trouble first (a failed or stale read), then its health
export function feedColor(feed: Pick<FeedStatus, 'state' | 'health'>): string {
  if (feed.state === 'error') return HEALTH_COLORS.bad;
  if (feed.state === 'stale') return HEALTH_COLORS.warn;
  if (feed.state === 'waiting') return HEALTH_COLORS.unknown;
  return HEALTH_COLORS[feed.health] ?? HEALTH_COLORS.unknown;
}

// A failed or stale read, or a service that is down or needs a look. Not read yet is not trouble
export function feedNeedsLook(feed: Pick<FeedStatus, 'state' | 'health'>): boolean {
  return feed.state === 'error' || feed.state === 'stale'
    || (feed.state === 'ok' && (feed.health === 'bad' || feed.health === 'warn'));
}

// The line a feed shows under its name when there is something to say
export function feedNote(feed: FeedStatus, ingestOn: boolean): string | null {
  // The note (a Ledger key no longer set, say) follows what the state says
  const withNote = (said: string) => (feed.note ? `${said} ${feed.note}` : said);
  const ledger = feed.source === 'stripe' || feed.source === 'gumroad';
  switch (feed.state) {
    case 'waiting':
      if (ledger) return feed.note ? `Not read yet. ${feed.note}` : 'Not read yet: Ledger reads it every hour.';
      return withNote(ingestOn ? 'Not read yet: the service ingestors read it on their next run.' : 'Not read: the service ingestors are off (SERVICE_INGEST=false).');
    case 'stale': {
      if (feed.note) return `Not read lately. ${feed.note}`;
      if (ledger) return 'No good read for a while: Ledger\'s hourly read may not be running.';
      return ingestOn ? 'No good read for a while: the service ingestors may not be running.' : 'Not read lately: the service ingestors are off (SERVICE_INGEST=false).';
    }
    case 'error':
      return withNote(feed.error ? `Last read failed: ${feed.error}` : 'Last read failed.');
    default:
      return feed.note;
  }
}

// "Railway: web", "Supabase: DIY Cutlist", or the target when there is no name
export function feedTitle(feed: Pick<FeedStatus, 'source_name' | 'name' | 'target'>): string {
  return `${feed.source_name}: ${feed.name || feed.target}`;
}

export const STATE_LABELS: Record<GithubState, string> = {
  ok: 'Connected',
  error: 'Read failed',
  stale: 'Not read lately',
  waiting: 'Not read yet',
  unsupported: 'Not a GitHub repo',
  not_set: 'No repo',
};

export const STATE_COLORS: Record<GithubState, string> = {
  ok: '#10B981',
  error: '#EF4444',
  stale: '#F59E0B',
  waiting: '#6B7280',
  unsupported: '#6B7280',
  not_set: '#6B7280',
};

export const CI_LABELS: Record<CiState, string> = {
  success: 'CI passing',
  failure: 'CI failing',
  pending: 'CI running',
  none: 'no CI',
  partial: 'CI partly read',
  unknown: 'CI not readable',
};

export const CI_COLORS: Record<CiState, string> = {
  success: '#10B981',
  failure: '#EF4444',
  pending: '#F59E0B',
  none: '#6B7280',
  partial: '#3B82F6',
  unknown: '#6B7280',
};

// A PR's CI label; carried: from an earlier read of the same commit (a time limit skipped it)
export function ciLabel(state: CiState, carried = false): string {
  return carried ? `${CI_LABELS[state]} (last read)` : CI_LABELS[state];
}

// The short label for a project: its key, or its APEX id when it has no key
export function projectLabel(project: IntegrationProjectRef): string {
  return project.key || project.apex_id;
}

// A link the page may open: only http(s) with a host. The API already checks; this is the
// second look, since a bad link would run in the dashboard's own page
export function safeLink(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return (parsed.protocol === 'https:' || parsed.protocol === 'http:') && parsed.hostname ? parsed.href : null;
  } catch {
    return null;
  }
}

// "3 commits in 7 days", "100+ commits in 7 days", or null when not known
export function commitsLabel(github: Pick<GithubStatus, 'commits_7d' | 'commits_7d_capped'>): string | null {
  if (github.commits_7d === null || github.commits_7d === undefined) return null;
  const n = github.commits_7d;
  const count = github.commits_7d_capped ? `${n}+` : String(n);
  return `${count} commit${n === 1 && !github.commits_7d_capped ? '' : 's'} in 7 days`;
}

// "3 open PRs", "1000+ open PRs" (capped: at least that many), or null when not known
export function prsLabel(github: Pick<GithubStatus, 'open_pr_count' | 'open_pr_count_capped'>): string | null {
  if (github.open_pr_count === null || github.open_pr_count === undefined) return null;
  const n = github.open_pr_count;
  const count = github.open_pr_count_capped ? `${n}+` : String(n);
  return `${count} open PR${n === 1 && !github.open_pr_count_capped ? '' : 's'}`;
}

// The open PRs, how many more there are than the page lists, and whether that is "at least"
export function shownPrs(github: Pick<GithubStatus, 'open_prs' | 'open_pr_count' | 'open_pr_count_capped'>, limit: number): { shown: GithubPullRequest[]; more: number; moreCapped: boolean } {
  const shown = github.open_prs.slice(0, limit);
  const total = Math.max(github.open_pr_count ?? 0, github.open_prs.length);
  return { shown, more: total - shown.length, moreCapped: !!github.open_pr_count_capped };
}

export type IntegrationCounts = {
  projects: number;
  connected: number; // GitHub read fine
  problems: number; // GitHub read failed or is stale
  failingCi: number; // projects whose default branch's CI fails
  needLook: number; // projects with either: each counted once, as the "need a look" filter
  openPrs: number;
  openPrsCapped: boolean; // some project has more than were counted: openPrs is "at least"
  services: number;
  feeds: number; // Railway, Render, Supabase, Search Console, GA4, Stripe and Gumroad parts
  feedsNeedLook: number;
};

// A failed or stale GitHub read, or failing CI on the default branch
export function githubNeedsLook(github: Pick<GithubStatus, 'state' | 'ci'>): boolean {
  // partial: the check runs not read may have failed
  return github.state === 'error' || github.state === 'stale' || github.ci === 'failure' || github.ci === 'partial';
}

// When a row's count was read, for comparing rows; no time or a bad one is the oldest
// The project's GitHub, or any of its feeds, needs a look
export function needsLook(project: Pick<IntegrationProject, 'github' | 'feeds'>): boolean {
  return githubNeedsLook(project.github) || (project.feeds ?? []).some(feedNeedsLook);
}

function readAt(okAt: string | null | undefined): number {
  const at = okAt ? Date.parse(okAt) : NaN;
  return Number.isNaN(at) ? -Infinity : at;
}

export function countIntegrations(projects: IntegrationProject[]): IntegrationCounts {
  const counts: IntegrationCounts = { projects: projects.length, connected: 0, problems: 0, failingCi: 0, needLook: 0, openPrs: 0, openPrsCapped: false, services: 0, feeds: 0, feedsNeedLook: 0 };
  // Two projects can share a repo: its PRs count once. Their rows can differ (one read later),
  // so each repo keeps the count of its newest good read (ok_at), with that read's capped flag,
  // whatever the order; one read at the same time keeps the larger. One not read adds nothing.
  const repoPrs = new Map<string, { count: number; capped: boolean; at: number }>();
  for (const p of projects) {
    const g = p.github;
    if (g.state === 'ok') counts.connected += 1;
    if (g.state === 'error' || g.state === 'stale') counts.problems += 1;
    if (g.ci === 'failure') counts.failingCi += 1;
    if (needsLook(p)) counts.needLook += 1;
    const feeds = p.feeds ?? [];
    counts.feeds += feeds.length;
    counts.feedsNeedLook += feeds.filter(feedNeedsLook).length;
    if (g.open_pr_count !== null && g.open_pr_count !== undefined) {
      const key = g.repo ? `repo:${g.repo.toLowerCase()}` : `project:${p.project.id}`;
      const prev = repoPrs.get(key);
      const row = { count: g.open_pr_count, capped: Boolean(g.open_pr_count_capped), at: readAt(g.ok_at) };
      if (!prev || row.at > prev.at || (row.at === prev.at && row.count > prev.count)) {
        repoPrs.set(key, row);
      } else if (row.at === prev.at && row.count === prev.count && row.capped) {
        repoPrs.set(key, { ...prev, capped: true });
      }
    }
    counts.services += p.services.length;
  }
  for (const { count, capped } of repoPrs.values()) {
    counts.openPrs += count;
    if (capped) counts.openPrsCapped = true;
  }
  return counts;
}

// What the page says under a project's GitHub line when there is no data to show
export function githubNote(github: GithubStatus, ingestOn: boolean): string | null {
  switch (github.state) {
    case 'not_set':
      return 'No GitHub repo in this project\'s docs.';
    case 'unsupported':
      return 'The repo address in this project\'s docs is not a GitHub repo.';
    case 'waiting':
      return ingestOn ? 'Not read yet: the GitHub ingestor reads it on its next run.' : 'Not read: the GitHub ingestor is off (GITHUB_INGEST=false).';
    case 'stale':
      return ingestOn ? 'No good read for a while: the GitHub ingestor may not be running.' : 'Not read lately: the GitHub ingestor is off (GITHUB_INGEST=false).';
    case 'error':
      return github.error ? `Last read failed: ${github.error}` : 'Last read failed.';
    default:
      return null;
  }
}

function time(value: string | null): number {
  const t = value ? Date.parse(value) : NaN;
  return Number.isNaN(t) ? -Infinity : t;
}

// How long ago, in the largest whole unit
export function ago(value: string | null, now: number = Date.now()): string {
  const t = time(value);
  if (t === -Infinity) return 'date unknown';
  const minutes = Math.max(0, Math.floor((now - t) / 60_000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  return `${Math.floor(hours / 24)} d ago`;
}

export function shortSha(sha: string): string {
  return sha.slice(0, 7);
}

export type IntegrationFilter = 'all' | 'problems' | 'connected';

export function filterProjects(projects: IntegrationProject[], filter: IntegrationFilter, search = ''): IntegrationProject[] {
  const words = search.toLowerCase().split(/\s+/).filter(Boolean);
  return projects.filter(p => {
    if (filter === 'problems' && !needsLook(p)) return false;
    if (filter === 'connected' && p.github.state !== 'ok') return false;
    if (words.length) {
      const text = [p.project.name, projectLabel(p.project), p.github.repo ?? '', ...p.services.map(s => s.name),
        ...(p.feeds ?? []).flatMap(f => [f.source_name, f.name ?? '', f.target])]
        .join(' ').toLowerCase();
      if (!words.every(w => text.includes(w))) return false;
    }
    return true;
  });
}

// Scout's scans of the live projects (src/scout/scans.py), for the Scout page: where a project's
// audience is, and what its competitors do. Tested in tests/scans.test.mjs.
// Every claim is a quote from a page, with the page and the day it was read. They are shown as plain text.

export type ScanKind = 'growth' | 'competitors';

export type Claim = {
  quote: string;
  url: string;
  page: string;
  read_on: string; // YYYY-MM-DD
  published_on: string | null;
  whole: boolean; // false: from the search engine's summary of the page
};

export type Place = {
  name: string;
  kind: string;
  url: string | null;
  named_by: number;
  what: Claim;
  fit: string | null; // the model's reading, not a claim
  rules: Claim | null;
  promotion: 'allowed' | 'limited' | 'forbidden' | 'unknown';
};

export type Rival = {
  name: string;
  url: string | null;
  named_by: number;
  named: Claim;
  what: Claim | null;
  price: Claim | null;
  offers: Claim[];
  pages: { url: string; prices: string[]; read_on: string; misses: number }[];
  misses: number; // scans in a row that none of its pages could be read
};

export type ScanChange = { rival: string; kind: string; text: string; url: string; before: string | null; now: string | null; since: string };

export type Scan = {
  id: string;
  written_at: string;
  kind: ScanKind;
  project: string;
  name: string;
  on: string;
  result: 'good' | 'thin' | 'nothing';
  notes: string[];
  about: string;
  searches: string[];
  pages_read: number;
  places: Place[];
  rivals: Rival[];
  also_named: { name: string; named_by: number; claim: Claim }[];
  changes: ScanChange[];
  known: string[];
  compared_with: string | null;
  private: boolean;
  models: string[];
};

export type ScansPage = {
  on: boolean;
  every_days: number;
  going: { project: string; kind: ScanKind; since: string } | null;
  projects: { key: string; name: string; by_itself: boolean; why_not: string | null }[];
  latest: Scan[];
  failures: { project: string; kind: ScanKind; at: string; error: string }[];
};

export const KIND_LABELS: Record<ScanKind, string> = { growth: 'Places for its audience', competitors: 'Competitors' };

const PROMOTION = {
  allowed: { label: 'promotion looks allowed', color: '#10B981' },
  limited: { label: 'promotion has limits', color: '#F59E0B' },
  forbidden: { label: 'no promotion', color: '#EF4444' },
  unknown: { label: 'no clear rules found', color: '#6B7280' },
} as const;

export function promotion(place: Pick<Place, 'promotion'>): { label: string; color: string } {
  return PROMOTION[place.promotion] ?? PROMOTION.unknown;
}

// An address as the page may link it: http(s) only
export function link(url: string | null): string | null {
  return url && /^https?:\/\//i.test(url) ? url : null;
}

// A calendar day, whatever the browser's time zone
export function day(value: string): string {
  const at = new Date(`${value}T12:00:00Z`);
  return Number.isNaN(at.getTime()) ? value
    : at.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
}

// Where a claim is from, in words
export function proof(claim: Claim): string {
  return `${claim.whole ? 'read' : 'as a search showed it,'} ${day(claim.read_on)}`
    + (claim.published_on ? `, page from ${day(claim.published_on)}` : '');
}

// The scans shown: the latest of each project and kind, project by project
export function shownScans(page: ScansPage, project: string): Scan[] {
  return page.latest.filter(s => project === 'all' || s.project === project)
    .sort((a, b) => a.project.localeCompare(b.project) || b.kind.localeCompare(a.kind));
}

// What a scan came to, in one line
export function summary(scan: Scan): string {
  const count = scan.kind === 'growth' ? scan.places.length : scan.rivals.length;
  const things = `${count} ${scan.kind === 'growth' ? 'place' : 'competitor'}${count === 1 ? '' : 's'}`;
  const changes = scan.kind === 'growth' ? ''
    : !scan.compared_with ? ', first scan'
      : `, ${scan.changes.length || 'no'} change${scan.changes.length === 1 ? '' : 's'} since ${day(scan.compared_with)}`;
  return `${things}${changes}${scan.result === 'good' ? '' : scan.result === 'nothing' ? ', nothing found' : ', thin result'}`;
}

// Which project the buttons scan: the one chosen there, else the one the page shows. Never another than the
// page shows without being chosen
export function scanTarget(ready: string[], chosen: string, shown: string): string {
  if (ready.includes(chosen)) return chosen;
  return shown === 'all' ? ready[0] ?? '' : ready.includes(shown) ? shown : '';
}

// When scans happen. The job leaves out projects that are local only, have no public page or no audience
export function schedule(page: Pick<ScansPage, 'on' | 'every_days' | 'projects'>): string {
  if (!page.on) return 'They are done only when asked (SCOUT_SCANS is off).';
  const ready = page.projects.filter(p => !p.why_not);
  const itself = ready.filter(p => p.by_itself).map(p => p.key);
  const asked = ready.filter(p => !p.by_itself).map(p => p.key);
  return [
    itself.length > 0 && `Done again every ${page.every_days} days by itself: ${itself.join(', ')}.`,
    asked.length > 0 && `Only when asked: ${asked.join(', ')}.`,
  ].filter(Boolean).join(' ');
}

export function startError(status: number | null, detail: string | null): string {
  if (status === null) return 'Could not reach APEX. The scan may not have started.';
  return detail || 'Scout could not start the scan.';
}

// What to say under the buttons about a scan that gave nothing, if it is the newest of its kind
export function failureLines(page: ScansPage, project: string): string[] {
  return page.failures.filter(f => project === 'all' || f.project === project)
    .map(f => `The last ${f.kind} scan of ${f.project} gave nothing: ${f.error}.`);
}

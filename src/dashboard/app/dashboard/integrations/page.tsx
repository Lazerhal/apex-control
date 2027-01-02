'use client';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { apiFetch } from '@/lib/api';
import {
  CI_COLORS,
  ciLabel,
  type CiState,
  type FeedStatus,
  FEED_STATE_LABELS,
  HEALTH_LABELS,
  type IntegrationFilter,
  type IntegrationProject,
  type IntegrationsData,
  STATE_COLORS,
  STATE_LABELS,
  ago,
  commitsLabel,
  countIntegrations,
  feedColor,
  feedNote,
  feedTitle,
  filterProjects,
  githubNote,
  projectLabel,
  safeLink,
  prsLabel,
  shortSha,
  shownPrs,
} from '@/lib/integrations';

// Open PRs listed per project; the rest are counted
const PRS_SHOWN = 5;

function Chip({ label, active, onClick }: { label: string; active: boolean; onClick: () => void }) {
  return (
    <button onClick={onClick} aria-pressed={active} style={{
      padding: '6px 14px', borderRadius: '20px', border: '1px solid',
      borderColor: active ? 'var(--accent)' : 'var(--border-bright)',
      background: active ? 'var(--accent)' : 'transparent',
      color: active ? '#fff' : 'var(--text-secondary)',
      fontSize: '12px', cursor: 'pointer', fontWeight: active ? '600' : '400',
    }}>{label}</button>
  );
}

function Stat({ label, value, color }: { label: string; value: number | string; color?: string }) {
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 18px', minWidth: '110px' }}>
      <div style={{ fontSize: '22px', fontWeight: '700', fontFamily: 'var(--mono)', color: color || 'var(--text-primary)' }}>{value}</div>
      <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em' }}>{label}</div>
    </div>
  );
}

function Badge({ label, color }: { label: string; color: string }) {
  return (
    <span style={{ fontSize: '11px', padding: '2px 8px', borderRadius: '10px', border: `1px solid ${color}60`, background: `${color}15`, color, whiteSpace: 'nowrap' }}>
      {label}
    </span>
  );
}

function Ci({ state, carried = false }: { state: CiState | null; carried?: boolean }) {
  if (!state) return null;
  return <Badge label={ciLabel(state, carried)} color={CI_COLORS[state]} />;
}

function Link({ href, children }: { href: string | null; children: ReactNode }) {
  const safe = safeLink(href);
  if (!safe) return <>{children}</>;
  return <a href={safe} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--accent)', textDecoration: 'none' }}>{children}</a>;
}

const label = { fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: '6px' } as const;

const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

function GithubPart({ item, ingestOn }: { item: IntegrationProject; ingestOn: boolean }) {
  const g = item.github;
  const note = githubNote(g, ingestOn);
  const commits = commitsLabel(g);
  const { shown, more, moreCapped } = shownPrs(g, PRS_SHOWN);
  const prs = prsLabel(g);
  return (
    <div style={{ flex: '1 1 340px', minWidth: 0 }}>
      <div style={label}>GitHub</div>
      <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap', marginBottom: '6px' }}>
        <Badge label={STATE_LABELS[g.state]} color={STATE_COLORS[g.state]} />
        {g.repo && <span style={{ fontFamily: 'var(--mono)', fontSize: '12px' }}><Link href={g.url}>{g.repo}</Link></span>}
        {g.default_branch && <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>{g.default_branch}</span>}
        {g.visibility && <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>{g.visibility}</span>}
        <Ci state={g.ci} />
      </div>
      {note && <div style={{ fontSize: '12px', color: g.state === 'error' ? '#EF4444' : 'var(--text-muted)', marginBottom: '6px', overflowWrap: 'anywhere' }}>{note}</div>}
      {g.last_commit && (
        <div style={{ fontSize: '13px', color: 'var(--text-secondary)', marginBottom: '4px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          <span style={{ fontFamily: 'var(--mono)', fontSize: '12px' }}><Link href={g.last_commit.url}>{shortSha(g.last_commit.sha)}</Link></span>
          {' '}{g.last_commit.message || '(no message)'}
          <span style={{ color: 'var(--text-muted)', fontSize: '12px' }}>
            {g.last_commit.author ? ` · ${g.last_commit.author}` : ''} · {ago(g.last_commit.at)}
          </span>
        </div>
      )}
      <div style={{ fontSize: '12px', color: 'var(--text-muted)', marginBottom: '8px', display: 'flex', gap: '10px', flexWrap: 'wrap' }}>
        {commits && <span>{commits}</span>}
        {prs && <span>{prs}</span>}
        {g.ok_at && <span>read {ago(g.ok_at)}</span>}
      </div>
      {shown.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
          {shown.map(pr => (
            <div key={pr.number} style={{ display: 'flex', gap: '8px', alignItems: 'center', fontSize: '12px', minWidth: 0 }}>
              <span style={{ fontFamily: 'var(--mono)', flexShrink: 0 }}><Link href={pr.url}>#{pr.number}</Link></span>
              <span style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', color: 'var(--text-secondary)' }}>{pr.title}</span>
              {pr.draft && <Badge label="draft" color="#6B7280" />}
              <Ci state={pr.ci} carried={pr.ci_carried} />
            </div>
          ))}
          {more > 0 && <div style={{ fontSize: '12px', color: 'var(--text-muted)' }}>and {more}{moreCapped ? '+' : ''} more on GitHub</div>}
        </div>
      )}
    </div>
  );
}

function Feed({ feed, ingestOn }: { feed: FeedStatus; ingestOn: boolean }) {
  const color = feedColor(feed);
  const note = feedNote(feed, ingestOn);
  return (
    <div style={{ fontSize: '12px', minWidth: 0 }}>
      <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
        <span aria-hidden style={{ width: '8px', height: '8px', borderRadius: '50%', background: color, flexShrink: 0 }} />
        <span style={{ fontWeight: '500', color: 'var(--text-primary)' }}><Link href={feed.url}>{feedTitle(feed)}</Link></span>
        {feed.state === 'ok'
          ? <Badge label={HEALTH_LABELS[feed.health]} color={color} />
          : <Badge label={FEED_STATE_LABELS[feed.state]} color={color} />}
        {feed.status && <span style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)' }}>{feed.status}</span>}
        {feed.ok_at && <span style={{ color: 'var(--text-muted)' }}>read {ago(feed.ok_at)}</span>}
      </div>
      {note && <div style={{ color: feed.state === 'error' ? '#EF4444' : 'var(--text-muted)', marginTop: '2px', overflowWrap: 'anywhere' }}>{note}</div>}
      {feed.facts.map((f, i) => (
        <div key={i} style={{ color: 'var(--text-secondary)', marginTop: '2px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          <span style={{ color: 'var(--text-muted)' }}>{f.label}: </span>
          <Link href={f.url}>{f.value}</Link>
          {f.at && <span style={{ color: 'var(--text-muted)' }}> · {ago(f.at)}</span>}
        </div>
      ))}
    </div>
  );
}

function FeedsPart({ item, ingestOn }: { item: IntegrationProject; ingestOn: boolean }) {
  const feeds = item.feeds ?? [];
  if (feeds.length === 0) return null;
  return (
    <div style={{ flex: '1 1 100%', minWidth: 0 }}>
      <div style={label}>Hosting, data and income</div>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(280px, 100%), 1fr))', gap: '10px' }}>
        {feeds.map(f => <Feed key={`${f.source}:${f.target}`} feed={f} ingestOn={ingestOn} />)}
      </div>
    </div>
  );
}

function ServicesPart({ item }: { item: IntegrationProject }) {
  return (
    <div style={{ flex: '1 1 260px', minWidth: 0 }}>
      <div style={label}>Services</div>
      {item.services.length === 0 ? (
        <div style={{ fontSize: '12px', color: 'var(--text-muted)' }}>None listed in this project&apos;s docs (docs/integrations.md).</div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
          {item.services.map(s => (
            <div key={s.id} style={{ fontSize: '12px', minWidth: 0 }}>
              <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
                <span style={{ fontWeight: '500', color: 'var(--text-primary)' }}><Link href={s.dashboard_url}>{s.name}</Link></span>
                {s.status && <span style={{ color: s.status === 'active' ? '#10B981' : 'var(--text-muted)' }}>{s.status}</span>}
                {s.tier && <span style={{ color: 'var(--text-muted)' }}>{s.tier}</span>}
                {s.criticality === 'critical' && <Badge label="critical" color="#F59E0B" />}
              </div>
              <div style={{ color: 'var(--text-muted)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{s.purpose}</div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export default function IntegrationsPage() {
  const router = useRouter();
  const [data, setData] = useState<IntegrationsData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<IntegrationFilter>('all');
  const [search, setSearch] = useState('');

  // Only the newest load's answer is used, so a slow older one never overwrites a newer one
  const latestLoad = useRef(0);
  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch('/api/integrations').then(
      (body: IntegrationsData) => {
        if (id !== latestLoad.current) return;
        setData(body);
        setError(null);
        setLoading(false);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setError('Could not load integrations.');
        setLoading(false);
      },
    );
  }, []);

  useEffect(() => { load(); }, [load]);

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  const projects = data?.projects ?? [];
  const counts = countIntegrations(projects);
  const shown = filterProjects(projects, filter, search);
  const ingest = data?.github_ingest;
  const services = data?.service_ingest;

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Integrations</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            Each project&apos;s connected services, its GitHub repo (commits, open PRs and CI), and its hosting, database, search and income as last read
          </p>
        </div>
        <button onClick={() => load()} style={smallButton}>Refresh</button>
      </div>

      {error && (
        <div role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {error}
        </div>
      )}

      {data && (
        <>
          <div style={{ display: 'flex', gap: '12px', marginBottom: '12px', flexWrap: 'wrap' }}>
            <Stat label="Projects" value={counts.projects} />
            <Stat label="GitHub connected" value={counts.connected} color={STATE_COLORS.ok} />
            <Stat label="Need a look" value={counts.needLook} color={counts.needLook ? '#EF4444' : undefined} />
            <Stat label="Open PRs" value={counts.openPrsCapped ? `${counts.openPrs}+` : counts.openPrs} />
            <Stat label="Services" value={counts.services} />
            <Stat label="Parts" value={counts.feeds} color={counts.feedsNeedLook ? '#F59E0B' : undefined} />
          </div>
          <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 16px' }}>
            {ingest?.enabled
              ? `The GitHub ingestor reads every ${ingest.interval_minutes} minutes${ingest.last_checked_at ? `; last run ${ago(ingest.last_checked_at)}` : '; it has not run yet'}.`
              : 'The GitHub ingestor is off (GITHUB_INGEST=false).'}
            {' '}
            {services && (services.enabled
              ? (services.sources.length
                ? `The service ingestors read every ${services.interval_minutes} minutes${services.last_checked_at ? `; last run ${ago(services.last_checked_at)}` : '; they have not run yet'}.`
                : 'No Railway, Render, Supabase, Search Console or GA4 is set up to read yet (README: Service ingestors).')
              : 'The service ingestors are off (SERVICE_INGEST=false).')}
          </p>

          <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
            <Chip label="all" active={filter === 'all'} onClick={() => setFilter('all')} />
            <Chip label="need a look" active={filter === 'problems'} onClick={() => setFilter('problems')} />
            <Chip label="connected" active={filter === 'connected'} onClick={() => setFilter('connected')} />
            <input
              value={search}
              onChange={e => setSearch(e.target.value)}
              placeholder="Search projects, repos, services"
              aria-label="Search projects, repos and services"
              style={{ marginLeft: 'auto', padding: '7px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)', background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', minWidth: '220px' }}
            />
          </div>

          {shown.length === 0 ? (
            <div style={{ padding: '32px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
              {projects.length === 0 ? 'No projects yet.' : 'No projects match these filters.'}
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
              {shown.map(item => (
                <div key={item.project.id} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px', borderLeft: `3px solid ${STATE_COLORS[item.github.state]}` }}>
                  <div style={{ display: 'flex', gap: '10px', alignItems: 'baseline', marginBottom: '12px' }}>
                    <button
                      onClick={() => router.push(`/dashboard/projects/${item.project.id}`)}
                      style={{ background: 'none', border: 'none', padding: 0, color: 'var(--accent)', fontFamily: 'var(--mono)', fontSize: '13px', cursor: 'pointer' }}
                    >{projectLabel(item.project)}</button>
                    <span style={{ fontSize: '14px', fontWeight: '600' }}>{item.project.name}</span>
                  </div>
                  <div style={{ display: 'flex', gap: '24px', flexWrap: 'wrap' }}>
                    <GithubPart item={item} ingestOn={!!ingest?.enabled} />
                    <ServicesPart item={item} />
                    <FeedsPart item={item} ingestOn={!!services?.enabled} />
                  </div>
                </div>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}

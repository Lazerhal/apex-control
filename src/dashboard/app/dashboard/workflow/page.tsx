'use client';
import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import Link from 'next/link';
import { apiFetch } from '@/lib/api';
import { ago } from '@/lib/reports';
import { action, headline, LOAD_MS, moves, moveWords, others, startWatch, visible, type Board, type Job, type Move, type WatchStatus } from '@/lib/workflow';
import styles from './workflow.module.css';

const LESS_MOTION = '(prefers-reduced-motion: reduce)';
const watchMotion = (changed: () => void) => {
  const query = window.matchMedia(LESS_MOTION);
  query.addEventListener('change', changed);
  return () => query.removeEventListener('change', changed);
};

const STATUS: Record<WatchStatus, { text: string; color: string }> = {
  connecting: { text: 'Connecting', color: '#F59E0B' },
  live: { text: 'Live', color: '#10B981' },
  reconnecting: { text: 'Reconnecting', color: '#F59E0B' },
  resting: { text: 'Once a minute', color: '#9CA3AF' },
  hidden: { text: 'Paused', color: '#9CA3AF' },
};

const GLIDE_MS = 700;

const cards = (route: HTMLElement | null) => Array.from(route?.querySelectorAll<HTMLElement>('[data-job]') ?? []);

function JobCard({ job, loadedAt }: { job: Job; loadedAt: number }) {
  const to = action(job);
  return (
    <li className={styles.job} data-job={job.id} data-state={job.state}>
      <span className={styles.top}>
        <span className="mono">{job.kind === 'idea' && job.project === null ? `Idea ${job.ref}` : job.ref}</span>
        {job.changed_at && <span>{ago(job.changed_at, loadedAt)}</span>}
      </span>
      <h3 className={styles.title} title={job.title}>{job.title}</h3>
      <p className={styles.now}>{job.now}</p>
      {to.outside
        ? <a className={styles.link} href={to.href} target="_blank" rel="noopener noreferrer">{to.label}</a>
        : <Link className={styles.link} href={to.href}>{to.label}</Link>}
      {job.next && (
        <details className={styles.more}>
          <summary>What to send Austin</summary>
          <p>{job.next}</p>
        </details>
      )}
    </li>
  );
}

export default function WorkflowPage() {
  const [board, setBoard] = useState<Board | null>(null);
  const [loadedAt, setLoadedAt] = useState(0);
  const [moved, setMoved] = useState<Move[]>([]);
  const [movedAt, setMovedAt] = useState('');
  const [status, setStatus] = useState<WatchStatus>('connecting');
  const [failed, setFailed] = useState(false);
  const [all, setAll] = useState<ReadonlySet<string>>(() => new Set());
  const [focused, setFocused] = useState<string>(); // the card the keyboard was on when this board came
  const lessMotion = useSyncExternalStore(watchMotion, () => window.matchMedia(LESS_MOTION).matches, () => true);

  const route = useRef<HTMLDivElement>(null);
  const shown = useRef<Board | null>(null);
  // Where the cards were just before a board in which something moved, and the card the keyboard was on
  const before = useRef<{ places: Map<string, DOMRect>; focus: string | undefined } | null>(null);
  const glides = useRef<Animation[]>([]);

  useEffect(() => startWatch({
    load: () => apiFetch('/api/workflow', { signal: AbortSignal.timeout(LOAD_MS) }),
    createSource: () => new EventSource('/api/proxy/api/events/stream', { withCredentials: true }),
    onBoard: next => {
      const fresh = moves(shown.current, next);
      shown.current = next;
      const focus = document.activeElement?.closest<HTMLElement>('[data-job]')?.dataset.job;
      setFocused(focus);
      if (fresh.length) {
        before.current = {
          places: new Map(cards(route.current).map(card => [card.dataset.job!, card.getBoundingClientRect()])),
          focus,
        };
        setMoved(fresh);
        setMovedAt(new Date().toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }));
      }
      setBoard(next);
      setLoadedAt(Date.now());
      setFailed(false);
    },
    onStatus: setStatus,
    onError: e => {
      console.error(e);
      setFailed(true);
    },
    isHidden: () => document.hidden,
    onVisibility: changed => {
      document.addEventListener('visibilitychange', changed);
      return () => document.removeEventListener('visibilitychange', changed);
    },
  }), []);

  const still = lessMotion || board?.rest != null;

  // A job that reached another stage glides there from where it was
  useLayoutEffect(() => {
    if (still) glides.current.forEach(glide => glide.cancel());
    glides.current = glides.current.filter(glide => glide.playState === 'running');
    const was = before.current;
    before.current = null;
    if (!was) return;
    for (const card of cards(route.current)) {
      const id = card.dataset.job!;
      if (id === was.focus && !card.contains(document.activeElement)) card.querySelector('a')?.focus({ preventScroll: true });
      const from = was.places.get(id);
      if (still || !from) continue;
      const to = card.getBoundingClientRect();
      if (from.left === to.left && from.top === to.top) continue;
      const travels = moved.some(move => move.id === id);
      glides.current.push(card.animate(
        [{ transform: `translate(${from.left - to.left}px, ${from.top - to.top}px)`, zIndex: travels ? 1 : 0 }, { transform: 'none', zIndex: travels ? 1 : 0 }],
        { duration: travels ? GLIDE_MS : GLIDE_MS / 2, easing: 'cubic-bezier(.2, .7, .2, 1)' },
      ));
    }
  }, [board, moved, still]);

  const pill = STATUS[status];
  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', gap: '12px', marginBottom: '6px' }}>
        <h1 style={{ fontSize: '22px', fontWeight: '700', margin: 0 }}>Workflow</h1>
        <span style={{ fontSize: '11px', padding: '3px 8px', borderRadius: '20px', border: `1px solid ${pill.color}40`, color: pill.color, background: `${pill.color}15`, fontWeight: '500' }}>{pill.text}</span>
      </div>
      {failed && (
        <p role="alert" style={{ fontSize: '13px', color: 'var(--danger)', margin: '0 0 10px' }}>
          {board ? 'Could not look again. This is what it showed last, and it keeps trying.' : 'Could not load the jobs. It keeps trying.'}
        </p>
      )}
      {!board ? (!failed && <p style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>Loading...</p>) : (
        <>
          <p style={{ fontSize: '15px', lineHeight: 1.5, margin: '0 0 6px', maxWidth: '75ch' }}>{headline(board)}</p>
          {others(board) && (
            <p style={{ fontSize: '13px', margin: '0 0 6px', color: 'var(--text-secondary)' }}>
              {`${others(board)}: `}
              <Link href="/dashboard/approvals" style={{ color: '#60A5FA' }}>open Approvals</Link>
            </p>
          )}
          {board.paused && <p style={{ fontSize: '13px', margin: '0 0 6px', color: 'var(--warning)' }}>APEX is paused: nothing new starts until you resume it.</p>}
          {board.rest && <p style={{ fontSize: '13px', margin: '0 0 6px', color: 'var(--text-secondary)' }}>{`This page looks once a minute and nothing moves on it: ${board.rest}.`}</p>}
          <p role="status" style={{ fontSize: '13px', minHeight: '20px', margin: '0 0 20px', color: 'var(--text-secondary)' }}>
            {moved.length > 0 && `At ${movedAt}: ${moved.slice(0, 3).map(move => moveWords(move, board.stages)).join(' ')}${moved.length > 3 ? ` And ${moved.length - 3} more.` : ''}`}
          </p>

          <div ref={route} className={styles.route}>
            <ol className={styles.stages}>
              {board.stages.map((stage, i) => {
                const jobs = board.jobs.filter(job => job.stage === stage.id);
                const list = all.has(stage.id) ? jobs : visible(jobs, focused);
                return (
                  <li key={stage.id} className={styles.stage} data-gate={stage.id === 'approval'}
                    data-moving={jobs.some(job => job.state === 'moving')} data-waits={jobs.some(job => job.state === 'approval')}>
                    {i < board.stages.length - 1 && <span aria-hidden className={styles.line}><span data-run={!still} /></span>}
                    <span aria-hidden className={styles.stop} />
                    <h2 className={styles.name}>{stage.name} <span className={styles.count}>{jobs.length || 'empty'}</span></h2>
                    <p className={styles.about}>{stage.about}</p>
                    {jobs.length > 0 && (
                      <ul className={styles.jobs}>
                        {list.map(job => <JobCard key={job.id} job={job} loadedAt={loadedAt} />)}
                      </ul>
                    )}
                    {list.length < jobs.length && (
                      <button className={styles.all} onClick={() => setAll(was => new Set(was).add(stage.id))}>{`Show ${jobs.length - list.length} more`}</button>
                    )}
                  </li>
                );
              })}
            </ol>
          </div>

          <p style={{ fontSize: '12px', color: 'var(--text-secondary)', lineHeight: 1.6, maxWidth: '85ch', margin: '24px 0 0' }}>
            {`Merged and failed jobs stay here for ${board.days} days. `}
            {board.cut && 'There are too many to show now: the oldest are left out. '}
            {board.backlog > 0 && `${board.backlog === 1 ? '1 idea is' : `${board.backlog} ideas are`} in the backlog, on the Ideas page. `}
            APEX knows whether GitHub’s checks passed, but not what Grok, CodeRabbit or Greptile said: that is on the pull request.
          </p>
        </>
      )}
    </div>
  );
}

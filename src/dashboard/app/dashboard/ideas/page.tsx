'use client';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import {
  type Idea,
  type IdeaIntake,
  type SortMode,
  TITLE_MAX,
  ago,
  charCount,
  countIdeas,
  excerpt,
  filterIdeas,
  ideaFormError,
  ideaPayload,
  intakeState,
  saveError,
  sortIdeas,
  statusOptions,
} from '@/lib/ideas';
import { type IdeaGate, byIdea, gateColor, waitingForYou, withStatuses } from '@/lib/idea-gates';
import GateSection from './gate-section';
import { type IdeaScore, scoreOrder } from '@/lib/idea-score';
import RepoSection from './repo-section';
import ScoreSection from './score-section';
import SpecSection from './spec-section';

const STATUS_COLORS: Record<string, string> = {
  new: '#8B5CF6',
  backlog: '#6B7280',
  promoted: '#10B981',
  rejected: '#6B7280',
  spec_ready: '#F59E0B',
  spec_approved: '#10B981',
};

function Chip({ label, active, onClick }: { label: string; active: boolean; onClick: () => void }) {
  return (
    <button onClick={onClick} style={{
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

// How often the page looks again where the ideas stand
const GATES_MS = 10_000;

const inputStyle = {
  width: '100%', boxSizing: 'border-box', padding: '8px 12px', borderRadius: '7px',
  border: '1px solid var(--border-bright)', background: 'var(--bg-base)',
  color: 'var(--text-primary)', fontSize: '13px', fontFamily: 'inherit',
} as const;

const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

function Intake({ id, status, intake }: { id: string; status: string; intake: IdeaIntake }) {
  return (
    <div style={{ borderTop: '1px solid var(--border)', paddingTop: '10px', marginBottom: '10px' }}>
      {intake.fields.filter(f => f.value).map(f => (
        <div key={f.name} style={{ fontSize: '12px', marginBottom: '8px' }}>
          <div style={{ color: 'var(--text-muted)', marginBottom: '2px' }}>
            {f.label}
            {f.source === 'guess' && <span style={{ color: '#F59E0B', fontFamily: 'var(--mono)' }}> · the model’s guess</span>}
          </div>
          <div style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', color: f.source === 'guess' ? 'var(--text-secondary)' : 'var(--text-primary)', fontStyle: f.source === 'guess' ? 'italic' : 'normal' }}>{f.value}</div>
        </div>
      ))}
      <div style={{ fontSize: '11px', color: 'var(--text-muted)', overflowWrap: 'anywhere' }}>{intakeState({ id, status, intake })}</div>
    </div>
  );
}

export default function IdeasPage() {
  const [ideas, setIdeas] = useState<Idea[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState('all');
  const [sort, setSort] = useState<SortMode>('newest');
  const [search, setSearch] = useState('');
  const [open, setOpen] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  // An open idea's score and spec load by themselves; this tells them that Refresh was pressed
  const [refreshes, setRefreshes] = useState(0);
  // Where each idea stands, by its id. Without it the page still shows the ideas
  const [gates, setGates] = useState<Record<string, IdeaGate> | null>(null);
  const [gatesFailed, setGatesFailed] = useState(false);

  // Counts loads, so only the newest one's answer reaches the page when two overlap
  const latestLoad = useRef(0);
  // Scores that open ideas showed since the newest load began: its answer may be older than those
  const newerScores = useRef(new Map<string, Pick<Idea, 'score_total' | 'recommendation'>>());

  // State is set only in the promise's callbacks, after the answer arrives
  const load = useCallback((): Promise<void> => {
    const ticket = ++latestLoad.current;
    const newer: typeof newerScores.current = new Map();
    newerScores.current = newer;
    return apiFetch('/api/ideas')
      .then((data: Idea[]) => {
        if (ticket !== latestLoad.current) return;
        setIdeas(data.map(i => ({ ...i, ...newer.get(i.id) })));
        setError(null);
      })
      .catch(e => {
        console.error(e);
        if (ticket === latestLoad.current) setError('Could not load ideas.');
      })
      .finally(() => {
        if (ticket === latestLoad.current) setLoading(false);
      });
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  // Again whenever an idea's status changes here, and now and then for what APEX does by itself
  const statuses = ideas.map(i => `${i.id} ${i.status}`).join();
  useEffect(() => {
    let newest = 0; // only the last look's answer counts: an older one can come in after it
    const look = () => {
      const ticket = ++newest;
      return apiFetch('/api/idea-gates').then(
        (data: IdeaGate[]) => {
          if (ticket !== newest) return;
          const now = byIdea(data);
          setGates(now);
          setIdeas(prev => withStatuses(prev, now));
          setGatesFailed(false);
        },
        (e: unknown) => {
          console.error(e);
          if (ticket === newest) setGatesFailed(true);
        },
      );
    };
    look();
    const timer = setInterval(look, GATES_MS);
    return () => { newest = -1; clearInterval(timer); };
  }, [statuses, refreshes]);

  const again = useCallback(() => { setRefreshes(n => n + 1); load(); }, [load]);

  const [order] = useState(scoreOrder);

  // An open idea loads its whole score: the list then shows the same
  const showScore = useCallback((id: string, score: IdeaScore) => {
    const shown = { score_total: score.total, recommendation: score.recommendation };
    newerScores.current.set(id, shown);
    setIdeas(prev => prev.map(i => i.id === id ? { ...i, ...shown } : i));
  }, []);

  // An open idea loads its spec, which changes its status: the list then shows the same
  const showStatus = useCallback((id: string, status: string) => {
    setIdeas(prev => prev.map(i => i.id === id && i.status !== status ? { ...i, status } : i));
  }, []);

  const save = async () => {
    const form = { title, description };
    const problem = ideaFormError(form);
    if (problem) {
      setFormError(problem);
      return;
    }
    setSaving(true);
    setFormError(null);
    try {
      const idea: Idea = await apiFetch('/api/ideas', { method: 'POST', body: JSON.stringify(ideaPayload(form)) });
      setTitle('');
      setDescription('');
      setAdding(false);
      // Show the new idea even if the reload fails, and clear the filters so it isn't hidden
      setIdeas(prev => [idea, ...prev.filter(i => i.id !== idea.id)]);
      setStatus('all');
      setSearch('');
      setOpen(idea.id);
      await load();
    } catch (e) {
      console.error(e);
      setFormError(saveError(e instanceof ApiError ? e.status : null));
    } finally {
      setSaving(false);
    }
  };

  // The open idea stays, also when a step in it gives it another status than the one picked below
  const matching = filterIdeas(ideas, { status, search });
  const shown = sortIdeas(ideas.filter(i => i.id === open || matching.includes(i)), sort);
  const counts = countIdeas(ideas);
  const titleLength = charCount(title.trim());

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Ideas</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            Every idea logged from Telegram or here, newest first or by score
          </p>
        </div>
        <button onClick={again} style={smallButton}>Refresh</button>
        <button
          onClick={() => { setAdding(a => !a); setFormError(null); }}
          // The form stays open while a save runs, so its result (or error) is never lost
          disabled={saving}
          style={{ ...smallButton, borderColor: 'var(--accent)', color: adding ? 'var(--text-secondary)' : 'var(--accent)', opacity: saving ? 0.6 : 1 }}
        >{adding ? 'Close' : 'New idea'}</button>
      </div>

      <div style={{ display: 'flex', gap: '12px', marginBottom: '20px', flexWrap: 'wrap' }}>
        <Stat label="Wait for you" value={gates ? waitingForYou(gates) : '–'} color="#F59E0B" />
        <Stat label="New" value={counts.new} color={STATUS_COLORS.new} />
        <Stat label="Scored" value={counts.scored} color="#10B981" />
        <Stat label="Total" value={counts.total} color="var(--text-muted)" />
      </div>

      {error && (
        <div role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {error}
        </div>
      )}

      {gatesFailed && (
        <div role="alert" style={{ marginBottom: '16px', fontSize: '12px', color: '#EF4444' }}>
          Could not load where the ideas stand{gates ? ': what you see is from the last load' : ''}. The page keeps trying.
        </div>
      )}

      {adding && (
        <form
          onSubmit={e => { e.preventDefault(); save(); }}
          style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '16px', marginBottom: '20px', display: 'flex', flexDirection: 'column', gap: '10px' }}
        >
          <div>
            <input
              value={title}
              onChange={e => setTitle(e.target.value)}
              placeholder="Title"
              aria-label="Idea title"
              readOnly={saving}
              style={inputStyle}
            />
            <div style={{ fontSize: '11px', fontFamily: 'var(--mono)', marginTop: '4px', color: titleLength > TITLE_MAX ? '#EF4444' : 'var(--text-muted)' }}>
              {titleLength}/{TITLE_MAX}
            </div>
          </div>
          <textarea
            value={description}
            onChange={e => setDescription(e.target.value)}
            placeholder="What is it, who is it for, why now?"
            aria-label="Idea description"
            readOnly={saving}
            rows={4}
            style={{ ...inputStyle, resize: 'vertical' }}
          />
          {formError && <div role="alert" style={{ color: '#EF4444', fontSize: '12px' }}>{formError}</div>}
          <div>
            <button type="submit" disabled={saving} style={{
              padding: '8px 16px', borderRadius: '7px', border: 'none', background: 'var(--accent)',
              color: '#fff', fontSize: '13px', fontWeight: '600', cursor: saving ? 'default' : 'pointer', opacity: saving ? 0.6 : 1,
            }}>{saving ? 'Saving...' : 'Save idea'}</button>
          </div>
        </form>
      )}

      <div style={{ display: 'flex', gap: '8px', marginBottom: '10px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="all" active={status === 'all'} onClick={() => { setStatus('all'); setOpen(null); }} />
        {statusOptions(ideas, status).map(s => <Chip key={s} label={s} active={status === s} onClick={() => { setStatus(s); setOpen(null); }} />)}
      </div>
      <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="newest" active={sort === 'newest'} onClick={() => setSort('newest')} />
        <Chip label="highest score" active={sort === 'score'} onClick={() => setSort('score')} />
        <input
          value={search}
          onChange={e => { setSearch(e.target.value); setOpen(null); }}
          placeholder="Search ideas"
          aria-label="Search ideas"
          style={{ ...inputStyle, width: '220px', padding: '6px 12px', fontSize: '12px', borderRadius: '20px' }}
        />
      </div>

      {shown.length === 0 ? (
        <div style={{ color: 'var(--text-muted)', fontSize: '13px', padding: '24px 0' }}>
          {ideas.length === 0 ? 'No ideas yet. Log one here or with /idea in Telegram.' : 'No ideas match.'}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
          {shown.map(idea => {
            const isOpen = open === idea.id;
            const color = STATUS_COLORS[idea.status] || '#3B82F6';
            const gate = gates?.[idea.id];
            return (
              <div key={idea.id} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px' }}>
                <button
                  onClick={() => setOpen(isOpen ? null : idea.id)}
                  aria-expanded={isOpen}
                  // Plain styles rather than all: 'unset', so the browser's keyboard focus ring stays
                  style={{ background: 'none', border: 'none', padding: 0, margin: 0, color: 'inherit', font: 'inherit', textAlign: 'left', cursor: 'pointer', display: 'flex', gap: '12px', alignItems: 'flex-start', width: '100%' }}
                >
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div style={{ fontSize: '14px', fontWeight: '600', marginBottom: '4px', overflowWrap: 'anywhere' }}>{idea.title}</div>
                    {!isOpen && (
                      <div style={{ fontSize: '12px', color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>{excerpt(idea.raw_description)}</div>
                    )}
                    {!isOpen && gate && (
                      <div style={{ fontSize: '12px', color: gateColor(gate), overflowWrap: 'anywhere', marginTop: '4px' }}>{gate.now}</div>
                    )}
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexShrink: 0 }}>
                    {idea.score_total !== null && (
                      <span title="Score" style={{ fontFamily: 'var(--mono)', fontSize: '13px', fontWeight: '700' }}>{idea.score_total}</span>
                    )}
                    <span style={{ fontSize: '11px', padding: '2px 8px', borderRadius: '10px', background: `${color}22`, color, fontFamily: 'var(--mono)' }}>{idea.status}</span>
                  </div>
                </button>
                {isOpen && (
                  <div style={{ marginTop: '10px' }}>
                    <div style={{ fontSize: '13px', color: 'var(--text-secondary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', marginBottom: '10px' }}>{idea.raw_description}</div>
                    {gate && <GateSection gate={gate} onStep={again} />}
                    {idea.intake && <Intake id={idea.id} status={idea.status} intake={idea.intake} />}
                    <ScoreSection ideaId={idea.id} refresh={refreshes} order={order} onScore={showScore} />
                    <SpecSection ideaId={idea.id} status={idea.status} refresh={refreshes} onStatus={showStatus} />
                    <RepoSection ideaId={idea.id} status={idea.status} refresh={refreshes} onStatus={showStatus} />
                  </div>
                )}
                <div style={{ fontSize: '11px', color: 'var(--text-muted)', fontFamily: 'var(--mono)', marginTop: '8px' }}>
                  from {idea.source} · {ago(idea.created_at)}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

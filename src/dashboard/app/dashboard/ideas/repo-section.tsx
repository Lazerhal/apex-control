'use client';
import { type CSSProperties, useEffect, useState } from 'react';
import Link from 'next/link';
import { ApiError, apiFetch } from '@/lib/api';
import {
  type IdeaRepo,
  type RepoForm,
  type RepoPreview,
  askFor,
  chosen,
  formOf,
  repoError,
  repoFiledNote,
  repoHeadline,
  repoFailedNote,
  repoRequestNote,
  sameForm,
} from '@/lib/idea-repo';

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };

const link: CSSProperties = {
  background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--accent)', fontSize: '12px',
};

const field: CSSProperties = {
  boxSizing: 'border-box', width: '100%', padding: '6px 10px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-base)', color: 'var(--text-primary)', fontSize: '12px', fontFamily: 'inherit',
};

const body: CSSProperties = {
  fontSize: '12px', color: 'var(--text-secondary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere',
  marginTop: '8px', padding: '10px 12px', borderRadius: '7px', background: 'var(--bg-base)',
};

// How often a request that isn't done is looked at again
const WAITING_MS = 15_000;

// The repo and project of one idea's approved spec: see exactly what would be made, ask for it, and later
// ask to put it on GitHub. status: the idea's own, so that approving the spec above shows here at once.
// onStatus: called when the idea became a project
export default function RepoSection({ ideaId, status, refresh, onStatus }: {
  ideaId: string; status: string; refresh: number; onStatus: (id: string, status: string) => void;
}) {
  const [repo, setRepo] = useState<IdeaRepo | null>(null);
  const [failed, setFailed] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // What would be made and what he chose since, together: a new spec never gets the old one's name or key
  const [shown, setShown] = useState<{ preview: RepoPreview; form: RepoForm } | null>(null);
  const [looks, setLooks] = useState(0);

  useEffect(() => {
    let newest = true;
    apiFetch(`/api/ideas/${ideaId}/repo`).then(
      (loaded: IdeaRepo) => {
        if (!newest) return;
        setRepo(loaded);
        setFailed(false);
        if (loaded.request) setNotice(null); // the request's own line says it from here on
        if (loaded.state !== 'ready') setShown(null);
        if (loaded.state === 'made') onStatus(ideaId, 'promoted');
      },
      (e: unknown) => {
        console.error(e);
        if (newest) setFailed(true);
      },
    );
    return () => { newest = false; };
  }, [ideaId, status, refresh, looks, onStatus]);

  const waiting = !!repo?.request;
  useEffect(() => {
    if (!waiting) return;
    const timer = setInterval(() => setLooks(n => n + 1), WAITING_MS);
    return () => clearInterval(timer);
  }, [waiting]);

  const run = async (step: () => Promise<void>) => {
    setBusy(true);
    setProblem(null);
    setNotice(null);
    try {
      await step();
    } catch (e) {
      console.error(e);
      setProblem(repoError(e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
      if (e instanceof ApiError && e.status === 409) setLooks(n => n + 1);
    } finally {
      setBusy(false);
    }
  };

  const post = (path: string, data: object) =>
    apiFetch(`/api/ideas/${ideaId}/repo${path}`, { method: 'POST', body: JSON.stringify(data) });

  const look = () => run(async () => {
    const preview: RepoPreview = await post('/preview', shown ? chosen(shown.preview, shown.form) : {});
    setShown({ preview, form: formOf(preview) });
  });

  const ask = (path: string, data: object) => run(async () => {
    setNotice(repoFiledNote(await post(path, data)));
    setShown(null);
    setLooks(n => n + 1);
  });

  if (!repo) return failed ? <div style={{ ...muted, marginBottom: '6px' }}>Could not load the repo.</div> : null;
  if (repo.state === 'no_spec' && !repo.request) return null;
  const request = repoRequestNote(repo);
  const lost = repoFailedNote(repo);
  const { preview, form } = shown ?? { preview: null, form: null };
  const changed = !!(preview && form && !sameForm(form, formOf(preview)));
  const change = (one: Partial<RepoForm>) => setShown(now => now && { ...now, form: { ...now.form, ...one } });
  const input = (name: 'name' | 'key' | 'folder', label: string) => form && (
    <label style={{ ...muted, flex: name === 'key' ? '0 1 90px' : '1 1 180px' }}>
      {label}
      <input value={form[name]} onChange={e => change({ [name]: e.target.value })} readOnly={busy} style={field} />
    </label>
  );
  return (
    <div style={{ borderTop: '1px solid var(--border)', paddingTop: '10px', marginBottom: '6px' }}>
      <div style={{ display: 'flex', gap: '12px', alignItems: 'baseline', flexWrap: 'wrap' }}>
        <span style={{ fontSize: '12px', fontWeight: '600' }}>Repo and project</span>
        <span style={{ fontSize: '12px', color: repo.state === 'made' ? '#10B981' : 'var(--text-secondary)', overflowWrap: 'anywhere' }}>{repoHeadline(repo)}</span>
        <span style={{ flex: 1 }} />
        {repo.state === 'ready' && !repo.request?.approved && !preview && (
          <button onClick={look} disabled={busy} style={link}>Show what would be made</button>
        )}
        {repo.project?.github_repo && <a href={repo.project.github_repo} target="_blank" rel="noreferrer" style={link}>On GitHub</a>}
        {repo.project && !repo.project.github_repo && !request && (
          <button onClick={() => ask('/github', {})} disabled={busy} style={link}>Put it on GitHub, private</button>
        )}
      </div>
      {request && (
        <details style={{ ...muted, marginTop: '4px' }}>
          <summary style={{ cursor: 'pointer' }}>
            {request} {!repo.request?.approved && <Link href="/dashboard/approvals" style={{ color: 'var(--accent)' }}>Open Approvals</Link>}
          </summary>
          <div style={body}>{repo.request?.description}</div>
        </details>
      )}
      {lost && !notice && <div style={{ fontSize: '12px', color: '#F59E0B', marginTop: '4px', overflowWrap: 'anywhere' }}>{lost} <Link href="/dashboard/approvals" style={{ color: 'var(--accent)' }}>Open Approvals</Link></div>}
      {notice && !request && <div role="status" style={{ ...muted, marginTop: '4px' }}>{notice}</div>}
      {failed && <div role="alert" style={{ fontSize: '12px', color: '#EF4444', marginTop: '4px' }}>Could not refresh this: it is from the last load.</div>}
      {problem && <div role="alert" style={{ fontSize: '12px', color: '#EF4444', marginTop: '4px', overflowWrap: 'anywhere' }}>{problem}</div>}

      {preview && form && (
        <form onSubmit={e => { e.preventDefault(); if (changed) look(); else ask('', askFor(preview)); }} style={{ marginTop: '8px' }}>
          <div style={{ display: 'flex', gap: '10px', flexWrap: 'wrap' }}>
            {input('name', 'Name')}
            {input('key', 'Project key')}
            {input('folder', 'Folder')}
            <label style={{ ...muted, flex: '1 1 160px' }}>
              Type
              <select value={form.type} onChange={e => change({ type: e.target.value })} disabled={busy} style={field}>
                {preview.types.map(t => <option key={t.type} value={t.type} title={t.about}>{t.type}</option>)}
              </select>
            </label>
          </div>
          {!changed && <div style={body}>{preview.description}</div>}
          {!changed && preview.files.map(file => (
            <details key={file.path} style={{ ...muted, marginTop: '4px' }}>
              <summary style={{ cursor: 'pointer', overflowWrap: 'anywhere' }}>{file.path}</summary>
              <div style={{ ...body, fontFamily: 'var(--mono)' }}>{file.text}</div>
            </details>
          ))}
          <div style={{ display: 'flex', gap: '12px', marginTop: '8px', flexWrap: 'wrap' }}>
            <button type="submit" disabled={busy} style={{ ...link, fontWeight: '600' }}>{changed ? 'Show it with these changes' : 'Ask for exactly this'}</button>
            <button type="button" onClick={() => { setShown(null); setProblem(null); }} disabled={busy} style={{ ...link, color: 'var(--text-muted)' }}>Close</button>
            <span style={muted}>Nothing is made before you approve and confirm it.</span>
          </div>
        </form>
      )}
    </div>
  );
}

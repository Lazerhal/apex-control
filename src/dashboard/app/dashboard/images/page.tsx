'use client';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, api, apiFetch } from '@/lib/api';
import { ago } from '@/lib/findings';
import {
  MAX_LIMIT,
  MOST_AT_ONCE,
  PAGE,
  SHAPES,
  type ImageForm,
  type ImageItem,
  type ImageList,
  emptyForm,
  fileName,
  filePath,
  formError,
  formOf,
  imageError,
  imagesQuery,
  isPending,
  megabytes,
  payload,
  projectLabel,
  queueLine,
  shows,
  withAsked,
  withoutDeleted,
} from '@/lib/images';

const POLL_MS = 4_000; // while an image waits or is being made

const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
} as const;

const field = {
  padding: '8px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', fontFamily: 'inherit',
  maxWidth: '100%', // a long project name is cut on a phone, not the page made wider
} as const;

function Notice({ tone, children }: { tone: 'error' | 'info'; children: ReactNode }) {
  const color = tone === 'error' ? '#EF4444' : '#3B82F6';
  return (
    <div role={tone === 'error' ? 'alert' : 'status'} style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: `1px solid ${color}60`, background: `${color}15`, color, fontSize: '13px', overflowWrap: 'anywhere' }}>
      {children}
    </div>
  );
}

// The image's bytes. An <img> can't send the sign-in, so they are fetched and shown from memory
async function fetchImage(id: string, small: boolean): Promise<{ blob: Blob; name: string }> {
  const token = localStorage.getItem('apex_token');
  const res = await fetch(`/api/proxy${filePath(id, small)}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {}, credentials: 'include',
  });
  if (!res.ok) throw new ApiError(res.status);
  return { blob: await res.blob(), name: fileName(res.headers.get('content-disposition'), id) };
}

// eslint can't know that these come from memory: next/image has nothing to add to them
function Shown({ image, small }: { image: ImageItem; small: boolean }) {
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const { id } = image;
  useEffect(() => {
    let made: string | null = null;
    let gone = false;
    fetchImage(id, small).then(({ blob }) => {
      if (gone) return;
      made = URL.createObjectURL(blob);
      setUrl(made);
    }).catch(e => {
      console.error(e);
      if (!gone) setFailed(true);
    });
    return () => { gone = true; if (made) URL.revokeObjectURL(made); };
  }, [id, small]);
  if (failed) return <span style={{ fontSize: '12px', color: '#EF4444' }}>Could not load this image.</span>;
  if (!url) return <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>Loading...</span>;
  // eslint-disable-next-line @next/next/no-img-element
  return <img src={url} alt={image.prompt} style={{ display: 'block', width: '100%', height: '100%', objectFit: 'contain' }} />;
}

function Card({ image, onOpen, onAgain, onDeleted, onError }: {
  image: ImageItem;
  onOpen: () => void;
  onAgain: () => void;
  onDeleted: () => void;
  onError: (message: string) => void;
}) {
  const [sure, setSure] = useState(false);
  const [busy, setBusy] = useState(false);
  const made = image.status === 'made';

  const download = async () => {
    setBusy(true);
    try {
      const { blob, name } = await fetchImage(image.id, false);
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = name;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 10_000);
    } catch (e) {
      console.error(e);
      onError('Could not download the image. Try again.');
    }
    setBusy(false);
  };

  const remove = async () => {
    setBusy(true);
    try {
      await apiFetch(`/api/images/${image.id}`, { method: 'DELETE' });
      onDeleted();
    } catch (e) {
      console.error(e);
      if (e instanceof ApiError && e.status === 404) onDeleted();
      else onError('Could not delete the image. Try again.');
      setBusy(false);
      setSure(false);
    }
  };

  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', overflow: 'hidden', display: 'flex', flexDirection: 'column' }}>
      <div style={{ aspectRatio: '1', minHeight: 0, background: 'var(--bg-base)', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: made ? 0 : '16px', textAlign: 'center' }}>
        {made ? (
          <button onClick={onOpen} aria-label="Show it larger" style={{ border: 'none', padding: 0, background: 'none', width: '100%', height: '100%', cursor: 'zoom-in' }}>
            <Shown image={image} small />
          </button>
        ) : image.status === 'failed' ? (
          <span style={{ fontSize: '12px', color: '#EF4444', overflowWrap: 'anywhere' }}>Not made. {image.error}</span>
        ) : (
          <span style={{ fontSize: '13px', color: 'var(--text-muted)' }}>{image.status === 'making' ? 'Making it...' : 'In the queue'}</span>
        )}
      </div>
      <div style={{ padding: '10px 12px', display: 'flex', flexDirection: 'column', gap: '8px', flex: 1 }}>
        <div title={image.prompt} style={{ fontSize: '12px', color: 'var(--text-secondary)', overflowWrap: 'anywhere', overflow: 'hidden', display: '-webkit-box', WebkitLineClamp: 3, WebkitBoxOrient: 'vertical' }}>{image.prompt}</div>
        <div style={{ display: 'flex', gap: '10px', fontSize: '11px', color: 'var(--text-muted)', flexWrap: 'wrap' }}>
          <span style={{ fontFamily: 'var(--mono)', color: image.project ? 'var(--accent)' : undefined }} title={image.project?.name}>{projectLabel(image.project)}</span>
          <span>{image.width} × {image.height}</span>
          <span>{ago(image.created_at)}</span>
        </div>
        <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap', marginTop: 'auto' }}>
          {sure ? (
            <>
              <button style={{ ...smallButton, color: '#EF4444', borderColor: '#EF4444' }} disabled={busy} onClick={remove}>{isPending(image) ? 'Yes, drop it' : 'Yes, delete it'}</button>
              <button style={smallButton} disabled={busy} onClick={() => setSure(false)}>Keep</button>
            </>
          ) : (
            <>
              {made && <button style={smallButton} disabled={busy} onClick={download}>Download</button>}
              <button style={smallButton} onClick={onAgain}>Use again</button>
              <button style={smallButton} onClick={() => setSure(true)}>{isPending(image) ? 'Cancel' : 'Delete'}</button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

function Large({ image, onClose }: { image: ImageItem; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  // The browser's own: it keeps the keyboard inside, closes on Escape and gives the focus back
  useEffect(() => { dialog.current?.showModal(); }, []);
  return (
    <dialog ref={dialog} aria-label="The image, larger" onClose={onClose} onClick={() => dialog.current?.close()} style={{ border: 'none', margin: 0, width: '100vw', height: '100dvh', maxWidth: 'none', maxHeight: 'none', background: 'rgba(0,0,0,0.85)', padding: '20px', display: 'flex', flexDirection: 'column', alignItems: 'center', gap: '12px' }}>
      <div style={{ flex: 1, minHeight: 0, width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
        <Shown image={image} small={false} />
      </div>
      <div style={{ fontSize: '12px', color: '#D1D5DB', maxWidth: '900px', maxHeight: '20vh', overflowY: 'auto', overflowWrap: 'anywhere' }}>{image.prompt}</div>
      <button autoFocus onClick={() => dialog.current?.close()} style={{ ...smallButton, color: '#fff' }}>Close</button>
    </dialog>
  );
}

export default function ImagesPage() {
  // With the filter it was read for: another project's images are never shown under this one's name
  const [loaded, setLoaded] = useState<{ list: ImageList; filter: string } | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [limit, setLimit] = useState(PAGE);
  const [project, setProject] = useState('all');
  const [projects, setProjects] = useState<{ key: string; name: string }[]>([]);
  const [form, setForm] = useState<ImageForm>(emptyForm);
  const [asking, setAsking] = useState(false);
  // What was asked for, until a list that shows it is read
  const [accepted, setAccepted] = useState<{ count: number; project: string } | null>(null);
  const [large, setLarge] = useState<ImageItem | null>(null);
  const promptBox = useRef<HTMLTextAreaElement>(null);
  const closeLarge = useCallback(() => setLarge(null), []);

  useEffect(() => {
    api.getProjects().then((all: { key: string | null; name: string }[]) =>
      setProjects(all.filter(p => p.key).map(p => ({ key: p.key as string, name: p.name }))
        .sort((a, b) => a.key.localeCompare(b.key)))).catch(console.error);
  }, []);

  // Only the newest load's answer is used, so a slow older one never overwrites it
  const latestLoad = useRef(0);
  const load = useCallback(async () => {
    const id = ++latestLoad.current;
    try {
      const data: ImageList = await apiFetch(`/api/images${imagesQuery({ project, limit })}`);
      if (id !== latestLoad.current) return;
      setLoaded({ list: data, filter: project });
      setLoadError(null);
      setAccepted(was => (was && shows(project, was.project) ? null : was));
    } catch (e) {
      if (id !== latestLoad.current) return;
      console.error(e);
      setLoadError('Could not load the images.');
    }
  }, [project, limit]);

  // eslint-disable-next-line react-hooks/set-state-in-effect
  useEffect(() => { load(); }, [load]);

  // What finishes later, such as asking for an image, reads the list as it is filtered by then
  const newestLoad = useRef(load);
  useEffect(() => { newestLoad.current = load; }, [load]);
  const refresh = useCallback(() => newestLoad.current(), []);

  const list = loaded?.list ?? null;
  const pending = !!list?.on && list.waiting > 0;
  useEffect(() => {
    if (!pending) return;
    const timer = setInterval(load, POLL_MS);
    return () => clearInterval(timer);
  }, [pending, load]);

  const wrong = formError(form);
  const ask = async () => {
    if (wrong) return;
    setAsking(true);
    setError(null);
    try {
      const asked: ImageItem[] = await apiFetch('/api/images', { method: 'POST', body: JSON.stringify(payload(form)) });
      setLoaded(was => was && { ...was, list: withAsked(was.list, asked, was.filter) });
      setAccepted({ count: asked.length, project: form.project });
      // A filter that would hide them is taken off
      setProject(filter => (shows(filter, form.project) ? filter : 'all'));
      await refresh();
    } catch (e) {
      console.error(e);
      setError(e instanceof ApiError ? imageError('ask for it', e.status, e.detail) : imageError('ask for it', null, null));
      await refresh();
    }
    setAsking(false);
  };

  const deleted = (id: string) => {
    setLoaded(was => was && { ...was, list: withoutDeleted(was.list, id) });
    refresh();
  };

  const again = (image: ImageItem) => {
    setForm(formOf(image));
    promptBox.current?.focus();
    promptBox.current?.scrollIntoView({ block: 'center' });
  };

  if (!list && !loadError) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;
  const queue = list && queueLine(list);

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Images</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            For your sites and posts, made on this PC&apos;s own graphics card. Nothing is posted anywhere.
          </p>
        </div>
        <button onClick={load} style={smallButton}>Refresh</button>
      </div>

      {list && !list.on && (
        <Notice tone="info">Making images is off. How to set it up is in the README, Image generation.</Notice>
      )}

      <fieldset disabled={asking || !list?.on} style={{ border: '1px solid var(--border)', background: 'var(--bg-surface)', borderRadius: '10px', padding: '14px 16px', margin: '0 0 20px', minWidth: 0, opacity: list?.on ? 1 : 0.6 }}>
        <textarea
          ref={promptBox}
          value={form.prompt}
          onChange={e => setForm(f => ({ ...f, prompt: e.target.value }))}
          placeholder="What should be in the image? Say what it shows, where, the light and the style"
          aria-label="What should be in the image"
          rows={3}
          style={{ ...field, width: '100%', resize: 'vertical' }}
        />
        <div style={{ display: 'flex', gap: '12px', alignItems: 'center', marginTop: '10px', flexWrap: 'wrap' }}>
          <select value={form.project} onChange={e => setForm(f => ({ ...f, project: e.target.value }))} aria-label="Project" style={field}>
            <option value="">No project</option>
            {projects.map(p => <option key={p.key} value={p.key}>{p.key} · {p.name}</option>)}
          </select>
          <select value={form.shape} onChange={e => setForm(f => ({ ...f, shape: e.target.value }))} aria-label="Shape" style={field}>
            {SHAPES.map(s => <option key={s.key} value={s.key}>{s.label}</option>)}
          </select>
          <select value={form.count} onChange={e => setForm(f => ({ ...f, count: Number(e.target.value) }))} aria-label="How many" style={field}>
            {Array.from({ length: MOST_AT_ONCE }, (_, n) => n + 1).map(n => <option key={n} value={n}>{n === 1 ? '1 image' : `${n} images`}</option>)}
          </select>
          <button
            onClick={ask}
            disabled={!!wrong}
            title={wrong ?? undefined}
            style={{ ...smallButton, marginLeft: 'auto', background: 'var(--accent)', borderColor: 'var(--accent)', color: '#fff', opacity: wrong ? 0.5 : 1 }}
          >{asking ? 'Asking...' : 'Make'}</button>
        </div>
        <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '10px 0 0', lineHeight: 1.5 }}>
          Check hands and words before you use one. It can look like a real product or place that isn&apos;t there, so don&apos;t show it as a photo of something you sell or reviewed.
        </p>
      </fieldset>

      {queue && loaded?.filter === project && <Notice tone="info">{queue}</Notice>}
      {[error, loadError].filter(Boolean).map(message => <Notice key={message} tone="error">{message}</Notice>)}

      {list && (
        <>
          <div style={{ display: 'flex', gap: '12px', marginBottom: '16px', alignItems: 'center', flexWrap: 'wrap' }}>
            <select value={project} onChange={e => { setProject(e.target.value); setLimit(PAGE); }} aria-label="Show the images of" style={field}>
              <option value="all">All projects</option>
              {projects.map(p => <option key={p.key} value={p.key}>{p.key}</option>)}
            </select>
            <span style={{ fontSize: '12px', color: 'var(--text-muted)', visibility: loaded?.filter === project ? undefined : 'hidden' }}>
              {list.total === 1 ? '1 image' : `${list.total} images`}{list.stored_bytes > 0 ? `, ${megabytes(list.stored_bytes)} on disk in all` : ''}
            </span>
          </div>
          {loaded?.filter !== project ? (
            accepted
              ? <div role="status" style={{ color: 'var(--text-secondary)', fontSize: '13px' }}>{accepted.count === 1 ? 'Your image is' : `Your ${accepted.count} images are`} in the queue. The list shows {accepted.count === 1 ? 'it' : 'them'} once it loads.</div>
              : !loadError && <div style={{ color: 'var(--text-muted)', fontSize: '13px' }}>Loading...</div>
          ) : list.images.length === 0 ? (
            <div style={{ padding: '32px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
              {project === 'all' ? 'No images yet.' : 'No images for this project.'}
            </div>
          ) : (
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(220px, 1fr))', gap: '12px' }}>
              {list.images.map(image => (
                <Card key={image.id} image={image} onOpen={() => setLarge(image)} onAgain={() => again(image)} onDeleted={() => deleted(image.id)} onError={setError} />
              ))}
            </div>
          )}
          {loaded?.filter === project && list.total > limit && limit < MAX_LIMIT && (
            <div style={{ textAlign: 'center', marginTop: '16px' }}>
              <button style={smallButton} onClick={() => setLimit(l => Math.min(l + PAGE, MAX_LIMIT))}>Show more</button>
            </div>
          )}
          {list.total > MAX_LIMIT && limit >= MAX_LIMIT && (
            <p style={{ fontSize: '12px', color: 'var(--text-muted)', textAlign: 'center' }}>Showing the newest {MAX_LIMIT}. Pick a project to see its older ones.</p>
          )}
        </>
      )}
      {large && <Large image={large} onClose={closeLarge} />}
    </div>
  );
}

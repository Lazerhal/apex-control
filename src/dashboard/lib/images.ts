// The Images page's data and the pure helpers it uses (tested in tests/images.test.mjs).
// Images are made on this PC's GPU, one at a time and only when it is free (src/images.py).

export type ImageProject = { id: string; apex_id: string; key: string | null; name: string };

// One image as GET /api/images returns it (ImageItem in src/api/image_schemas.py)
export type ImageItem = {
  id: string;
  created_at: string;
  project: ImageProject | null;
  prompt: string;
  shape: string;
  width: number;
  height: number;
  seed: number;
  status: string;
  error: string | null;
  made_at: string | null;
  seconds: number | null;
  model: string;
  requested_by: string;
};

export type ImageList = {
  on: boolean;
  waiting: number; // of every project, with the one being made
  why_waiting: string | null;
  total: number; // with the project filter
  stored_bytes: number;
  images: ImageItem[];
};

export type ImageForm = { prompt: string; project: string; shape: string; count: number };

// The same as in src/images.py (checked in the tests)
export const SHAPES: { key: string; label: string; width: number; height: number }[] = [
  { key: 'square', label: 'Square', width: 1024, height: 1024 },
  { key: 'landscape', label: 'Landscape (3:2)', width: 1216, height: 832 },
  { key: 'wide', label: 'Wide, for a banner (16:9)', width: 1344, height: 768 },
  { key: 'portrait', label: 'Portrait (2:3)', width: 832, height: 1216 },
];
export const MAX_PROMPT = 2000;
export const MOST_AT_ONCE = 4;

export const PAGE = 24;
export const MAX_LIMIT = 1000; // the API's largest page

export const emptyForm: ImageForm = { prompt: '', project: '', shape: 'square', count: 1 };

export function imagesQuery(params: { project: string; limit: number }): string {
  const q = new URLSearchParams({ limit: String(Math.min(Math.max(1, params.limit), MAX_LIMIT)) });
  if (params.project !== 'all') q.set('project', params.project);
  return `?${q.toString()}`;
}

export function filePath(id: string, small: boolean): string {
  return `/api/images/${encodeURIComponent(id)}/file${small ? '?small=true' : ''}`;
}

// What is wrong with the form, or null when it can be sent
export function formError(form: ImageForm): string | null {
  const prompt = form.prompt.trim();
  if (!prompt) return 'Say what should be in the image.';
  // Counted as the API counts them
  if (Array.from(prompt).length > MAX_PROMPT) return `Keep it to ${MAX_PROMPT} characters.`;
  return null;
}

export function payload(form: ImageForm) {
  return { prompt: form.prompt.trim(), project: form.project || null, shape: form.shape, count: form.count };
}

// The form filled in to make more like this one. Each new image has a seed of its own, so it differs
export function formOf(image: Pick<ImageItem, 'prompt' | 'project' | 'shape'>): ImageForm {
  return { prompt: image.prompt, project: image.project?.key ?? '', shape: image.shape, count: 1 };
}

// Whether a list filtered by this ("all" or a project's key) has the images of a project ('': of none)
export function shows(filter: string, project: string): boolean {
  return filter === 'all' || filter === project;
}

// The list with what the API just said was asked for, or was deleted: it holds whether or not the next
// load works. filter: what the list is filtered by, "all" or a project's key
export function withAsked(list: ImageList, asked: ImageItem[], filter: string): ImageList {
  const known = new Set(list.images.map(i => i.id));
  const fresh = asked.filter(i => !known.has(i.id)); // a load can have brought them before the answer
  const added = fresh.filter(i => shows(filter, i.project?.key ?? '')).reverse();
  // Of one that the filter hides, nothing says whether the count has it already: at least these wait
  const waiting = added.length === fresh.length ? list.waiting + fresh.length : Math.max(list.waiting, asked.length);
  return { ...list, waiting, total: list.total + added.length, images: [...added, ...list.images] };
}

export function withoutDeleted(list: ImageList, id: string): ImageList {
  const gone = list.images.find(i => i.id === id);
  if (!gone) return list;
  return {
    ...list, waiting: Math.max(0, list.waiting - (isPending(gone) ? 1 : 0)), total: Math.max(0, list.total - 1),
    images: list.images.filter(i => i.id !== id),
  };
}

export function isPending(image: Pick<ImageItem, 'status'>): boolean {
  return image.status === 'waiting' || image.status === 'making';
}

export function projectLabel(project: ImageProject | null): string {
  return project ? project.key || project.apex_id : 'no project';
}

// What the page says about the queue, or null when nothing waits
export function queueLine(list: Pick<ImageList, 'on' | 'waiting' | 'why_waiting'>): string | null {
  if (!list.waiting) return null;
  const images = list.waiting === 1 ? '1 image' : `${list.waiting} images`;
  if (!list.on) return `${images} will be made once making images is on again.`;
  return list.why_waiting ? `${images} to make. Not now: ${list.why_waiting}.` : `${images} to make.`;
}

export function megabytes(bytes: number): string {
  return bytes < 1e9 ? `${Math.round(bytes / 1e6)} MB` : `${(bytes / 1e9).toFixed(1)} GB`;
}

// The name in the API's Content-Disposition, or one of our own
export function fileName(header: string | null, id: string): string {
  return header?.match(/filename="([\w.-]+)"/)?.[1] ?? `image-${id.slice(0, 6)}.png`;
}

// The message for a call that failed, from the API's status code (null: no answer) and its own words
export function imageError(what: string, status: number | null, detail: string | null): string {
  if (detail && (status === 404 || status === 409 || status === 503)) return detail;
  if (status === 422) return 'The API refused it. Check the text and try again.';
  return `Could not ${what}. Look at the list before you try again.`;
}

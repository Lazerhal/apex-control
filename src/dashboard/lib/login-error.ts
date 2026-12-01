// The message the login page shows for a failed sign-in.

export function loginErrorMessage(err: unknown): string {
  const e = err as { status?: unknown; retryAfter?: unknown } | null;
  if (e && e.status === 429) {
    const seconds = typeof e.retryAfter === 'number' && e.retryAfter > 0 ? e.retryAfter : null;
    if (seconds === null) return 'Too many attempts. Try again in a few minutes.';
    const minutes = Math.ceil(seconds / 60);
    return `Too many attempts. Try again in ${minutes} ${minutes === 1 ? 'minute' : 'minutes'}.`;
  }
  return 'Invalid credentials';
}

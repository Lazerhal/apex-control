// Deletes calls older than KEEP_DAYS days, once a day, through Langfuse's own API. (Its built-in
// retention needs a paid license, and changing its tables is not supported.)
//   node cleanup.mjs --once   one round, then stop
const { LANGFUSE_URL, LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY } = process.env;
const KEEP_DAYS = Number(process.env.KEEP_DAYS);
const DAY = 24 * 60 * 60 * 1000;
const BATCH = 500;

if (!(KEEP_DAYS >= 1)) {
  console.error("KEEP_DAYS must be a number of days, at least 1");
  process.exit(2);
}

async function api(method, path, body) {
  const answer = await fetch(LANGFUSE_URL + path, {
    method,
    headers: {
      Authorization: "Basic " + Buffer.from(`${LANGFUSE_PUBLIC_KEY}:${LANGFUSE_SECRET_KEY}`).toString("base64"),
      "Content-Type": "application/json",
    },
    body: body && JSON.stringify(body),
    signal: AbortSignal.timeout(60_000),
  });
  if (!answer.ok) throw new Error(`${method} ${path.split("?")[0]} answered ${answer.status}`);
  return answer.json();
}

async function round() {
  const before = new Date(Date.now() - KEEP_DAYS * DAY).toISOString();
  const old = new Set();
  let cursor;
  do {
    const query = new URLSearchParams({ toStartTime: before, fields: "core", limit: "1000" });
    if (cursor) query.set("cursor", cursor);
    const page = await api("GET", `/api/public/v2/observations?${query}`);
    for (const call of page.data) old.add(call.traceId);
    cursor = page.meta?.cursor;
  } while (cursor);
  const ids = [...old];
  for (let i = 0; i < ids.length; i += BATCH) {
    await api("DELETE", "/api/public/traces", { traceIds: ids.slice(i, i + BATCH) });
  }
  console.log(`${new Date().toISOString()} asked Langfuse to delete ${ids.length} calls from before ${before}`);
}

for (;;) {
  let wait = DAY;
  try {
    await round();
  } catch (e) {
    console.error(`${new Date().toISOString()} cleanup failed: ${e.message}`);
    wait = DAY / 24;
    if (process.argv.includes("--once")) process.exit(1);
  }
  if (process.argv.includes("--once")) break;
  await new Promise((done) => setTimeout(done, wait));
}

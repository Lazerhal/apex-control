// APEX's outside check: runs on Cloudflare, so it still works when the PC doesn't (README.md).
//
// The PC sends a signal every 5 minutes (src/outside_check.py). Every 5 minutes this looks when it
// last heard one, and sends Hunter a Telegram message, from a bot of its own, when APEX has gone
// silent, when its supervisor has stopped or the tunnel is down, and when that is over.
//
// It has no way into the PC: it only hears what the PC sends. Anything but a POST with the key gets
// an empty 404. Nothing is logged: the bot's token is part of Telegram's addresses.
import { botIsDue, heard, isQuiet, round, shouldLook, trouble } from "./watch.mjs";

const WAIT = 10_000;
const MOST_BYTES = 1000;

const json = (body, status = 200) => Response.json(body, { status });

async function sameKey(given, key) {
  const digest = async (text) => new Uint8Array(
    await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));
  const [a, b] = [await digest(given), await digest(key)];
  let different = 0;
  for (let i = 0; i < a.length; i++) different |= a[i] ^ b[i];
  return different === 0;
}

// Returns null when Telegram took it, else what is wrong: "token", "chat" or "telegram"
async function telegram(env, method, body) {
  try {
    const response = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ chat_id: env.CHAT_ID, ...body }),
      signal: AbortSignal.timeout(WAIT),
    });
    await response.body?.cancel();
    if (response.ok) return null;
    if (response.status === 401 || response.status === 404) return "token";
    return response.status === 400 || response.status === 403 ? "chat" : "telegram";
  } catch {
    return "telegram";
  }
}

// Error 1033 in an answer of 530 is Cloudflare's own, when the tunnel isn't connected. With another
// 1xxx error (a DNS record gone, say) it says nothing about the tunnel. Only the page's own words show
// that an answer came through it: Cloudflare can send a challenge, a redirect or an error page itself.
async function lookAtPage(env, now) {
  try {
    const url = new URL(env.PUBLIC_PAGE);
    url.searchParams.set("outside-check", String(now)); // never a stored copy
    const response = await fetch(url, { redirect: "manual", signal: AbortSignal.timeout(WAIT) });
    if (response.status !== 530) {
      const copy = !["", "DYNAMIC", "MISS", "BYPASS", "EXPIRED"].includes(response.headers.get("cf-cache-status") ?? "");
      return !copy && (await response.text()).includes(env.PUBLIC_PAGE_SAYS) ? "up" : null;
    }
    const text = await response.text();
    return !text.includes("1033") && /error\s*(code)?\s*:?\s*1\d{3}/i.test(text) ? null : "down";
  } catch {
    return null;
  }
}

export class Watch {
  constructor(ctx, env) {
    this.storage = ctx.storage;
    this.env = env;
    this.running = null;
  }

  async fetch(request) {
    const { pathname } = new URL(request.url);
    if (pathname === "/signal") return this.signal(await request.json());
    if (pathname === "/test") return this.test();
    // Two rounds at once could both tell the same news
    this.running ??= this.round().finally(() => { this.running = null; });
    await this.running;
    return json({});
  }

  async signal(body) {
    const now = Date.now();
    // Two signals at once can't undo each other: while an object waits for its storage, Cloudflare
    // gives it no other request, and nothing but storage is waited for between the get and the put
    const signal = heard(await this.storage.get("signal"), body, now);
    await this.storage.put("signal", signal);
    return json({ trouble: trouble(signal, await this.storage.get("watch"), now) });
  }

  async test() {
    const problem = await telegram(this.env, "sendMessage", {
      text: "👋 This is a test. APEX's outside check can reach you here.",
    });
    return json({ trouble: problem ? [problem] : [] });
  }

  async round() {
    const now = Date.now();
    const before = await this.storage.get("watch");
    const known = await this.storage.get("signal");
    const page = shouldLook(known, now) ? await lookAtPage(this.env, now) : undefined;
    // Read again: a signal may have come in while the page took its time
    const signal = await this.storage.get("signal");
    const { text, soft, told, untold } = round(signal, before, page, Date.now(), this.env.TIME_ZONE);
    let bot = before?.bot ?? {};
    let sent = true;
    if (text) {
      const problem = await telegram(this.env, "sendMessage", {
        text,
        disable_notification: soft || isQuiet(now, this.env.TIME_ZONE,
          Number(this.env.QUIET_FROM), Number(this.env.QUIET_UNTIL)),
      });
      sent = problem === null;
      bot = { checked: now, trouble: problem };
    } else if (botIsDue(before, now)) {
      // "typing" shows for a moment in the chat and leaves no message, and fails as a message would
      bot = { checked: now, trouble: await telegram(this.env, "sendChatAction", { action: "typing" }) };
    }
    await this.storage.put("watch", { ...(sent ? told : untold), bot });
  }
}

const watch = (env) => env.WATCH.get(env.WATCH.idFromName("apex"));

export default {
  async fetch(request, env) {
    const nothing = new Response(null, { status: 404 });
    const { pathname } = new URL(request.url);
    if (request.method !== "POST" || !["/signal", "/test"].includes(pathname)) return nothing;
    if (!env.SIGNAL_KEY || !env.BOT_TOKEN || !env.CHAT_ID) return json({ error: "not set up" }, 503);
    const given = request.headers.get("authorization") ?? "";
    if (!(await sameKey(given, `Bearer ${env.SIGNAL_KEY}`))) return nothing;
    const text = await request.text();
    if (text.length > MOST_BYTES) return json({ error: "too long" }, 413);
    let body;
    try {
      body = JSON.parse(text || "{}");
    } catch {
      body = null;
    }
    if (typeof body !== "object" || body === null || Array.isArray(body)) return json({ error: "not JSON" }, 400);
    return watch(env).fetch(`https://watch${pathname}`, { method: "POST", body: JSON.stringify(body) });
  },

  async scheduled(event, env) {
    if (!env.BOT_TOKEN || !env.CHAT_ID) return; // not set up yet
    await watch(env).fetch("https://watch/round", { method: "POST" });
  },
};

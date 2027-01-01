// What the outside check decides, apart from any network or storage (worker.mjs does those), so
// check.test.mjs can run it with a clock of its own. Times are milliseconds since 1970.

export const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;
export const SILENT_AFTER = 15 * MINUTE; // a deploy, a restart or a short internet drop is over by then
const FRESH = 11 * MINUTE; // two signals' time: the PC can be heard now
const SUPERVISOR_LATE_FOR = 30 * MINUTE; // on top of what the PC itself calls late
const TUNNEL_TRIES = 3; // rounds in a row, 5 minutes apart
const CRON_LATE = 20 * MINUTE; // Cloudflare may take 15 to start a new schedule
const BOT_CHECK_EVERY = DAY;

// A planned shutdown's notice (up to 10 minutes) ends before this is added
const SHUTDOWN_TAKES = 2 * MINUTE;

// The record of what the PC said, from the one before it and the signal that just came.
// Only signals write it, and only rounds write the other record, so neither can undo the other.
export function heard(before, body, now) {
  const boot = typeof body.boot === "string" ? body.boot.slice(0, 64) : "";
  const record = {
    at: now,
    first: before?.first ?? now,
    back: before && now - before.at < SILENT_AFTER ? before.back : now, // the first one after a silence
    boot,
    // null: just booted, so the PC can't tell yet. What was known then stays as it was
    lateSince: body.supervisor_late === false ? null
      : before?.lateSince ?? (body.supervisor_late === true ? now : null),
    lateNow: body.supervisor_late === true,
    planned: null,
  };
  if (Number.isFinite(body.shutdown_in)) {
    const seconds = Math.min(Math.max(body.shutdown_in, 0), 3600);
    record.planned = { downBy: now + seconds * 1000 + SHUTDOWN_TAKES, boot };
  } else if (before?.planned && before.planned.boot === boot && now <= before.planned.downBy) {
    record.planned = before.planned; // still in its notice
  }
  // Otherwise the PC has started again, or the shutdown was cancelled: no longer planned
  return record;
}

// Whether to open the public page this round. With the PC silent its answer says nothing new.
export function shouldLook(signal, now) {
  return Boolean(signal) && now - signal.at < FRESH && !signal.planned;
}

export function botIsDue(watch, now) {
  return !watch?.bot?.checked || Boolean(watch.bot.trouble) || now - watch.bot.checked >= BOT_CHECK_EVERY;
}

// What the PC is told in answer to its signal: what is wrong with the check itself.
export function trouble(signal, watch, now) {
  const found = [];
  if (now - Math.max(watch?.ran ?? 0, signal.first) > CRON_LATE) found.push("schedule");
  if (watch?.bot?.trouble) found.push(watch.bot.trouble);
  return found;
}

export function clock(at, zone) {
  return new Intl.DateTimeFormat("en-US", {
    timeZone: zone, month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  }).format(at);
}

export function lasted(ms) {
  const minutes = Math.max(1, Math.round(ms / MINUTE));
  const [days, hours, rest] = [Math.floor(minutes / 1440), Math.floor((minutes % 1440) / 60), minutes % 60];
  if (days) return `${days} d ${hours} h`;
  return hours ? `${hours} h ${rest} min` : `${rest} min`;
}

export function isQuiet(now, zone, from, until) {
  const hour = Number(new Intl.DateTimeFormat("en-US", {
    timeZone: zone, hour: "numeric", hourCycle: "h23",
  }).format(now));
  return from <= until ? hour >= from && hour < until : hour >= from || hour < until;
}

const STARTS = {
  silent: (when) => `🔴 No sign of life from APEX since ${when}.\n`
    + "The PC is off, frozen or waiting for you to sign in to Windows, or the internet there is down. "
    + "If the PC is on and online, look at: systemctl status apex-signal.timer",
  supervisor: (when) => `🟠 The PC is on, but APEX's supervisor has stopped (late since ${when}). `
    + "Until it runs again, nothing tells you when a part of APEX fails.\n"
    + "On the PC: systemctl status apex-supervisor.timer",
  tunnel: (when) => `🟠 The Cloudflare tunnel is down since about ${when}. The PC is on, and Austin `
    + "should still answer. The dashboard and the public pages don't open.\n"
    + "On the PC: sudo systemctl restart cloudflared",
};
const STILL = {
  silent: "Still no sign of life from APEX",
  supervisor: "APEX's supervisor is still stopped",
  tunnel: "The Cloudflare tunnel is still down",
};
const OVER = {
  silent: "✅ APEX is back. It was silent for",
  supervisor: "✅ APEX's supervisor runs again. It was late for",
  tunnel: "✅ The Cloudflare tunnel is back. It was down for about",
};

// One round: the message to send ("" for none), and the record to keep once it is sent (told) or
// if it can't be (untold: the next round finds the same and tries again).
// page: "down" (Cloudflare says that the tunnel isn't there), "up", or null (not looked, or no answer)
export function round(signal, watch, page, now, zone) {
  const open = watch?.open ?? {};
  const base = { ...watch, ran: now, open };
  if (!signal) return { text: "", told: base, untold: base }; // nothing was ever heard: not set up yet
  const quietFor = now - signal.at;
  const problems = {}; // name: since when
  if (!signal.planned && quietFor >= SILENT_AFTER) problems.silent = signal.at;
  const hears = quietFor < FRESH && !signal.planned;
  // Failed looks from before a silence don't count towards three in a row
  const downBefore = hears || open.tunnel ? (watch?.pageDown ?? 0) : 0;
  base.pageDown = page === "down" ? downBefore + 1 : page === "up" ? 0 : downBefore;
  base.pageSince = base.pageDown ? (watch?.pageSince ?? now) : null;
  if (hears) {
    if (signal.lateSince && (open.supervisor || signal.lateNow && now - signal.lateSince >= SUPERVISOR_LATE_FOR)) {
      problems.supervisor = signal.lateSince;
    }
    if (base.pageDown && (open.tunnel || base.pageDown >= TUNNEL_TRIES)) problems.tunnel = base.pageSince;
  }

  const lines = [];
  const next = {};
  for (const name of ["silent", "supervisor", "tunnel"]) {
    const known = open[name];
    // What can't be seen now is not over: the silence hides the other two
    const unseen = name === "silent" ? Boolean(known) && !hears && !(name in problems) : !hears;
    if (known && unseen) {
      next[name] = known;
    } else if (name in problems && !known) {
      lines.push(STARTS[name](clock(problems[name], zone)));
      next[name] = { since: problems[name], told: now };
    } else if (name in problems) {
      const due = now - known.told >= DAY;
      if (due) lines.push(`⏳ ${STILL[name]}, since ${clock(known.since, zone)}.`);
      next[name] = due ? { ...known, told: now } : known;
    } else if (known) {
      const end = name === "silent" ? signal.back : now;
      lines.push(`${OVER[name]} ${lasted(end - known.since)}, since ${clock(known.since, zone)}.`);
    }
  }
  return { text: lines.join("\n\n"), told: { ...base, open: next }, untold: base };
}

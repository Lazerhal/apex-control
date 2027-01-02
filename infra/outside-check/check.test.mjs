// node --test infra/outside-check/check.test.mjs (tests/test_outside_check.py runs it too)
import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";

import { MINUTE, heard, isQuiet, lasted, round } from "./watch.mjs";
import worker, { Watch } from "./worker.mjs";

const ZONE = "America/Chicago";
const START = Date.parse("2027-01-05T18:00:00Z"); // noon in Chicago
const KEY = "a-key";

// The check as Cloudflare runs it, with a clock, a storage, Telegram and the public page of its own
class World {
  constructor() {
    this.stored = new Map();
    this.sent = [];
    this.typing = 0;
    this.telegram = 200;
    this.page = 200;
    this.says = null; // the page's own words, or Cloudflare's error
    this.cached = null;
    this.looks = 0;
    const storage = {
      get: async (name) => structuredClone(this.stored.get(name)),
      put: async (name, value) => void this.stored.set(name, structuredClone(value)),
    };
    this.env = {
      BOT_TOKEN: "1:secret", CHAT_ID: "42", SIGNAL_KEY: KEY, PUBLIC_PAGE: "https://page.example/",
      PUBLIC_PAGE_SAYS: "page of ours",
      TIME_ZONE: ZONE, QUIET_FROM: "22", QUIET_UNTIL: "7",
    };
    const object = new Watch({ storage }, this.env);
    this.env.WATCH = { idFromName: (name) => name, get: () => ({
      fetch: (url, init) => object.fetch(new Request(url, init)),
    }) };
    mock.timers.enable({ apis: ["Date"], now: START });
    mock.method(globalThis, "fetch", async (url, init) => {
      if (String(url).startsWith("https://page.example/")) {
        this.looks += 1;
        if (this.page === null) throw new Error("no answer");
        return new Response(this.says ?? (this.page === 530 ? "error code: 1033" : "<h1>A page of ours</h1>"), {
          status: this.page, headers: this.cached ? { "cf-cache-status": this.cached } : {} });
      }
      assert.ok(String(url).startsWith("https://api.telegram.org/bot1:secret/"));
      if (this.telegram === null) throw new Error("no answer");
      const body = JSON.parse(init.body);
      assert.equal(body.chat_id, "42");
      if (String(url).endsWith("/sendMessage")) {
        if (this.telegram === 200) this.sent.push(body);
      } else this.typing += 1;
      return new Response("{}", { status: this.telegram });
    });
  }

  post(path, body, headers = { authorization: `Bearer ${KEY}` }) {
    return worker.fetch(new Request(`https://check.example${path}`, {
      method: "POST", headers, body: typeof body === "string" ? body : JSON.stringify(body),
    }), this.env);
  }

  async signal(body = {}) {
    const response = await this.post("/signal", { boot: "one", supervisor_late: false, ...body });
    assert.equal(response.status, 200);
    return (await response.json()).trouble;
  }

  // Rounds every 5 minutes, with a signal a minute before each unless the PC is silent
  async pass(minutes, body = {}) {
    for (let gone = 0; gone < minutes; gone += 5) {
      mock.timers.tick(4 * MINUTE);
      if (body) await this.signal(body);
      mock.timers.tick(MINUTE);
      await worker.scheduled({}, this.env);
    }
  }

  texts() {
    return this.sent.splice(0).map((message) => message.text);
  }
}

let world;
beforeEach(() => { world = new World(); });
afterEach(() => { mock.timers.reset(); mock.restoreAll(); });

test("with signals coming in, nothing is said", async () => {
  await world.pass(24 * 60);
  assert.deepEqual(world.texts(), []);
  assert.deepEqual(await world.signal(), []);
});

test("before the first signal nothing is said", async () => {
  await world.pass(120, null);
  assert.deepEqual(world.texts(), []);
  assert.equal(world.looks, 0);
});

test("15 minutes of silence get one message, and one more when it is over", async () => {
  await world.pass(30);
  await world.pass(10, null);
  assert.deepEqual(world.texts(), []); // a deploy or a restart
  await world.pass(5, null);
  const [text, ...more] = world.texts();
  assert.match(text, /^🔴 No sign of life from APEX since Jan 5, 12:29 PM\./);
  assert.deepEqual(more, []);
  await world.pass(120, null);
  assert.deepEqual(world.texts(), []);
  await world.pass(5, { boot: "two" });
  assert.deepEqual(world.texts(), ["✅ APEX is back. It was silent for 2 h 20 min, since Jan 5, 12:29 PM."]);
  await world.pass(60, { boot: "two" });
  assert.deepEqual(world.texts(), []);
});

test("a short drop says nothing, however often", async () => {
  for (let i = 0; i < 10; i++) {
    await world.pass(10);
    await world.pass(10, null);
  }
  assert.deepEqual(world.texts(), []);
});

test("10 minutes offline say nothing, whenever they start", () => {
  // Two missed signals, each as late as the timer allows, and rounds at any moment in between
  const signal = heard(undefined, { boot: "one" }, START);
  for (let quiet = 0; quiet < 3 * 310; quiet += 5) {
    assert.equal(round(signal, { ran: START }, undefined, START + quiet * 1000, ZONE).text, "", String(quiet));
  }
});

test("a long silence is told again once a day", async () => {
  await world.pass(10);
  await world.pass(24 * 60 + 20, null);
  const texts = world.texts();
  assert.equal(texts.length, 2);
  assert.match(texts[1], /^⏳ Still no sign of life from APEX, since Jan 5, 12:09 PM\.$/);
});

test("a planned shutdown stays quiet for a day, and so does a return before that", async () => {
  await world.pass(10);
  await world.signal({ shutdown_in: 60 });
  await world.signal(); // the timer's own signal during the notice
  await world.pass(23 * 60, null);
  assert.deepEqual(world.texts(), []);
  await world.pass(10, { boot: "two" });
  assert.deepEqual(world.texts(), []);
  await world.pass(20, null); // and from then on silence counts again
  assert.match(world.texts()[0], /^🔴/);
});

test("a day after a planned shutdown comes one message, without a sound", async () => {
  await world.pass(10);
  await world.signal({ shutdown_in: 60 });
  await world.pass(24 * 60, null);
  assert.equal(world.sent[0].disable_notification, true); // it is noon
  assert.match(world.texts()[0], /^⚪ The PC has been off since Jan 5, 12:10 PM, after the shutdown you asked for\./);
  await world.pass(5 * 24 * 60, null);
  assert.deepEqual(world.texts(), []);
  await world.pass(5, { boot: "two" });
  assert.deepEqual(world.texts(), ["✅ APEX is back. It was off for 6 d 0 h, since Jan 5, 12:10 PM."]);
  await world.pass(20, null);
  assert.match(world.texts()[0], /^🔴/);
});

test("a failure right after a shutdown that was called off is told within a day", async () => {
  await world.pass(10);
  await world.signal({ shutdown_in: 600 });
  await world.pass(5); // still up, and then the internet goes before the notice would have ended
  await world.pass(24 * 60 + 5, null);
  assert.match(world.texts()[0], /may have failed instead/);
});

test("a shutdown that was called off doesn't keep the check quiet", async () => {
  await world.pass(10);
  await world.signal({ shutdown_in: 60 });
  await world.pass(10); // the same boot, after the notice: the PC never went down
  await world.pass(20, null);
  assert.match(world.texts()[0], /^🔴/);
});

for (const [name, body, icon] of [["silence", null, "🔴"], ["planned shutdown", { shutdown_in: 60 }, "⚪"]]) {
  test(`back from a ${name} and shut down again before the next round: both are told`, async () => {
    await world.pass(10);
    if (body) await world.signal(body);
    await world.pass(24 * 60, null);
    assert.match(world.texts()[0], new RegExp(`^${icon}`));
    await world.signal({ boot: "two" });
    await world.signal({ boot: "two", shutdown_in: 60 });
    world.telegram = 500; // what isn't taken is tried again
    await world.pass(5, null);
    world.telegram = 200;
    await world.pass(5, null);
    const [back, ...more] = world.texts();
    assert.match(back, /^✅ APEX is back\./);
    assert.deepEqual(more, []);
    await world.pass(3 * 24 * 60, null);
    assert.deepEqual(world.texts().map((text) => text.slice(0, 1)), ["⚪"]);
  });
}

test("back from a silence and silent again before the next round: both are told", async () => {
  await world.pass(10);
  await world.pass(30, null);
  world.texts();
  await world.signal({ boot: "two" });
  mock.timers.tick(30 * MINUTE); // no round meanwhile
  await worker.scheduled({}, world.env);
  const [text, ...more] = world.texts();
  assert.match(text, /^✅ APEX is back\.[^]*\n\n🔴 No sign of life/);
  assert.deepEqual(more, []);
});

test("a fast start after a planned shutdown ends the quiet within the notice", () => {
  const planned = heard(null, { boot: "one", shutdown_in: 600 }, START);
  assert.ok(heard(planned, { boot: "one" }, START + MINUTE).planned);
  assert.equal(heard(planned, { boot: "two" }, START + MINUTE).planned, null);
});

test("a notice is at most an hour, whatever the signal says", () => {
  const planned = heard(null, { boot: "one", shutdown_in: 1e9 }, START).planned;
  assert.ok(planned.downBy <= START + 62 * MINUTE);
});

test("a supervisor that stays late is told, and when it runs again", async () => {
  await world.pass(10);
  await world.pass(30, { supervisor_late: true });
  assert.deepEqual(world.texts(), []);
  await world.pass(5, { supervisor_late: true });
  assert.match(world.texts()[0], /^🟠 The PC is on, but APEX's supervisor has stopped/);
  await world.pass(60, { supervisor_late: true });
  assert.deepEqual(world.texts(), []);
  await world.pass(5);
  assert.match(world.texts()[0], /^✅ APEX's supervisor runs again/);
});

test("the tunnel counts as down after three looks in a row", async () => {
  await world.pass(10);
  world.page = 530;
  await world.pass(10);
  world.page = 200;
  await world.pass(5);
  world.page = 530;
  await world.pass(10);
  assert.deepEqual(world.texts(), []);
  await world.pass(5);
  assert.match(world.texts()[0], /^🟠 The Cloudflare tunnel is down since about Jan 5, 12:30 PM/);
  world.page = null; // no answer at all says nothing either way
  await world.pass(30);
  assert.deepEqual(world.texts(), []);
  world.page = 502; // an error page can be Cloudflare's own
  world.says = "Bad gateway";
  await world.pass(10);
  assert.deepEqual(world.texts(), []);
  world.page = 200;
  world.says = null;
  await world.pass(5);
  assert.match(world.texts()[0], /^✅ The Cloudflare tunnel is back/);
});

test("another error of Cloudflare's own says nothing about the tunnel", async () => {
  await world.pass(10);
  world.page = 530;
  world.says = "error code: 1016";
  await world.pass(60);
  assert.deepEqual(world.texts(), []);
  world.says = "";
  await world.pass(15);
  assert.match(world.texts()[0], /tunnel is down/);
});

test("an answer Cloudflare gives itself never hides that the tunnel is down", async () => {
  await world.pass(10);
  for (const [page, says, cached] of [[403, "Just a moment...", null], [301, "", null], [200, "A parked page", null],
    [200, null, "HIT"], [200, null, "STALE"]]) {
    Object.assign(world, { page: 530, says: null, cached: null });
    await world.pass(15);
    assert.match(world.texts()[0], /tunnel is down/);
    Object.assign(world, { page, says, cached });
    await world.pass(10);
    assert.deepEqual(world.texts(), [], `${page} ${says} ${cached}`);
    Object.assign(world, { page: 200, says: null, cached: null });
    await world.pass(5);
    assert.match(world.texts()[0], /tunnel is back/);
  }
});

test("the PC hears when the public page can't be read for half an hour", async () => {
  await world.pass(10);
  world.page = 403;
  world.says = "Just a moment...";
  await world.pass(30);
  assert.deepEqual(await world.signal(), []);
  await world.pass(5);
  assert.deepEqual(await world.signal(), ["page"]);
  await world.pass(30, null); // off meanwhile: counted anew
  await world.pass(5, { boot: "two" });
  assert.deepEqual(await world.signal(), []);
  world.page = 200;
  world.says = null;
  await world.pass(5);
  assert.deepEqual(await world.signal(), []);
});

test("a restart doesn't make a stopped supervisor look well again", async () => {
  await world.pass(10);
  await world.pass(35, { supervisor_late: true });
  assert.match(world.texts()[0], /supervisor has stopped/);
  await world.pass(50, { boot: "two", supervisor_late: null }); // too early to tell
  await world.pass(60, { boot: "two", supervisor_late: true });
  assert.deepEqual(world.texts(), []);
  await world.pass(5, { boot: "two" });
  assert.match(world.texts()[0], /^✅ APEX's supervisor runs again/);
});

test("not knowing about the supervisor is no alarm", async () => {
  await world.pass(10, { supervisor_late: true });
  await world.pass(120, { supervisor_late: null });
  assert.deepEqual(world.texts(), []);
});

test("while the PC is silent, the tunnel isn't looked at and isn't called over", async () => {
  await world.pass(10);
  world.page = 530;
  await world.pass(15);
  assert.match(world.texts()[0], /^🟠/);
  await world.pass(5, null);
  const looks = world.looks;
  await world.pass(60, null);
  assert.ok(world.looks <= looks + 1);
  assert.deepEqual(world.texts().map((text) => text.slice(0, 2)), ["🔴"]);
  world.page = 200;
  await world.pass(5, { boot: "two" });
  const [text] = world.texts();
  assert.match(text, /✅ APEX is back/);
  assert.match(text, /✅ The Cloudflare tunnel is back/);
});

test("looks from before a silence don't count towards three in a row", async () => {
  await world.pass(10);
  world.page = 530;
  await world.pass(10);
  await world.pass(60, null);
  world.texts();
  await world.pass(5, { boot: "two" }); // just started: the tunnel needs a moment
  assert.deepEqual(world.texts().map((text) => text.slice(0, 1)), ["✅"]);
});

test("nor when no round ran during that silence", async () => {
  await world.pass(10);
  world.page = 530;
  await world.pass(10);
  mock.timers.tick(60 * MINUTE);
  await world.pass(10, { boot: "two" });
  assert.deepEqual(world.texts(), []);
  await world.pass(5, { boot: "two" });
  assert.match(world.texts()[0], /^🟠 The Cloudflare tunnel is down since about Jan 5, 1:25 PM\./);
});

test("a message Telegram didn't take is tried again, and the PC hears of it", async () => {
  await world.pass(10);
  world.telegram = null;
  await world.pass(30, null);
  world.telegram = 200;
  await world.pass(5, null);
  assert.equal(world.texts().length, 1);

  for (const [status, code] of [[401, "token"], [403, "chat"], [500, "telegram"]]) {
    world = (mock.timers.reset(), mock.restoreAll(), new World());
    world.telegram = status;
    await world.pass(10);
    assert.deepEqual(await world.signal(), [code]);
    world.telegram = 200;
    await world.pass(5);
    assert.deepEqual(await world.signal(), []);
  }
});

test("the bot is tried once a day without a message", async () => {
  await world.pass(3 * 24 * 60);
  assert.ok(world.typing >= 3 && world.typing <= 4, String(world.typing));
});

test("the PC hears when the schedule has stopped", async () => {
  assert.deepEqual(await world.signal(), []);
  mock.timers.tick(21 * MINUTE); // no round ever ran
  assert.deepEqual(await world.signal(), ["schedule"]);
  await worker.scheduled({}, world.env);
  assert.deepEqual(await world.signal(), []);
});

test("two rounds at once tell the news once", async () => {
  await world.pass(10);
  mock.timers.tick(20 * MINUTE);
  await Promise.all([worker.scheduled({}, world.env), worker.scheduled({}, world.env)]);
  assert.equal(world.texts().length, 1);
});

test("a signal during a round isn't lost", async () => {
  await world.pass(10);
  mock.timers.tick(4 * MINUTE);
  const before = world.stored.get("signal").at;
  await Promise.all([worker.scheduled({}, world.env), world.signal()]);
  assert.ok(world.stored.get("signal").at > before);
  assert.ok(world.stored.get("watch").ran);
});

test("at night the message comes without a sound", async () => {
  mock.timers.setTime(Date.parse("2027-01-06T04:00:00Z")); // 10 PM
  await world.pass(5);
  await world.pass(20, null);
  assert.equal(world.sent[0].disable_notification, true);
  const at = (time) => isQuiet(Date.parse(time), ZONE, 22, 7);
  assert.deepEqual([at("2027-01-06T03:59:00Z"), at("2027-01-06T12:59:00Z"), at("2027-01-06T13:00:00Z")],
    [false, true, false]);
  assert.equal(at("2027-07-06T12:30:00Z"), false); // 7:30 AM in summer time
});

test("only a POST with the key gets in, and the rest learn nothing", async () => {
  const turnedAway = [
    await worker.fetch(new Request("https://check.example/signal"), world.env),
    await world.post("/signal", {}, {}),
    await world.post("/signal", {}, { authorization: "Bearer wrong" }),
    await world.post("/signal", {}, { authorization: `Bearer ${KEY}x` }),
    await world.post("/test", {}, {}),
    await world.post("/round", {}),
    await world.post("/", {}),
  ];
  for (const response of turnedAway) {
    assert.equal(response.status, 404);
    assert.equal(await response.text(), "");
  }
  assert.equal(world.stored.size, 0);
  assert.equal(world.sent.length, 0);
  assert.equal((await world.post("/signal", "{")).status, 400);
  assert.equal((await world.post("/signal", "[]")).status, 400);
  assert.equal((await world.post("/signal", JSON.stringify({ boot: "x".repeat(2000) }))).status, 413);
});

test("without its key or its bot it takes nothing and does nothing", async () => {
  for (const name of ["SIGNAL_KEY", "BOT_TOKEN", "CHAT_ID"]) {
    const { [name]: gone, ...env } = world.env;
    const request = new Request("https://check.example/signal", {
      method: "POST", headers: { authorization: `Bearer ${KEY}` }, body: "{}" });
    assert.equal((await worker.fetch(request, env)).status, 503);
  }
  await worker.scheduled({}, { ...world.env, BOT_TOKEN: undefined });
  assert.equal(world.stored.size, 0);
});

test("the test message says that it is one", async () => {
  const response = await world.post("/test", {});
  assert.deepEqual(await response.json(), { trouble: [] });
  assert.match(world.texts()[0], /This is a test/);
  world.telegram = 403;
  assert.deepEqual(await (await world.post("/test", {})).json(), { trouble: ["chat"] });
});

test("durations read well", () => {
  assert.deepEqual([1, 59, 60, 1439, 1500].map((m) => lasted(m * MINUTE)),
    ["1 min", "59 min", "1 h 0 min", "23 h 59 min", "1 d 1 h"]);
});

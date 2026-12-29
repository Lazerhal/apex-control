// Passes requests from this PC (the Cloudflare tunnel, and you) on to Listmonk. A container that
// has a port on this PC can also reach the internet; this one can, so that Listmonk itself can't.
//
// Port 8000 is the public side (lists.lazerhal.dev): only the pages a subscriber needs get
// through, so Listmonk's admin pages and its API can't be reached there even if Cloudflare Access
// is missing. Port 8001 is the whole app (lists-admin.lazerhal.dev, behind Cloudflare Access).
import http from "node:http";

const LISTMONK = { host: "listmonk", port: 9000 };

// The public side holds only so many connections, closes one that has been quiet for 2 minutes,
// and takes at most 1 MB from a visitor (a sign-up form is a few hundred bytes)
const IDLE_MS = 120_000;
const MOST_CONNECTIONS = 500;
const MOST_PUBLIC_BYTES = 1024 * 1024;

// What subscribers reach: Listmonk's landing page, sign-up form and API, the subscription,
// opt-in and unsubscribe pages, link and view tracking, the archive, its own styles and the
// newsletters' pictures. Everything else (/admin, /api/... but /api/public/, /webhooks) is refused
const PUBLIC_PATHS = new Set([
  "/", "/health", "/robots.txt", "/archive", "/archive.xml",
  "/public/custom.css", "/public/custom.js",
]);
const PUBLIC_PREFIXES = [
  "/subscription/", "/link/", "/campaign/", "/archive/", "/public/static/", "/api/public/",
  "/uploads/",
];
const PUBLIC_METHODS = new Set(["GET", "HEAD", "POST", "OPTIONS"]);

const listed = (path) =>
  PUBLIC_PATHS.has(path) || PUBLIC_PREFIXES.some((prefix) => path.startsWith(prefix));

// A path that could mean something else once decoded ("/subscription/%2e%2e/admin", "//admin",
// a backslash) is refused, and both the path as sent and as decoded must be on the list
export function isPublic(method, target) {
  if (!PUBLIC_METHODS.has(method) || !target.startsWith("/")) return false;
  const sent = target.split(/[?#]/, 1)[0];
  let path;
  try {
    path = decodeURIComponent(sent);
  } catch {
    return false;
  }
  if (/[\\%\0]/.test(path)) return false;  // a % left after decoding: encoded twice
  const parts = path.split("/").slice(1);
  if (parts.some((part, i) => part === "." || part === ".." || (part === "" && i < parts.length - 1))) {
    return false;
  }
  // Every project shares this Listmonk: its own sign-up page and list of lists would show them all
  // together, so only the sites' forms (a POST) get through there
  if (path === "/api/public/lists" || (path === "/subscription/form" && method !== "POST")) {
    return false;
  }
  return listed(sent) && listed(path);
}

function refuse(res, status, text) {
  res.writeHead(status, { "content-type": "text/plain; charset=utf-8", connection: "close" });
  res.end(text + "\n");
}

// Headers about one connection, not the request: each side's are its own
const HOP_BY_HOP = ["connection", "keep-alive", "proxy-connection", "transfer-encoding", "te",
  "trailer", "upgrade"];

// What says where a request or an answer ends, or who it is for, stays whatever Connection names
const FRAMING = new Set(["content-length", "host"]);

function withoutHopByHop(headers) {
  const kept = { ...headers };
  // Headers that Connection names are about this connection too (RFC 9110, section 7.6.1)
  const named = String(headers.connection || "").split(",").map((name) => name.trim().toLowerCase());
  for (const name of [...HOP_BY_HOP, ...named]) if (name && !FRAMING.has(name)) delete kept[name];
  return kept;
}

function forward(req, res, mostBytes) {
  if (mostBytes && Number(req.headers["content-length"] || 0) > mostBytes) {
    return refuse(res, 413, "Too large");
  }
  const headers = withoutHopByHop(req.headers);
  // Listmonk takes the visitor's address from X-Forwarded-For. Behind the tunnel the one address
  // that can be trusted is Cloudflare's CF-Connecting-IP (Cloudflare replaces one a visitor sends)
  headers["x-forwarded-for"] = req.headers["cf-connecting-ip"] || req.socket.remoteAddress || "";
  delete headers["x-real-ip"];
  // A body that came chunked goes on chunked, whatever the method: Node sends a GET's body with no
  // framing at all, and Listmonk would read it as a request of its own
  if (req.headers["transfer-encoding"] && !("content-length" in headers)) {
    headers["transfer-encoding"] = "chunked";
  }
  // One connection to Listmonk per request, so nothing one caller sends can run into another's
  const listmonk = http.request({ ...LISTMONK, method: req.method, path: req.url, headers,
    agent: false });
  let tooLarge = false;  // once the body is over the limit, the 413 is the only answer
  // A caller that resets or aborts must not take this process (and every page) down with it
  req.on("error", () => listmonk.destroy());
  res.on("error", () => listmonk.destroy());
  listmonk.on("response", (answer) => {
    if (tooLarge) return;
    res.writeHead(answer.statusCode, withoutHopByHop(answer.headers));
    // Listmonk stopped partway through its answer: the caller's answer can't be finished either
    answer.on("error", () => res.destroy());
    answer.on("close", () => {
      if (!answer.complete) res.destroy();
    });
    answer.pipe(res);
  });
  listmonk.on("error", () => {
    if (tooLarge) return;  // stopped on purpose, below
    if (!res.headersSent) refuse(res, 502, "Listmonk is not answering");
    else res.destroy();
  });
  // The caller left before the answer was done: stop asking Listmonk (this also ends the admin
  // page's live log stream)
  res.on("close", () => {
    if (!res.writableFinished) listmonk.destroy();
  });
  let bytes = 0;
  req.on("data", (chunk) => {
    bytes += chunk.length;
    if (mostBytes && bytes > mostBytes && !tooLarge) {
      tooLarge = true;
      req.unpipe(listmonk);
      listmonk.destroy();
      if (!res.headersSent) {
        res.writeHead(413, { "content-type": "text/plain; charset=utf-8", connection: "close" });
        res.end("Too large\n", () => req.destroy());
      } else {
        req.destroy();
      }
    }
  });
  req.pipe(listmonk);
}

const open = http.createServer((req, res) => {
  if (!isPublic(req.method, req.url)) return refuse(res, 404, "Not found");
  forward(req, res, MOST_PUBLIC_BYTES);
});
open.maxConnections = MOST_CONNECTIONS;
open.timeout = IDLE_MS;
open.headersTimeout = 20_000;
// The tunnel keeps idle connections for 90 seconds: closing them sooner can meet a request
// already on its way, which Cloudflare shows as a 502
open.keepAliveTimeout = 100_000;
open.requestTimeout = 60_000;
open.listen(8000, "0.0.0.0");

// The admin side: Cloudflare Access and Listmonk's own sign-in guard it. No size limit (a
// subscriber import can be large) and no idle limit (the admin page's live logs stay open)
const admin = http.createServer((req, res) => forward(req, res, 0));
admin.maxConnections = 100;
admin.requestTimeout = 0;  // Node's default would cut off an import after 5 minutes
admin.keepAliveTimeout = 100_000;
admin.listen(8001, "0.0.0.0");

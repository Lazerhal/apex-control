// The public pages of https://lazerhal.dev: the homepage and the privacy page that Google asks for
// before the APEX Google app can be published. It serves only the files in ./public that are
// named below, from memory, and nothing else: no directory listing, no other path, no scripts.
import { readFileSync } from "node:fs";
import http from "node:http";

const PORT = Number(process.env.SITE_PORT ?? 8000);
const HOST = process.env.SITE_HOST ?? "0.0.0.0";

// Read once at start: a missing file stops the server, so the healthcheck fails instead of the
// page going blank
const read = (name) => readFileSync(new URL(`./public/${name}`, import.meta.url));
const HTML = "text/html; charset=utf-8";
const PAGES = new Map([
  ["/", { type: HTML, body: read("index.html") }],
  ["/privacy", { type: HTML, body: read("privacy.html") }],
  ["/style.css", { type: "text/css; charset=utf-8", body: read("style.css") }],
  ["/robots.txt", { type: "text/plain; charset=utf-8", body: Buffer.from("User-agent: *\nAllow: /\n") }],
]);
// Other spellings of the same pages go to the one address, so Google sees one URL for each
const MOVED = new Map([
  ["/index.html", "/"],
  ["/privacy/", "/privacy"],
  ["/privacy.html", "/privacy"],
]);
const NOT_FOUND = Buffer.from(
  '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Not found</title>' +
  '<link rel="stylesheet" href="/style.css"></head><body><main><h1>Not found</h1>' +
  '<p><a href="/">Go to the homepage</a></p></main></body></html>\n');

// The pages load nothing but their own style sheet, run no script and can't be framed
const HEADERS = {
  "Content-Security-Policy":
    "default-src 'none'; style-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "no-referrer",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
  "Cross-Origin-Opener-Policy": "same-origin",
};

function send(res, status, type, body, head, extra = {}) {
  res.writeHead(status, {
    ...HEADERS,
    "Content-Type": type,
    "Content-Length": body.length,
    "Cache-Control": status === 200 ? "public, max-age=300" : "no-store",
    ...extra,
  });
  res.end(head ? undefined : body);
}

const server = http.createServer((req, res) => {
  const head = req.method === "HEAD";
  if (req.method !== "GET" && !head) {
    send(res, 405, "text/plain; charset=utf-8", Buffer.from("Method not allowed\n"), false,
      { Allow: "GET, HEAD" });
    return;
  }
  let path;
  try {
    // The query string is left out: /privacy?from=google is still the privacy page
    path = new URL(req.url ?? "/", "http://lazerhal.dev").pathname;
  } catch {
    path = "";
  }
  const page = PAGES.get(path);
  if (page) {
    send(res, 200, page.type, page.body, head);
  } else if (MOVED.has(path)) {
    send(res, 301, "text/plain; charset=utf-8", Buffer.from("Moved\n"), head,
      { Location: MOVED.get(path) });
  } else {
    send(res, 404, HTML, NOT_FOUND, head);
  }
});

// The page is public: a slow or broken caller is cut off, and only so many are open at once
server.requestTimeout = 10_000;
server.headersTimeout = 5_000;
server.keepAliveTimeout = 5_000;
server.maxConnections = 200;
// A request too broken to parse never reaches the handler above, so its answer is written here,
// with the same headers. end() closes the connection once it is written; destroy() only where
// nothing can be written, since it would drop the answer
const BAD_REQUEST = [
  "HTTP/1.1 400 Bad Request",
  ...Object.entries({ ...HEADERS, "Content-Type": "text/plain; charset=utf-8",
                      "Content-Length": 12, "Cache-Control": "no-store", Connection: "close" })
    .map(([name, value]) => `${name}: ${value}`),
  "",
  "Bad request\n",
].join("\r\n");
server.on("clientError", (_error, socket) => {
  if (socket.writable) {
    socket.end(BAD_REQUEST);
  } else {
    socket.destroy();
  }
});
server.listen(PORT, HOST);

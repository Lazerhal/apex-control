// Passes connections from this PC (the Cloudflare tunnel, and you) on to Plausible. A container
// that has a port on this PC can also reach the internet; this one can, so that Plausible itself
// can't. It passes the bytes as they are, so Plausible still sees Cloudflare's CF-Connecting-IP.
import net from "node:net";

// The page is public, so a pair that stops talking both ways is closed, and only so many are open
// at once. The dashboard's live connection sends a heartbeat every 30 seconds, well inside this
const IDLE_MS = 120_000;
const MOST_CONNECTIONS = 500;

// allowHalfOpen: a caller that has sent all of its request and closed its side still gets the
// answer. pipe() passes each side's end on to the other once what was read has been written
const server = net.createServer({ allowHalfOpen: true }, (visitor) => {
  const plausible = net.connect({ port: 8000, host: "plausible", allowHalfOpen: true });
  const abort = () => {
    clearTimeout(idle);
    visitor.destroy();
    plausible.destroy();
  };
  // One timer for the pair: bytes either way keep both open
  let idle = setTimeout(abort, IDLE_MS);
  const active = () => idle.refresh();
  for (const socket of [visitor, plausible]) {
    socket.on("data", active);
    socket.on("error", abort);
  }
  // When one side is fully closed, end the other gracefully: what is still queued is sent first
  visitor.on("close", () => plausible.end());
  plausible.on("close", () => visitor.end());
  // Both closed: nothing left to time
  let open = 2;
  const closed = () => {
    if (--open === 0) clearTimeout(idle);
  };
  visitor.on("close", closed);
  plausible.on("close", closed);
  visitor.pipe(plausible).pipe(visitor);
});
server.maxConnections = MOST_CONNECTIONS;
server.listen(8000, "0.0.0.0");

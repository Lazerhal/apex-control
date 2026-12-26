// Passes connections from this PC (the Cloudflare tunnel, and you) on to Plausible. A container
// that has a port on this PC can also reach the internet; this one can, so that Plausible itself
// can't. It passes the bytes as they are, so Plausible still sees Cloudflare's CF-Connecting-IP.
import net from "node:net";

// The page is public, so a connection that stops talking is closed, and only so many are open at
// once. The dashboard's live connection sends a heartbeat every 30 seconds, well inside this
const IDLE_MS = 120_000;
const MOST_CONNECTIONS = 500;

// allowHalfOpen: a caller that has sent all of its request and closed its side still gets the
// answer. Each side's end is passed on to the other by pipe()
const server = net.createServer({ allowHalfOpen: true }, (visitor) => {
  const plausible = net.connect({ port: 8000, host: "plausible", allowHalfOpen: true });
  const close = () => {
    visitor.destroy();
    plausible.destroy();
  };
  for (const socket of [visitor, plausible]) {
    socket.setTimeout(IDLE_MS, close);
    socket.on("error", close);
    socket.on("close", close);
  }
  visitor.pipe(plausible).pipe(visitor);
});
server.maxConnections = MOST_CONNECTIONS;
server.listen(8000, "0.0.0.0");

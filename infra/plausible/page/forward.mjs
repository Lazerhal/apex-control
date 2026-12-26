// Passes connections from this PC (the Cloudflare tunnel, and you) on to Plausible. A container
// that has a port on this PC can also reach the internet; this one can, so that Plausible itself
// can't. It passes the bytes as they are, so Plausible still sees Cloudflare's CF-Connecting-IP.
import net from "node:net";

const server = net.createServer((visitor) => {
  const plausible = net.connect(8000, "plausible");
  visitor.pipe(plausible).pipe(visitor);
  visitor.on("error", () => plausible.destroy());
  plausible.on("error", () => visitor.destroy());
  visitor.on("close", () => plausible.destroy());
  plausible.on("close", () => visitor.destroy());
});
server.listen(8000, "0.0.0.0");

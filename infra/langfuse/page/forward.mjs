// Passes connections from this PC on to Langfuse's page. A container that has a port on this PC can
// also reach the internet; this one can, so that Langfuse itself can't.
import net from "node:net";

const server = net.createServer((visitor) => {
  const langfuse = net.connect(3000, "web");
  visitor.pipe(langfuse).pipe(visitor);
  visitor.on("error", () => langfuse.destroy());
  langfuse.on("error", () => visitor.destroy());
  visitor.on("close", () => langfuse.destroy());
  langfuse.on("close", () => visitor.destroy());
});
server.listen(3000, "0.0.0.0");

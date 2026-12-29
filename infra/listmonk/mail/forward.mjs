// Listmonk's only way out: it passes Listmonk's connections to the mail server (SMTP_HOST,
// SMTP_PORT) and to nothing else. On Listmonk's network this container answers to the mail
// server's own name, so Listmonk's TLS goes all the way to the real server and its certificate
// still matches. The bytes pass as they are: this container never sees the mail or the login.
import net from "node:net";
import { Resolver } from "node:dns/promises";

// Taken exactly as written: compose gives the same value to the network alias Listmonk looks up,
// so a name in capitals or with spaces is refused here rather than changed
const HOST = process.env.SMTP_HOST || "";
const PORT = Number(process.env.SMTP_PORT);
// Docker's own name lookup would answer with this container (the name is its alias), so the real
// address comes from public resolvers. IPv4 only: Docker's networks here have no IPv6
const NAMESERVERS = ["1.1.1.1", "9.9.9.9"];
// The usual mail submission ports, and the ones some providers add for networks that block those
const PORTS = new Set([25, 465, 587, 2465, 2587]);
const IDLE_MS = 120_000;
// Per address, before the next one is tried: short, since Listmonk waits about 10 seconds in all
const CONNECT_MS = 4_000;
// Listmonk opens up to 10 at once to each SMTP server it has (its default): room for a few
const MOST_CONNECTIONS = 50;

const NAME = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;
if (!NAME.test(HOST) || !PORTS.has(PORT)) {
  console.error("SMTP_HOST must be the mail server's name in small letters, and SMTP_PORT one of 25, 465, 587, 2465, 2587");
  process.exit(1);
}

const resolver = new Resolver({ timeout: 5000, tries: 2 });
resolver.setServers(NAMESERVERS);

const server = net.createServer({ allowHalfOpen: true, pauseOnConnect: true }, (listmonk) => {
  let smtp;  // the connection to the mail server, once one is up
  let trying;  // the connection being tried before that
  let idle;
  const abort = () => {
    clearTimeout(idle);
    listmonk.destroy();
    trying?.destroy();
    smtp?.destroy();
  };
  // One timer for the pair: bytes either way keep both open
  idle = setTimeout(abort, IDLE_MS);
  listmonk.on("error", abort);
  // Listmonk gone: end the mail server's side, or stop trying to reach it
  listmonk.on("close", () => {
    if (smtp) smtp.end();
    else abort();
  });

  const connected = (socket) => {
    smtp = socket;
    const active = () => idle.refresh();
    listmonk.on("data", active);
    smtp.on("data", active);
    smtp.on("error", abort);
    smtp.on("close", () => {
      clearTimeout(idle);
      listmonk.end();
      // Listmonk gets a moment to close its side too, then the slot is freed anyway
      setTimeout(() => listmonk.destroy(), 10_000).unref();
    });
    listmonk.pipe(smtp).pipe(listmonk);
    listmonk.resume();
  };

  // The server's addresses in turn, until one takes the connection
  const attempt = (addresses, i) => {
    const socket = net.connect({ host: addresses[i], port: PORT, allowHalfOpen: true });
    trying = socket;
    let settled = false;  // one outcome per address, whether error or timeout comes first
    const failed = () => {
      if (settled) return;
      settled = true;
      socket.removeListener("connect", succeeded);
      socket.setTimeout(0);
      socket.destroy();
      trying = undefined;
      if (listmonk.destroyed) return;
      if (i + 1 < addresses.length) attempt(addresses, i + 1);
      else {
        console.error(`could not reach ${HOST} on port ${PORT}`);
        abort();
      }
    };
    const succeeded = () => {
      if (settled) return;
      settled = true;
      socket.setTimeout(0);
      trying = undefined;
      if (listmonk.destroyed) {
        socket.destroy();
        return;
      }
      connected(socket);
    };
    socket.setTimeout(CONNECT_MS, failed);
    socket.on("error", failed);  // stays: an error after the connect is ignored by the guard,
    socket.once("connect", succeeded);  // and connected() adds abort for those
  };

  resolver.resolve4(HOST).then(
    (answer) => {
      if (listmonk.destroyed) return;
      // No address would make connect() go to this container itself
      const addresses = (Array.isArray(answer) ? answer : []).filter((a) => net.isIPv4(a));
      if (!addresses.length) {
        console.error(`no address for ${HOST}`);
        abort();
        return;
      }
      attempt(addresses, 0);
    },
    () => {
      console.error(`could not look up ${HOST}`);
      abort();
    },
  );
});
server.maxConnections = MOST_CONNECTIONS;
server.listen(PORT, "0.0.0.0");

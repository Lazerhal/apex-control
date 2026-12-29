// Listmonk's only way out: it passes Listmonk's connections to the mail server (SMTP_HOST,
// SMTP_PORT) and to nothing else. On Listmonk's network this container answers to the mail
// server's own name, so Listmonk's TLS goes all the way to the real server and its certificate
// still matches. The bytes pass as they are: this container never sees the mail or the login.
import net from "node:net";
import { Resolver } from "node:dns/promises";

const HOST = (process.env.SMTP_HOST || "").trim().toLowerCase();
const PORT = Number(process.env.SMTP_PORT);
// Docker's own name lookup would answer with this container (the name is its alias), so the real
// address comes from public resolvers
const NAMESERVERS = ["1.1.1.1", "9.9.9.9"];
// The usual mail submission ports, and the ones some providers add for networks that block those
const PORTS = new Set([25, 465, 587, 2465, 2587]);
const IDLE_MS = 120_000;
const CONNECT_MS = 10_000;  // per address, before the next one is tried
const MOST_CONNECTIONS = 20;

const NAME = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;
if (!NAME.test(HOST) || !PORTS.has(PORT)) {
  console.error("SMTP_HOST must be the mail server's name, and SMTP_PORT one of 25, 465, 587, 2465, 2587");
  process.exit(1);
}

const resolver = new Resolver({ timeout: 5000, tries: 2 });
resolver.setServers(NAMESERVERS);

const server = net.createServer({ allowHalfOpen: true, pauseOnConnect: true }, (listmonk) => {
  let smtp;
  const abort = () => {
    clearTimeout(idle);
    listmonk.destroy();
    smtp?.destroy();
  };
  // One timer for the pair: bytes either way keep both open
  let idle = setTimeout(abort, IDLE_MS);
  listmonk.on("error", abort);
  listmonk.on("close", () => smtp?.end());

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
      // The server's addresses in turn, until one takes the connection
      const attempt = (i) => {
        const tried = net.connect({ host: addresses[i], port: PORT, allowHalfOpen: true });
        const next = () => {
          tried.destroy();
          if (listmonk.destroyed) return;
          if (i + 1 < addresses.length) attempt(i + 1);
          else {
            console.error(`could not reach ${HOST} on port ${PORT}`);
            abort();
          }
        };
        tried.setTimeout(CONNECT_MS, next);
        tried.once("error", next);
        tried.once("connect", () => {
          tried.setTimeout(0);
          tried.off("error", next);
          smtp = tried;
          const active = () => idle.refresh();
          listmonk.on("data", active);
          smtp.on("data", active);
          smtp.on("error", abort);
          smtp.on("close", () => {
            clearTimeout(idle);
            listmonk.end();
          });
          listmonk.pipe(smtp).pipe(listmonk);
          listmonk.resume();
        });
      };
      attempt(0);
    },
    () => {
      console.error(`could not look up ${HOST}`);
      abort();
    },
  );
});
server.maxConnections = MOST_CONNECTIONS;
server.listen(PORT, "0.0.0.0");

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
    (addresses) => {
      if (listmonk.destroyed) return;
      // No address would make connect() go to this container itself
      if (!addresses?.length || !net.isIPv4(addresses[0])) {
        console.error(`no address for ${HOST}`);
        abort();
        return;
      }
      smtp = net.connect({ host: addresses[0], port: PORT, allowHalfOpen: true });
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
    },
    () => {
      console.error(`could not look up ${HOST}`);
      abort();
    },
  );
});
server.maxConnections = MOST_CONNECTIONS;
server.listen(PORT, "0.0.0.0");

# SearXNG for Scout

Scout searches with this SearXNG. It listens on `127.0.0.1:8890` only, with JSON output on.
Do not publish it through the tunnel or a proxy, and do not change the port binding to
`0.0.0.0`. (8888 stays with Dozzle in `infra/monitoring`.)

Start it (once, then Docker restarts it after reboots):

```sh
cd ~/repos/apex-control/infra/searxng
umask 077
echo "SEARXNG_SECRET=$(openssl rand -hex 32)" > .env   # once; .env is not committed
docker compose up -d
```

Check it:

```sh
curl -s 'http://127.0.0.1:8890/search?q=test&format=json' | head -c 300
```

A JSON reply means Scout can use it. A 403 means JSON output is off: check `settings.yml` is
mounted. Stop it with `docker compose down` in this folder.

SearXNG passes each query on to public search engines. Sensitive questions (`/scout private`)
never reach it: Scout answers those offline with the local model.

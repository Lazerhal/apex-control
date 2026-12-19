# Langfuse, charts of the model calls

LiteLLM (`../litellm`) reports every model call to this: the task, model, tokens, time, cost and
the kind of error if it failed. Questions, answers and error texts are never sent: only the fields
listed in `../litellm/app/to_langfuse.py` are. Open it at <http://127.0.0.1:3900>, on this
PC only. Do not publish it through the tunnel or a proxy, and do not change the port binding to
`0.0.0.0`.

`model_runs` in APEX's database stays the record of what each call cost. Calls made while Langfuse
is down still work and are in `model_runs`, but can be missing here.

It takes about 1.5 to 2 GB of memory.

## Set up (once)

1. Make the keys. This prints eleven lines: save them in Bitwarden, with your email address filled
   in on the last one.

   ```sh
   for k in NEXTAUTH_SECRET SALT ENCRYPTION_KEY DB_PASSWORD CLICKHOUSE_PASSWORD REDIS_PASSWORD MINIO_PASSWORD; do echo "$k=$(openssl rand -hex 32)"; done; echo "LANGFUSE_PUBLIC_KEY=pk-lf-$(openssl rand -hex 16)"; echo "LANGFUSE_SECRET_KEY=sk-lf-$(openssl rand -hex 32)"; echo "LOGIN_PASSWORD=Lf-$(openssl rand -hex 12)"; echo "LOGIN_EMAIL="
   ```

2. Paste the eleven lines into `.env` in this folder (it is not committed):

   ```sh
   cd ~/repos/apex-control/infra/langfuse && (umask 077 && nano .env)
   ```

3. Add the two `LANGFUSE_` lines, the same ones, to LiteLLM's `.env`:

   ```sh
   cd ~/repos/apex-control/infra/litellm && nano .env
   ```

4. Start LiteLLM again, then Langfuse. In this order: LiteLLM makes the network they share. Models
   don't answer for about a minute.

   ```sh
   cd ~/repos/apex-control/infra/litellm && docker compose up -d --wait && cd ../langfuse && docker compose up -d --wait
   ```

5. Open <http://127.0.0.1:3900> and log in with `LOGIN_EMAIL` and `LOGIN_PASSWORD`. Ask Scout
   something: the call shows up under Tracing within a minute or so.

Docker starts it again after a reboot. The account, the project and its keys are made at the first
start. Nobody can sign up. `SALT` and `ENCRYPTION_KEY` must stay the same for as long as the data
lives.

## Check it

```sh
docker compose ps
curl -s http://127.0.0.1:3900/api/public/health
docker compose logs --tail 5 cleanup
```

The supervisor reports it when the page or its database stops answering, so also between a first
deploy and the end of step 4. It does not notice a worker or a cleanup that fails: if calls are
missing, or older than 90 days, look at `docker compose logs --tail 50 worker cleanup`.

## What is kept

Calls are deleted after 90 days: `cleanup/cleanup.mjs` does it once a day through Langfuse's API
(its own retention setting needs a paid license), and MinIO deletes its copies by itself. There is
no backup: after a loss, start again with step 4.

`docker compose down -v` deletes all of it. To switch Langfuse off for good, also take out the
`callbacks` line in `../litellm/app/config.yaml`, the `LANGFUSE_` lines in
`../litellm/docker-compose.yml`, and its page in `src/supervisor.py`.

## Why it is set up like this

- Langfuse itself, its databases and its worker can't reach the internet, and telemetry is off. Only
  `page`, a few lines that pass this PC's connections on to it, has a port.
- Images are pinned by digest, and all containers run without capabilities and with a memory limit.

Langfuse does not sign its images. To upgrade, pick a release that is at least a week old, check
<https://github.com/langfuse/langfuse/security/advisories>, and see that both places have the same
digest before putting it in `docker-compose.yml`, for `langfuse` and `langfuse-worker`:

```sh
docker buildx imagetools inspect ghcr.io/langfuse/langfuse:4.97.0 | grep -m1 Digest
docker buildx imagetools inspect docker.io/langfuse/langfuse:4.97.0 | grep -m1 Digest
```

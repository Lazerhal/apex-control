# Hermes, the local assistant

[Hermes Agent](https://github.com/NousResearch/hermes-agent) (Nous Research, MIT) on a free local model,
for cheap work that doesn't need Claude. It listens on `127.0.0.1:8642` only. Do not publish it through
the tunnel or a proxy, and do not change the port binding to `0.0.0.0`.

It has no Telegram bot of its own. Austin passes every message that isn't a command on to it, through
APEX's API (`src/hermes.py`), and shows its answer. Its answers are only text: nothing in them is run.

## What it can and can't do

Hermes's own security policy says that only the operating system can hold an agent in, not its settings.
So the sandbox is the container:

- It can reach LiteLLM and nothing else: not the internet, this PC, APEX's database, a repository, Ollama
  or Langfuse. `page` passes connections in from this PC, so that Hermes itself needs no way out.
- Its LiteLLM key works for one model, `agent`, which is `gpt-oss:20b` on this PC. What it is told can't
  go to an outside model.
- It runs as an ordinary user without any privileges. Only its data volume and `/tmp` can be written to.
- On top of that, only two of its tools are on: its own notes and a to-do list. Commands, files, code,
  web pages, messages, scheduled jobs and skills are off.

At each start it warns that its "terminal backend is 'local' (unsandboxed)". That means the container,
where the terminal tool is off as well.

The model is `gpt-oss:20b` because Hermes refuses a context under 64,000 tokens, and `qwen3:14b` stops at
40,960. With 64K context it takes about 14.3 GB of the GPU, so Ollama unloads `qwen3:14b` for it: after a
switch, the first answer takes some 5 to 40 seconds longer, and up to 90 when the disk is cold. While one of the two is answering, a question
for the other waits, so an answer from `agent` is cut off after 2 minutes.

It stores conversations and notes in its data volume. A conversation is deleted after about 90 days
without use; its notes stay.

## Set up (once)

1. Make the two keys, and save them in Bitwarden:

   ```sh
   echo "HERMES_API_KEY=$(openssl rand -hex 32)"; echo "LITELLM_HERMES_KEY=sk-$(openssl rand -hex 32)"
   ```

2. Add the `LITELLM_HERMES_KEY=...` line to LiteLLM's `.env`:

   ```sh
   cd ~/repos/apex-control/infra/litellm && nano .env
   ```

   If `ollama list` doesn't show `gpt-oss:20b`, run `ollama pull gpt-oss:20b` too (13 GB).

3. Give LiteLLM the new model and register the key. Models don't answer for about a minute:

   ```sh
   cd ~/repos/apex-control/infra/litellm && docker compose up -d --wait && docker compose exec litellm python /etc/litellm/keys.py
   ```

   It says `apex: ready`, `hermes: ready` and `claude: not set up` (fine: that one is optional).

4. Paste both lines into `.env` in this folder (it is not committed):

   ```sh
   cd ~/repos/apex-control/infra/hermes && (umask 077 && nano .env)
   ```

5. Start Hermes. The first time, it downloads about 5 GB:

   ```sh
   cd ~/repos/apex-control/infra/hermes && docker compose up -d --wait
   ```

   Docker starts it again after a reboot.

6. Paste the `HERMES_API_KEY=...` line into APEX's own `.env` too, so that Austin can ask it, and restart
   the API:

   ```sh
   cd ~/repos/apex-control && nano .env && sudo systemctl restart apex-api
   ```

## Check it

`docker compose ps` shows `hermes` as healthy, and this answers `"status": "ok"`:

```sh
curl -s http://127.0.0.1:8642/health
```

That doesn't ask the model anything. This does, and prints Hermes's answer:

```sh
docker compose exec hermes python3 -I -c 'import json, os, urllib.request as u; print(json.load(u.urlopen(u.Request("http://127.0.0.1:8642/v1/chat/completions", json.dumps({"messages": [{"role": "user", "content": "Who are you?"}]}).encode(), {"Authorization": "Bearer " + os.environ["API_SERVER_KEY"], "Content-Type": "application/json"})))["choices"][0]["message"]["content"])'
```

After a change to `app/config.yaml` or `app/SOUL.md` (who it is, and how it answers):
`docker compose restart hermes`. Changes that Hermes makes to its own copies are lost at each start.

To make it forget everything: `docker compose down -v`, then start it again.

## Upgrade

Releases come every few days, and security fixes with them. Pick one that is at least a week old and is
not covered by <https://github.com/NousResearch/hermes-agent/security/advisories>. Put its digest in
`docker-compose.yml`:

```sh
docker buildx imagetools inspect nousresearch/hermes-agent:v1.0.3
```

Run `docker compose up -d --wait`, then check its tools again: an upgrade can add new ones. `GET /v1/toolsets` (with the API key) must show
only `memory` and `todo` as enabled.

v1.0.3 was checked on 2026-12-19: it is newer than the fixes for all four published advisories.

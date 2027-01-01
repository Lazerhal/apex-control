# LiteLLM, the model router

APEX's model calls go through this, so that one place decides which models there are, and knows
each call's model, tokens, time and cost. It listens on `127.0.0.1:4000` only. Do not publish it through the tunnel or a proxy, and do not change the port binding to `0.0.0.0`.

| Name | What is behind it | For |
|---|---|---|
| `local` | `qwen3:14b` in Ollama on this PC | anything, private work included |
| `agent` | `gpt-oss:20b` in Ollama on this PC, with 64K context | Hermes (`../hermes`), private work included |
| `vision` | `qwen3-vl:8b-instruct` in Ollama on this PC | pictures and receipts (`src/vision.py`), private work included |
| `embed` | `qwen3-embedding:0.6b` in Ollama on this PC | vectors for APEX's semantic search (`src/semantic`), private work included |
| `nemotron` | NVIDIA's hosted Nemotron (free tier, 30 calls a minute) | non-sensitive work only |
| `claude` | `claude-sonnet-5-6` at Anthropic, **paid** | the nightly GPU backlog's sample jobs (`src/gpu_backlog`), once you set it up |

The models are in `app/config.yaml`, and `MODELS` and `EMBEDDING_MODELS` in `src/llm.py` must match the
ones APEX uses (`agent` and `claude`: `src/gpu_backlog`). There are no fallbacks between them: a question
for `local` or `agent`, a picture for `vision` or a text for `embed` must never end up at NVIDIA.
Questions, pictures, texts and answers are not stored or logged.

APEX uses its own key, which can only use `local`, `vision`, `agent`, `embed` and `nemotron` (chat,
embeddings and the model list), with a budget of $5 a month. Hermes has one for `agent` alone. All five
are free today. `claude` has a key of its own too, with a budget of $2 for good. The master key is for
setup only.

## Set up (once)

1. Make the keys. This prints five lines: save them in Bitwarden, with the real NVIDIA key
   filled in on the last one.

   ```sh
   for k in LITELLM_DB_PASSWORD LITELLM_SALT_KEY; do echo "$k=$(openssl rand -hex 32)"; done; for k in LITELLM_MASTER_KEY LITELLM_APEX_KEY; do echo "$k=sk-$(openssl rand -hex 32)"; done; echo "NVIDIA_API_KEY="
   ```

   It also needs the two `LANGFUSE_` keys from step 1 of `../langfuse/README.md`, and the
   `LITELLM_HERMES_KEY` from step 1 of `../hermes/README.md`.

2. Paste all eight lines into `.env` in this folder (it is not committed):

   ```sh
   cd ~/repos/apex-control/infra/litellm && (umask 077 && nano .env)
   ```

3. Let containers reach Ollama. It listens on this PC's `127.0.0.1`, which containers can't
   reach; this puts it on a socket file that only leads there:

   ```sh
   cd ~/repos/apex-control && sudo cp infra/apex-ollama.socket infra/apex-ollama.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now apex-ollama.socket
   ```

4. Start it and register APEX's key:

   ```sh
   cd ~/repos/apex-control/infra/litellm && docker compose up -d --wait && docker compose exec litellm python /etc/litellm/keys.py
   ```

   It says `apex: ready`, `hermes: ready` and `claude: not set up` (see below). Docker starts it again
   after a reboot.

5. Give APEX its key: put the same `LITELLM_APEX_KEY=...` line in `~/repos/apex-control/.env` and
   restart the API (`sudo systemctl restart apex-api`).

`LITELLM_SALT_KEY` must stay the same for as long as the database lives.

## Claude, for the nightly GPU backlog (paid, optional)

Until this is done there is no way from here to a paid model. What it is for, and its limits: the main
README, Nightly GPU backlog.

1. In the Claude Console (<https://platform.claude.com>), make a workspace "APEX backlog" with a spend
   limit of a few dollars a month, and an API key in it. Save the key in Bitwarden.
2. Make its LiteLLM key, and save that in Bitwarden too:

   ```sh
   echo "LITELLM_CLAUDE_KEY=sk-$(openssl rand -hex 32)"
   ```

3. Add both lines to `.env` in this folder (`ANTHROPIC_API_KEY=sk-ant-...` and
   `LITELLM_CLAUDE_KEY=sk-...`):

   ```sh
   cd ~/repos/apex-control/infra/litellm && nano .env
   ```

4. Start it with them and register the key. It says `claude: ready`.

   ```sh
   cd ~/repos/apex-control/infra/litellm && docker compose up -d --wait && docker compose exec litellm python /etc/litellm/keys.py
   ```

5. Add the same `LITELLM_CLAUDE_KEY=...` line and `GPU_BACKLOG_CLAUDE=true` to `~/repos/apex-control/.env`,
   then:

   ```sh
   cd ~/repos/apex-control && nano .env && sudo systemctl restart apex-api
   ```

6. Ask it one question. It costs under a cent, and says so:

   ```sh
   cd ~/repos/apex-control && .venv/bin/python -m src.gpu_backlog check --claude
   ```

To stop: `GPU_BACKLOG_CLAUDE=false`, and restart the API. To go past $2 in all, raise both
`GPU_BACKLOG_CLAUDE_TOTAL_USD` in APEX's `.env` and `max_budget` in `app/keys.py`, then run step 4 again.

LiteLLM's prices for `claude` are written in `app/config.yaml`, since it takes a model it doesn't know for
free and its budgets then don't hold. They must match `src/ledger/prices.py` (a test checks it).

## Check it

```sh
docker compose ps
curl -s http://127.0.0.1:4000/health/liveliness
docker compose exec db psql -U litellm -d litellm -c 'select "startTime", model_group, status, prompt_tokens, completion_tokens, spend, request_duration_ms from "LiteLLM_SpendLogs" order by "startTime" desc limit 10'
```

Every `docker compose` command here needs all eight lines in `.env`. A setup from before Hermes lacks
`LITELLM_HERMES_KEY`: add it first, as `../hermes/README.md` says. One from before Langfuse also lacks the
two `LANGFUSE_` keys (`../langfuse/README.md`).

After a change to `app/config.yaml`: `docker compose restart litellm`. After a change to
`app/keys.py`: run step 4 again. To replace APEX's key, put the new one in Bitwarden and `.env`,
then do steps 4 and 5 again. The old key stops working at once.

The database holds only keys and call logs (kept 90 days), so it has no backup: after a loss,
start again with step 4.

It reports each call to Langfuse on this PC, see `../langfuse`. `app/to_langfuse.py` does that, and
sends only the fields listed in it. Don't use LiteLLM's own `langfuse_otel` instead: it sends error
texts, which can quote a question, and goes to Langfuse's cloud when no address is set.

## Why it is locked down like this

LiteLLM has had many security holes, most of them in the admin parts, and in March 2026 two of its
PyPI releases held malware. So:

- It runs from the signed container image, pinned by digest, never from PyPI.
- The admin login, the API docs, telemetry and adding models at run time are off.
- It runs as `nobody`, without capabilities, and its database has no way out or in.

To upgrade, pick a release that is at least a week old, check
<https://github.com/BerriAI/litellm/security/advisories>, and verify the signature before putting
the new digest in `docker-compose.yml` (`cosign`: <https://github.com/sigstore/cosign>):

```sh
cosign verify --certificate-identity https://github.com/BerriAI/project-releaser/.github/workflows/release.yml@refs/heads/main --certificate-oidc-issuer https://token.actions.githubusercontent.com ghcr.io/berriai/litellm-non_root:v1.108.30
```

Its output has the digest (`docker-manifest-digest`). v1.111.0 and later have no `-non_root`
image: there the normal `litellm` image runs as a normal user.

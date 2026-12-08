# apex-control

The main APEX application. Contains the FastAPI backend, Next.js dashboard, background workers, APScheduler, Telegram bot, model router, doc engine, machine control, UPS safety, and integration ingestors.

**See [apex-core](https://github.com/Lazerhal/apex-core) for shared schemas and tooling.**

## Services
- `src/api/` — FastAPI REST API
- `src/worker/` — Background job workers
- `src/scheduler/` — APScheduler with SQLAlchemyJobStore
- `src/telegram_bot/` — Telegram control interface
- `src/model_router/` — AI model routing and cost tracking
- `src/doc_engine/` — Markdown parser, validator, sync engine
- `src/machine_control/` — Build node mode switching
- `src/power_safety/` — UPS monitoring and safe shutdown
- `src/ingestors/` — External service data collectors
- `src/dashboard/` — Next.js frontend (panelised)
- `src/forge_worker/` — Forge worker: builds queued change requests with headless Claude Code

## Forge worker

Takes queued change requests oldest first, one at a time. For `model=claude` it makes a
worktree and `forge/<KEY>-<n>` branch from fresh `origin/<primary branch>`, runs `claude -p` in
it under the rules in `~/repos/.claude/settings.json`, and moves the request to `review` when a
PR is open or `failed` with the reason. `nemotron` and `local` are not supported yet.

It reads only its own `FORGE_*` settings (see `infra/forge-worker.env.example`), never `.env`.

Install (once, by hand):

```sh
mkdir -p ~/.config/apex
cp infra/forge-worker.env.example ~/.config/apex/forge-worker.env
chmod 600 ~/.config/apex/forge-worker.env   # then set FORGE_DATABASE_URL in it
sudo cp infra/apex-forge-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now apex-forge-worker
journalctl -u apex-forge-worker -f
```

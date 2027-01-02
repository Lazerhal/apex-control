# APEX runbook: restarts, outages, restores

For when something is down. Find what you see in the table, go to that section, and copy the
commands top to bottom. They run in the Ubuntu (WSL) window on the PC unless a step says PowerShell
or Phone.

This page is public on GitHub, so you can read it on your phone while the PC is off. It holds no
passwords: those are in Bitwarden.

- **Never paste `.env`, a key or a token into a chat**, also when asking Claude for help. Error
  lines are fine.
- **Warning** stands above every command that deletes or overwrites something. Read it first.
- What was never tried on the real PC is listed at the end, with [drills](#drills).

## What do you see?

Three quick tests from the phone tell most of it. Send Austin `/help`, then `/status`, then open the
dashboard.

| What you see | What it usually is | Go to |
| --- | --- | --- |
| Austin answers, the dashboard doesn't open | The tunnel (Cloudflare error 1033) or the dashboard (error 502) | [1](#1-the-dashboard-wont-open) |
| `/help` gets no answer, the dashboard works | Austin himself | [2](#2-austin-is-silent) |
| Neither answers | The PC is off or frozen, WSL stopped, or the internet is out | [5](#5-the-pc-froze-or-lost-power) |
| `/help` works, `/status` says "Could not reach APEX API" or "Error fetching status" | The API or the database | [3](#3-the-database-or-the-api-is-down) |
| It broke right after a deploy | The deploy | [4](#4-a-deploy-went-wrong) |
| It broke right after you changed `.env` | A typo in `.env` | [4](#a-bad-env) |
| Every address fails: the dashboard, the status page, the newsletter pages | The tunnel | [6](#6-the-tunnel-is-down) |
| Hermes, `/scout private` or pictures get no answer or "the GPU is paused" | The GPU or the local models | [7](#7-the-gpu-or-the-local-models-hang) |
| "No space left on device", or an alert about disk space | The disk | [8](#8-the-disk-is-full) |
| "Login expired", "unauthorized", 401 or 403 from one service | A key ran out | [9](#9-a-key-or-a-login-ran-out) |
| The supervisor says a backup failed or is old | The backup | [10](#10-a-backup-failed) |
| Data is gone or wrong | | [Restores](#restores) |

GearGame Daily and DIY Cutlist run at their own hosts. They stay up when this PC is down; only their
visitor counts and the newsletter sign-up wait for it.

### One command that checks everything

On the PC. It changes nothing, and takes up to a minute and a half:

```sh
cd ~/repos/apex-control && .venv/bin/python -m src.supervisor --dry-run
```

`All is well` means that the services, the API, the dashboard, the database, the models' router, the
scheduled jobs and last night's backup are fine. It doesn't look at the public addresses or the GPU.
Otherwise it names each problem. Run it again after every fix: it is the "did it work" of this page.

If that command itself fails, look at the parts:

```sh
systemctl --no-pager list-units --all 'apex-*' cloudflared.service docker.service ollama.service
docker ps -a --format 'table {{.Names}}\t{{.Status}}'
```

### What you can do from the phone

| Where | What |
| --- | --- |
| Austin | `/pause` and `/resume`, `/gpu` and `/gpu clear`, `/ups`, `/forge status`, `/approvals`. `/reboot`, then `/approve A-n`, then the `/confirm` line within 60 seconds, restarts the PC. Needs the API. |
| The Claude app | The PC session can look at logs and states, and deploys after "deploy APX". It uses no sudo, so most restarts here need you at the PC. |
| Coolify's dashboard | Restart the database. Needs the tunnel. |
| Uptime Kuma and Dozzle | What is up, and the containers' logs. Need the tunnel. |
| GitHub | Revert a PR ([4](#4-a-deploy-went-wrong)). |

Sentinel helps by itself: every 20 minutes the supervisor restarts a stuck API or dashboard, and the
API, Austin, the dashboard or the Forge worker when they gave up. Each at most once in 6 hours, and
Austin says so. So after a small hiccup, waiting 25 minutes is a fair first step on the phone. It
doesn't help while the database is down, while APEX is paused, or after one of its restarts failed (then
Austin gives you the line to run).

### The services

| Name | What it is | Restarting it interrupts |
| --- | --- | --- |
| `apex-api` | The API and every scheduled job | Running jobs; they are marked as cut off |
| `apex-bot` | Austin | Nothing |
| `apex-dashboard` | The dashboard | Nothing |
| `apex-forge-worker` | Builds `/forge` requests | The build that is running: it fails, queue it again |
| `apex-forge` | Forge, the Claude you chat with in Telegram | What it is doing |
| `apex-rc` | Remote Control, the PC session in the Claude app | What it is doing |
| `cloudflared` | The tunnel | All public addresses, for seconds |
| `ollama`, `apex-ollama.socket` | The local models, and the containers' way to them | The answer being written |
| `docker` | The database, Coolify and every container | Everything |

One restart, and its last lines if it doesn't come back (put the name in place of `apex-api`):

```sh
sudo systemctl restart apex-api && sleep 10 && systemctl is-active apex-api
journalctl -u apex-api -n 40 --no-pager
```

## 1. The dashboard won't open

**Check.** The number Cloudflare shows says where to look: **1033** is the tunnel
([6](#6-the-tunnel-is-down)); **502** means that the tunnel works and the dashboard doesn't. A page
that asks you to sign in is Cloudflare Access doing its job. On the PC:

```sh
curl -s -m 20 -o /dev/null -w '%{http_code} dashboard\n' http://127.0.0.1:3000/login
curl -s -m 20 -w '\n%{http_code} API\n' http://127.0.0.1:8001/health
```

`200 dashboard` and `200 API` mean both run, so it is the tunnel. `000` means not running.

**Fix.**

```sh
sudo systemctl restart apex-api apex-dashboard
```

If the log (`journalctl -u apex-dashboard -n 40 --no-pager`) says that it can't find a production
build, a build was cut off. Build it again. The supervisor is off meanwhile, or Sentinel restarts the
dashboard halfway through:

```sh
sudo systemctl stop apex-supervisor.timer apex-supervisor.service
cd ~/repos/apex-control/src/dashboard && npm ci && npm run build && sudo systemctl restart apex-dashboard && sudo systemctl start apex-supervisor.timer && echo BUILT
```

**It worked** when the login page opens on your phone.

**Ask Claude** when the build fails (no `BUILT`), or pages open but stay empty. Paste the last 40 log
lines. Without `BUILT` the supervisor is still off: once the dashboard works, start it again with
`sudo systemctl start apex-supervisor.timer`.

**From the phone:** wait for Sentinel, or ask the PC session to look.

## 2. Austin is silent

**Check.** Only commands come from Austin himself: a plain message goes to Hermes, so use `/help`.
If Telegram itself is down, nothing here helps. On the PC:

```sh
systemctl is-active apex-bot; journalctl -u apex-bot -n 40 --no-pager
```

**Fix.**

```sh
sudo systemctl restart apex-bot
```

- The log says `Unauthorized` or `InvalidToken`: the bot's token no longer works
  ([9](#9-a-key-or-a-login-ran-out)).
- The log says `Conflict`: a second copy of Austin is running somewhere. Close it.
- "Unknown command" right after a deploy: the bot wasn't restarted. The line above does it.

**It worked** when `/help` answers. What you sent him while he was down may not be carried out: send
it again.

**Ask Claude** when it stops again within minutes.

**From the phone:** the dashboard does most of what Austin does, approvals included.

## 3. The database or the API is down

APEX's database is a container that Coolify runs. In the commands below `DB` is its name. Set it once
in each new window:

```sh
export DB=${APEX_DB_CONTAINER:-lbkx3r75w3gyostpl87xq2yc}
```

**Check.**

```sh
docker ps -a --filter "name=$DB" --format '{{.Names}}  {{.Image}}  {{.Status}}'
docker exec "$DB" sh -c 'pg_isready -U "$POSTGRES_USER"'
curl -s -m 20 http://127.0.0.1:8001/health; echo
```

`accepting connections` means that the database is fine: then it is the API (its `ok` only says that
it runs, not that it reaches the database). No line at all from the
first command: the container has another name now. Look for it with
`docker ps -a | grep -i -E 'postgres|pgvector'` and set `DB` to it.

**Fix the database.** One step, then look again, before the next one:

1. `docker restart "$DB"`, wait a minute, and run the check again. "Starting up" or "recovery" in
   `docker logs --tail 30 "$DB"` after a power cut is normal: give it a few minutes.
2. If Docker itself doesn't answer: `sudo systemctl restart docker`. Every container restarts.
3. If the log says "No space left on device": [8](#8-the-disk-is-full) first.

**Fix the API.**

```sh
sudo systemctl restart apex-api apex-bot && sleep 10 && curl -s -m 20 http://127.0.0.1:8001/health; echo
journalctl -u apex-api -n 40 --no-pager
```

**It worked** when `/status` answers with your projects.

**Stop and ask Claude** when the database's log says `PANIC`, `corrupt`, `invalid page` or that its
files are for another version. Don't delete or recreate the database in Coolify, and don't change its
image: the data could go with it. The way back is a [restore](#restores).

**From the phone:** Coolify's dashboard, APEX's database, **Restart**.

## 4. A deploy went wrong

`apex-deploy` makes a backup, saves a copy of `.env`, gets the new code, changes the database
(a "migration", only when the PR has one), and restarts.

**First, find the version from before.** This only reads:

```sh
cd ~/repos/apex-control && git reflog --date=format:'%b %d %H:%M' -30
```

The newest line that says `merge` (or `pull`) is this deploy, with its time. The line **under** it starts
with the version from before, with two exceptions:

- **That line says `checkout`:** you went back a version earlier. Take the newest line that says
  `checkout: moving from main to`.
- **The deploy before this one stopped halfway:** its version never fully ran. Take the line under that
  deploy's own line.

Put it in place of `put-it-here`, and do this again in every new window:

```sh
export OLD=put-it-here
git log -1 --format='%h %cd %s' ${OLD:?} && git diff --name-only --diff-filter=A ${OLD:?} main -- src/db/migrations/versions
```

It names the older version. If nothing follows, there was **no migration**. Each file that follows is
one migration.

**Then keep the backup from before.** `apex-deploy` made it just before the deploy, but files are named by
the day, so the next good backup that day replaces it. In the list, take the newest one that is **older
than the deploy**, and put its day in place of `put-the-day-here`. After a deploy that stopped, that can be
one like `apex-2027-01-31-earlier-1.dump`: then put `2027-01-31-earlier-1` there.

```sh
ls -lt --time-style='+%b %d %H:%M' /mnt/f/APEX-backups/apex-*.dump | head -14
export GOOD=/mnt/f/APEX-backups/apex-put-the-day-here.dump
mkdir -p /mnt/f/APEX-backups/keep && cp "${GOOD:?}" /mnt/f/APEX-backups/keep/before-deploy-$(date +%F-%H%M%S).dump && echo KEPT
```

**The deploy itself stopped with an error?** Don't restart anything, and give Claude the last lines. The
last one that starts with `==` says what runs now:

- **Up to `== Migrate`:** the old version, everywhere. A migration that stopped halfway has undone itself.
- **`== Restart` or `== Build dashboard`:** the new version, in the API and Austin. The dashboard is still
  the old one, or doesn't open.
- **`== Status`:** the new version, everywhere, but a service doesn't run. The lines under it name which.

Once the cause is fixed, say "deploy APX" again. It says "The last deploy stopped before it was done", and
does every step after the backup again, with whatever was merged since.

### Back to the version before, without a migration

**From the phone,** when it can wait for the checks (about half an hour): open the PR on GitHub,
**Revert**, merge the new PR when its checks pass, and say "deploy APX".

**On the PC, now:**

```sh
sudo systemctl stop apex-supervisor.timer apex-supervisor.service
cd ~/repos/apex-control && git switch --detach ${OLD:?} && .venv/bin/python -m pip install -q -r requirements.txt \
  && cd src/dashboard && npm ci && npm run build \
  && sudo systemctl restart apex-api apex-bot apex-dashboard apex-forge-worker \
  && sudo systemctl start apex-supervisor.timer && echo WENT BACK
```

The supervisor is off during the build, or Sentinel restarts the dashboard halfway through. Without
`WENT BACK`, a step failed and nothing was restarted: stop and ask Claude. That is also so when it says
that local changes would be overwritten. Don't restart the PC or a service meanwhile: the folder may
already be on the older version, and a restart would start that one half prepared. The supervisor stays
off for the same reason. Once all works, `sudo systemctl start apex-supervisor.timer`.

**It worked** when the [check of everything](#one-command-that-checks-everything) says all is well.

**Before the next deploy,** once the fix is merged, put the folder back on main, with its packages:

```sh
cd ~/repos/apex-control && git switch main && .venv/bin/python -m pip install -q -r requirements.txt && echo READY
```

**After that deploy,** do by hand what it may skip. It builds and restarts only what the fix itself
touches, and the rest would stay on the older version:

```sh
sudo systemctl stop apex-supervisor.timer apex-supervisor.service
cd ~/repos/apex-control/src/dashboard && npm ci && npm run build \
  && sudo systemctl restart apex-api apex-bot apex-dashboard apex-forge-worker \
  && sudo systemctl start apex-supervisor.timer && echo ALL NEW
```

Without `ALL NEW`, ask Claude. The supervisor is then still off, as above.

You don't need this block when the deploy you went back from had stopped with an error: the next one then
does every step again by itself.

### Back to the version before, when a migration already ran

**Don't press Revert on GitHub for this one.** It takes the migration's file away while the database
still says that it ran, and every deploy after that stops with `Can't locate revision`. Ask Claude
for a revert that keeps the file.

Take these in order, and stop at the first that works:

1. **Only the code goes back.** Most migrations just add a table or a column, and the older version
   doesn't mind those. Do the steps for the PC above and leave the database alone.

2. **The older version fails because of the database.** Then the migration is undone, which needs the
   new version's file. First ask the older version which migration was its last. This only reads, from a
   copy in a temporary folder:

   ```sh
   cd ~/repos/apex-control && T=$(mktemp -d) && git archive ${OLD:?} alembic.ini src/db/migrations | tar -x -C "$T"
   export LAST=$(cd "${T:?}" && ~/repos/apex-control/.venv/bin/python -m alembic heads | cut -d' ' -f1); echo "${LAST:?}"
   ```

   It shows one code of letters and numbers. No code: stop and ask Claude.

   **Warning: the next block deletes what the newer migrations added, with everything stored in it
   since.** Ask Claude what that is before you run it. It also needs the kept backup from above. It goes
   back to exactly that code, never further:

   ```sh
   cd ~/repos/apex-control && git switch main && .venv/bin/python -m pip install -q -r requirements.txt \
     && sudo systemctl stop apex-supervisor.timer apex-supervisor.service apex-bot apex-forge-worker apex-api \
     && .venv/bin/python -m alembic downgrade ${LAST:?} && .venv/bin/python -m alembic current && echo UNDONE
   ```

   It ends with the same code and `UNDONE`.

   Then go back with the steps for the PC above. They also start the supervisor again.

3. **The migration damaged what was there.** Restore the kept backup
   ([the database](#the-database)), with the older version in place. In its step 1, set `DUMP` to the
   `before-deploy-` file in `/mnt/f/APEX-backups/keep`, not to the day's own file: a later backup that day
   may have replaced that one. Everything since the deploy is lost.

### A bad .env

The API and Austin don't start after a change to `.env`: the log names the setting, without its value.

```sh
journalctl -u apex-api -n 30 --no-pager
nano ~/repos/apex-control/.env
```

Every deploy saves a copy, kept 30 days. This shows the newest, then the names that differ (never
the values):

```sh
ls -lAt /mnt/f/APEX-backups/env | head -4
export COPY=/mnt/f/APEX-backups/env/put-the-name-here
diff <(grep -oE '^[A-Za-z0-9_]+=' ~/repos/apex-control/.env | sort) <(grep -oE '^[A-Za-z0-9_]+=' "$COPY" | sort)
```

**Warning: this replaces your `.env`,** so keys added since that copy are gone from it. The one you
have now is kept beside it as `.env.broken-` and the time (git ignores it): delete that once all works.

```sh
cd ~/repos/apex-control && test -s "$COPY" && cp -p .env .env.broken-$(date +%H%M%S) && cat "$COPY" > .env && sudo systemctl restart apex-api apex-bot && echo PUT BACK
```

Without `PUT BACK`, look at `ls -lA .env*`: nothing is replaced unless `$COPY` names a real file.

## 5. The PC froze or lost power

**From the phone:** if Austin still answers, `/reboot` is the clean way. If nothing answers, somebody
has to be at the PC. Nothing outside the PC tells you that it is off: Uptime Kuma runs on it too.

**At the PC.**

1. Frozen: try Ctrl+Alt+Del first. Else hold the power button for 10 seconds, then switch it on.
2. **Sign in to Windows.** APEX only starts after that, about 90 seconds later.
3. After five minutes, send `/help` to Austin.

**Austin stays silent?** Open the Ubuntu window, which also starts WSL. Then:

```sh
systemctl is-system-running; systemctl --no-pager --failed
docker ps -a --format 'table {{.Names}}\t{{.Status}}'
```

Start what failed (`sudo systemctl restart` and its name). For a container that says `Exited`, run
`docker start` and its name. Only Listmonk's `uploads` is meant to be like that: it runs once at each
start.

**WSL itself doesn't react?** In PowerShell:

**Warning: this stops everything in WSL at once,** builds included. The database repairs itself at
the next start, but use it only when Ubuntu doesn't react.

```powershell
wsl --shutdown
wsl -l -v
```

Then open Ubuntu again and wait five minutes.

**After any power cut,** once it runs:

```sh
sudo systemctl restart apex-rc
cd ~/repos/apex-control && .venv/bin/python -m src.supervisor --dry-run
```

- The PC session loses its connection in an outage. The first line brings it back.
- `/forge status`: a build that was running has failed. Queue it again.
- `/ups`: after a safe shutdown by the UPS, APEX stays paused until you send `/resume`.
- On Windows: LibreHardwareMonitor and OpenRGB (with its server) run again? Never start SignalRGB
  beside LibreHardwareMonitor: together they froze the PC twice.

**It worked** when the check says all is well and the Machine page shows fresh readings.

**Ask Claude** when it freezes again within days, or when a service won't start.

**Switching it off on purpose?** `/shutdown`, or stop it cleanly and then use Windows' own menu. Never
`docker stop` for this: a container stopped by hand stays down after the restart.

```sh
sudo systemctl stop apex-supervisor.timer apex-bot apex-forge-worker apex-api && sudo systemctl stop docker.socket docker
```

## 6. The tunnel is down

**Check.** All public addresses fail (error 1033), and Austin still answers: he doesn't need the
tunnel. On the PC:

```sh
systemctl is-active cloudflared
curl -sI https://www.cloudflare.com | head -1
sudo journalctl -u cloudflared -n 30 --no-pager
```

No answer to the second line: your internet is out. Wait for it, then
`sudo systemctl restart apex-rc`.

**Fix.**

```sh
sudo systemctl restart cloudflared && sleep 10 && sudo journalctl -u cloudflared --since '1 min ago' --no-pager | grep -c 'Registered tunnel connection'
```

**It worked** when that prints 1 or more (usually 4) and the dashboard opens on your phone.

- "Failed to read token file" or "token is not valid": do steps 2 to 5 of
  [Rotating the Cloudflare tunnel token](README.md#rotating-the-cloudflare-tunnel-token).
- Only one address fails: the tunnel is fine. Its route is gone in Cloudflare, or the program behind
  it is down (`docker ps -a`).

**Ask Claude** when it is active and still prints 0. Cloudflare's own status page is worth a look first.

**From the phone:** the Cloudflare dashboard shows whether the tunnel is healthy. The restart needs
the PC.

## 7. The GPU or the local models hang

**From the phone first:** `/gpu`. It says what runs, what waits and why. A hold (gaming, or the UPS)
ends with `/gpu clear`. If nothing is held and the line doesn't move, go to the PC.

**Check.** One after the other; the one that fails or hangs is where it is:

```sh
timeout 20 nvidia-smi
timeout 20 ollama ps
curl -s -m 20 http://127.0.0.1:4000/health/liveliness; echo
curl -s -m 20 http://127.0.0.1:8642/health; echo
```

They are the card, the local models, the models' router (LiteLLM) and Hermes.

**Fix.**

| What failed | Do |
| --- | --- |
| `nvidia-smi` hangs or sees no card | Press Win+Ctrl+Shift+B: Windows restarts the screen driver. Still nothing: restart Windows. |
| `ollama ps` | `sudo systemctl restart ollama` |
| The check of everything names "the model router's way to Ollama" | `sudo systemctl restart apex-ollama.socket` |
| It answers, but not `100% GPU` | Something else fills the card. Close games, then `sudo systemctl restart ollama`. |
| LiteLLM | `cd ~/repos/apex-control/infra/litellm && docker compose restart litellm` |
| LiteLLM says a model's key or budget is refused | Step 4 in [its README](infra/litellm/README.md) registers the keys again |
| Hermes | `cd ~/repos/apex-control/infra/hermes && docker compose restart hermes` |
| Images (from Stage 7 on) | `sudo systemctl restart apex-images.socket`, and `journalctl -u apex-comfyui -n 50 --no-pager` |

**It worked** when this gives a sentence:

```sh
timeout 180 ollama run qwen3:14b "Say hello in five words."
```

**Ask Claude** when the card disappears more than once, or a model stops halfway every time.

## 8. The disk is full

**Check.** `/` is WSL's disk, which is one big file on `C:`. `F:` holds the backups.

```sh
df -h / /mnt/c /mnt/f
docker system df
```

**Fix.** These only remove what can be made again. The two Docker lines ask first:

```sh
sudo journalctl --vacuum-size=500M
docker builder prune
docker image prune
npm cache clean --force
```

**Warning: never add `--volumes` or `-v`, and never run `docker volume prune`** or
`docker compose down -v`. Volumes are the data: the database, the newsletter lists, the visits.

Still over 90%? This finds the biggest folders. Delete none of them by hand before asking Claude:

```sh
sudo du -xh --max-depth=3 / 2>/dev/null | sort -h | tail -25
ollama list
```

`ollama rm` and a model's name removes a model; `ollama pull` gets it back.

- **`C:` is full and `/` isn't:** WSL's file doesn't shrink when you delete things in it. Free space
  in Windows (Settings, System, Storage) and ask Claude about making WSL's file smaller.
- **`F:` is full:** the nightly backups remove their own after 14 days. Look in
  `/mnt/f/APEX-backups/keep` for the copies made by the steps here: nothing but you deletes those.

**It worked** when `df` shows under 85%, which also ends Austin's alert. Then restart what stopped: the
database first ([3](#3-the-database-or-the-api-is-down)), then the API.

## 9. A key or a login ran out

Put every new key in Bitwarden first, then in its place. Edit with `nano`, which shows it only to you,
then restart what the table says.

| What stops | New one | Where it goes, then |
| --- | --- | --- |
| `/today`, `/inbox`, Search Console, GA4 | `cd ~/repos/apex-control && .venv/bin/python scripts/google_auth.py` | It saves the login itself |
| Claude Code: Forge, builds, the PC session | `claude`, then `/login` | Restart `apex-forge-worker`, `apex-forge` and `apex-rc` |
| Grok reviews, `/scout live` | `grok login` | Nothing |
| The Integrations page's GitHub part, Grok's comments | `gh auth login` | Nothing |
| The Forge worker can't push or open PRs | `GH_CONFIG_DIR=~/.config/apex/forge-gh gh auth login --insecure-storage`, as the worker's own account | Restart `apex-forge-worker` |
| Austin: `Unauthorized` | BotFather, `/mybots`, the bot, API Token | `TELEGRAM_BOT_TOKEN` in `.env`; restart `apex-api` and `apex-bot`. Uptime Kuma's Telegram notification uses it too |
| The off-site backup: Google refuses | `sudo rclone --config /etc/apex-backup/rclone.conf config reconnect gdrive:` | `sudo systemctl start apex-backup-offsite` |
| The tunnel | Cloudflare | [The README's steps](README.md#rotating-the-cloudflare-tunnel-token) |
| Nemotron | NVIDIA's site | `NVIDIA_API_KEY` in `infra/litellm/.env`; there, `docker compose up -d --wait` |
| Railway, Render, Supabase, Anthropic costs | [Service ingestors](README.md#service-ingestors) says where and how narrow | `.env`; restart `apex-api` |
| Sentry, Plausible, PostHog findings | [Findings](README.md#findings-from-sentry-and-plausible) | `.env`; restart `apex-api` |
| Stripe, Gumroad income | [Income](README.md#income-ledger) | `.env`; restart `apex-api` |
| Newsletter mail | Resend, a key for that domain only | Listmonk's settings, SMTP |
| Newsletter drafts (from Stage 7 on) | Listmonk, Users, the API user `apex` | `LISTMONK_API_TOKEN` in `.env`; restart `apex-api` |
| The Claude connector (from Stage 7 on) | The README's "Claude connector" | `.env`; restart `apex-api` |

Two things are fixed for good: `LITELLM_SALT_KEY`, and the `SALT`, `ENCRYPTION_KEY`, `SECRET_KEY_BASE`
and `TOTP_VAULT_KEY` of Langfuse and Plausible. A new one makes the stored data unreadable.

**It worked** when the Integrations page, or the command that failed, reads again. Most jobs run again
within half an hour.

**A key leaked?** Make the new one first, put it in place, then delete the old one where it was made.

## 10. A backup failed

**Check.**

```sh
ls -lht /mnt/f/APEX-backups/apex-*.dump | head -3
journalctl -u apex-backup -n 20 --no-pager
cat /var/lib/apex-backup/offsite.json; echo
```

**Fix.** If `F:` can't be read, `sudo mount -t drvfs F: /mnt/f` brings it back when it dropped out of
WSL. Then run both again.

**Warning: a good backup replaces today's earlier one** (one that fails leaves it as it was). So don't run
this when the data itself looks wrong: today's dump may be the last one from before. Ask Claude first.

```sh
sudo systemctl start apex-backup && sudo systemctl start apex-backup-offsite && echo BOTH RAN
```

**It worked** when it says `BOTH RAN`, and the check above shows a newest dump with the time of just now and
`"result": "ok"`. Look at the dump's time as well: the off-site copy also takes yesterday's, and then says
`ok` too. What the off-site messages mean is in [its README](infra/backup/README.md).

## Restores

### What is backed up, and where

Every night at 3:00, kept 14 days:

| What | On F: | On Google Drive, encrypted |
| --- | --- | --- |
| APEX's database | `/mnt/f/APEX-backups/apex-DAY.dump` | yes |
| APEX's `.env` (saved at each deploy, 30 days) | `/mnt/f/APEX-backups/env/` | the newest |
| Coolify: its database, settings and keys | encrypted, `coolify-DAY.tar.gz` | yes |
| Listmonk: lists, campaigns, pictures, `.env` | encrypted, `listmonk-DAY.tar.gz` | yes |
| Plausible: accounts, visits, `.env` | encrypted, `plausible-DAY.tar.gz` | yes |

`F:` is a disk in the same PC. Against fire or theft only Google Drive helps, and only with the key
in Bitwarden ("APEX backup key").

### Get the files

In the commands, put the day you want in place of `put-the-day-here`, written like in the list:
year-month-day.

**From F:.** The database's dump is plain, so nothing to get. For an encrypted one, list them and
take one:

```sh
sudo rclone --config /etc/apex-backup/rclone.conf lsf apex-local:
mkdir -p ~/restore && chmod 700 ~/restore && sudo rclone --config /etc/apex-backup/rclone.conf copy apex-local:listmonk-put-the-day-here.tar.gz ~/restore && sudo chown -R "$USER": ~/restore
```

**From Google Drive.** One folder a day, everything in it:

```sh
sudo rclone --config /etc/apex-backup/rclone.conf lsf apex-offsite:
test -z "$(ls -A ~/restore 2>/dev/null)" && mkdir -p ~/restore && chmod 700 ~/restore && sudo rclone --config /etc/apex-backup/rclone.conf copy apex-offsite:put-the-day-here ~/restore && sudo chown -R "$USER": ~/restore \
  && cd ~/restore && sha256sum -c SHA256SUMS && echo ALL GOOD
```

It has to end with `ALL GOOD`. When nothing at all happens, `~/restore` still holds files from an earlier
time: move them away or delete them first, or you could restore the wrong day. `~/restore` then holds keys and passwords, so delete
it when you are done (**warning:** this deletes the folder): `rm -rf ~/restore`.

### The database

This puts the backup **beside** the live database first, and swaps the two only once it looks right.
The old one is kept, so each step can be taken back. APEX is down from step 2 to step 6.

1. Find the database's container and the dumps:

   ```sh
   export DB=${APEX_DB_CONTAINER:-lbkx3r75w3gyostpl87xq2yc}; docker ps -a --filter "name=$DB" --format '{{.Names}} {{.Status}}'
   ls -lht /mnt/f/APEX-backups/apex-*.dump | head -14
   ```

   The first line has to show the container, with `Up`. `Exited`: run `docker start "$DB"` and look again.
   Nothing at all: the container has another name. Find it with `docker ps -a`, run
   `export APEX_DB_CONTAINER=` with that name, and start this step again.

   Pick a dump and put its day in place of `put-the-day-here`. This also keeps a copy that no later backup
   replaces:

   ```sh
   export DUMP=/mnt/f/APEX-backups/apex-put-the-day-here.dump
   KEEP=/mnt/f/APEX-backups/keep/restored-$(date +%F-%H%M%S).dump
   mkdir -p /mnt/f/APEX-backups/keep && cp "$DUMP" "$KEEP" && export DUMP="$KEEP" && echo KEPT
   ```

   With `KEPT`, the next steps use that copy. In a new window, set `DUMP` to it.

   **A dump from Google Drive** is in `~/restore` and needs no copy. Instead of the second block:

   ```sh
   export DUMP=~/restore/apex-put-the-day-here.dump; ls -lh "$DUMP"
   ```

2. Stop everything that writes, and save the database as it is now:

   ```sh
   sudo systemctl stop apex-supervisor.timer apex-supervisor.service && sudo systemctl stop apex-bot apex-forge-worker apex-api
   mkdir -p /mnt/f/APEX-backups/keep && docker exec "$DB" sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > /mnt/f/APEX-backups/keep/before-restore-$(date +%F-%H%M%S).dump && echo SAVED; ls -lh /mnt/f/APEX-backups/keep
   ```

   Without `SAVED`, that new file is empty or cut off, and **no backup**. Is the database itself broken?
   Then go on: step 5 keeps the old one anyway. Otherwise find out why first (a full disk, `F:` gone).

3. Put the backup in a new database. It has to end with `RESTORED`:

   ```sh
   test -s "${DUMP:?}" && docker exec "$DB" sh -c 'createdb -U "$POSTGRES_USER" -T template0 apex_restored' && docker exec -i "$DB" sh -c 'pg_restore --exit-on-error --no-owner -U "$POSTGRES_USER" -d apex_restored' < "$DUMP" && echo RESTORED
   ```

   Nothing at all: `$DUMP` names no file, so go back to step 1.

   `database "apex_restored" already exists`: an earlier try left it. **Warning: this deletes it.** If you
   once took a restore back, it holds everything from while that restore was in use: then delete it only
   when its `since-restore-` file is in `keep`. Run step 3 again afterwards.

   ```sh
   docker exec "$DB" sh -c 'dropdb -U "$POSTGRES_USER" apex_restored' && echo GONE
   ```

   `extension "vector" is not available`: the database runs on the wrong image. See step 3 of
   [Semantic search, setting it up](README.md#setting-it-up-once).

4. Look at it: your projects, and how new the newest event is.

   ```sh
   docker exec "$DB" sh -c 'psql -X -U "$POSTGRES_USER" -d apex_restored -c "select version_num from alembic_version" -c "select key, name, stage from projects where deleted_at is null order by key" -c "select count(*) as events, max(created_at) as newest from events"'
   ```

   Not right? Nothing has changed yet. **Warning:** this deletes the new copy, so you can try another
   day: `docker exec "$DB" sh -c 'dropdb -U "$POSTGRES_USER" apex_restored'`. Or start APEX again
   as it was: steps 6 and 7.

5. **Warning: from here on APEX works with the backup.** What happened after it is only in the old
   database, which stays as `apex_before_restore`. Both names change together, or neither:

   <!-- -1 runs both renames in one transaction. PostgreSQL allows that for ALTER DATABASE ... RENAME
        (not for CREATE or DROP DATABASE, or SET TABLESPACE): tried on 16.16 -->

   ```sh
   docker exec "$DB" sh -c 'psql -X -1 -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d template1 -c "ALTER DATABASE \"$POSTGRES_DB\" RENAME TO apex_before_restore" -c "ALTER DATABASE apex_restored RENAME TO \"$POSTGRES_DB\""' && echo SWAPPED
   ```

   "Is being accessed by other users": nothing changed. Run it again after a few seconds. If it stays,
   something of APEX still runs: step 2 again. "apex_before_restore already exists": that is from an
   earlier restore. Look at "After a good week" below.

6. Bring it up to the version of the code, then start:

   ```sh
   cd ~/repos/apex-control && .venv/bin/python -m alembic upgrade head && .venv/bin/python -m alembic current \
     && sudo systemctl start apex-api apex-bot apex-supervisor.timer && echo STARTED
   ```

   It ends with `(head)` and `STARTED`. `Can't locate revision` means that the backup is
   newer than the code: ask Claude.

7. Before you start the worker, send `/forge status` and `/approvals`. What was finished after the
   backup can look open again: cancel it, or it is built a second time. Then:

   ```sh
   sudo systemctl start apex-forge-worker && .venv/bin/python -m src.supervisor --dry-run
   ```

**To take it back,** do step 2's first line, then the two blocks here, then steps 6 and 7. Without step 7
no build runs.

**Warning: APEX then no longer has what happened since the restore.** That stays only in `apex_restored`,
which the next restore has to delete. The first block saves it in a file. Go on once it says `SAVED`:

```sh
mkdir -p /mnt/f/APEX-backups/keep && docker exec "$DB" sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > /mnt/f/APEX-backups/keep/since-restore-$(date +%F-%H%M%S).dump && echo SAVED
```

```sh
docker exec "$DB" sh -c 'psql -X -1 -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d template1 -c "ALTER DATABASE \"$POSTGRES_DB\" RENAME TO apex_restored" -c "ALTER DATABASE apex_before_restore RENAME TO \"$POSTGRES_DB\""' && echo BACK
```

**After a good week,** remove the old one. A later restore needs the name free, too.
**Warning: this deletes the database from before the restore for good.**

```sh
docker exec "$DB" sh -c 'dropdb -U "$POSTGRES_USER" apex_before_restore'
```

### APEX's .env

Under [A bad .env](#a-bad-env). From Google Drive, the copy is in `~/restore` (`ls -A ~/restore` shows
it: its name can start with a dot).

### Listmonk and Plausible

Each goes into an **empty** stack.

1. Say which one, `listmonk` or `plausible`. Every step below then works on that one only. Do this again in
   every new window:

   ```sh
   export STACK=put-listmonk-or-plausible-here
   ```

   [Get](#get-the-files) its archive, and unpack it:

   ```sh
   mkdir -p ~/restore/${STACK:?} && tar -xzf ~/restore/${STACK:?}-put-the-day-here.tar.gz -C ~/restore/${STACK:?} && ls -A ~/restore/${STACK:?}
   ```

2. Put its settings back first: without an `.env`, `docker compose` does nothing at all. **Warning:** this
   replaces the `.env` there. One that is there now is kept beside it, as `.env.broken-` and the time.

   ```sh
   cd ~/repos/apex-control/infra/${STACK:?} && { test ! -e .env || cp -p .env .env.broken-$(date +%H%M%S); } \
     && cp ~/restore/${STACK:?}/.env .env && echo PUT BACK
   ```

3. On a new PC, skip this step. Is the old data still there, even damaged? Ask Claude before you run it.
   **Warning: this deletes every list and subscriber (or every visit) that is in it now.** Only after
   step 1 showed `db.dump`:

   ```sh
   cd ~/repos/apex-control/infra/${STACK:?} && docker compose down -v && echo EMPTY
   ```

4. Run the block for that stack from
   [If the PC is lost](infra/backup/README.md#if-the-pc-is-lost), in the stack's own folder. Plausible
   has to be the version that made the backup.

**It worked** when you can sign in, and the lists or the visits are there.

### Coolify

Coolify only holds the settings of what it runs. Its database and keys come back; the data of the
databases it runs doesn't (APEX's has its own backup, above).

Do this one together with Claude: a mistake here takes APEX's database offline. Coolify's own steps are
at <https://coolify.io/docs/core/backup-and-recovery/instance-restore>. In this backup, after unpacking
`coolify-DAY.tar.gz`:

| Their page says | Here it is |
| --- | --- |
| The backup file, `.dmp` | `coolify-db.dump` |
| The saved `APP_KEY` | The `APP_KEY=` line in `data/source/.env`. Change only that line in the new `.env` |
| The SSH keys | `data/ssh/keys/` |

### The whole PC is lost

In this order, with Claude.

1. Windows, WSL with Ubuntu and systemd, mirrored networking, the NVIDIA driver, Docker, Ollama, rclone,
   and Node with nvm.
2. The backup key from Bitwarden into `/etc/apex-backup/rclone.conf`, and
   `sudo chmod 600 /etc/apex-backup/rclone.conf`, so that only root can read it. Then
   [get the files](#get-the-files) from Google Drive
   ([details](infra/backup/README.md#if-the-pc-is-lost)).
3. The repos from GitHub into `~/repos`. In `apex-control`: the `.env` from the backup, and
   `python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt`, then
   `cd src/dashboard && npm ci && npm run build`.
4. Coolify, then start APEX's database in it. If its container has another name now, run
   `export APEX_DB_CONTAINER=` with that name first. Then [the database](#the-database), step 1
   with the dump from Google Drive, then steps 3 to 5.
5. APEX's scripts and services, in this order:
   - Copy those in `infra/pc/` to where [its README](infra/pc/README.md) says, and change what is different
     on this PC. Write the heartbeat's script and the sudo rules again (the same README says what they do).
   - Install the ones that live elsewhere: the [supervisor](README.md#supervisor), with
     [Sentinel](README.md#sentinel-restarts); the [Forge worker](README.md#forge-worker), without starting it;
     [Ollama's socket](infra/litellm/README.md); and the
     [off-site backup](infra/backup/README.md#setup-once-at-the-pc-in-wsl), with the block below in place of
     its steps 3 and 4. Step 3 would make a new key, and the old backups need the one from Bitwarden.
   - `sudo systemctl daemon-reload`, then step 6 of the database.
   - `sudo systemctl enable apex-api apex-bot`, and `sudo systemctl enable --now` for `apex-dashboard`,
     `apex-forge`, `apex-rc`, `apex-backup.timer` and `apex-heartbeat.timer`.
   - Step 7 of the database: first cancel what was already finished. Only then
     `sudo systemctl enable --now apex-forge-worker`.

   The note in Bitwarden holds the key for Google Drive only. This uses the same key for the archives on
   `F:`, without showing it:

   ```sh
   sudo bash -c 'F=/etc/apex-backup/rclone.conf; mkdir -p /mnt/f/APEX-backups/coolify
     grep -q "^\[apex-local\]" $F || { S=$(grep -A6 "^\[apex-offsite\]" $F | sed -e "s/^\[apex-offsite\]/[apex-local]/" -e "s#^remote = .*#remote = /mnt/f/APEX-backups/coolify#")
     printf "\n%s\n" "$S" >> $F; }'
   sudo rclone --config /etc/apex-backup/rclone.conf listremotes --long
   ```

   It lists `gdrive`, `apex-offsite` and `apex-local`, the last two as `crypt`. The off-site backup works
   when its steps 5 and 6 are done, after a first backup.
6. The stacks in `infra/`: LiteLLM first, then Langfuse, Hermes, SearXNG, Listmonk, Plausible, the site
   and the monitoring. Each README has its setup.
7. The tunnel ([a new token](README.md#rotating-the-cloudflare-tunnel-token)). Its addresses are kept at
   Cloudflare.
8. The logins under [9](#9-a-key-or-a-login-ran-out), the local models (`ollama pull`), and
   [Morpheus](windows/morpheus_agent/README.md) on Windows.

## What is in no backup

| What | If it is lost |
| --- | --- |
| The heartbeat's script (it holds a key), and the sudo rules for `apex-deploy` | Written again by hand: [infra/pc](infra/pc/README.md) says what they do |
| `~/.config/apex` (the Forge worker's settings, the Google login, the worker's GitHub login) | Made again: the README's setup steps and section 9 |
| The `.env` of LiteLLM, Langfuse, Hermes, SearXNG and the monitoring | From Bitwarden, if every key was saved there |
| Uptime Kuma, Beszel and Dozzle: what they watch, and their history | Set up again by hand |
| LiteLLM's and Langfuse's databases | Nothing much: only call logs. Each README, step 4 |
| What Hermes remembers | Gone |
| Morpheus's settings and key, the fan and light profiles on Windows | Made again; the key is in Bitwarden |
| Work on the PC that was never pushed to GitHub | Gone |
| The data of anything else you run in Coolify | Gone: only its settings are saved |
| The local models, images of containers, caches | Downloaded again |
| From Stage 7 on: the images APEX made, and the machine shop's facts (`~/.local/state/apex/images` and `shop.json`) | Gone; the facts are typed in again |

Also gone is whatever happened after the last night at 3:00.

## Drills

None of these touches live data, except the restart in the last one.

| Drill | How long | How often |
| --- | --- | --- |
| **The off-site backup reads back:** `sudo apex-restore-test` ends with `PASSED` | 5 minutes | Monthly |
| **The restore steps work here:** steps 1, 3 and 4 of [the database](#the-database), with APEX running, at a quiet moment: it needs room for a second copy. Then delete the copy with the line in step 4. If step 3 says that `apex_restored` already exists, stop: that one isn't the drill's, so don't delete it | 10 minutes | Once now, then twice a year |
| **You can find the version before:** the first two blocks of [4](#4-a-deploy-went-wrong), which only read | 2 minutes | Once |
| **It comes back by itself:** `/reboot` from the phone while you are home. Then the check of everything | 15 minutes | Twice a year |

## Not tried yet

Written in the cloud from the code and the notes, on January 1, 2027. Nothing here ran on the real PC.

What did run, on a real Postgres 16 with APEX's own tables and hardly any data, without Docker around it:
the database's restore, the swap and the way back; a backup from an older version brought up to date;
five migrations undone one by one; and a migration that stops halfway, which leaves the database as it
was. Not tried:

- **Any of it with the real backup.** The second [drill](#drills) is for that.
- **A deploy that stops, and the next one that finishes it.** Read in the script and its tests.
- **The steps for a lost PC.** The block that makes `apex-local` ran on a made-up `rclone.conf` only.
- **The older version running on the newer database,** and the Coolify restore.
- **Plausible's restore** ran only in part. Listmonk's ran once, live.
- **The restarts and the Windows steps.** The names are checked against the code.

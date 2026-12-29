# Plausible, visitor counts for the sites

Plausible Community Edition counts the visitors of geargamedaily.com and diycutlist.com, without
cookies. APEX's Findings read it every hour through its Stats API (see "Findings from Sentry and
Plausible" in the main README). Coolify has no template for it, so it runs here, like
`../langfuse`.

It listens on `127.0.0.1:8130`. The Cloudflare tunnel publishes it as
<https://plausible.lazerhal.dev>, and that one is public, **not** behind Cloudflare Access: every
visitor's browser loads Plausible's script from it (`/js/...`) and sends each page view to it
(`/api/event`). Access would block those, and the sites would count nothing. Its dashboard is
behind your password and two-factor sign-in instead (step 3).

It takes about 1 to 1.5 GB of memory. ClickHouse is held to 1 GB, since Langfuse's ClickHouse runs on
this PC too.

## Set up (once)

1. Make the keys. This prints four lines: save them in Bitwarden.

   ```sh
   echo "SECRET_KEY_BASE=$(openssl rand -base64 48)"; echo "TOTP_VAULT_KEY=$(openssl rand -base64 32)"; for k in DB_PASSWORD CLICKHOUSE_PASSWORD; do echo "$k=$(openssl rand -hex 32)"; done
   ```

2. Paste the four lines into `.env` in this folder (it is not committed):

   ```sh
   cd ~/repos/apex-control/infra/plausible && (umask 077 && nano .env)
   ```

3. Start it on this PC only, and make your account before it is on the internet: until the first
   account exists, anyone who opens the page can make one. `SETUP_BASE_URL` makes Plausible take
   `127.0.0.1:8130` as its address for this one start. The first start sets up its databases and
   takes a few minutes:

   ```sh
   cd ~/repos/apex-control/infra/plausible && SETUP_BASE_URL=http://127.0.0.1:8130 docker compose up -d --wait && curl -s http://127.0.0.1:8130/api/system/health/ready
   ```

   The last line says `"postgres":"ok"` and `"clickhouse":"ok"`. Then open
   <http://127.0.0.1:8130/register> in your browser on this PC, and fill in your name, email and a
   new password (save it in Bitwarden first). After this first account, nobody can sign up unless
   you invite them (`DISABLE_REGISTRATION=invite_only`). Check that yours is the only account. It
   must print one line, your email:

   ```sh
   docker compose exec db psql -U plausible -d plausible_db -tc 'select email from users'
   ```

   Turn on two-factor sign-in now, while the page is still on this PC only: your name at the top
   right, **Account settings**, **Security**, **Two-Factor Authentication (2FA)**. Save the
   recovery codes in Bitwarden. Plausible sends no email from here, so a lost password can't be
   reset by mail: keep it in Bitwarden.

   Then start it again with its real address. From now on it only lets you in at
   <https://plausible.lazerhal.dev>, and Docker starts it again after a reboot:

   ```sh
   docker compose up -d --wait
   ```

4. Publish it through the tunnel. In the Cloudflare dashboard: Zero Trust, Networks, Tunnels,
   `apex-build-node`, **Published application routes** (on older pages: Public Hostname), **Add**:

   | Field | Value |
   | --- | --- |
   | Subdomain | `plausible` |
   | Domain | `lazerhal.dev` |
   | Path | empty |
   | Service type | `HTTP` |
   | URL | `127.0.0.1:8130` |

   Save. Cloudflare makes the DNS record itself. Do **not** add an Access application for
   `plausible.lazerhal.dev` (the ones for apex, status, logs, metrics and coolify stay as they
   are). Check it from outside:

   ```sh
   curl -s https://plausible.lazerhal.dev/api/system/health/live
   ```

5. Sign in at <https://plausible.lazerhal.dev> with the account from step 3, and its two-factor
   code. Opening <https://plausible.lazerhal.dev/register> in a private window now goes to the
   login page with "Registration is disabled on this instance".

6. Add the two sites: **Add website**, domain `geargamedaily.com` (no `www`, no `https://`),
   time zone **America/Chicago**, then the same for `diycutlist.com`. Each one shows a snippet
   (a `<script>` from `https://plausible.lazerhal.dev/js/...`): it goes into the `<head>` of
   every page of that site, which is a change to that site's own repo. Skip Plausible's **Verify
   installation**: it can't reach the internet from here (see below). Instead open the site in a
   browser and look at the site's dashboard: you show up under **Current visitors** within a minute.

7. Make APEX's key: your name at the top right, **Account settings**, **API keys**, **New API
   Key**, name `APEX`, then copy the key. It is shown only once: save it in Bitwarden. It is a Stats API key,
   and can only read the numbers.

8. Give it to APEX: add these three lines to `~/repos/apex-control/.env`, with the key from step 7,
   then restart the API:

   ```sh
   PLAUSIBLE_URL=https://plausible.lazerhal.dev
   PLAUSIBLE_KEY=the key from step 7
   PLAUSIBLE_SITES=GGD=geargamedaily.com,DCL=diycutlist.com
   ```

   ```sh
   sudo systemctl restart apex-api && cd ~/repos/apex-control && .venv/bin/python -m src.findings_ingest --dry-run
   ```

   The dry run reads both sites and writes nothing. Findings compare two whole weeks and skip a site
   with under 50 visitors in the first, so the first ones come about two weeks after the snippets
   are on the sites.

`SECRET_KEY_BASE` and `TOTP_VAULT_KEY` must stay the same for as long as the data lives: without them
nobody can sign in, and two-factor sign-in can't be read.

## Check it

```sh
docker compose ps
curl -s http://127.0.0.1:8130/api/system/health/ready
curl -s https://plausible.lazerhal.dev/api/system/health/live
```

If the sites show no visitors: is `plausible.lazerhal.dev` still in the tunnel's routes, with no
Access application in front of it? Is the snippet still in the pages? An ad blocker hides you from
it too.

## What is kept

The visits (ClickHouse) and the accounts and sites (Postgres) stay in Docker volumes until you
delete them. Each night after the database backup, `apex-backup-offsite` (`../backup`) saves both
and this folder's `.env` to F: and to Google Drive, encrypted, 14 days kept; how to put them back is
in its README. It needs `db` and `events_db` running then. `docker compose down -v` deletes all
of it, accounts included: before starting it again, take `plausible.lazerhal.dev` out of the
tunnel's routes and do steps 3 and 4 again, so the first account is yours again.

## Why it is set up like this

- Plausible itself and its two databases can't reach the internet. Only `page`, a few lines that
  pass connections on to Plausible, has a port, and it listens on this PC only. It holds at most
  500 connections and closes one that has been quiet for 2 minutes. The tunnel reaches
  it there, and so does nothing else from outside. So Plausible sends no email (no invites, no
  password reset, no weekly reports), shows no icons beside traffic sources, and can't run
  **Verify installation**. Counting works without any of that.
- Plausible takes a visitor's address from the `CF-Connecting-IP` header that Cloudflare sets, to
  tell visitors apart and find their country (from a database inside the image). `page` passes
  that header on as it is. Plausible doesn't keep the addresses.
- Images are pinned by digest, and all containers run without capabilities and with a memory limit.
  ClickHouse has no limit on its number of threads: with one it crashes at start.
- ClickHouse uses Plausible's own settings for small machines, keeps under 800 MB, and drops its
  logs about itself. Its built-in user, which has no password, only works inside its own
  container. Plausible signs in as its own user, with `CLICKHOUSE_PASSWORD`.

## Upgrades

Plausible does not sign its images. To upgrade, pick a release that is at least a week old on
<https://github.com/plausible/analytics/releases>, and read its notes and
<https://github.com/plausible/analytics/security/advisories>. Then compare
<https://github.com/plausible/community-edition>'s `compose.yml` and `clickhouse/` for that version
with this folder: v3.2.0, for one, changed the ClickHouse settings. Get the digest and put it in
`docker-compose.yml`:

```sh
docker buildx imagetools inspect ghcr.io/plausible/community-edition:v3.2.2 | grep -m1 Digest
```

Then `docker compose up -d --wait`: Plausible updates its databases itself at start.

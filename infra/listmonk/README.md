# Listmonk, the shared newsletter and list manager

Listmonk keeps the email lists and sends the newsletters for every project (GearGame Daily,
DIY Cutlist and the ones after them): one list or more per project, sign-up forms for the sites,
double opt-in, unsubscribe links and campaign stats. Coolify's Listmonk template would run it with
none of the limits below, so it runs here as a Docker Compose stack, like `../plausible`.

It has two addresses, both on this PC only, and the Cloudflare tunnel publishes each one:

| Port | Address | What it lets through |
| --- | --- | --- |
| `127.0.0.1:8150` | <https://lists.lazerhal.dev>, public, **no** Cloudflare Access | Only what subscribers need: the sign-up form and Listmonk's public sign-up API, the opt-in, subscription and unsubscribe pages, link and open tracking, the archive, its styles and the newsletters' pictures. `/admin`, the rest of `/api` and anything else get 404, even if Access is ever missing on the other address. |
| `127.0.0.1:8151` | <https://lists-admin.lazerhal.dev>, behind Cloudflare Access | The whole app: the admin pages and the API. Listmonk's own password and two-factor sign-in come after Access. |

Listmonk itself can't reach the internet. Its one way out is `mail`, which passes its connections
to your mail server (`SMTP_HOST`) and to nothing else.

It takes about 150 MB of memory.

## Set up (once)

1. Make the database password and your admin password. This prints two lines: save both in
   Bitwarden (the second one is your Listmonk password; the name `hunter` is yours to change).

   ```sh
   echo "DB_PASSWORD=$(openssl rand -hex 32)"; echo "LISTMONK_ADMIN_PASSWORD=$(openssl rand -base64 24)"
   ```

2. Pick the mail server that sends the newsletters. Your Resend account works: it takes mail over
   SMTP at `smtp.resend.com`, port `465`. Put these five lines in `.env` in this folder (it is not
   committed), the first two from step 1:

   ```sh
   cd ~/repos/apex-control/infra/listmonk && (umask 077 && nano .env)
   ```

   ```sh
   DB_PASSWORD=the line from step 1
   LISTMONK_ADMIN_USER=hunter
   LISTMONK_ADMIN_PASSWORD=the line from step 1
   SMTP_HOST=smtp.resend.com
   SMTP_PORT=465
   ```

   `SMTP_HOST` is written in small letters, with no spaces, and the server needs an IPv4 address
   (an A record; Resend's has one). `SMTP_PORT` can be 25, 465, 587, 2465 or 2587. The mail login
   itself goes in Listmonk's settings in step 6, not here. The admin name needs 3 or more
   characters and the password 8 or more; a shorter one stops the first start before anything is
   set up.

3. Start it. The first start sets up the database and makes your admin account from the two
   `LISTMONK_ADMIN_` lines, so nobody else can make the first one (without them it stops, and
   `docker compose logs listmonk` says so):

   ```sh
   cd ~/repos/apex-control/infra/listmonk && docker compose up -d --wait; curl -s http://127.0.0.1:8150/health
   ```

   The last line is `{"data":true}`. Docker starts it again after a reboot. `uploads` shows as
   exited: it runs once at each start and stops (an older Docker Compose may count that as a
   failed `--wait`; if the `curl` line still prints `{"data":true}`, all is well).

   Sign in at <http://127.0.0.1:8151/admin> in your browser on this PC with `hunter` and the
   password. The two `LISTMONK_ADMIN_` lines are only read on that first start: take
   `LISTMONK_ADMIN_PASSWORD` out of `.env` now (it stays in Bitwarden), then start it again so the
   running container no longer holds it:

   ```sh
   cd ~/repos/apex-control/infra/listmonk && docker compose up -d --wait; curl -s http://127.0.0.1:8150/health
   ```

   Turn on two-factor sign-in now: your name at the top right, **Profile**, **Two-factor
   authentication**, and scan the code with Bitwarden's authenticator (or another one that keeps a
   copy). Listmonk gives no recovery codes.

4. Settings, **General**:

   | Field | Value |
   | --- | --- |
   | Root URL | `https://lists.lazerhal.dev` (no `/` at the end) |
   | Check for updates | off (it can't reach the internet, so it would only log errors) |
   | Default 'from' email | the address you will send from, for example `GearGame Daily <news@geargamedaily.com>` |

   Save. **Security**: **Enable CAPTCHA** and pick **ALTCHA**, which protects the public sign-up
   form without the internet (hCaptcha needs it and would fail). Save. **Media** stays as it is (`uploads`, `/uploads`).

5. Publish it through the tunnel, Access first, so the admin address is never on the internet
   without it. In the Cloudflare dashboard: Zero Trust, Access, Applications, **Add an
   application**, Self-hosted, domain `lists-admin.lazerhal.dev`, with the same policy as
   `apex.lazerhal.dev`. Save. Do **not** add one for `lists.lazerhal.dev`: subscribers' browsers
   and mail apps must reach it.

   Then Zero Trust, Networks, Tunnels, `apex-build-node`, **Published application routes** (on
   older pages: Public Hostname). Add two:

   | Subdomain | Domain | Path | Service type | URL |
   | --- | --- | --- | --- | --- |
   | `lists` | `lazerhal.dev` | empty | `HTTP` | `127.0.0.1:8150` |
   | `lists-admin` | `lazerhal.dev` | empty | `HTTP` | `127.0.0.1:8151` |

   Check it from outside.
   The first line must print `{"data":true}`, the second `404`, and the third `302` with an
   address on `cloudflareaccess.com` (Access answering before Listmonk). `307` with
   `/admin/login` would be Listmonk itself, which means Access is missing:

   ```sh
   curl -s https://lists.lazerhal.dev/health; echo; curl -s -o /dev/null -w '%{http_code}\n' https://lists.lazerhal.dev/admin; curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://lists-admin.lazerhal.dev/admin
   ```

   From now on sign in at <https://lists-admin.lazerhal.dev/admin>.

6. Sending. First, in Resend: **Domains**, add the domain the newsletters come from and put the DNS
   records it shows in Cloudflare. A subdomain of its own, like `news.geargamedaily.com`, keeps
   newsletter complaints away from the site's other mail. Then **API Keys**, a new key named
   `Listmonk` with **Sending access** for that domain only. Save it in Bitwarden. When a second
   project starts sending, add and verify its domain in Resend, make a key for that domain alone,
   and add a second SMTP server in Listmonk with it. Then set **From addresses / domains** on both
   servers (each its own domain), so every mail goes out with the key for its sender's domain.

   In Listmonk, Settings, **SMTP**, change the first server (it says `smtp.yoursite.com`):

   | Field | Value |
   | --- | --- |
   | Host | `smtp.resend.com` (the same as `SMTP_HOST`) |
   | Port | `465` (the same as `SMTP_PORT`) |
   | Auth protocol | `LOGIN` |
   | Username | `resend` |
   | Password | the Resend key |
   | TLS | `SSL/TLS` for port 465 (`STARTTLS` for 587) |
   | Skip TLS verification | off |

   Save, then **Test connection** with your own address: the test mail reaches your inbox. Check
   your Resend plan's daily and monthly limits against the list sizes before the first campaign.
   Sending anything to subscribers is your call, every time.

7. Lists. **Lists**, **New**, one per project, for example `GearGame Daily newsletter`: type
   **Public**, opt-in **Double** (a sign-up only counts after the person clicks the link in the
   confirmation mail). **Lists**, **Forms** makes the sign-up form for a site: tick only that
   project's list. Make it after step 4, since the form carries the ALTCHA check only when the
   CAPTCHA is on (make it again if that changes). Its HTML posts to
   `https://lists.lazerhal.dev/subscription/form`, and putting it on the site is a change to that
   site's own repo. The check on the site's page asks `lists.lazerhal.dev` for its puzzle, so add
   each site to Settings, **Security**, **Trusted URLs** (one per line, like
   `https://geargamedaily.com` and `https://diycutlist.com`).

   All projects share this one Listmonk, so turn off Settings, **Privacy**, **Allow blocklisting**
   (it is on at first): otherwise a subscriber who picks "blocklist" stops mail from every project.
   Unsubscribing from a newsletter then leaves only the lists that newsletter went to. Leave
   Settings, **General**, **Enable public subscription page** on: the sites' forms post through
   it. The page itself and the list of lists, which would show every project's public lists
   together, are refused on the public address anyway.

8. Optional: let APEX put the newsletters it drafts here, once you approved them. It gets an API user that can
   prepare campaigns and not start one: see "Newsletters" in APEX's own README (`../../README.md`).

## Check it

```sh
cd ~/repos/apex-control/infra/listmonk && docker compose ps
curl -s http://127.0.0.1:8150/health
curl -s https://lists.lazerhal.dev/health
```

`docker compose ps` lists `listmonk`, `db`, `page` and `mail` as running (`uploads` only runs once
at start). If a test mail or a campaign fails with a connection error, look at
`docker compose logs mail`: `could not look up` means this PC can't reach the public name servers
(1.1.1.1, 9.9.9.9) on port 53; a `SMTP_HOST` that differs from the SMTP host in Listmonk's settings
means Listmonk is asking for a server `mail` doesn't stand in for.

A password reset mail links to `lists.lazerhal.dev/admin/reset`, which the public address refuses:
change `lists` to `lists-admin` in the link (or use the password in Bitwarden).

## What is kept

Subscribers, lists, campaigns and settings (the SMTP login too) are in the `db` volume, the
newsletters' pictures in `uploads`. They stay until you delete them. Each night after the
database backup, `apex-backup-offsite` (`../backup`) saves both and this folder's `.env` to F: and
to Google Drive, encrypted, 14 days kept; how to put them back is in its README. It needs the
stack running then. `docker compose down -v` deletes all of it, your
account included: before starting it again, take both routes out of the tunnel, put the two
`LISTMONK_ADMIN_` lines back in `.env` from Bitwarden, and do step 3 again (and the steps after
it). Put the routes back only once you can sign in.

## Why it is set up like this

- Listmonk and its database can't reach the internet. `page`, a few lines that pass requests on to
  Listmonk, has the two ports and listens on this PC only. On the public port it lets through
  only Listmonk's subscriber pages (`page/proxy.mjs` has the list), holds at most 500 connections,
  closes one that has been quiet for 2 minutes and takes at most 1 MB per request. A path that
  could mean something else once decoded (`%2e%2e`, `//`, a backslash) is refused. Each request
  gets its own connection to Listmonk, with its body framed, so no body can pass as a request.
- Listmonk takes a subscriber's address from `X-Forwarded-For`. `page` sets it to the
  `CF-Connecting-IP` Cloudflare sends, so a visitor can't put another address there.
- `mail` is the only way out. On Listmonk's network it answers to the mail server's own name, so
  Listmonk's TLS goes all the way to the real server and its certificate is checked as usual:
  `mail` never sees the mail or the login, and it connects only to `SMTP_HOST` on `SMTP_PORT`,
  which it looks up at 1.1.1.1 and 9.9.9.9 (Docker's own lookup would answer with `mail` itself).
- Listmonk runs as `nobody`, not through the image's start script (which needs root). `uploads`
  runs once at each start, with only the right to change a file's owner, to give the pictures
  volume to `nobody`.
- Images are pinned by digest, and all containers run without capabilities and with a memory
  limit.

## Upgrades

Listmonk does not sign its images. To upgrade, pick a release that is at least a week old on
<https://github.com/knadh/listmonk/releases> (not a beta), and read its notes and
<https://github.com/knadh/listmonk/security/advisories>. Compare its `docker-compose.yml` with
this folder's. Get the digest and put it in `docker-compose.yml` (both `listmonk` and `uploads`):

```sh
docker buildx imagetools inspect listmonk/listmonk:v6.2.0 | grep -m1 Digest
```

Then `docker compose up -d --wait`: Listmonk updates its database itself at start (`--upgrade`).

v6.2.0 (June 2026) is the newest release that isn't a beta. Fixes made since then are for things
a signed-in user can do (stricter checks on admin queries, imports and previews); they come with
v7.0.0, which is in beta as of December 2026. Move to it once it is out and a week old.

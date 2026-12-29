# lazerhal.dev: the homepage and privacy page

Google asks for a homepage and a privacy policy, on a domain you have verified, before the APEX
Google app can leave Testing mode. While it is in Testing mode, every Google login runs out after
7 days, so `/today`, `/inbox` and the brief's calendar and email lines stop until
`scripts/google_auth.py` is run again. These two pages are what Google needs:

- <https://lazerhal.dev/>: what APEX is, and what it asks Google for.
- <https://lazerhal.dev/privacy>: what APEX reads from Google, what it does with it, what it keeps
  and how to remove its access. It is written from what the code does (`src/integrations/google.py`,
  the Search Console and GA4 ingestors and Austin's `/today`, `/inbox` and morning brief).
  `tests/test_site_setup.py` fails if the Google helpers ask for a scope the page does not name, so
  the page changes with the code.

`serve.mjs` serves only those pages, their style sheet and `robots.txt`, from memory: no other path,
no directory listing, no script on the pages, and nothing loaded from another site. It runs in the
same pinned `node:24-alpine` image as Plausible's forwarder, read-only, with no capabilities, and
listens on `127.0.0.1:8140`. The Cloudflare tunnel publishes it, **not** behind Cloudflare Access:
Google must be able to read both pages without signing in.

## Set up (once, after the merge)

1. Check that nothing uses `lazerhal.dev` itself yet. In the Cloudflare dashboard: the
   `lazerhal.dev` zone, **DNS**, **Records**. Look for an `A`, `AAAA` or `CNAME` record whose name is
   `lazerhal.dev` (shown as `@` or `lazerhal.dev`, not a subdomain). If there is one, stop: it
   serves something today, and the tunnel route in step 4 would have to replace it. Also look in
   **Zero Trust**, **Access**, **Applications** for one whose domain is exactly `lazerhal.dev`
   with no subdomain: a wildcard `*.lazerhal.dev` does not cover it, but that one would. The ones
   for apex, status, logs, metrics and coolify stay as they are.

2. Get the files onto the PC. `deploy APX` pulls them (there is no migration and nothing restarts
   for them), or the next deploy does.

3. Start it, and check both pages on this PC. Docker starts it again after a reboot:

   ```sh
   cd ~/repos/apex-control/infra/site && docker compose up -d --wait && curl -s -o /dev/null -w '%{http_code} home\n' http://127.0.0.1:8140/ && curl -s -o /dev/null -w '%{http_code} privacy\n' http://127.0.0.1:8140/privacy
   ```

   It prints `200 home` and `200 privacy`.

4. Publish it through the tunnel. In the Cloudflare dashboard: Zero Trust, Networks, Tunnels,
   `apex-build-node`, **Published application routes** (on older pages: Public Hostname), **Add**:

   | Field | Value |
   | --- | --- |
   | Subdomain | empty |
   | Domain | `lazerhal.dev` |
   | Path | empty |
   | Service type | `HTTP` |
   | URL | `127.0.0.1:8140` |

   Save. Cloudflare makes the DNS record itself. Do **not** add an Access application for it.
   Check it from outside, and open <https://lazerhal.dev/privacy> in a private window: it must
   show the page, not a Cloudflare sign-in:

   ```sh
   curl -s -o /dev/null -w '%{http_code}\n' https://lazerhal.dev/privacy
   ```

5. Optional: a monitor in Uptime Kuma (status.lazerhal.dev), **HTTP(s)**, URL
   `https://lazerhal.dev/privacy`, every 10 minutes, so you hear if the page Google reads goes
   down. The PC serves it, so it is down whenever the PC or the tunnel is.

## Publish the Google app

Do these in the Google account that owns the APEX Cloud project (the one `scripts/google_auth.py`
signs in with).

1. Verify the domain. In [Search Console](https://search.google.com/search-console): **Add
   property**, **Domain**, `lazerhal.dev`, **Continue**. Copy the `google-site-verification=...`
   TXT value. In Cloudflare: the `lazerhal.dev` zone, **DNS**, **Add record**, type `TXT`, name
   `@`, content the value you copied, **Save**. Back in Search Console, **Verify**. (It can take a
   few minutes to be seen.)

2. Fill in the branding. In the [Google Cloud console](https://console.cloud.google.com/), the APEX
   project, **Google Auth Platform** (on older pages: APIs & Services, OAuth consent screen),
   **Branding**:

   | Field | Value |
   | --- | --- |
   | App name | `APEX` (the homepage calls it that; Google wants them to match) |
   | Application home page | `https://lazerhal.dev/` |
   | Application privacy policy link | `https://lazerhal.dev/privacy` |
   | Authorized domains | `lazerhal.dev` |

   Leave the logo empty: a logo sends the app to Google's brand review. **Save**.

3. Publish. **Audience**, **Publishing status**, **Publish app**, **Confirm**. Gmail read is a
   restricted scope, so Google says the app needs verification. Do not submit it for verification:
   that is for apps other people use, and for Gmail it means a yearly outside security assessment. An app
   that is published but not verified still works for you. Google shows "Google hasn't verified
   this app" when you sign in (**Advanced**, **Go to APEX**), and it can sign in at most 100
   accounts over its life, which doesn't matter for one. (Google's help page "Manage App
   Audience" says so, as of December 2026.)

   If Google ever refuses the Gmail scope for the unverified app, the other way is a new OAuth
   client in **Personal** mode: it signs in only the Google account that made it, needs no
   verification and no homepage, shows no warning and has no 7-day limit. An existing app can't be
   switched to Personal, so it means a new client file in `~/.config/apex/google-client.json` and
   running `scripts/google_auth.py` again.

4. Sign in again at the keyboard. The login from Testing mode still runs out on its own date; the
   new one has no 7-day limit. Google can still end it in other cases, such as six months without
   use, a change of your Google password or a revoke, and then Austin says to run this again:

   ```sh
   cd ~/repos/apex-control && .venv/bin/python scripts/google_auth.py
   ```

   Then send `/today` and `/inbox` to Austin.

## Changing a page

Edit the file in `public/`, change the date at the top of the privacy page when what it says
changes, and restart the container after the deploy pulls it (it reads the files once, at start):

```sh
cd ~/repos/apex-control/infra/site && docker compose restart && curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8140/privacy
```

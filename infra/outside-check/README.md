# The outside check: a message when the PC is off

Everything else that watches APEX runs on the PC: the supervisor, Sentinel, Uptime Kuma. None of it
can say that the PC is off. This small program runs on your Cloudflare account instead. The PC sends
it a sign of life every 5 minutes, and when that stops for 15 minutes you get a Telegram message from
a bot of its own.

| What happens | What you get |
| --- | --- |
| The PC is off, frozen or waiting for the Windows sign-in, WSL stopped, or the internet at home is down | One message, 10 to 20 minutes later. It can't tell which of these it is |
| The supervisor has stopped while the PC is on | One message, about an hour and a half after its last round |
| The Cloudflare tunnel is down while the PC is on | One message after three failed looks, 10 to 15 minutes later |
| It is over | One message, with how long it lasted |
| It lasts | The same again once a day |
| A deploy, or a restart or an internet drop of less than 10 minutes | Nothing |
| `/shutdown`, or Shut down on the Machine page | Nothing for a day, then one message without a sound: a shutdown that was called off, and a PC that failed right after, look the same from outside. Windows' own Shut down isn't announced, so that gets a message |
| `/reboot` | Nothing if APEX is back within 10 minutes. It starts after you sign in to Windows |
| The safe shutdown by the UPS | A message: Austin's own may not have made it out of the house |

From 10 PM to 7 AM the messages come without a sound. One stuck service isn't its job: the supervisor
tells you that through Austin.

It costs nothing: about 600 of the free plan's 100,000 requests a day, and one of its five schedules.

## Set up (once, after the deploy)

You need Node 22.19 or newer (`nvm install 22`; what APEX runs on stays as it is) and Bitwarden. Then:

```sh
cd ~/repos/apex-control && .venv/bin/python -m src.outside_check setup
```

It asks for what it needs as it goes:

1. **A new bot.** In Telegram, open BotFather, send `/newbot`, and name it, for instance, APEX Watch.
   Save its token in Bitwarden, paste it, and press Start in the new bot.
2. **Cloudflare's OK,** in the browser: it lets Wrangler, Cloudflare's own setup tool, change Workers on
   your account. The setup signs it out again at the end. If the browser can't get back to the setup,
   stop it with Ctrl+C and add `--device` to the command.
3. **A name for your `workers.dev` address,** the first time. Any name will do.
4. **Your Linux password,** to start the timer.

You have it when the new bot has sent you a test message and the last line says `Done`.

**Then try the real thing,** which takes about 25 minutes:

```sh
sudo systemctl stop apex-signal.timer
```

Wait for the 🔴 message, 10 to 20 minutes later. Then start it again, and the ✅ one follows within 10
minutes:

```sh
sudo systemctl start apex-signal.timer && sudo systemctl start apex-signal.service
```

## Who checks the check

The PC does. The check answers every signal with what is wrong with itself: its schedule has stopped,
Telegram refuses its bot (it tries that once a day, without a message), or it can't read the public
page that shows whether the tunnel works. When that, or no answer at
all, lasts an hour while the internet works, Austin tells you. The same goes for a broken file with the
check's address and key: then no signal goes out, and the check takes the PC for off. If Cloudflare or Telegram is down at the
very moment the PC goes off, you hear nothing until they are back.

To look by hand: `.venv/bin/python -m src.outside_check signal` sends one signal and says whether the
check works; `.venv/bin/python -m src.outside_check test` has its bot write to you;
`journalctl -u apex-signal -n 20` shows the last signals.

## How it is kept safe

- **Nothing can come in.** The PC only sends. The check has no way to reach it and starts nothing.
- **Its own bot, not Austin.** Telegram has no tokens that can only send. Whoever has Austin's can read
  what you send him and write as him. Whoever has this one can only send you made-up alerts. The setup
  turns Austin's token down.
- **The token is at Cloudflare as a secret,** which nobody can read back there, your own login included.
  It is in no file on the PC: Bitwarden has it.
- **The address and the key** for the signal are in `~/.config/apex/outside-check.json`, which only your
  user can read. They are not in `.env`, so a typo there can't look like a PC that is off. Whoever has
  the key can pretend that APEX is alive, and nothing else. No backup holds the file: run the setup again.
- **What the signal says:** a random number for this boot, whether the supervisor is late, and that a
  shutdown is planned. No names, no addresses, nothing from APEX's data.

## It and the heartbeat to Uptime Kuma

`apex-heartbeat.timer` tells Uptime Kuma every minute that the API answers. That stays as it is: Kuma
runs on the PC too, so it shows when the API was up, and is silent together with the PC. This signal
goes out of the house, and doesn't ask the API: it says that the PC and its supervisor are alive.

## Changing it

- **The quiet hours, the time zone or the page that stands for the tunnel:** `vars` in `wrangler.jsonc`.
  That page must not be behind Cloudflare Access, where Cloudflare itself answers, tunnel or not. Change
  `PUBLIC_PAGE_SAYS` with it, and when those words leave the page: an answer without them doesn't count.
- **After a change here,** run the setup again and press Enter at the token. The address and the key stay.
- **A newer Wrangler:** change the version in `package.json`, run `npm install --package-lock-only
  --ignore-scripts` here, then the setup.
- **A new token:** run the setup again and paste it.

To take it away: `sudo systemctl disable --now apex-signal.timer`, delete
`~/.config/apex/outside-check.json`, and delete the Worker `apex-outside-check` in Cloudflare's dashboard
(Workers & Pages) and the bot in BotFather.

## The files

`worker.mjs` is what Cloudflare runs, `watch.mjs` what it decides, and `check.test.mjs` tests both
(`node --test infra/outside-check/check.test.mjs`). The PC's side is `src/outside_check.py`.

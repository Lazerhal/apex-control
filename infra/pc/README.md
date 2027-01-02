# APEX's own files on the PC

Copies of the scripts and systemd files that were only on the PC, taken on January 1, 2027. They are
here so a lost PC doesn't mean writing them again. Nothing on the PC reads this folder: the live files
are the ones in the table, and `apex-deploy` doesn't install these. So a change here reaches the PC only
when you [put it in place](#putting-a-changed-script-in-place), and a change on the PC has to be copied here.

| Here | On the PC |
| --- | --- |
| `apex-deploy` | `/usr/local/bin/apex-deploy`, owned by root, executable |
| `apex-backup.sh` | `/home/lazerhal/apex-backup.sh`, executable |
| everything in `systemd/` | `/etc/systemd/system/`, same names and folders |

Elsewhere in the repo: the Forge worker, the supervisor and Ollama's socket (`infra/`), the signal to
the [outside check](../outside-check/README.md), and the off-site backup with its `apex-backup.service.d/offsite.conf` ([infra/backup](../backup/README.md)).

## What they do when something fails

**`apex-backup.sh`** writes the dump as `apex-DAY.dump.partial.NUMBER`, reads it back in full with
`pg_restore`, and only then renames it to `apex-DAY.dump`. So a run that fails leaves that day's earlier
dump as it was. A good second run on a day still replaces the first. It deletes dumps after 14 days, in
`F:\APEX-backups` itself only: a copy in a folder inside it, such as `keep`, stays until you delete it.

**`apex-deploy`** keeps the version from before in `.git/apex-deploy-unfinished` from just before Pull until
the API answers and all four services run again. When it stopped in between, run it again once the cause is
fixed. It says that the last deploy stopped, and does every step after Pull again for all that changed since
that version, with what was merged since. That includes the restarts, so a build that the Forge worker is
doing can be cut off. It makes a new backup too, and first renames that day's earlier one to
`apex-DAY-earlier-1.dump` (then `-2` and so on), since that may be the only one from before a migration. Those
go after 14 days as well. A service that you stopped on purpose also counts as not running. So does one that
crashes and starts again every few seconds. All four have to run for 20 seconds without a restart, in one of
three tries. Else it says "active, but it restarted in the last 20 seconds". The API has to answer at the end
of them too. One that runs longer than that before each crash can still pass. Only one deploy runs at a time.
Two deploys that both finish on one day still leave only the second one's backup: copy the first to `keep` if
you want both.

Each deploy that finishes writes its version to `.git/apex-deploy-done`. When the folder holds another version
the next time, someone changed it by hand (`git pull`, or going back a version), and the services may still
run the old code. So `apex-deploy` says so, makes a backup, keeps that day's earlier one as above, and does
every step for what changed since that note. Also when GitHub has nothing newer. Code changed by hand while a
deploy runs leaves no note: the deploy says so at the end, and the next one does every step.

Each deploy looks at the database's version first. When that isn't the one of the code here (a change is
waiting, or an older backup was restored) or can't be read, every step runs, after a backup, so the services
start again on the changed database. With nothing to do, that look is all it does.

Without that note, or when its version is no longer part of the code, every step runs, once. That is so for
the first deploy with this script. And it is the way to have the next deploy do everything, for instance after
going back a version and forward again to the same one, which `apex-deploy` can't see:

    rm ~/repos/apex-control/.git/apex-deploy-done

## Putting a changed script in place

Once it is merged, not during a deploy and not at 3:00. The first block saves the live ones in a new
folder and gets the new ones from GitHub, without touching the live folder. Go on only if it ends with
`READY`:

    cd ~/repos/apex-control && old=~/apex-scripts-before/$(date +%F-%H%M) && mkdir -p "$old/new" \
      && cp -p ~/apex-backup.sh /usr/local/bin/apex-deploy "$old"/ && git fetch -q origin main \
      && git show origin/main:infra/pc/apex-backup.sh > "$old/new/apex-backup.sh" \
      && git show origin/main:infra/pc/apex-deploy > "$old/new/apex-deploy" \
      && bash -n "$old/new/apex-backup.sh" && bash -n "$old/new/apex-deploy" && echo READY

    install -m 755 "$old/new/apex-backup.sh" ~/apex-backup.sh
    sudo install -o root -g root -m 755 "$old/new/apex-deploy" /usr/local/bin/apex-deploy

To go back, run the last two lines without `/new`. In a new window, set `old` to that folder first.

## Not here

- **`/home/lazerhal/apex-heartbeat.sh`:** it holds Uptime Kuma's push key, and this repo is public. To
  write it again: if `http://127.0.0.1:8001/health` answers within 5 seconds, it opens the push address
  that Uptime Kuma shows for its APEX monitor. `apex-heartbeat.timer` runs it every minute.
- **`~/.config/apex/forge-claude-settings.json`**, which `apex-forge` starts with.
- **The sudo rules** that let `apex-deploy` start the backup and restart the services.

## On a new PC

The files name the user `lazerhal`, Node `v20.20.2` under nvm, and the database's container in
`apex-backup.sh`: change what is different. After copying them, run `sudo systemctl daemon-reload`,
then `sudo systemctl enable --now` with each service that should run and both timers
(`apex-backup.timer`, `apex-heartbeat.timer`).

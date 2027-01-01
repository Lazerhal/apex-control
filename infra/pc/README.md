# APEX's own files on the PC

Copies of the scripts and systemd files that were only on the PC, taken on January 1, 2027. They are
here so a lost PC doesn't mean writing them again. Nothing reads this folder: the live files are the
ones on the PC, and `apex-deploy` doesn't install these. Change a live file, then change its copy here.

| Here | On the PC |
| --- | --- |
| `apex-deploy` | `/usr/local/bin/apex-deploy`, owned by root, executable |
| `apex-backup.sh` | `/home/lazerhal/apex-backup.sh`, executable |
| everything in `systemd/` | `/etc/systemd/system/`, same names and folders |

Elsewhere in the repo: the Forge worker, the supervisor and Ollama's socket (`infra/`), the signal to
the [outside check](../outside-check/README.md), and the off-site backup with its `apex-backup.service.d/offsite.conf` ([infra/backup](../backup/README.md)).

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

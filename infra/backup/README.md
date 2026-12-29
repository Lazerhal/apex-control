# Backups: Coolify configs and the encrypted off-site copy

The nightly `apex-backup` (3:00, `pg_dump` to `F:\APEX-backups\apex-YYYY-MM-DD.dump`, 14 days)
stays as it is. When it succeeds, systemd starts `apex-backup-offsite` (`OnSuccess=`), which:

| What | Where | Kept |
| --- | --- | --- |
| Coolify archive: Coolify's database (`coolify-db`, `pg_dump -Fc`) plus `source/.env` (APP_KEY), `ssh/`, `proxy/`, `services/`, `applications/`, `databases/` from `/data/coolify`. Files over 50 MB are listed in `SKIPPED-LARGE-FILES.txt`, not kept. Linked files are kept as their contents. The run fails if `source/.env` is missing or empty (`ALLOW_NO_APP_KEY=1` allows it). | `F:\APEX-backups\coolify\`, encrypted | 14 days |
| Listmonk archive (`listmonk-YYYY-MM-DD.tar.gz`): its database (`pg_dump -Fc`, `db.dump`), the newsletters' pictures (`uploads.tar`) and its `.env`. Plausible archive (`plausible-YYYY-MM-DD.tar.gz`): its accounts and sites (`db.dump`), the visits from ClickHouse, per table its rows (`events/TABLE.native`) and how to make it (`events/TABLE.sql`), with the row counts in `events/ROWS.tsv`, and its `.env`. A stack that isn't set up on this PC (no containers and no volumes) is skipped, and the status says so. One that is set up but whose data containers are stopped (Postgres, and Listmonk itself or Plausible's ClickHouse), or whose `.env` is missing, fails the run; Plausible's own app may be stopped, as its data is all in the databases: start it, or list only the stacks to keep in `STACKS=` in `/etc/apex-backup/settings.env` (such as `STACKS=listmonk`). | `F:\APEX-backups\coolify\`, encrypted | 14 days; the newest archive of each stack always stays |
| The newest database dump, the Coolify, Listmonk and Plausible archives, the newest `.env` copy from `F:\APEX-backups\env`, and `SHA256SUMS` | Google Drive, `APEX-offsite/`, one folder per day, encrypted | 14 days (the newest 3 always) |

After the upload, `rclone cryptcheck` compares every file with what reached Drive. The supervisor
reports a failed run, or none for 27 hours, once the unit is installed. Status:
`/var/lib/apex-backup/offsite.json` (names, sizes, times only). Keep `STATE_DIR` at its default:
the supervisor reads that path. Only one run goes at a time. Each day is uploaded to a side folder and checked before it
replaces that day's folder, so a failed upload leaves the earlier copy whole, and a rerun on the
same day leaves exactly the new set of files.

**How secrets are protected.** Everything is encrypted on this PC before it is written: rclone
`crypt` (XSalsa20-Poly1305 for contents, file and folder names encrypted too). Google only ever
sees random names and encrypted bytes. The script refuses to send anything if `apex-offsite` or
`apex-local` is not a crypt remote. The key is two random passwords that `apex-backup-setup` makes
and writes only to `/etc/apex-backup/rclone.conf` (root, 600). Nothing prints them. The Drive sign-in
uses the `drive.file` scope, so rclone can only see the files it made, not the rest of your Drive.
The `.env` copy goes too, because a rebuild needs it. Leave it out with `INCLUDE_ENV_COPY=0` in
`/etc/apex-backup/settings.env`.

**The key must be in Bitwarden.** If this PC is lost, the backups can only be read with the key.

## Setup (once, at the PC, in WSL)

1. Install the scripts and the unit:

        cd ~/repos/apex-control
        rclone version | head -1      # 1.60 or newer; if it is missing: sudo apt install rclone
        sudo install -d -m 700 /etc/apex-backup
        sudo install -m 755 infra/backup/apex-backup-offsite infra/backup/apex-backup-setup infra/backup/apex-restore-test /usr/local/bin/
        sudo install -m 644 infra/backup/apex-backup-offsite.service /etc/systemd/system/
        sudo systemctl daemon-reload

2. Sign in to Google Drive. rclone prints a link starting `http://127.0.0.1:53682/`: open it in
   your Windows browser, pick your Google account and allow access.

        sudo rclone --config /etc/apex-backup/rclone.conf config create gdrive drive scope=drive.file
        sudo chmod 600 /etc/apex-backup/rclone.conf

   This uses rclone's own Google sign-in, which Google rate-limited on Dec 8. If it says so again,
   try later; the F: backups keep running. Don't use the APEX Google app for this until it is
   published: unpublished, its sign-in expires every 7 days, so the nightly upload would fail
   weekly. Because of `drive.file`, a later switch to another Google app can't see the folders made
   before it; they would need deleting by hand in Drive.

3. Make the two encrypted remotes and their key:

        sudo apex-backup-setup

4. Save the key in Bitwarden. Show the `apex-offsite` section straight from the file (rclone's
   `config show` hides the passwords as `*** ENCRYPTED ***` on this version), check that both the
   `password` and `password2` lines hold a long string, not stars, then copy all seven lines into
   a Secure Note named "APEX backup key" and clear the screen.

        sudo grep -A6 '^\[apex-offsite\]' /etc/apex-backup/rclone.conf
        clear

5. Run it once by hand (it needs a dump from the last 26 hours, so after a nightly backup) and
   look at the result:

        sudo systemctl start apex-backup-offsite
        cat /var/lib/apex-backup/offsite.json

   `"result": "ok"` is good. In Google Drive, `APEX-offsite` now has one folder with a random name.

6. Turn it on for every night:

        sudo install -d /etc/systemd/system/apex-backup.service.d
        sudo install -m 644 infra/backup/apex-backup.service.d/offsite.conf /etc/systemd/system/apex-backup.service.d/
        sudo systemctl daemon-reload

## The restore test

    sudo apex-restore-test

It downloads the newest day from Drive, checks every file against `SHA256SUMS`, and restores the
APEX dump (custom format, `pg_dump -Fc`, as the nightly backup makes it) into a scratch database `apex_restore_test` in APEX's Postgres container. It then compares
it with the live database, which it only reads. It fails when a live table is missing from the
restore, the restore has no rows at all, or it has no Alembic version. It notes, without failing,
a table that is empty in the restore but not live and an Alembic version that differs. Row counts
that differ are expected (the live database changed since 3:00) and are not checked one by one.
Coolify's dump is only read (`pg_restore --list`); Coolify itself is not touched. The Listmonk and
Plausible archives must open and hold their database dump, which is read the same way in the
stack's own Postgres (a note instead when it isn't running), Listmonk's uploads, and for every
ClickHouse table in `ROWS.tsv` its rows and how to make it, `events_v2` (the visits) among them.
A day without one of them gets a note, not a failure, since the stack may not have been set up
then. The scratch
database and the files are removed afterwards (`--keep` leaves them), and only one restore test
runs at a time. It ends with `PASSED` or `FAILED` and saves the result of the newest attempt,
also one that stopped early, to `/var/lib/apex-backup/restore-test.json`.

If APEX's container or database has another name: `sudo APEX_DB_CONTAINER=... LIVE_DB=... apex-restore-test`
(or put `APEX_DB_CONTAINER=` in `/etc/apex-backup/settings.env`).

## If the PC is lost

On the new machine: install rclone, do Setup step 2 with the same Google account, then paste the
Bitwarden note into `/etc/apex-backup/rclone.conf` (`sudo chmod 600` it). Then:

    sudo rclone --config /etc/apex-backup/rclone.conf lsf apex-offsite:
    sudo rclone --config /etc/apex-backup/rclone.conf copy apex-offsite:YYYY-MM-DD ~/restore

The database restores with `pg_restore`. Coolify restores as in its docs ("Restore Coolify"):
`coolify-db.dump` with `pg_restore --clean`, and APP_KEY from `data/source/.env` in the archive.

Listmonk and Plausible: unpack the archive, put its `.env` in `infra/listmonk/` or
`infra/plausible/`, and start only the database first. Start from empty volumes (a new PC, or
after `docker compose down -v`): the dump goes into an empty database, and each step runs only if
the one before it worked. Run each block from that folder, with the archive unpacked in
`~/restore/listmonk` or `~/restore/plausible`.

    # Listmonk: waits on Listmonk alone (some Compose versions count the finished one-shot
    # uploads service as a failed --wait), then the rest starts
    docker compose up -d --wait db \
      && docker compose exec -T db pg_restore --no-owner --no-acl --exit-on-error -U listmonk -d listmonk < ~/restore/listmonk/db.dump \
      && docker compose up -d --wait listmonk \
      && docker compose exec -T listmonk tar -C /listmonk/uploads -xf - < ~/restore/listmonk/uploads.tar \
      && docker compose up -d

    # Plausible: its first start (without page, so no visits come in) makes the tables, then the
    # rows go back in, and only when all of them are back does it start, page included
    restored=no
    tables=$(cut -f1 ~/restore/plausible/events/ROWS.tsv) && [ -n "$tables" ] \
      && docker compose up -d --wait db \
      && docker compose exec -T db pg_restore --no-owner --no-acl --exit-on-error -U plausible -d plausible_db < ~/restore/plausible/db.dump \
      && docker compose up -d --wait plausible \
      && docker compose stop plausible \
      && restored=yes
    for t in $tables; do
      [ "$restored" = yes ] || break
      docker compose exec -T events_db clickhouse-client --host 127.0.0.1 --user plausible --query "TRUNCATE TABLE plausible_events_db.$t" < /dev/null \
        && docker compose exec -T events_db clickhouse-client --host 127.0.0.1 --user plausible --query "INSERT INTO plausible_events_db.$t FORMAT Native" < ~/restore/plausible/events/$t.native \
        || { echo "Stopped at $t: fix it before going on"; restored=no; }
    done
    [ "$restored" = yes ] && docker compose up -d || echo "Not restored: Plausible stays stopped"

Restore Plausible with the same version that made the backup: check out `infra/plausible` as it
was on the backup's day (`git log -- infra/plausible`) before the steps above. A newer one can
have other tables, and the old `schema_migrations` rows would make it run its changes again. A
table that Plausible's start didn't make can be made first from its `events/TABLE.sql`.

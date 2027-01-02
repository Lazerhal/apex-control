#!/bin/bash
set -euo pipefail
DEST=/mnt/f/APEX-backups
DB=lbkx3r75w3gyostpl87xq2yc
# F: sometimes fails for a moment ("Cannot allocate memory"), so the steps after the dump get three tries
three_tries() {
  for i in 1 2 3; do
    "$@" && return 0
    [ "$i" = 3 ] || sleep 20
  done
  return 1
}
mkdir -p "$DEST"
# Wait up to 5 minutes for Docker and the database after boot
for i in $(seq 1 30); do
  docker exec "$DB" pg_isready -U apex > /dev/null 2>&1 && break
  sleep 10
done
DUMP="$DEST/apex-$(date +%F).dump"
# Written under another name, checked, then renamed: a run that fails leaves the day's earlier dump
# as it was. Whatever reads the backups looks for apex-*.dump, so it never takes this one
PART="$DUMP.partial.$$"
trap 'rm -f -- "$PART" 2> /dev/null || true' EXIT
docker exec "$DB" pg_dump -U apex -d apex -Fc > "$PART"
# Onto the disk before the rename, so a power cut can't leave an empty file in a good dump's place. Not
# with sync, which opens the file to read only: Windows may refuse to flush such a file
on_disk() { dd if=/dev/null of="$PART" oflag=append conv=notrunc,fsync status=none; }
three_tries on_disk || { echo "STOP: F: did not take the whole new dump; earlier backups are as they were" >&2; exit 1; }
# Reads the whole file back, every row of it, and writes nothing: a dump that was cut off fails here
reads_back() { docker exec -i "$DB" pg_restore -f /dev/null < "$PART"; }
three_tries reads_back || { echo "STOP: the new dump can't be read back; earlier backups are as they were" >&2; exit 1; }
# On the same drive a rename replaces the old file in one step. Windows refuses it while a program
# has the old file open. F: may report an error for a rename that did happen: then the other name is gone
# and the day's file is the new one
NEW=$(three_tries stat -c '%s %Y' -- "$PART") \
  || { echo "STOP: F: can't be read; earlier backups are as they were" >&2; exit 1; }
put_in_place() {
  mv -fT -- "$PART" "$DUMP" || { [ ! -e "$PART" ] && [ "$(stat -c '%s %Y' -- "$DUMP")" = "$NEW" ]; }
}
three_tries put_in_place || { echo "STOP: could not rename the new dump to $DUMP; earlier backups are as they were" >&2; exit 1; }
echo "Backup written: $DUMP"
# Only this folder, so copies set aside in a folder inside it (keep/) stay. Also what a run that was
# cut off (power, a restart) left behind. The new backup is already complete, so only warn
three_tries find "$DEST" -maxdepth 1 -type f \
  \( -name 'apex-*.dump' -mtime +14 -o -name 'apex-*.dump.partial.*' -mtime +0 \) -delete \
  || echo "Warning: old backups were not deleted (F: drive error); the new backup is complete" >&2

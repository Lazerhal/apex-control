#!/bin/bash
set -euo pipefail
DEST=/mnt/f/APEX-backups
DB=lbkx3r75w3gyostpl87xq2yc
mkdir -p "$DEST"
# Wait up to 5 minutes for Docker and the database after boot
for i in $(seq 1 30); do
  docker exec "$DB" pg_isready -U apex > /dev/null 2>&1 && break
  sleep 10
done
STAMP=$(date +%F)
docker exec "$DB" pg_dump -U apex -d apex -Fc > "$DEST/apex-$STAMP.dump"
echo "Backup written: $DEST/apex-$STAMP.dump"
# Deleting old backups can fail with "Cannot allocate memory" on the F: drive mount.
# The new backup is already complete, so retry, then only warn
for i in 1 2 3; do
  find "$DEST" -name 'apex-*.dump' -mtime +14 -delete && exit 0
  sleep 20
done
echo "Warning: old backups were not deleted (F: drive error); the new backup is complete" >&2

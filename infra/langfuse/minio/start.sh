#!/bin/sh
# Starts MinIO with its one bucket, where incoming calls are deleted after KEEP_DAYS days.
export HOME=/tmp
mkdir -p /data/langfuse
(
    until mc alias set apex http://127.0.0.1:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null 2>&1; do
        sleep 1
    done
    # import replaces the rules that are there, so a restart doesn't add another one
    until echo "{\"Rules\":[{\"ID\":\"old-events\",\"Status\":\"Enabled\",\"Filter\":{\"Prefix\":\"events/\"},\"Expiration\":{\"Days\":$KEEP_DAYS}}]}" |
        mc ilm rule import apex/langfuse; do
        sleep 5
    done
) &
exec minio server --address ":9000" /data

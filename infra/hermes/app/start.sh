#!/bin/sh
# Starts Hermes with the settings from this folder. It reads them only from its data folder, and may
# write there: each start puts ours back.
set -eu
cp /apex/config.yaml /apex/SOUL.md /opt/data/
exec /opt/hermes/.venv/bin/hermes gateway run

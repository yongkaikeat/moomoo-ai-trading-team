#!/bin/bash
# First live session on the competition paper account (5829882).
# Armed by the operator's GO LIVE on 2026-11-17; waits for the execution window
# (04:00-20:00 ET) instead of running immediately and being vetoed by O4.
# Kept under logs/ (gitignored): it is an operational artifact, not source.
set -euo pipefail
cd "/Users/kaikeat/Desktop/moomoo agent"

target=$(TZ=America/New_York date -j -f "%Y-%m-%d %H:%M:%S" "2026-11-17 04:05:00" +%s)
now=$(date +%s)
wait_s=$((target - now))
echo "armed $(date '+%F %T %Z'); target 2026-11-17 04:05:00 ET; waiting ${wait_s}s"
if (( wait_s > 0 )); then
  sleep "$wait_s"
fi

echo "starting live session $(date '+%F %T %Z')"
.venv/bin/python -m tools.run_session \
  --broker moomoo --no-dry-run --json logs/session_2026-11-17.json
echo "session command exited $? at $(date '+%F %T %Z')"

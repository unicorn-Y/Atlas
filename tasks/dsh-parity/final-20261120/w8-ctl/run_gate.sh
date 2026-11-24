#!/usr/bin/env bash
# Wave 8 four-way full gate.
#
# Each shard gets its own D-drive TEMP/basetemp and a hard timeout so a
# "summary printed but interpreter never exits" hang can no longer wedge the
# gate: the timeout exit code (124) is recorded next to the pytest exit code.
set -u
# Basetemp must live OUTSIDE the repository: several tests assert that a temp
# directory is not a git repository, and `git -C <tmp>` walks up into Atlas if
# the temp dir sits under D:\Atlas.
ATLAS=/d/temp/w8/gate
MASTER="$(cd "$(dirname "$0")" && pwd)"
GROUP_DIR="$MASTER/gate-groups"
TIMEOUT_SECS="${GATE_TIMEOUT_SECS:-3000}"

if [ ! -f "$GROUP_DIR/g1.txt" ]; then
  echo "missing shard lists; run build_w8_groups.py first" >&2
  exit 2
fi

for i in 1 2 3 4; do
  mkdir -p "$ATLAS/g$i" "$ATLAS/g$i/tmp"
done

for i in 1 2 3 4; do
  (
    cd /d/Atlas/core || exit 2
    TEMP="D:\\temp\\w8\\gate\\g$i\\tmp" TMP="D:\\temp\\w8\\gate\\g$i\\tmp" \
      PYTHONFAULTHANDLER=1 PYTHONUNBUFFERED=1 \
      timeout --signal=ABRT "$TIMEOUT_SECS" \
      python -m pytest -q -p no:cacheprovider \
      --basetemp="D:\\temp\\w8\\gate\\g$i\\pytest" -rf \
      $(tr -d '\r' < "$GROUP_DIR/g$i.txt") \
      > "$MASTER/final-pytest-g$i.log" 2>&1
    echo "GATE_G${i}_EXIT:$?" >> "$MASTER/final-pytest-g$i.log"
  ) &
done
wait
echo "chunks done $(date '+%H:%M:%S')"
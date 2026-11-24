#!/usr/bin/env bash
# Merge the four Wave 8 shard short summaries into one failure-id file.
# Only pytest's own "FAILED " short-summary lines count; logger lines that
# merely start with "ERROR " are not test ids.
set -u
MASTER="$(cd "$(dirname "$0")" && pwd)"
OUT="$MASTER/final-failed-chunks.txt"
: > "$OUT"
for i in 1 2 3 4; do
  log="$MASTER/final-pytest-g$i.log"
  [ -f "$log" ] || continue
  grep '^FAILED ' "$log" | sed 's/ - .*$//' | sort -u >> "$OUT"
  printf 'g%s: ' "$i"
  tail -40 "$log" | grep -E '^(=+ )?[0-9]+ (failed|passed|skipped|deselected)' | tail -1
  grep -E '^GATE_G[0-9]+_EXIT:' "$log" || true
done
sort -u "$OUT" -o "$OUT"
echo "unique failing ids: $(wc -l < "$OUT")"
echo "hang check (124 = timed out, 134 = SIGABRT dump):"
grep -h 'GATE_G[0-9]_EXIT:' "$MASTER"/final-pytest-g*.log || true
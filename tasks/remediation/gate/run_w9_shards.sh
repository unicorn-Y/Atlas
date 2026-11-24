#!/usr/bin/env bash
# Serial backend regression for W9. Invoked from any cwd by absolute path.
set -u
cd /c/Users/youdu/Atlas/core || exit 90
export NO_PROXY="127.0.0.1,localhost,::1"
export no_proxy="127.0.0.1,localhost,::1"
export HF_HUB_OFFLINE=1
export PATH="/c/Program Files/Git/usr/bin:/c/Program Files/Git/bin:$PATH"
GATE=/c/Users/youdu/Atlas/tasks/remediation/gate
: > "$GATE/w9-summary.txt"
echo "PWD=$(pwd)" >> "$GATE/w9-summary.txt"
for n in 1 2 3 4; do
  start=$(date -u +%H:%M:%S)
  echo "START G$n $start" >> "$GATE/w9-summary.txt"
  mapfile -t files < <(sed 's/\r$//' "$GATE/w9-g$n.txt")
  .venv/Scripts/python.exe -m pytest "${files[@]}" -q -p no:cacheprovider -rfE \
      > "$GATE/w9-g$n-final.log" 2>&1
  code=$?
  echo "G$n EXIT=$code $(date -u +%H:%M:%S)" >> "$GATE/w9-summary.txt"
done
echo "ALL_DONE $(date -u +%H:%M:%S)" >> "$GATE/w9-summary.txt"
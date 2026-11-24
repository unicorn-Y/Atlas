#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Compare Wave 8's failing-test ids with the accepted Wave 7 baseline.

Only pytest's own ``FAILED `` short-summary lines are ids. A non-empty
``new_failures`` list makes the verdict FAIL: Wave 8 is allowed to leave the
141 historical failures and 5 hermes_env errors untouched, but it may not add
one. Fixed failures are reported for information and never required.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def read_ids(path: Path) -> list[str]:
    ids: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("FAILED "):
            line = line[len("FAILED "):]
        ids.append(line.split(" - ", 1)[0].strip())
    return sorted(set(ids))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default=str(HERE / "baseline-w7-failed.txt"))
    parser.add_argument("--final", default=str(HERE / "final-failed-chunks.txt"))
    parser.add_argument("--out", default=str(HERE / "compare-vs-wave7.json"))
    args = parser.parse_args()

    baseline_path = Path(args.baseline)
    final_path = Path(args.final)
    baseline = set(read_ids(baseline_path))
    final = set(read_ids(final_path))
    new = sorted(final - baseline)
    fixed = sorted(baseline - final)

    payload = {
        "baseline": {"path": str(baseline_path), "failures": len(baseline)},
        "final": {"path": str(final_path), "failures": len(final)},
        "new_failures": new,
        "fixed_failures": fixed,
        "still_failing_count": len(baseline & final),
        "new_failure_count": len(new),
        "fixed_failure_count": len(fixed),
        "verdict": "PASS" if not new else "FAIL",
    }
    Path(args.out).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not new else 1


if __name__ == "__main__":
    raise SystemExit(main())
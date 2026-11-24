#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Build the Wave 8 four-way pytest shard lists.

Starts from the accepted Wave 7 groups so shard boundaries stay comparable,
then distributes every test file added since (the new ``test_w8_*`` files) into
the currently smallest group. ``tests/live`` stays out: pytest's
``norecursedirs`` skips it and naming it explicitly only adds noise.
"""

from __future__ import annotations

import argparse
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
W7 = ROOT / "w7-ctl" / "gate-groups"
OUT = HERE / "gate-groups"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tests", default=str(ROOT.parents[2] / "core" / "tests"))
    args = parser.parse_args()
    tests = pathlib.Path(args.tests)

    groups: list[list[str]] = []
    for index in (1, 2, 3, 4):
        path = W7 / f"g{index}.txt"
        groups.append([
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ])

    known = {name for group in groups for name in group}
    extras = sorted(
        f"tests/{path.relative_to(tests).as_posix()}"
        for path in tests.rglob("test_*.py")
        if "live" not in path.relative_to(tests).parts
    )
    added = [name for name in extras if name not in known]
    for name in added:
        min(groups, key=len).append(name)

    OUT.mkdir(parents=True, exist_ok=True)
    for index, group in enumerate(groups, 1):
        group.sort()
        (OUT / f"g{index}.txt").write_text("\n".join(group) + "\n", encoding="utf-8")
        print(f"g{index}: {len(group)} files")
    print(f"added {len(added)} file(s) not present in the Wave 7 shards")
    for name in added:
        print("  +", name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""Gate a locust run against the P2-K latency targets.

    python loadtest/check_results.py loadtest/results/p2k_stats.csv

Exits 0 only if every route in the profile met its target *and* nothing failed.
It is a separate script rather than prose in the results document so the claim
"p95 uploads < 3 s" is checkable by a command instead of by reading a table, and
so a future run that regresses fails loudly.

Three ways a run could look green without proving anything, all refused here:

* a route that never executed (absent from the CSV) is a failure, not a pass;
* the ``Aggregated`` row is ignored — it is weighted by request count, so 500
  readers would bury one slow upload, which is exactly the row the targets
  protect;
* any 4xx/5xx fails the gate outright, because a p95 measured partly over error
  responses is a latency figure for the wrong thing.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

#: Milliseconds. The three figures P2-K names.
UPLOAD_P95_MS = 3_000.0
READ_P95_MS = 500.0
AGENT_P95_MS = 15_000.0

#: Every request name the profile emits, with the target that applies to it.
TARGETS: dict[str, float] = {
    "upload: ingest contract": UPLOAD_P95_MS,
    "read: contracts list": READ_P95_MS,
    "read: contract detail": READ_P95_MS,
    "read: contract fields": READ_P95_MS,
    "read: dashboard": READ_P95_MS,
    "read: agent decisions": READ_P95_MS,
    "agent: decide channel": AGENT_P95_MS,
}


def _percentile(row: dict[str, str], column: str) -> float:
    """The CSV's percentile column as a float, or NaN-ish 0 when it is absent.

    Locust writes ``95%`` — the sign is part of the header — and leaves the cell
    empty for a row with no requests, which must not read as ``0.0`` and pass.
    """
    raw = row.get(column, "").strip()
    if not raw:
        return float("inf")
    return float(raw)


def check(path: Path) -> int:
    """Print the measured table and return a process exit code."""
    with path.open(newline="", encoding="utf-8") as handle:
        rows = {row["Name"]: row for row in csv.DictReader(handle)}

    failures: list[str] = []
    print(f"{'route':<26}{'count':>8}{'fail':>6}{'p95 ms':>10}{'target':>9}  ")
    for name, target in TARGETS.items():
        row = rows.get(name)
        if row is None:
            failures.append(f"{name}: never executed")
            print(f"{name:<26}{'-':>8}{'-':>6}{'-':>10}{target:>9.0f}  MISSING")
            continue
        count = int(row["Request Count"])
        failed = int(row["Failure Count"])
        p95 = _percentile(row, "95%")
        verdict = "ok"
        if failed:
            failures.append(f"{name}: {failed} failed request(s)")
            verdict = "FAILED"
        if p95 > target:
            failures.append(f"{name}: p95 {p95:.0f} ms > {target:.0f} ms")
            verdict = "SLOW"
        print(f"{name:<26}{count:>8}{failed:>6}{p95:>10.0f}{target:>9.0f}  {verdict}")

    if failures:
        print("\nnot met:")
        for line in failures:
            print(f"  - {line}")
        return 1

    print("\nall P2-K targets met")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python loadtest/check_results.py <locust_stats.csv>", file=sys.stderr)
        return 2
    path = Path(argv[1])
    if not path.is_file():
        print(f"no such stats file: {path}", file=sys.stderr)
        return 2
    return check(path)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

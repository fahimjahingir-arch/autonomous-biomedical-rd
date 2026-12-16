"""Run every offline evaluation and print a Markdown summary; optionally write JSON (`--json PATH`)."""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import tempfile
import time
from pathlib import Path

from cbid_rnd.db import Database

from . import MODULES


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evals")
    ap.add_argument("--json", type=Path, help="write machine-readable results here")
    ap.add_argument("only", nargs="*", help="subset of eval modules")
    args = ap.parse_args(argv)
    results, failed = [], False
    print("| Eval | Question | Cases | Passed | Known gaps | Regressions | Seconds |")
    print("|---|---|---:|---:|---:|---:|---:|")
    for name in args.only or MODULES:
        mod = importlib.import_module(f"evals.{name}")
        t0 = time.time()
        with tempfile.TemporaryDirectory() as d:
            r = mod.evaluate(Path(d))
            Database.close_all_in_thread()
        s = r.summary() | {"seconds": round(time.time() - t0, 1)}
        results.append(s)
        failed |= bool(r.regressions)
        print(
            f"| {r.name} | {r.question} | {r.total} | {r.passed} | {len(r.known_gaps)} | {len(r.regressions)} "
            f"| {s['seconds']} |"
        )
    for s in results:
        for g in s["known_gaps"]:
            print(f"\nKnown gap [{s['eval']}] {g['id']}: {g['note']}")
        for reg in s["regressions"]:
            print(f"\nREGRESSION [{s['eval']}] {reg}")
    if args.json:
        args.json.write_text(json.dumps(results, indent=2) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

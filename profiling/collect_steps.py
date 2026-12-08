#!/usr/bin/env python3
"""Merge the per-step rows written by profiling/wrap.py into one steps.csv.

Usage:

    python3 profiling/collect_steps.py PROFILE_DIR

Reads PROFILE_DIR/steps/*.csv and writes PROFILE_DIR/steps.csv, sorted by
start time. steps.csv is derived: it is rewritten on every run, so it can be
regenerated at any point, including while jobs are still running.

Standard library only, Python >= 3.6.
"""
import argparse
import csv
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wrap import COLUMNS  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("profile_dir", help="Profiling directory given to submit_all_jobs.sh -p")
    args = parser.parse_args(argv)

    rows = []
    extra_columns = []
    for path in sorted(glob.glob(os.path.join(args.profile_dir, "steps", "*.csv"))):
        with open(path, newline="") as handle:
            for row in csv.DictReader(handle):
                for key in row:
                    if key not in COLUMNS and key not in extra_columns:
                        extra_columns.append(key)
                rows.append(row)

    rows.sort(key=lambda row: (row.get("start_utc", ""), row.get("section", ""), row.get("step", "")))
    out_path = os.path.join(args.profile_dir, "steps.csv")
    tmp = out_path + ".tmp"
    with open(tmp, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS + extra_columns, restval="")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, out_path)
    failed = sum(1 for row in rows if row.get("exit_code") not in ("0", ""))
    # wrap.py leaves exit_code empty until the step ends: still running, or killed.
    incomplete = sum(1 for row in rows if row.get("exit_code", "") == "")
    print("Wrote {} rows ({} failed, {} incomplete) to {}".format(len(rows), failed, incomplete, out_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())

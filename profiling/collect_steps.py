#!/usr/bin/env python3
"""Merge the per-step files written by profiling/wrap.py and stitch_setup.py.

Usage:

    python3 profiling/collect_steps.py PROFILE_DIR

Writes, each rewritten from scratch on every run:
  PROFILE_DIR/steps.csv    from steps/*.csv (wrap.py), sorted by start time
  PROFILE_DIR/stages.csv   from stages/*.csv (BigStitcher stage timings, WP2)
  PROFILE_DIR/runinfo.csv  from runinfo/*.csv (Fiji/Java versions per stitch)
So it can be re-run at any point, including while jobs are still running.

Standard library only, Python >= 3.6.
"""
import argparse
import csv
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wrap import COLUMNS  # noqa: E402
from stitch_setup import RUNINFO_COLUMNS, STAGE_COLUMNS  # noqa: E402


def merge(profile_dir, subdir, columns, out_name, sort_key, always=False):
    """Merge PROFILE_DIR/subdir/*.csv into PROFILE_DIR/out_name; return (rows, out_path).

    Returns None, writing nothing, if there's no subdir and always is False.
    """
    rows = []
    extra_columns = []
    for path in sorted(glob.glob(os.path.join(profile_dir, subdir, "*.csv"))):
        with open(path, newline="") as handle:
            for row in csv.DictReader(handle):
                for key in row:
                    if key not in columns and key not in extra_columns:
                        extra_columns.append(key)
                rows.append(row)
    if not always and not rows and not os.path.isdir(os.path.join(profile_dir, subdir)):
        return None  # nothing of this kind was recorded; don't write an empty file

    rows.sort(key=sort_key)
    out_path = os.path.join(profile_dir, out_name)
    tmp = out_path + ".tmp"
    with open(tmp, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns + extra_columns, restval="")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, out_path)
    return rows, out_path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("profile_dir", help="Profiling directory given to submit_all_jobs.sh -p")
    args = parser.parse_args(argv)

    rows, out_path = merge(args.profile_dir, "steps", COLUMNS, "steps.csv",
                           lambda r: (r.get("start_utc", ""), r.get("section", ""), r.get("step", "")),
                           always=True)
    failed = sum(1 for row in rows if row.get("exit_code") not in ("0", ""))
    # wrap.py leaves exit_code empty until the step ends: still running, or killed.
    incomplete = sum(1 for row in rows if row.get("exit_code", "") == "")
    print("Wrote {} rows ({} failed, {} incomplete) to {}".format(len(rows), failed, incomplete, out_path))

    result = merge(args.profile_dir, "stages", STAGE_COLUMNS, "stages.csv",
                   lambda r: (r.get("slurm_job_id", ""), int(r.get("stage_index") or 0)))
    if result:
        print("Wrote {} stage rows to {}".format(len(result[0]), result[1]))
    result = merge(args.profile_dir, "runinfo", RUNINFO_COLUMNS, "runinfo.csv",
                   lambda r: (r.get("slurm_job_id", ""), r.get("key", "")))
    if result:
        print("Wrote {} run-info rows to {}".format(len(result[0]), result[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Merge the per-step files written by profiling/wrap.py and stitch_setup.py.

Usage:

    python3 profiling/collect_steps.py PROFILE_DIR

Writes, each rewritten from scratch on every run:
  PROFILE_DIR/steps.csv    from steps/*.csv (wrap.py), sorted by start time, plus a
                           derived `status` column (WP3, see step_status)
  PROFILE_DIR/stages.csv   from stages/*.csv (BigStitcher stage timings, WP2)
  PROFILE_DIR/runinfo.csv  from runinfo/*.csv (Fiji/Java versions per stitch)
  PROFILE_DIR/outcome.csv  from outcome/*.csv (what each stitch produced, WP3)
So it can be re-run at any point, including while jobs are still running.

Standard library only, Python >= 3.6.
"""
import argparse
import csv
import glob
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wrap import COLUMNS  # noqa: E402
from stitch_setup import RUNINFO_COLUMNS, STAGE_COLUMNS  # noqa: E402
from stitch_check import OUTCOME_COLUMNS  # noqa: E402

# A stitch whose fused image is this many times wider or taller than its tiles at
# their stage positions has had its tiles scattered by a failed global optimisation.
# In the 20-section baseline, good stitches were 1.05-1.13x; the two that fused
# despite a failed optimisation were 3.38x and 5.17x (the other failures crashed in
# fusion and left no TIFF, so they are no_output).
OVERSIZED_RATIO = 1.5

# The same in z: fused planes / planes per tile. Every delaune stitch was 6 planes
# from 5-plane tiles (1.2), good or failed; the first JKAW216 stitches were 17-26
# from 8-plane tiles (2.1-3.25), tiles moved in z by pairwise shifts on thin stacks.
# Outcome files written before depth_ratio existed (before 2026-12-10) skip this.
Z_SPREAD_RATIO = 1.5


def step_status(row, outcome):
    """One of: ok, incomplete, timeout, failed, no_output, oversized, z_spread, unchecked.

    exit_code/timed_out come from wrap.py. For a stitch, Fiji exits 0 even when
    BigStitcher fails, so `ok` also needs the outcome file from stitch_check.py:
    fused TIFFs present, and a fused image not far larger than the tile grid,
    in x/y (else `oversized`) or in z (else `z_spread`).
    A stitch without an outcome file (before WP3, or the check failed) is
    `unchecked`, never `ok`. Other steps are `no_output` if their --output path
    was empty or missing after the run.
    """
    exit_code = row.get("exit_code", "")
    if exit_code == "":
        return "incomplete"  # still running, or the wrapper was killed
    if row.get("timed_out") == "1":
        return "timeout"
    if exit_code != "0":
        return "failed"
    if row.get("step") != "stitch":
        return "ok" if row.get("output_bytes") not in ("", "0") else "no_output"
    if outcome is None:
        return "unchecked"
    # Values are strings when read from outcome CSVs, numbers straight from stitch_check.check().
    fused_files = str(outcome.get("fused_files", ""))
    bbox_ratio = str(outcome.get("bbox_ratio", ""))
    if fused_files in ("", "0"):
        return "no_output"
    if not bbox_ratio:
        return "unchecked"  # fused output exists, but its size couldn't be judged
    depth_ratio = str(outcome.get("depth_ratio", ""))
    try:
        if float(bbox_ratio) > OVERSIZED_RATIO:
            return "oversized"
        if depth_ratio and float(depth_ratio) > Z_SPREAD_RATIO:
            return "z_spread"
    except ValueError:
        return "unchecked"
    return "ok"


def read_rows(profile_dir, subdir, columns):
    """All rows of PROFILE_DIR/subdir/*.csv, and any columns not in `columns`."""
    rows = []
    extra_columns = []
    for path in sorted(glob.glob(os.path.join(profile_dir, subdir, "*.csv"))):
        with open(path, newline="") as handle:
            for row in csv.DictReader(handle):
                for key in row:
                    if key not in columns and key not in extra_columns:
                        extra_columns.append(key)
                rows.append(row)
    return rows, extra_columns


def merge(profile_dir, subdir, columns, out_name, sort_key, always=False, add=None):
    """Merge PROFILE_DIR/subdir/*.csv into PROFILE_DIR/out_name; return (rows, out_path).

    `add`, if given, is (column names, function(row) -> dict) for derived columns.
    Returns None, writing nothing, if there's no subdir and always is False.
    """
    rows, extra_columns = read_rows(profile_dir, subdir, columns)
    if not always and not rows and not os.path.isdir(os.path.join(profile_dir, subdir)):
        return None  # nothing of this kind was recorded; don't write an empty file
    if add:
        added, derive = add
        for row in rows:
            row.update(derive(row))
        extra_columns = [c for c in extra_columns if c not in added] + list(added)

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

    outcomes, _extra = read_rows(args.profile_dir, "outcome", OUTCOME_COLUMNS)
    by_job = {(o.get("section", ""), o.get("slurm_job_id", "")): o for o in outcomes}

    def derive(row):
        outcome = by_job.get((row.get("section", ""), row.get("slurm_job_id", "")))
        return {"status": step_status(row, outcome)}

    rows, out_path = merge(args.profile_dir, "steps", COLUMNS, "steps.csv",
                           lambda r: (r.get("start_utc", ""), r.get("section", ""), r.get("step", "")),
                           always=True, add=(["status"], derive))
    print("Wrote {} rows to {}".format(len(rows), out_path))
    for step in sorted({row.get("step", "") for row in rows}):
        counts = Counter(row["status"] for row in rows if row.get("step", "") == step)
        print("  {}: {}".format(step, ", ".join("{} {}".format(n, s) for s, n in counts.most_common())))

    result = merge(args.profile_dir, "stages", STAGE_COLUMNS, "stages.csv",
                   lambda r: (r.get("slurm_job_id", ""), int(r.get("stage_index") or 0)))
    if result:
        print("Wrote {} stage rows to {}".format(len(result[0]), result[1]))
    result = merge(args.profile_dir, "runinfo", RUNINFO_COLUMNS, "runinfo.csv",
                   lambda r: (r.get("slurm_job_id", ""), r.get("key", "")))
    if result:
        print("Wrote {} run-info rows to {}".format(len(result[0]), result[1]))
    result = merge(args.profile_dir, "outcome", OUTCOME_COLUMNS, "outcome.csv",
                   lambda r: (r.get("slurm_job_id", ""), r.get("section", "")))
    if result:
        print("Wrote {} stitch outcome rows to {}".format(len(result[0]), result[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

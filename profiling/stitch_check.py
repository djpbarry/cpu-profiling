#!/usr/bin/env python3
"""Record what a stitch actually produced, so its status can be judged honestly (WP3).

Usage (from run_bigstitcher.sh, only when PROFILE_DIR is set, after Fiji exits):

    python3 ./profiling/stitch_check.py --profile-dir DIR --section NAME \
        --output "$OUTPUT_DIR" --exit-code "$rc"

Or afterwards, for a stitch that ran before this script existed (its output
directory and log must still exist):

    python3 profiling/stitch_check.py --profile-dir DIR --section NAME \
        --output STITCHED_DIR --exit-code 0 --job-id JOBID --log slurm-JOBID.out

Fiji exits 0 even when BigStitcher fails, so the exit code alone says little.
This script records facts, not a verdict: collect_steps.py turns them into a
status, so the thresholds can be changed later without rerunning anything.

Written to DIR/outcome/<section>__stitch__<jobid>.csv (same name as the steps row),
one row with OUTCOME_COLUMNS:
  stitch_exit_code   the exit status of the wrapped Fiji command (124 = timeout)
  fused_files        number of *.tif files in the output directory (what upstream's
                     cleanup job and resume check look for)
  fused_bytes        their total size
  fused_width/height/depth  of the largest one, read from its TIFF header
  grid_width/height  the extent of the tiles at their stage positions, from the
                     dataset XML (before stitching moved them), in fused pixels
  n_views            views in the dataset XML
  bbox_ratio         max(fused_width / grid_width, fused_height / grid_height).
                     About 1.0-1.15 for a normal stitch; far above that when the
                     global optimisation scattered the tiles.
  grid_depth         the same extent in z: the planes per tile (times the z/xy
                     calibration), since every tile of a section has the same stage z
  depth_ratio        fused_depth / grid_depth. About 1.2-1.4 for delaune's 5-plane
                     tiles; far above that when pairwise shifts moved tiles in z
                     (17-26 fused planes from JKAW216's 8-plane tiles)
  avg_error_px       BigStitcher's last "Avg Error" in the job log, if the log
                     was found (the final error of the global optimisation)
  log_path           the log that was read
  error              anything this script couldn't determine, and why

It never changes the stitch's own exit status: on any problem it warns on
stderr and exits 0.

Standard library only, Python >= 3.6.
"""
import argparse
import csv
import datetime
import glob
import os
import re
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wrap import step_ident  # noqa: E402

OUTCOME_COLUMNS = ["section", "slurm_job_id", "checked_utc", "stitch_exit_code",
                   "fused_files", "fused_bytes", "fused_width", "fused_height", "fused_depth",
                   "grid_width", "grid_height", "n_views", "bbox_ratio",
                   "avg_error_px", "log_path", "error",
                   # Added 2026-12-10, at the end so older outcome files still line up.
                   "grid_depth", "depth_ratio"]

AVG_ERROR = re.compile(r"Avg Error:\s*([0-9.Ee+-]+)\s*px")


def tiff_dimensions(path):
    """(width, height, depth) of a TIFF, from its first IFD and ImageJ description.

    BigStitcher saves fused stacks through ImageJ, which writes files over 4 GB as a
    classic TIFF with one full IFD and the slice count only in the ImageDescription
    ("images=N"), so the IFD chain can't be counted. Depth falls back to the IFD
    count when there is no such description.
    """
    with open(path, "rb") as handle:
        header = handle.read(16)
        order = {b"II": "<", b"MM": ">"}.get(header[:2])
        if order is None:
            raise ValueError("not a TIFF")
        big = struct.unpack(order + "H", header[2:4])[0] == 43
        off_fmt, count_fmt, entry_size = ("Q", "Q", 20) if big else ("I", "H", 12)
        offset = struct.unpack(order + off_fmt, header[8:16] if big else header[4:8])[0]

        def read_ifd(offset):
            handle.seek(offset)
            count = struct.unpack(order + count_fmt, handle.read(8 if big else 2))[0]
            raw = handle.read(count * entry_size)
            tags = {}
            for i in range(count):
                entry = raw[i * entry_size:(i + 1) * entry_size]
                tag, typ = struct.unpack(order + "HH", entry[:4])
                n = struct.unpack(order + off_fmt, entry[4:12] if big else entry[4:8])[0]
                tags[tag] = (typ, n, entry[12:20] if big else entry[8:12])
            nxt = struct.unpack(order + off_fmt, handle.read(8 if big else 4))[0]
            return tags, nxt

        def value(entry):
            typ, _n, data = entry
            return struct.unpack(order + ("H" if typ == 3 else "I"), data[:2 if typ == 3 else 4])[0]

        tags, nxt = read_ifd(offset)
        width, height = value(tags[256]), value(tags[257])

        depth = None
        if 270 in tags:  # ImageDescription
            _typ, n, data = tags[270]
            inline = n <= len(data)
            if inline:
                text = data[:n]
            else:
                handle.seek(struct.unpack(order + off_fmt, data[:8 if big else 4])[0])
                text = handle.read(min(n, 4096))
            match = re.search(rb"images=(\d+)", text)
            if match:
                depth = int(match.group(1))
        if depth is None:
            depth, seen = 1, {offset}
            while nxt and nxt not in seen and depth < 100000:
                seen.add(nxt)
                _tags, nxt = read_ifd(nxt)
                depth += 1
    return width, height, depth


def affine(text):
    v = [float(x) for x in text.split()]
    return [v[0:4], v[4:8], v[8:12]]


def grid_extent(xml_path):
    """(width, height, depth, n_views): extent of all tiles at their pre-stitching positions.

    Each view's position is its registration without the "Stitching Transform",
    i.e. the stage-position translation composed with the calibration.
    """
    root = ET.parse(xml_path).getroot()
    sizes = {}
    for setup in root.iter("ViewSetup"):
        sizes[setup.find("id").text.strip()] = [float(x) for x in setup.find("size").text.split()]
    x0 = y0 = z0 = float("inf")
    x1 = y1 = z1 = float("-inf")
    views = 0
    for reg in root.iter("ViewRegistration"):
        size = sizes.get(reg.get("setup"))
        if size is None:
            continue
        # Compose the transforms that place the tile from metadata, outermost first.
        m = [[1.0, 0, 0, 0], [0, 1.0, 0, 0], [0, 0, 1.0, 0]]
        for vt in reg.findall("ViewTransform"):
            if (vt.findtext("Name") or "").strip() == "Stitching Transform":
                continue
            a = affine(vt.find("affine").text)
            m = [[sum(m[r][k] * a[k][c] for k in range(3)) + (m[r][3] if c == 3 else 0)
                  for c in range(4)] for r in range(3)]
        for cx in (0.0, size[0]):
            for cy in (0.0, size[1]):
                for cz in (0.0, size[2]):
                    gx = m[0][0] * cx + m[0][1] * cy + m[0][2] * cz + m[0][3]
                    gy = m[1][0] * cx + m[1][1] * cy + m[1][2] * cz + m[1][3]
                    gz = m[2][0] * cx + m[2][1] * cy + m[2][2] * cz + m[2][3]
                    x0, x1, y0, y1 = min(x0, gx), max(x1, gx), min(y0, gy), max(y1, gy)
                    z0, z1 = min(z0, gz), max(z1, gz)
        views += 1
    if not views:
        raise ValueError("no view registrations")
    return x1 - x0, y1 - y0, z1 - z0, views


def find_log(job_id):
    """The job's stdout file, from scontrol ('' if it can't be found)."""
    if not job_id:
        return ""
    try:
        out = subprocess.run(["scontrol", "show", "job", "-o", job_id], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"\bStdOut=(\S+)", out)
    return match.group(1) if match else ""


def last_avg_error(log_path):
    last = ""
    with open(log_path, errors="replace") as handle:
        for line in handle:
            if "Avg Error" in line:
                match = AVG_ERROR.search(line)
                if match:
                    last = match.group(1)
    return last


def check(section, output_dir, exit_code, job_id, log_path):
    row = {c: "" for c in OUTCOME_COLUMNS}
    errors = []
    row.update(section=section, slurm_job_id=job_id, stitch_exit_code=exit_code,
               checked_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))

    fused = sorted(glob.glob(os.path.join(output_dir, "*.tif")))
    row["fused_files"] = len(fused)
    row["fused_bytes"] = sum(os.path.getsize(p) for p in fused)
    if fused:
        largest = max(fused, key=os.path.getsize)
        try:
            row["fused_width"], row["fused_height"], row["fused_depth"] = tiff_dimensions(largest)
        except Exception as exc:
            errors.append("fused TIFF header: {}".format(exc))

    xml_path = os.path.join(output_dir, section + "_dataset.xml")
    if os.path.isfile(xml_path):
        try:
            gw, gh, gd, row["n_views"] = grid_extent(xml_path)
            row["grid_width"], row["grid_height"] = int(round(gw)), int(round(gh))
            row["grid_depth"] = "{:.2f}".format(gd)
            if row["fused_width"] != "" and gw > 0 and gh > 0:
                row["bbox_ratio"] = "{:.3f}".format(max(row["fused_width"] / gw, row["fused_height"] / gh))
            if row["fused_depth"] not in ("", None) and gd > 0:
                row["depth_ratio"] = "{:.3f}".format(row["fused_depth"] / gd)
        except Exception as exc:
            errors.append("dataset XML: {}".format(exc))
    else:
        errors.append("no dataset XML")

    log_path = log_path or find_log(job_id)
    if log_path:
        row["log_path"] = log_path
        try:
            row["avg_error_px"] = last_avg_error(log_path)
        except OSError as exc:
            errors.append("log: {}".format(exc))
    row["error"] = "; ".join(errors)
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile-dir", required=True)
    parser.add_argument("--section", required=True)
    parser.add_argument("--output", required=True, help="The stitch's output directory ($OUTPUT_DIR)")
    parser.add_argument("--exit-code", required=True, help="Exit status of the wrapped Fiji command")
    parser.add_argument("--job-id", help="Only for checking a past stitch: its SLURM job ID")
    parser.add_argument("--log", help="The job's log (default: found with scontrol)")
    parser.add_argument("--step", default="stitch")
    args = parser.parse_args(argv)

    try:
        if args.job_id:
            os.environ["SLURM_JOB_ID"] = args.job_id
            os.environ.pop("SLURM_ARRAY_JOB_ID", None)
            os.environ.pop("SLURM_ARRAY_TASK_ID", None)
        job_id = os.environ.get("SLURM_JOB_ID", "")
        row = check(args.section, args.output, args.exit_code, job_id, args.log)
        out_dir = os.path.join(os.path.abspath(args.profile_dir), "outcome")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, step_ident(args.section, args.step) + ".csv")
        tmp = path + ".tmp"
        with open(tmp, "w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=OUTCOME_COLUMNS)
            writer.writeheader()
            writer.writerow(row)
        os.replace(tmp, path)
        print("profiling/stitch_check.py: fused={} {}x{}x{} bbox_ratio={} depth_ratio={} avg_error={} -> {}".format(
            row["fused_files"], row["fused_width"], row["fused_height"], row["fused_depth"],
            row["bbox_ratio"], row["depth_ratio"], row["avg_error_px"], path), file=sys.stderr)
    except Exception as exc:  # never affect the stitch's outcome
        print("profiling/stitch_check.py: warning: could not record outcome: {}".format(exc),
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

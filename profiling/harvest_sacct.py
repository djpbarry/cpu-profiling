#!/usr/bin/env python3
"""Harvest SLURM accounting for past pipeline jobs, at no compute cost (WP8, and WP4's
historical AllocCPUS question).

Usage, on the HPC from the repository root:

    python3 profiling/harvest_sacct.py OUT_DIR --start 2026-01-01 [--end now]
        [--all-users | --user NAME] [--log-dir DIR ...]

    python3 profiling/harvest_sacct.py OUT_DIR --sacct-file OUT_DIR/sacct_raw.txt
        # re-process a saved harvest, e.g. after changing this script

It runs sacct once for jobs named brainsaw-positions, brainsaw-conv and
brainsaw-stitch (the names upstream's scripts give them), saves its raw output,
and writes:

  OUT_DIR/sacct_raw.txt  sacct's output, exactly as returned (with the query on line 1)
  OUT_DIR/jobs.csv       one row per job or array task (JOB_COLUMNS)
  OUT_DIR/sections.csv   one row per section (SECTION_COLUMNS)

sacct doesn't record which section a job processed (INPUT_DIR is passed through
--export), so each job's log is read for it. These lines come from upstream code,
so old logs have them too:
  positions  "Converting <dir>/tilePositions.mat -> ..." / "<dir>/tilePositions.csv already exists"
  convert    "Job <n> processing: <raw tile>"
  stitch     "Reading input files from <converted dir>" / "Output will be saved in <fused dir>"
A log is looked for at sacct's StdOut (if this Slurm reports it), then as
slurm-<jobid>.out / slurm-<arrayjob>_<task>.out in the job's WorkDir and in each
--log-dir. Jobs whose log is gone keep their accounting but have no section.

A stitch is judged as in WP3 (collect_steps.step_status, using stitch_check.py
on its fused directory as it is *now*): `ok` needs fused TIFFs that still exist,
so a section whose output was deleted since is `output_gone`, not a failure.
Upstream's stitch job always exits 0 and wraps Fiji in `timeout 119m`, so
SLURM's state is COMPLETED even for most failures; it is recorded anyway.

Standard library only, Python >= 3.6.
"""
import argparse
import csv
import datetime
import os
import re
import statistics
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collect_steps import step_status  # noqa: E402
import stitch_check  # noqa: E402

JOB_NAMES = {"brainsaw-positions": "positions", "brainsaw-conv": "convert", "brainsaw-stitch": "stitch"}

# Always requested. SubmitLine must stay last: it is free text and may contain the delimiter.
BASE_FIELDS = ["JobID", "JobIDRaw", "JobName", "User", "State", "ExitCode", "Submit", "Start", "End", "Elapsed",
               "AllocCPUS", "TotalCPU", "MaxRSS", "ReqMem", "NodeList"]
OPTIONAL_FIELDS = ["WorkDir", "StdOut", "SubmitLine"]  # only if this Slurm's sacct knows them

JOB_COLUMNS = [
    "job_id", "array_job_id", "array_task_id", "kind", "user", "state", "exit_code",
    "submit", "start", "end", "queue_wait_s", "elapsed_s", "alloc_cpus", "total_cpu_s",
    "cpu_efficiency", "core_h_alloc", "core_h_used", "max_rss_mb", "req_mem_gb", "nodelist",
    "workdir", "log_path", "section", "raw_dir", "input_dir", "output_dir", "profiled",
    "status", "fused_files", "fused_bytes", "bbox_ratio", "avg_error_px", "depth_ratio",
]
SECTION_COLUMNS = [
    "section", "raw_dir", "raw_bytes", "raw_tiles", "users",
    "convert_tasks", "convert_core_h_alloc", "convert_core_h_used", "convert_not_completed",
    "stitch_jobs", "stitch_core_h_alloc", "stitch_core_h_used",
    "last_stitch_job", "last_stitch_status", "last_stitch_alloc_cpus", "last_stitch_elapsed_s",
    "last_stitch_max_rss_mb", "last_stitch_bbox_ratio", "any_stitch_ok", "profiled_jobs",
]

LOG_PATTERNS = {
    "positions": [("raw_dir", re.compile(r"Converting (\S+)/tilePositions\.mat")),
                  ("raw_dir", re.compile(r"(\S+)/tilePositions\.csv already exists"))],
    "convert": [("raw_tile", re.compile(r"^Job \d+ processing: (\S+)", re.M))],
    "stitch": [("input_dir", re.compile(r"Reading input files from (\S+)")),
               ("output_dir", re.compile(r"Output will be saved in (\S+)"))],
}
PROFILED_MARK = "profiling/wrap.py: recorded"
LOG_HEAD_BYTES = 256 * 1024  # the path lines are near the top; stitch logs run to ~30 MB


# ---------------------------------------------------------------- sacct values

def duration_s(text):
    """sacct [D-][HH:]MM:SS[.fff] -> seconds (None if empty or not a duration)."""
    text = (text or "").strip()
    if not text or not text[0].isdigit():
        return None
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d)
    parts = [float(p) for p in text.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    h, m, s = parts
    return days * 86400 + h * 3600 + m * 60 + s


MEM_UNITS = {"": 1 / 1024.0 ** 2, "K": 1 / 1024.0, "M": 1.0, "G": 1024.0, "T": 1024.0 ** 2}


def mem_mb(text):
    """sacct memory (e.g. 711M, 728064K, 4G; bytes if no unit) -> MB (None if empty)."""
    match = re.match(r"^\s*([0-9.]+)\s*([KMGT]?)", text or "")
    if not match:
        return None
    return float(match.group(1)) * MEM_UNITS[match.group(2)]


def req_mem_gb(text, alloc_cpus):
    """ReqMem -> GB per job. Older Slurm suffixes n (per node) or c (per CPU)."""
    mb = mem_mb(text)
    if mb is None:
        return None
    if (text or "").strip().endswith("c") and alloc_cpus:
        mb *= alloc_cpus
    return mb / 1024.0


def timestamp(text):
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        return None


def to_int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def fmt(value, digits=3):
    if value is None:
        return ""
    if isinstance(value, float):
        return ("{:.%df}" % digits).format(value)
    return str(value)


# ---------------------------------------------------------------- running sacct

def available_fields():
    out = subprocess.run(["sacct", "--helpformat"], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, universal_newlines=True, check=True).stdout
    return {f.lower() for f in out.split()}


class SacctError(Exception):
    pass


SACCT_TIME = "%Y-%m-%dT%H:%M:%S"
FIRST_WINDOW = datetime.timedelta(days=30)
MIN_WINDOW = datetime.timedelta(hours=1)
TOO_WIDE = "Too wide of a date range"  # slurmdbd's MaxQueryTimeRange refusal


def parse_when(text):
    if text == "now":
        return datetime.datetime.now().replace(microsecond=0)
    for form in (SACCT_TIME, "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(text, form)
        except ValueError:
            pass
    raise ValueError("can't read date {!r}; use YYYY-MM-DD[THH:MM[:SS]] or now".format(text))


def sacct_command(args, fields, start, end):
    cmd = ["sacct", "--parsable2", "--noheader", "--name=" + ",".join(JOB_NAMES),
           "--starttime=" + start.strftime(SACCT_TIME), "--endtime=" + end.strftime(SACCT_TIME),
           "--format=" + ",".join(fields)]
    if args.all_users:
        cmd.append("--allusers")
    elif args.user:
        cmd.append("--user=" + args.user)
    return cmd


def sacct_once(cmd):
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if proc.returncode == 0 and proc.stderr.strip():
        print("sacct said: " + proc.stderr.strip(), file=sys.stderr)
    return proc


def run_sacct(args):
    """Run sacct over [start, end] in windows, as narrow as the database requires.

    slurmdbd can refuse wide queries (MaxQueryTimeRange): on that error the window
    is halved and retried. A job running across a window boundary is returned by
    both windows, so duplicate lines are dropped. Optional fields are dropped if
    sacct rejects them. Line 1 of the result records the query's fields and range.
    """
    start, end = parse_when(args.start), parse_when(args.end)
    try:
        known = available_fields()
    except (OSError, subprocess.CalledProcessError) as exc:
        print("warning: sacct --helpformat failed ({}); not requesting optional fields".format(exc),
              file=sys.stderr)
        known = set()
    fields = BASE_FIELDS + [f for f in OPTIONAL_FIELDS if f.lower() in known]

    window, t0, lines, seen, queries = FIRST_WINDOW, start, [], set(), 0
    while t0 < end:
        t1 = min(t0 + window, end)
        cmd = sacct_command(args, fields, t0, t1)
        proc = sacct_once(cmd)
        if proc.returncode != 0:
            message = proc.stderr.strip() or "(no message)"
            if TOO_WIDE in message and window > MIN_WINDOW:
                window = max(window / 2, MIN_WINDOW)
                continue
            if fields != BASE_FIELDS and TOO_WIDE not in message:
                print("sacct failed with the optional fields ({}); retrying without them".format(message),
                      file=sys.stderr)
                fields = list(BASE_FIELDS)
                continue
            raise SacctError("sacct failed (exit {}): {}\n  command: {}".format(
                proc.returncode, message, " ".join(cmd)))
        queries += 1
        for line in proc.stdout.splitlines():
            if line.strip() and line not in seen:
                seen.add(line)
                lines.append(line)
        t0 = t1
    print("sacct: {} queries of up to {} each, {} lines".format(queries, window, len(lines)))
    header = " ".join(sacct_command(args, fields, start, end))
    return "# " + header + "\n" + "\n".join(lines) + ("\n" if lines else "")


def parse_sacct(text):
    """Group sacct lines into jobs: {job_id: {"job": fields, "steps": [fields, ...]}}."""
    lines = text.splitlines()
    query = lines[0] if lines and lines[0].startswith("# ") else ""
    match = re.search(r"--format=(\S+)", query)
    if not match:
        raise ValueError("first line must be the sacct query this script saved (# sacct ... --format=...)")
    fields = match.group(1).split(",")
    jobs = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        values = line.split("|", len(fields) - 1)
        values += [""] * (len(fields) - len(values))
        row = dict(zip(fields, values))
        job_id, _, step = row["JobID"].partition(".")
        if "[" in job_id:
            continue  # pending array range, never ran
        entry = jobs.setdefault(job_id, {"job": None, "steps": {}})
        # The last line wins: a job seen by two date windows can differ between them.
        if step:
            entry["steps"][step] = row
        else:
            entry["job"] = row
    return {k: {"job": v["job"], "steps": list(v["steps"].values())}
            for k, v in jobs.items() if v["job"] is not None}


# ---------------------------------------------------------------- logs

class PathMap:
    """Rewrites path prefixes, e.g. /nemo/stp/lm=Z: to read HPC paths from a desktop."""

    def __init__(self, specs):
        self.pairs = [tuple(s.split("=", 1)) for s in specs or []]

    def __call__(self, path):
        for src, dst in self.pairs:
            if path.startswith(src):
                return dst + path[len(src):]
        return path


def expand_stdout(pattern, raw_id, array_job, task, user, name):
    """Expand the sbatch filename patterns sacct may report unexpanded in StdOut."""
    out = pattern.replace("%%", "\0")
    for key, value in (("%j", raw_id), ("%A", array_job if task else raw_id), ("%a", task),
                       ("%u", user), ("%x", name)):
        out = out.replace(key, value or "")
    return out.replace("\0", "%")


def find_log(job, array_job, task, log_dirs, pmap):
    names = ["slurm-{}_{}.out".format(array_job, task)] if task else ["slurm-{}.out".format(job["JobID"])]
    candidates = []
    stdout = job.get("StdOut", "")
    if stdout:
        path = expand_stdout(stdout, job.get("JobIDRaw") or job["JobID"], array_job, task,
                             job.get("User"), job.get("JobName"))
        if not os.path.isabs(path) and job.get("WorkDir"):
            path = os.path.join(job["WorkDir"], path)
        candidates.append(path)
    for directory in ([job["WorkDir"]] if job.get("WorkDir") else []) + list(log_dirs):
        candidates += [os.path.join(directory, n) for n in names]
    for path in candidates:
        if os.path.isfile(pmap(path)):
            return path
    return ""


def read_log_head(path, pmap):
    with open(pmap(path), "rb") as handle:
        return handle.read(LOG_HEAD_BYTES).decode("utf-8", "replace")


def log_mentions(path, text, pmap):
    """True if the whole log contains text (read in chunks; stitch logs are large)."""
    with open(pmap(path), "rb") as handle:
        needle, tail = text.encode(), b""
        while True:
            chunk = handle.read(4 * 1024 * 1024)
            if not chunk:
                return False
            if needle in tail + chunk:
                return True
            tail = chunk[-len(needle):]


# ---------------------------------------------------------------- jobs

def job_row(job_id, entry, kind, log_dirs, pmap):
    job = entry["job"]
    array_job, _, task = job_id.partition("_")
    alloc = to_int(job.get("AllocCPUS"))
    elapsed = duration_s(job.get("Elapsed"))
    total_cpu = duration_s(job.get("TotalCPU"))
    if not total_cpu:  # some Slurm configurations report CPU on the steps only
        step_cpu = [duration_s(s.get("TotalCPU")) or 0.0 for s in entry["steps"]]
        total_cpu = sum(step_cpu) if step_cpu else total_cpu
    # MaxRSS is on the steps; the job line usually has 0 or nothing. 0 means "not reported".
    rss = [m for m in (mem_mb(s.get("MaxRSS")) for s in entry["steps"] + [job]) if m]
    submit, start = timestamp(job.get("Submit")), timestamp(job.get("Start"))

    row = {c: "" for c in JOB_COLUMNS}
    row.update(
        job_id=job_id, array_job_id=array_job if task else "", array_task_id=task, kind=kind,
        user=job.get("User", ""), state=job.get("State", ""), exit_code=job.get("ExitCode", ""),
        submit=job.get("Submit", ""), start=job.get("Start", ""), end=job.get("End", ""),
        queue_wait_s=fmt((start - submit).total_seconds() if submit and start else None, 0),
        elapsed_s=fmt(elapsed, 0), alloc_cpus=fmt(alloc), total_cpu_s=fmt(total_cpu, 1),
        cpu_efficiency=fmt(total_cpu / (alloc * elapsed) if alloc and elapsed and total_cpu is not None else None),
        core_h_alloc=fmt(alloc * elapsed / 3600 if alloc and elapsed is not None else None, 4),
        core_h_used=fmt(total_cpu / 3600 if total_cpu is not None else None, 4),
        max_rss_mb=fmt(max(rss) if rss else None, 1),
        req_mem_gb=fmt(req_mem_gb(job.get("ReqMem"), alloc), 1),
        nodelist=job.get("NodeList", ""), workdir=job.get("WorkDir", ""),
    )

    log = find_log(job, array_job, task, log_dirs, pmap)
    row["log_path"] = log
    if log:
        head = read_log_head(log, pmap)
        found = {}
        for key, pattern in LOG_PATTERNS[kind]:
            match = pattern.search(head)
            if match and key not in found:
                found[key] = os.path.normpath(match.group(1)).replace("\\", "/")
        if kind == "convert" and "raw_tile" in found:
            row["raw_dir"] = os.path.dirname(found["raw_tile"])
        if kind == "positions" and "raw_dir" in found:
            row["raw_dir"] = found["raw_dir"]
        if kind == "stitch":
            row["input_dir"] = found.get("input_dir", "")
            row["output_dir"] = found.get("output_dir", "")
            row["section"] = os.path.basename(row["input_dir"]) if row["input_dir"] else ""
        if row["raw_dir"]:
            row["section"] = os.path.basename(row["raw_dir"])
        # wrap.py prints the mark at the end. Scan the whole log when it's longer than
        # the head: stitch logs always are, and so are multi-tile conversion tasks
        # (a 128-tile loop task logged 263 KB, past LOG_HEAD_BYTES).
        row["profiled"] = "1" if (PROFILED_MARK in head or
                                  (os.path.getsize(pmap(log)) > LOG_HEAD_BYTES
                                   and log_mentions(log, PROFILED_MARK, pmap))) else "0"

    row["status"], outcome = job_status(row, kind, log, pmap)
    if outcome:
        for key in ("fused_files", "fused_bytes", "bbox_ratio", "avg_error_px", "depth_ratio"):
            row[key] = outcome.get(key, "")
    return row


def exit_fields(row):
    """SLURM state -> the exit_code/timed_out that collect_steps.step_status expects."""
    state = row["state"].split()[0] if row["state"] else ""
    if state in ("RUNNING", "PENDING", "REQUEUED", "SUSPENDED", "RESIZING"):
        return {"exit_code": ""}
    if state == "TIMEOUT":
        return {"exit_code": "124", "timed_out": "1"}
    if state == "COMPLETED":
        return {"exit_code": "0"}
    return {"exit_code": "1"}  # FAILED, CANCELLED, OUT_OF_MEMORY, NODE_FAIL, ...


def job_status(row, kind, log, pmap):
    """(status, stitch outcome or None), using the same rules as collect_steps.py."""
    fake = dict(exit_fields(row), step=kind)
    if kind != "stitch":
        fake["output_bytes"] = "1"  # outputs aren't checked for these; judge by state only
        return step_status(fake, None), None
    status = step_status(fake, None)
    if status != "unchecked":
        return status, None  # still running, timed out or failed: SLURM's state is enough
    out_dir = row["output_dir"]
    if not out_dir:
        return "unknown", None  # no log, so the fused output can't be found
    if not os.path.isdir(pmap(out_dir)):
        return "output_gone", None  # deleted since; success can't be judged
    outcome = stitch_check.check(row["section"], pmap(out_dir), fake["exit_code"], row["job_id"],
                                 pmap(log) if log else "")
    return step_status(fake, outcome), outcome


# ---------------------------------------------------------------- sections

def raw_size(raw_dir, pmap, cache):
    if raw_dir not in cache:
        size = count = 0
        try:
            for entry in os.scandir(pmap(raw_dir)):
                if entry.name.endswith(".tif") and entry.is_file():
                    size += entry.stat().st_size
                    count += 1
            cache[raw_dir] = (size, count)
        except OSError:
            cache[raw_dir] = (None, None)
    return cache[raw_dir]


def section_rows(jobs, pmap):
    by_section = {}
    for row in jobs:
        if row["section"]:
            by_section.setdefault(row["section"], []).append(row)
    cache, out = {}, []
    num = lambda v: float(v) if v not in ("", None) else 0.0
    for section in sorted(by_section):
        rows = by_section[section]
        conv = [r for r in rows if r["kind"] == "convert"]
        stitch = sorted((r for r in rows if r["kind"] == "stitch"), key=lambda r: r["submit"])
        raw_dir = next((r["raw_dir"] for r in rows if r["raw_dir"]), "")
        raw_bytes, raw_tiles = raw_size(raw_dir, pmap, cache) if raw_dir else (None, None)
        last = stitch[-1] if stitch else {}
        out.append({
            "section": section, "raw_dir": raw_dir, "raw_bytes": fmt(raw_bytes), "raw_tiles": fmt(raw_tiles),
            "users": ";".join(sorted({r["user"] for r in rows if r["user"]})),
            "convert_tasks": len(conv),
            "convert_core_h_alloc": fmt(sum(num(r["core_h_alloc"]) for r in conv), 3),
            "convert_core_h_used": fmt(sum(num(r["core_h_used"]) for r in conv), 3),
            "convert_not_completed": sum(1 for r in conv if r["status"] != "ok"),
            "stitch_jobs": len(stitch),
            "stitch_core_h_alloc": fmt(sum(num(r["core_h_alloc"]) for r in stitch), 3),
            "stitch_core_h_used": fmt(sum(num(r["core_h_used"]) for r in stitch), 3),
            "last_stitch_job": last.get("job_id", ""), "last_stitch_status": last.get("status", ""),
            "last_stitch_alloc_cpus": last.get("alloc_cpus", ""),
            "last_stitch_elapsed_s": last.get("elapsed_s", ""),
            "last_stitch_max_rss_mb": last.get("max_rss_mb", ""),
            "last_stitch_bbox_ratio": last.get("bbox_ratio", ""),
            "any_stitch_ok": "1" if any(r["status"] == "ok" for r in stitch) else "0",
            "profiled_jobs": sum(1 for r in rows if r["profiled"] == "1"),
        })
    return out


# ---------------------------------------------------------------- output

def write_csv(path, columns, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, restval="", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)


def summarise(jobs, sections):
    print("Jobs: {}".format(len(jobs)))
    for kind in ("positions", "convert", "stitch"):
        rows = [r for r in jobs if r["kind"] == kind]
        if not rows:
            continue
        no_log = sum(1 for r in rows if not r["log_path"])
        print("  {:9s} {:6d} jobs, {} without a log, profiled {}, upstream {}".format(
            kind, len(rows), no_log, sum(r["profiled"] == "1" for r in rows),
            sum(r["profiled"] == "0" for r in rows)))
        counts = {}
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print("            status: " + ", ".join("{} {}".format(n, s) for s, n in
                                                 sorted(counts.items(), key=lambda kv: -kv[1])))
    stitch = [r for r in jobs if r["kind"] == "stitch" and r["alloc_cpus"]]
    if stitch:
        cpus = {}
        for r in stitch:
            cpus[r["alloc_cpus"]] = cpus.get(r["alloc_cpus"], 0) + 1
        print("Stitch AllocCPUS (WP4, historical): " + ", ".join(
            "{} CPUs x {}".format(c, n) for c, n in sorted(cpus.items(), key=lambda kv: int(kv[0]))))
        eff = [float(r["cpu_efficiency"]) for r in stitch if r["cpu_efficiency"] and float(r["elapsed_s"] or 0) > 300]
        if eff:
            print("Stitch CPU used / allocated (jobs > 5 min): median {:.2f}, range {:.2f}-{:.2f}".format(
                statistics.median(eff), min(eff), max(eff)))
    print("Sections: {} ({} with a stitch judged ok now)".format(
        len(sections), sum(s["any_stitch_ok"] == "1" for s in sections)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("out_dir")
    parser.add_argument("--start", default="2026-01-01", help="sacct --starttime (default 2026-01-01)")
    parser.add_argument("--end", default="now", help="sacct --endtime (default now)")
    who = parser.add_mutually_exclusive_group()
    who.add_argument("--all-users", action="store_true", help="every user's jobs (if sacct allows it)")
    who.add_argument("--user", help="this user's jobs (default: yours)")
    parser.add_argument("--log-dir", action="append", default=[],
                        help="also look for slurm-*.out logs here (repeatable)")
    parser.add_argument("--sacct-file", help="re-process a saved sacct_raw.txt instead of running sacct")
    parser.add_argument("--path-map", action="append", default=[], metavar="FROM=TO",
                        help="rewrite path prefixes before reading files (e.g. to read HPC paths "
                             "through a desktop mount)")
    args = parser.parse_args(argv)

    os.makedirs(args.out_dir, exist_ok=True)
    raw_path = os.path.join(args.out_dir, "sacct_raw.txt")
    if args.sacct_file:
        with open(args.sacct_file) as handle:
            raw = handle.read()
    else:
        try:
            raw = run_sacct(args)
        except (OSError, ValueError, SacctError) as exc:
            print("error: {}".format(exc), file=sys.stderr)
            return 1
        with open(raw_path, "w") as handle:
            handle.write(raw)
        print("Saved sacct output to {}".format(raw_path))

    pmap = PathMap(args.path_map)
    parsed = parse_sacct(raw)
    jobs = []
    for job_id, entry in sorted(parsed.items()):
        kind = JOB_NAMES.get(entry["job"].get("JobName", ""))
        if kind:
            try:
                jobs.append(job_row(job_id, entry, kind, args.log_dir, pmap))
            except Exception as exc:
                print("warning: job {}: {}".format(job_id, exc), file=sys.stderr)
    jobs.sort(key=lambda r: (r["submit"], r["job_id"]))
    sections = section_rows(jobs, pmap)
    write_csv(os.path.join(args.out_dir, "jobs.csv"), JOB_COLUMNS, jobs)
    write_csv(os.path.join(args.out_dir, "sections.csv"), SECTION_COLUMNS, sections)
    summarise(jobs, sections)
    return 0


if __name__ == "__main__":
    sys.exit(main())

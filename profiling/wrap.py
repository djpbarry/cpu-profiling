#!/usr/bin/env python3
"""Run one pipeline step as a child process and record what it cost (WP1).

Usage (from the repository root):

    python3 profiling/wrap.py --profile-dir DIR --section NAME --step STEP \
        [--input PATH ...] [--output PATH ...] -- COMMAND [ARGS ...]

Writes one small CSV (header + one row) per call to DIR/steps/, named so that
concurrent SLURM array tasks never write to the same file (appending to one
shared CSV from hundreds of nodes isn't safe on a network filesystem). Merge
them into DIR/steps.csv with profiling/collect_steps.py.

The wrapper does not change what the step does: the command runs with the same
arguments, environment and stdin/stdout/stderr, and the wrapper exits with the
command's exit status, so SLURM dependencies (afterok) behave as before. If
recording fails, a warning goes to stderr and the step's exit status is still
returned. A failed step still gets a row, with exit_code and error filled in.

A step killed from outside still leaves a row. On scancel, the SLURM time limit
or an out-of-memory kill, SLURM signals every process in the job. The batch
script's bash then exits, and SLURM kills whatever is left, which may include
this wrapper before it can write its final row. So the row is written three
times, each write replacing the last:
  1. when the step starts: identity, allocation, start_utc, input_bytes and
     error "incomplete: ...". exit_code is empty.
  2. if the wrapper receives SIGTERM, SIGINT or SIGHUP: end_utc and wall_s up
     to the signal, and the error names the signal. This is written before the
     signal is forwarded. The CPU, memory and I/O columns stay empty, because
     they come from reaping the child.
  3. when the command ends: the full row, as described below.
A row with an empty exit_code therefore means the step never finished
normally, or is still running.

What is measured, for the command and all its descendants that it waited for:
  wall_s           elapsed time of the command (monotonic clock)
  user_s, sys_s    CPU time, from wait4() rusage
  max_rss_mb       peak RSS of the largest single process in the tree
                   (not the sum across processes)
  fs_read_bytes,   bytes the kernel counted as read from / written to storage
  fs_write_bytes   (/proc/self/io read_bytes/write_bytes delta). Often 0 on
                   network filesystems (NFS, GPFS, Lustre), so io_rchar /
                   io_wchar (bytes passed through read/write syscalls) are
                   recorded too.
  input_bytes,     apparent size of the --input paths before the command runs
  output_bytes     and of the --output paths after it ends (files, or
                   directories summed recursively; missing paths count as 0)

Time spent outside the command (module loads, the wrapper itself, SLURM
scheduling) is not included; WP6/WP8 take that from sacct.

Standard library only, compatible with Python >= 3.6, so it can run under the
compute nodes' system python3 without pixi. Linux only (wait4, /proc).
"""
import argparse
import csv
import datetime
import os
import shlex
import signal
import socket
import subprocess
import sys
import time

COLUMNS = [
    # identity
    "section", "step", "slurm_job_id", "array_job_id", "array_task_id", "node",
    # allocation
    "alloc_cpus", "affinity_cpus", "req_mem_gb",
    # time
    "start_utc", "end_utc", "wall_s", "user_s", "sys_s",
    # memory
    "max_rss_mb",
    # I/O
    "fs_read_bytes", "fs_write_bytes", "io_rchar", "io_wchar",
    # data (n_inputs: number of --input paths, e.g. tiles per conversion task, WP6)
    "input_bytes", "output_bytes", "n_inputs",
    # outcome
    "exit_code", "timed_out", "error",
    # provenance
    "command",
]

TIMEOUT_EXIT_CODE = 124  # what coreutils `timeout` returns when it fires


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def alloc_cpus():
    """CPUs SLURM allocated to this job, as SLURM reports them ('' outside SLURM).

    SLURM_JOB_CPUS_PER_NODE first: it is the real allocation, which is what the job
    is charged for. SLURM_CPUS_PER_TASK is only the request, and SLURM may allocate
    more to cover the memory request (on nemo, --mem=128G brings 6 CPUs). Before
    2026-12-10 the order was reversed, but no job set --cpus-per-task, so every
    earlier row came from SLURM_JOB_CPUS_PER_NODE anyway.
    """
    # e.g. "4", "4(x2)" or "4,2"; these jobs are single-task, single-node.
    value = os.environ.get("SLURM_JOB_CPUS_PER_NODE", "")
    if value:
        return value.split("(")[0].split(",")[0]
    return os.environ.get("SLURM_CPUS_PER_TASK", "")


def affinity_cpus():
    """CPUs this process may actually run on (cpuset/cgroup), for comparison with alloc_cpus."""
    try:
        return str(len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return ""


def req_mem_gb():
    """Memory SLURM allocated, in GB ('' outside SLURM)."""
    per_node = os.environ.get("SLURM_MEM_PER_NODE")
    if per_node:
        return "{:.3f}".format(int(per_node) / 1024.0)
    per_cpu = os.environ.get("SLURM_MEM_PER_CPU")
    cpus = alloc_cpus()
    if per_cpu and cpus:
        return "{:.3f}".format(int(per_cpu) * int(cpus) / 1024.0)
    return ""


def read_proc_io():
    """This process's /proc/self/io counters, or None if unavailable.

    The kernel adds a child's counters (and those of its reaped descendants)
    to its parent's when the parent reaps it, so the delta across wait4()
    covers the whole command tree.
    """
    try:
        with open("/proc/self/io") as handle:
            counters = {}
            for line in handle:
                key, _, value = line.partition(":")
                counters[key.strip()] = int(value)
            return counters
    except (OSError, ValueError):
        return None


def path_bytes(paths):
    total = 0
    for path in paths:
        if os.path.isfile(path):
            total += os.path.getsize(path)
        elif os.path.isdir(path):
            for root, _dirs, files in os.walk(path):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        pass  # removed while walking
    return total


def run_command(command, on_signal=None):
    """Run command, wait for it with wait4, return (exit_code, rusage, error, wall_s, signal_received).

    on_signal(signum, elapsed_s), if given, is called on the first SIGTERM,
    SIGINT or SIGHUP, before the signal is forwarded to the child.
    """
    received = {"signal": None}
    proc_holder = {"pid": None}
    start = time.monotonic()

    def forward(signum, _frame):
        # SLURM sends SIGTERM to every process in the job at its time limit or
        # on scancel; the child usually gets it directly too. Record the signal
        # first, because SLURM may kill this wrapper soon after (see module
        # docstring). Then forward it in case the child didn't get it. Don't
        # call Popen.poll() here: it would reap the child and lose its rusage.
        first = received["signal"] is None
        received["signal"] = signum
        if first and on_signal is not None:
            try:
                on_signal(signum, time.monotonic() - start)
            except Exception:
                pass  # recording must never get in the way of the step
        if proc_holder["pid"] is not None:
            try:
                os.kill(proc_holder["pid"], signum)
            except OSError:
                pass

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, forward)

    try:
        proc = subprocess.Popen(command)
    except OSError as exc:
        return 127, None, "could not start command: {}".format(exc), time.monotonic() - start, None
    proc_holder["pid"] = proc.pid
    _pid, status, rusage = os.wait4(proc.pid, 0)  # retried on EINTR (PEP 475)
    wall_s = time.monotonic() - start
    proc.returncode = 0  # already reaped; stop Popen from trying again

    error = ""
    if os.WIFSIGNALED(status):
        signum = os.WTERMSIG(status)
        exit_code = 128 + signum
        error = "killed by signal {} ({})".format(signum, signal.Signals(signum).name)
    else:
        exit_code = os.WEXITSTATUS(status)
        if exit_code != 0:
            error = "exit status {}".format(exit_code)
    if received["signal"] is not None:
        note = "wrapper received {} (SLURM time limit or scancel?)".format(
            signal.Signals(received["signal"]).name)
        error = "{}; {}".format(error, note) if error else note
    return exit_code, rusage, error, wall_s, received["signal"]


def step_ident(section, step):
    """File-name stem for one step run: <section>__<step>__<jobid>[_<taskid>].

    Also used by stitch_setup.py, so a stitch's stages and run-info files share
    the name of its steps row.
    """
    job = os.environ.get("SLURM_ARRAY_JOB_ID") or os.environ.get("SLURM_JOB_ID")
    task = os.environ.get("SLURM_ARRAY_TASK_ID")
    if job:
        ident = "{}_{}".format(job, task) if task else job
    else:
        ident = "local-{}-{}".format(socket.gethostname(), os.getppid())
    safe = lambda text: "".join(c if c.isalnum() or c in "-_." else "_" for c in text)
    return "{}__{}__{}".format(safe(section), safe(step), safe(ident))


def row_filename(section, step):
    return step_ident(section, step) + ".csv"


def write_row(profile_dir, row):
    steps_dir = os.path.join(profile_dir, "steps")
    os.makedirs(steps_dir, exist_ok=True)
    final = os.path.join(steps_dir, row_filename(row["section"], row["step"]))
    tmp = final + ".tmp"
    with open(tmp, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerow(row)
    os.replace(tmp, final)  # never leave a half-written row for collect_steps.py
    return final


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile-dir", required=True, help="Directory for profiling output")
    parser.add_argument("--section", required=True, help="Section name (input subdirectory name)")
    parser.add_argument("--step", required=True, help="Step name, e.g. positions, convert, stitch")
    parser.add_argument("--input", action="append", default=[], help="Input path to size (repeatable)")
    parser.add_argument("--output", action="append", default=[], help="Output path to size (repeatable)")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- followed by the command to run")
    args = parser.parse_args(argv)

    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no command given after --")

    row = dict.fromkeys(COLUMNS, "")
    row.update(
        section=args.section,
        step=args.step,
        slurm_job_id=os.environ.get("SLURM_JOB_ID", ""),
        array_job_id=os.environ.get("SLURM_ARRAY_JOB_ID", ""),
        array_task_id=os.environ.get("SLURM_ARRAY_TASK_ID", ""),
        node=os.environ.get("SLURMD_NODENAME") or socket.gethostname(),
        n_inputs=len(args.input),
        command=" ".join(shlex.quote(part) for part in command),
    )
    try:
        row.update(alloc_cpus=alloc_cpus(), affinity_cpus=affinity_cpus(), req_mem_gb=req_mem_gb(),
                   input_bytes=path_bytes(args.input))
    except Exception as exc:  # profiling must never stop the step from running
        print("profiling/wrap.py: warning: {}".format(exc), file=sys.stderr)

    def record(stage):
        try:
            return write_row(args.profile_dir, row)
        except Exception as exc:
            print("profiling/wrap.py: warning: could not record {} profile row: {}".format(stage, exc),
                  file=sys.stderr)
            return None

    def on_signal(signum, elapsed_s):
        # Interim row: SLURM may kill the wrapper before the command ends.
        row.update(end_utc=utc_now(), wall_s="{:.3f}".format(elapsed_s),
                   error="incomplete: wrapper received {} (scancel, SLURM time limit or "
                         "out-of-memory kill?); no CPU/memory figures".format(
                             signal.Signals(signum).name))
        record("interim")

    io_before = read_proc_io()
    row["start_utc"] = utc_now()
    row["error"] = "incomplete: step started but no end record (still running, or killed before it finished?)"
    record("provisional")
    exit_code, rusage, error, wall_s, _signal = run_command(command, on_signal)
    row["end_utc"] = utc_now()
    io_after = read_proc_io()

    try:
        row.update(wall_s="{:.3f}".format(wall_s), exit_code=exit_code, error=error,
                   timed_out=int(exit_code == TIMEOUT_EXIT_CODE
                                 and os.path.basename(command[0]) == "timeout"))
        if rusage is not None:
            row.update(user_s="{:.3f}".format(rusage.ru_utime),
                       sys_s="{:.3f}".format(rusage.ru_stime),
                       max_rss_mb="{:.1f}".format(rusage.ru_maxrss / 1024.0))  # KiB on Linux
        if io_before is not None and io_after is not None:
            delta = lambda key: io_after.get(key, 0) - io_before.get(key, 0)
            row.update(fs_read_bytes=delta("read_bytes"), fs_write_bytes=delta("write_bytes"),
                       io_rchar=delta("rchar"), io_wchar=delta("wchar"))
        row["output_bytes"] = path_bytes(args.output)
        path = write_row(args.profile_dir, row)
        print("profiling/wrap.py: recorded {} -> {}".format(args.step, path), file=sys.stderr)
    except Exception as exc:
        print("profiling/wrap.py: warning: could not record profile row: {}".format(exc),
              file=sys.stderr)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())

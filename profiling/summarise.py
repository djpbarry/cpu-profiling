#!/usr/bin/env python3
"""Summarise profiling runs into cpu_intensity_summary.csv for the demand model (WP7, WP9).

Usage (after collect_steps.py has merged each profiling directory):

    python profiling/summarise.py --run JKAW216=ladder/prof --run JKAW216=wp4/prof \
        --run delaune=prof_brain --section-sizes jkaw_sections.csv --outdir summary/

--run DATASET=PROFILE_DIR   repeatable; rows are pooled per dataset
--section-sizes CSV         optional, columns section,raw_bytes (e.g. every section of a
                            whole brain): adds a brain-weighted cost per TB, from fits
--outdir DIR                default: current directory

Writes:
  cpu_intensity_summary.csv  one row per (dataset, task_family, config): conversion mode and
                             tiles per task, or stitch threads and allocated CPUs
  storage_by_section.csv     WP7: bytes at each stage per stitched section
  scaling_fit.csv            fits of core-h against raw bytes per (dataset, family, config):
                             linear (a + b x, as gpu-benchmark's fit_scaling.py) and power law
  cpu_intensity.png          core-h per TB against threads, and stitch core-h against raw
                             bytes (only if matplotlib is installed)

Conventions (plan §3.5, as gpu-benchmark): a core-hour is wall time x allocated CPUs, what
the allocation costs; CPU used (user + sys) is reported beside it. Per-TB figures use raw
bytes as acquired (the conversion step's --input bytes: the raw tiles), all channels.

Which rows count:
  - conversion: every task of a section that has a counted stitch, whatever its status (a
    failed conversion still cost its allocation; counts are in `statuses`).
  - stitch: status ok or z_spread (z_spread = tiles moved in z by pairwise shifts; the cost
    is real, the alignment is doubtful: see notes). Other statuses are listed in `statuses`
    and left out of the rates.
Core-h come from the profiling rows (wall_s), which leave out SLURM job start-up (15-20 s per
job on nemo, WP6). Use sacct (harvest_sacct.py) for the billed allocation.
"""
import argparse
import csv
import math
import os
import statistics
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DATA_CLASS = "high-end LM (serial two-photon tomography)"
COUNTED_STITCH = ("ok", "z_spread")
TB = 1e12

SUMMARY_COLUMNS = [
    "dataset", "data_class", "task_family", "config", "threads", "alloc_cpus",
    "n_points", "sections", "raw_tb",
    "core_h_per_TB_raw", "core_h_per_TB_raw_low", "core_h_per_TB_raw_high",
    "cpu_used_h_per_TB_raw", "cpu_efficiency",
    "peak_rss_gb", "peak_rss_gb_per_raw_gb",
    "storage_multiplier", "storage_multiplier_after_cleanup",
    "wall_h_per_section", "parallel_efficiency", "fixed_cost_s",
    "fit_core_h_per_TB", "fit_r2", "loglog_exponent",
    "brain_core_h", "brain_core_h_per_TB_raw",
    "statuses", "source", "notes",
]
STORAGE_COLUMNS = [
    "dataset", "section", "raw_bytes", "converted_bytes", "stitched_bytes", "fused_bytes",
    "dataset_h5_xml_bytes", "peak_scratch_bytes", "storage_multiplier",
    "storage_multiplier_after_cleanup", "source",
]
FIT_COLUMNS = [
    "dataset", "task_family", "config", "n_points", "raw_bytes_min", "raw_bytes_max",
    "a_core_h", "b_core_h_per_TB", "r2", "loglog_exponent", "power_coeff", "power_r2_log",
    "power_max_rel_residual",
]


def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return math.nan


def read_csv(path):
    if not os.path.isfile(path):
        return []
    with open(path, newline="") as handle:
        return list(csv.DictReader(handle))


def fmt(value, digits=4):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    if isinstance(value, float):
        return "{:.{}g}".format(value, digits)
    return str(value)


def convert_config(rows):
    """Conversion configuration of a group of tasks, from their commands and n_inputs."""
    k = max(int(num(r.get("n_inputs")) or 1) if not math.isnan(num(r.get("n_inputs"))) else 1
            for r in rows)
    commands = " ".join(r.get("command", "") for r in rows[:5])
    if "--tile" in commands:
        mode = "batch"
    elif "bash -c" in commands:
        mode = "loop"
    else:
        mode = "one tile per task" if k == 1 else "batch"
    return "{} K={}".format(mode, k) if mode != "one tile per task" else "upstream (K=1)"


def linear_fit(x, y):
    n = len(x)
    if n < 2 or len(set(x)) < 2:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sxx = sum((a - mx) ** 2 for a in x)
    b = sum((a - mx) * (c - my) for a, c in zip(x, y)) / sxx
    a = my - b * mx
    ss_tot = sum((c - my) ** 2 for c in y)
    ss_res = sum((c - (a + b * xi)) ** 2 for xi, c in zip(x, y))
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else math.nan
    return a, b, r2


def power_fit(x, y):
    """y = c * x^k, by least squares on logs: (c, k, r2 on the log scale, max relative residual)."""
    pts = [(a, c) for a, c in zip(x, y) if a > 0 and c > 0]
    if len(pts) < 2:
        return None
    fit = linear_fit([math.log(a) for a, _ in pts], [math.log(c) for _, c in pts])
    if fit is None:
        return None
    lc, k, r2 = fit
    c = math.exp(lc)
    worst = max(abs(yy / (c * xx ** k) - 1) for xx, yy in pts)
    return c, k, r2, worst


def load_run(dataset, profile_dir):
    """Per-section records from one profiling directory."""
    steps = read_csv(os.path.join(profile_dir, "steps.csv"))
    if steps and "status" not in steps[0]:
        raise SystemExit("{}: steps.csv has no status column; run collect_steps.py on it first".format(profile_dir))
    runinfo = defaultdict(dict)
    for r in read_csv(os.path.join(profile_dir, "runinfo.csv")):
        runinfo[r["slurm_job_id"]][r["key"]] = r["value"]
    outcome = {r["slurm_job_id"]: r for r in read_csv(os.path.join(profile_dir, "outcome.csv"))}

    by_section = defaultdict(list)
    for r in steps:
        by_section[r["section"]].append(r)

    sections = []
    for section, rows in sorted(by_section.items()):
        conv = [r for r in rows if r["step"] == "convert"]
        stitches = [r for r in rows if r["step"] == "stitch"]
        raw = sum(num(r["input_bytes"]) for r in conv if not math.isnan(num(r["input_bytes"])))
        converted = sum(num(r["output_bytes"]) for r in conv if not math.isnan(num(r["output_bytes"])))
        tiles = sum(int(num(r.get("n_inputs"))) if num(r.get("n_inputs")) > 0 else 1 for r in conv)
        rec = dict(dataset=dataset, section=section, source=profile_dir, raw=raw, converted=converted,
                   tiles=tiles, conv=conv, stitches=[])
        for s in stitches:
            info = runinfo.get(s["slurm_job_id"], {})
            oc = outcome.get(s["slurm_job_id"], {})
            rec["stitches"].append(dict(
                row=s, status=s.get("status", ""), threads=info.get("stitch_threads", ""),
                variant=info.get("stitch_variant", ""),
                ij_threads=info.get("ij_threads", ""), alloc=num(s["alloc_cpus"]),
                wall=num(s["wall_s"]), cpu=num(s["user_s"]) + num(s["sys_s"]),
                rss_gb=num(s["max_rss_mb"]) / 1024, out=num(s["output_bytes"]),
                fused=num(oc.get("fused_bytes")), job=s["slurm_job_id"]))
        sections.append(rec)
    return sections


def is_upstream_params(st):
    """Upstream's stitching parameters: no variant, or the labelled 'baseline'."""
    return st.get("variant", "") in ("", "baseline")


def stitch_config(st):
    parts = []
    if st["threads"]:
        parts.append("{} threads".format(st["threads"]))
    if not is_upstream_params(st):
        parts.append("variant " + st["variant"])
    return ", ".join(parts) or "upstream allocation"


def summarise(all_sections, sizes):
    summary, storage, fits = [], [], []

    # ---- WP7 storage, per section with a counted stitch (the last one, if several)
    for rec in all_sections:
        counted = [s for s in rec["stitches"] if s["status"] in COUNTED_STITCH]
        if not counted or not rec["raw"]:
            continue
        # A parameter variant can change the fused size: prefer upstream's parameters.
        counted = [s for s in counted if is_upstream_params(s)] or counted
        st = counted[-1]
        fused = st["fused"] if not math.isnan(st["fused"]) else math.nan
        peak = rec["converted"] + st["out"]
        storage.append(dict(
            dataset=rec["dataset"], section=rec["section"], raw_bytes=int(rec["raw"]),
            converted_bytes=int(rec["converted"]), stitched_bytes=fmt(st["out"], 12),
            fused_bytes=fmt(fused, 12),
            dataset_h5_xml_bytes=fmt(st["out"] - fused if not math.isnan(fused) else math.nan, 12),
            peak_scratch_bytes=fmt(peak, 12), storage_multiplier=fmt(peak / rec["raw"]),
            storage_multiplier_after_cleanup=fmt(st["out"] / rec["raw"]), source=rec["source"]))
    storage_by = {(s["dataset"], s["section"]): s for s in storage}

    # ---- Conversion: group sections by (dataset, config)
    groups = defaultdict(list)
    for rec in all_sections:
        if rec["conv"] and any(s["status"] in COUNTED_STITCH for s in rec["stitches"]) and rec["raw"]:
            groups[(rec["dataset"], convert_config(rec["conv"]))].append(rec)
    for (dataset, config), recs in sorted(groups.items()):
        per = []
        for rec in recs:
            core_h = sum(num(r["wall_s"]) * num(r["alloc_cpus"]) for r in rec["conv"]) / 3600
            cpu_h = sum(num(r["user_s"]) + num(r["sys_s"]) for r in rec["conv"]) / 3600
            starts = [r["start_utc"] for r in rec["conv"] if r.get("start_utc")]
            ends = [r["end_utc"] for r in rec["conv"] if r.get("end_utc")]
            per.append(dict(raw=rec["raw"], core_h=core_h, cpu_h=cpu_h,
                            rss=max(num(r["max_rss_mb"]) for r in rec["conv"]) / 1024,
                            alloc=statistics.median(num(r["alloc_cpus"]) for r in rec["conv"]),
                            makespan_h=span_h(starts, ends), statuses=[r["status"] for r in rec["conv"]]))
        tasks = [len(r["conv"]) for r in recs]
        summary.append(rate_row(dataset, "format_conversion", config, "", per, recs, storage_by, sizes, fits,
                                notes="{}-{} tasks per section; wall_h_per_section is the array's "
                                      "first start to last end".format(min(tasks), max(tasks)),
                                wall_key="makespan_h"))

    # ---- Stitch: group by (dataset, thread config); one point per stitch
    groups = defaultdict(list)
    for rec in all_sections:
        for st in rec["stitches"]:
            groups[(rec["dataset"], stitch_config(st))].append((rec, st))
    # Parallel efficiency = core-h of the smallest allocation / core-h of this one, per section
    # (allocated CPUs, not threads: SLURM allocates at least 2 CPUs on nemo, and Java uses more
    # than its thread count for JIT and GC).
    base = {}  # (dataset, section) -> (alloc, median wall) of the smallest thread setting
    for (dataset, config), pairs in groups.items():
        for rec, st in pairs:
            if st["status"] in COUNTED_STITCH and st["threads"]:
                key = (dataset, rec["section"])
                n = num(st["threads"])
                if key not in base or n < base[key][0]:
                    base[key] = (n, [])
    for (dataset, config), pairs in groups.items():
        for rec, st in pairs:
            key = (dataset, rec["section"])
            if st["status"] in COUNTED_STITCH and key in base and num(st["threads"]) == base[key][0]:
                base[key][1].append(st["wall"] * st["alloc"])
    base = {k: statistics.median(v[1]) for k, v in base.items() if v[1]}

    def order(item):
        (dataset, config), _pairs = item
        threads = num(config.split()[0])
        return (dataset, math.isnan(threads), threads)

    for (dataset, config), pairs in sorted(groups.items(), key=order):
        counted = [(rec, st) for rec, st in pairs if st["status"] in COUNTED_STITCH and rec["raw"]]
        per = [dict(raw=rec["raw"], core_h=st["wall"] * st["alloc"] / 3600, cpu_h=st["cpu"] / 3600,
                    rss=st["rss_gb"], alloc=st["alloc"], makespan_h=st["wall"] / 3600,
                    statuses=[st["status"]], section=rec["section"], wall=st["wall"],
                    threads=num(st["threads"]) if st["threads"] else st["alloc"])
               for rec, st in counted]
        statuses = [st["status"] for _rec, st in pairs]
        effs = [base[(dataset, p["section"])] / (p["alloc"] * p["wall"])
                for p in per if (dataset, p["section"]) in base and p["wall"] > 0]
        ij = sorted({st["ij_threads"] for _r, st in counted if st["ij_threads"]})
        notes = []
        if any(s == "z_spread" for s in statuses):
            notes.append("z_spread stitches counted (cost real; tiles displaced in z)")
        if ij:
            notes.append("ij_threads " + "/".join(ij))
        row = rate_row(dataset, "stitching", config,
                       pairs[0][1]["threads"] if pairs[0][1]["threads"] else "", per,
                       [rec for rec, _st in counted], storage_by, sizes, fits,
                       notes="; ".join(notes), wall_key="makespan_h", all_statuses=statuses)
        row["parallel_efficiency"] = fmt(statistics.median(effs)) if effs else ""
        summary.append(row)
    return summary, storage, fits


def span_h(starts, ends):
    if not starts or not ends:
        return math.nan
    from datetime import datetime
    # wrap.py writes e.g. 2026-12-10T11:34:13.911496Z
    parse = lambda s: datetime.strptime(s.replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S")
    try:
        return (max(map(parse, ends)) - min(map(parse, starts))).total_seconds() / 3600
    except ValueError:
        return math.nan


def rate_row(dataset, family, config, threads, per, recs, storage_by, sizes, fits, notes="",
             wall_key="makespan_h", all_statuses=None):
    raw = sum(p["raw"] for p in per)
    core_h = sum(p["core_h"] for p in per)
    cpu_h = sum(p["cpu_h"] for p in per)
    rates = [p["core_h"] / (p["raw"] / TB) for p in per if p["raw"]]
    statuses = all_statuses if all_statuses is not None else [s for p in per for s in p["statuses"]]
    counts = defaultdict(int)
    for s in statuses:
        counts[s] += 1
    sections = sorted({r["section"] for r in recs})
    store = [storage_by[(dataset, s)] for s in sections if (dataset, s) in storage_by]
    peak_rss = max((p["rss"] for p in per), default=math.nan)
    row = dict(
        dataset=dataset, data_class=DATA_CLASS, task_family=family, config=config, threads=threads,
        alloc_cpus="/".join(sorted({fmt(p["alloc"], 3) for p in per})),
        n_points=len(per), sections=len(sections), raw_tb=fmt(raw / TB),
        core_h_per_TB_raw=fmt(core_h / (raw / TB)) if raw else "",
        core_h_per_TB_raw_low=fmt(min(rates)) if rates else "",
        core_h_per_TB_raw_high=fmt(max(rates)) if rates else "",
        cpu_used_h_per_TB_raw=fmt(cpu_h / (raw / TB)) if raw else "",
        cpu_efficiency=fmt(cpu_h / core_h) if core_h else "",
        peak_rss_gb=fmt(peak_rss),
        peak_rss_gb_per_raw_gb=fmt(max(p["rss"] / (p["raw"] / 1e9) for p in per)) if per else "",
        storage_multiplier=fmt(statistics.median(num(s["storage_multiplier"]) for s in store)) if store else "",
        storage_multiplier_after_cleanup=fmt(statistics.median(
            num(s["storage_multiplier_after_cleanup"]) for s in store)) if store else "",
        wall_h_per_section=fmt(statistics.median(p[wall_key] for p in per)) if per else "",
        statuses=";".join("{} {}".format(n, s) for s, n in sorted(counts.items())),
        source=";".join(sorted({r["source"] for r in recs})), notes=notes)

    # Fits of core-h against raw bytes (one point per section or stitch)
    x = [p["raw"] for p in per]
    y = [p["core_h"] for p in per]
    lin, pw = linear_fit(x, y), power_fit(x, y)
    if lin:
        a, b, r2 = lin
        row.update(fit_core_h_per_TB=fmt(b * TB), fit_r2=fmt(r2), fixed_cost_s=fmt(a * 3600))
        if a < 0:
            row["notes"] = (row["notes"] + "; " if row["notes"] else "") + "negative linear intercept"
    if pw:
        row["loglog_exponent"] = fmt(pw[1], 3)
        if pw[1] > 1.1:
            row["notes"] = (row["notes"] + "; " if row["notes"] else "") + \
                "superlinear: use brain_core_h_per_TB_raw (power law over real section sizes), not the linear fit"
    if lin or pw:
        fits.append(dict(dataset=dataset, task_family=family, config=config, n_points=len(per),
                         raw_bytes_min=fmt(min(x), 12), raw_bytes_max=fmt(max(x), 12),
                         a_core_h=fmt(lin[0]) if lin else "", b_core_h_per_TB=fmt(lin[1] * TB) if lin else "",
                         r2=fmt(lin[2]) if lin else "", loglog_exponent=fmt(pw[1], 3) if pw else "",
                         power_coeff=fmt(pw[0], 6) if pw else "", power_r2_log=fmt(pw[2]) if pw else "",
                         power_max_rel_residual=fmt(pw[3]) if pw else ""))
    # Brain-weighted cost over a whole brain's section sizes. Stitching: the power law,
    # since its cost is superlinear in section size. Conversion: the pooled rate, since it
    # is linear in tiles (its power fit is poor: per-task start-up varies).
    if sizes.get(dataset) and raw and (family != "stitching" or (pw and len(per) >= 3)):
        brain = sizes[dataset]
        if family == "stitching":
            total = sum(pw[0] * b ** pw[1] for b in brain)
        else:
            total = core_h / raw * sum(brain)
        row["brain_core_h"] = fmt(total)
        row["brain_core_h_per_TB_raw"] = fmt(total / (sum(brain) / TB))
        if min(brain) < min(x) * 0.9 or max(brain) > max(x) * 1.1:
            row["notes"] = (row["notes"] + "; " if row["notes"] else "") + \
                "brain sections outside the fitted size range (extrapolated)"
    return row


def write(path, columns, rows):
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, restval="")
        writer.writeheader()
        writer.writerows(rows)
    print("Wrote {} rows to {}".format(len(rows), path))


def plot(summary, all_sections, path):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib not installed; no figure", file=sys.stderr)
        return
    from matplotlib.ticker import ScalarFormatter
    fig, (ax1, ax2, ax3) = plt.subplots(1, 3, figsize=(15, 4.3))

    by_ds = defaultdict(list)
    for r in summary:
        if r["task_family"] == "stitching" and r["threads"]:
            by_ds[r["dataset"]].append((num(r["threads"]), num(r["core_h_per_TB_raw"]),
                                        num(r["wall_h_per_section"]) * 60))
    ax1b = ax1.twinx() if by_ds else None
    for ds, pts in by_ds.items():
        pts.sort()
        line, = ax1.plot([p[0] for p in pts], [p[1] for p in pts], "o-", label=ds + ": core-h per TB")
        ax1b.plot([p[0] for p in pts], [p[2] for p in pts], "s--", color=line.get_color(), alpha=0.5,
                  label=ds + ": wall per stitch")
    ax1.set_xscale("log", base=2)
    ax1.xaxis.set_major_formatter(ScalarFormatter())
    ax1.xaxis.get_major_formatter().set_scientific(False)
    ax1.set_xticks([1, 2, 4, 8, 16, 32])
    ax1.set_xticklabels(["1", "2", "4", "8", "16", "32"])
    ax1.set_xlabel("stitch threads (-u)")
    ax1.set_ylabel("core-h per TB raw (allocated)")
    ax1.set_title("Stitching cost against threads")
    if by_ds:
        ax1.set_ylim(bottom=0)
        ax1b.set_ylim(bottom=0)
        ax1b.set_ylabel("median wall per stitch (min)")
        handles = ax1.get_legend_handles_labels()
        handles_b = ax1b.get_legend_handles_labels()
        ax1.legend(handles[0] + handles_b[0], handles[1] + handles_b[1], fontsize=8, loc="upper center")
    else:
        ax1.text(0.5, 0.5, "no thread sweep in these runs", ha="center", va="center",
                 transform=ax1.transAxes, color="grey")

    # Stitch core-h per section at upstream's allocation, against raw bytes and tiles,
    # with the power-law fit from scaling_fit where there is one.
    fits = {r["dataset"]: r for r in summary if r["task_family"] == "stitching" and not r["threads"]}
    for ds in sorted({rec["dataset"] for rec in all_sections}):
        pts = [(rec["raw"] / 1e9, rec["tiles"], st["wall"] * st["alloc"] / 3600)
               for rec in all_sections if rec["dataset"] == ds and rec["raw"]
               for st in rec["stitches"]
               if st["status"] in COUNTED_STITCH and not st["threads"] and is_upstream_params(st)]
        if not pts:
            continue
        line, = ax2.plot([p[0] for p in pts], [p[2] for p in pts], "o", label=ds)
        ax3.plot([p[1] for p in pts], [p[2] for p in pts], "o", color=line.get_color(), label=ds)
        pw = power_fit([p[0] * 1e9 for p in pts], [p[2] for p in pts])
        if pw and len({p[0] for p in pts}) > 2:
            xs = [min(p[0] for p in pts) * (max(p[0] for p in pts) / min(p[0] for p in pts)) ** (i / 50)
                  for i in range(51)]
            ax2.plot(xs, [pw[0] * (x * 1e9) ** pw[1] for x in xs], "-", color=line.get_color(), alpha=0.6,
                     label="{} fit, exponent {:.2f}".format(ds, pw[1]))
    for ax, label in ((ax2, "raw GB per section"), (ax3, "tiles per section")):
        ax.set_xscale("log")
        ax.set_yscale("log")
        for axis in (ax.xaxis, ax.yaxis):
            axis.set_major_formatter(ScalarFormatter())
            axis.set_minor_formatter(ScalarFormatter())
        ax.tick_params(axis="both", which="minor", labelsize=7)
        ax.set_xlabel(label)
        ax.set_ylabel("stitch core-h (upstream allocation)")
        ax.legend(fontsize=8)
    ax2.xaxis.set_minor_formatter(plt.NullFormatter())
    lo, hi = ax2.get_xlim()
    ax2.set_xticks([t for t in (0.2, 0.3, 0.5, 1, 2, 3, 5, 8, 10, 20, 50) if lo <= t <= hi])
    ax2.set_xlim(lo, hi)
    ax2.set_title("Stitching cost against section size")
    ax3.set_title("... against tiles per section")
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    print("Wrote", path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--run", action="append", required=True, metavar="DATASET=PROFILE_DIR")
    parser.add_argument("--section-sizes", action="append", default=[], metavar="[DATASET=]CSV",
                        help="CSV with section,raw_bytes for a whole brain; DATASET= defaults to the first --run's")
    parser.add_argument("--outdir", default=".")
    args = parser.parse_args(argv)

    all_sections = []
    for spec in args.run:
        dataset, _, path = spec.partition("=")
        if not path:
            raise SystemExit("--run needs DATASET=PROFILE_DIR, got " + spec)
        all_sections += load_run(dataset, path)
    sizes = {}
    for spec in args.section_sizes:
        dataset, _, path = spec.rpartition("=")
        dataset = dataset or args.run[0].partition("=")[0]
        sizes[dataset] = [num(r["raw_bytes"]) for r in read_csv(path) if num(r.get("raw_bytes")) > 0
                          and r.get("section", "").startswith(dataset)]

    summary, storage, fits = summarise(all_sections, sizes)
    os.makedirs(args.outdir, exist_ok=True)
    write(os.path.join(args.outdir, "cpu_intensity_summary.csv"), SUMMARY_COLUMNS, summary)
    write(os.path.join(args.outdir, "storage_by_section.csv"), STORAGE_COLUMNS, storage)
    write(os.path.join(args.outdir, "scaling_fit.csv"), FIT_COLUMNS, fits)
    plot(summary, all_sections, os.path.join(args.outdir, "cpu_intensity.png"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

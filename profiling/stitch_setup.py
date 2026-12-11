#!/usr/bin/env python3
"""Prepare a profiled stitch: a timed copy of the macro, and a record of the software (WP2).

Usage (from run_bigstitcher.sh, only when PROFILE_DIR is set):

    macro=$(python3 ./profiling/stitch_setup.py --profile-dir DIR --section NAME \
                --macro ./Run_BigStitcher.ijm --fiji "$FIJI_PATH")

It prints the path of the timed macro on stdout, and nothing else. If anything
goes wrong, it exits non-zero with a warning on stderr, and the caller falls back
to the original macro. A profiling failure must never stop the stitch.

The timed macro is generated from the original at job start, never edited by
hand, so its BigStitcher parameters are always the original's. Each line that
starts with run("...") is kept byte for byte, with two lines added: a timestamp
before it, and after it a call that appends one row to the stage file. After
the last stage comes one call that records software info, plus the helper
functions at the end. Every added line ends with "// [profiling]".
Everything else is copied unchanged. The generator checks that removing the
added lines gives back the original exactly.

Files written, named like the stitch's steps row (<section>__stitch__<jobid>):
  DIR/macros/<ident>.ijm      the timed macro that was run
  DIR/stages/<ident>.csv      one row per BigStitcher stage, appended by the macro
                              as each stage ends. A killed stitch keeps the
                              stages it finished.
  DIR/runinfo/<ident>.csv     key,value: launcher, Fiji directory, key jar
                              versions, repository commit (written here), plus
                              ImageJ and Java versions, max heap and ImageJ
                              thread count (appended by the macro from inside
                              Fiji, where they are authoritative)
  DIR/runinfo/<ident>_jars.txt  every jar in Fiji's jars/ and plugins/

Parameter variants (submit_all_jobs.sh -P <name>, which sets STITCH_VARIANT): the named
variant from profiling/stitch_variants.txt is applied to the original macro first, and
the timed macro is generated from the result. The identity check is then against the
variant. Its name and changes go into the run info (stitch_variant, stitch_variant_spec).
If a variant can't be applied, this exits non-zero like any other failure, and
run_bigstitcher.sh then refuses to stitch rather than run upstream's parameters under
the variant's name. To check a variant without a job:

    python3 profiling/stitch_setup.py --check --variant NAME --macro ./Run_BigStitcher.ijm

Standard library only, Python >= 3.6.
"""
import argparse
import csv
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wrap import step_ident  # noqa: E402

STAGE_COLUMNS = ["section", "slurm_job_id", "stage_index", "stage", "command",
                 "start_ms", "end_ms", "duration_s"]
RUNINFO_COLUMNS = ["section", "slurm_job_id", "key", "value"]

# BigStitcher command -> stage name in stages.csv. Other commands get a slug of their name.
STAGE_NAMES = {
    "Define Multi-View Dataset": "define_resave",
    "Calculate pairwise shifts ...": "pairwise_shifts",
    "Filter pairwise shifts ...": "filter",
    "Optimize globally and apply shifts ...": "optimize",
    "Image Fusion": "fusion",
}

# Jars whose versions go into runinfo as separate keys (prefix of the jar file name).
KEY_JARS = ["BigStitcher", "multiview-reconstruction", "bigdataviewer-core", "spim_data",
            "n5", "n5-hdf5", "imglib2", "ij", "imagej", "formats-api"]

RUN_LINE = re.compile(r'^(\s*)run\("([^"]+)"')
MARK = "// [profiling] "  # every added line ends with this, so it can be stripped again


def slug(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def ijm_string(text):
    """An ImageJ macro string literal."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def timed_macro(original, section, job_id, stages_path, runinfo_path):
    """Return the timed macro text and the list of (index, stage, command) it times."""
    mark = MARK.rstrip()
    lines = [l if l.endswith("\n") else l + "\n" for l in original.splitlines(True)]
    out, stages, last_stage_line = [], [], None
    for line in lines:
        match = RUN_LINE.match(line)
        if not match:
            out.append(line)
            continue
        if not line.rstrip().endswith(");"):
            raise ValueError("run(...) call spans several lines, can't time it: " + line.strip())
        indent, command = match.group(1), match.group(2)
        index = len(stages) + 1
        stage = STAGE_NAMES.get(command, slug(command))
        stages.append((index, stage, command))
        out.append("{}profT0 = getTime(); {}\n".format(indent, mark))
        out.append(line)
        out.append("{}profStage({}, {}, {}, profT0, getTime()); {}\n".format(
            indent, index, ijm_string(stage), ijm_string(command), mark))
        last_stage_line = (len(out), indent)
    if not stages:
        raise ValueError("no run(...) lines found in the macro")
    # Software info from inside Fiji, after the last stage: if a call() here
    # fails, the macro aborts, and it should cost these fields, not the stitch.
    position, indent = last_stage_line
    out.insert(position, "{}profRunInfo(); {}\n".format(indent, mark))

    prefix = "{},{},".format(section, job_id)
    out.append("// Added by profiling/stitch_setup.py; not part of the pipeline. {}\n".format(mark))
    out.append("""function profStage(index, stage, command, t0, t1) {{ {mark}
\tline = {prefix} + index + "," + stage + "," + "\\"" + command + "\\"" + "," + d2s(t0, 0) + "," + d2s(t1, 0) + "," + d2s((t1 - t0) / 1000, 3); {mark}
\tFile.append(line, {stages}); {mark}
\tprint("PROFILE_STAGE," + stage + "," + d2s(t1 - t0, 0)); {mark}
}} {mark}
function profRunInfo() {{ {mark}
\tprofInfo("imagej_version", getVersion()); {mark}
\tprofInfo("java_version", getInfo("java.version")); {mark}
\tprofInfo("java_vendor", getInfo("java.vendor")); {mark}
\tprofInfo("java_home", getInfo("java.home")); {mark}
\tprofInfo("max_heap_bytes", d2s(IJ.maxMemory(), 0)); {mark}
\tprofInfo("ij_threads", call("ij.Prefs.getThreads")); {mark}
}} {mark}
function profInfo(key, value) {{ {mark}
\tFile.append({prefix} + key + "," + "\\"" + value + "\\"", {runinfo}); {mark}
}} {mark}
""".format(mark=mark, prefix=ijm_string(prefix), stages=ijm_string(stages_path),
           runinfo=ijm_string(runinfo_path)))
    text = "".join(out)

    # The timed macro must be the original plus marked lines, nothing else.
    stripped = "".join(l for l in text.splitlines(True) if not l.rstrip().endswith(mark))
    if stripped.rstrip("\n") != original.rstrip("\n"):
        raise ValueError("timed macro differs from the original beyond the added lines")
    return text, stages


VARIANTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stitch_variants.txt")


def load_variants(path=VARIANTS_FILE):
    """name -> spec, from the variants file (see its header for the format)."""
    variants = {}
    with open(path) as handle:
        for number, line in enumerate(handle, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, sep, spec = line.partition(":")
            name = name.strip()
            if not sep or not re.match(r"^[A-Za-z0-9_-]+$", name):
                raise ValueError("{} line {}: expected 'name: changes'".format(path, number))
            if name in variants:
                raise ValueError("{} line {}: variant '{}' defined twice".format(path, number, name))
            variants[name] = spec.strip()
    return variants


def apply_variant(original, spec):
    """Apply a variant's changes to the macro's run() lines.

    Returns (new text, [(old line, new line), ...]). Raises ValueError if any change can't
    be applied exactly as written, so a variant is never silently partly applied.
    """
    lines = original.splitlines(True)
    run_lines = [i for i, l in enumerate(lines) if RUN_LINE.match(l)]
    stage_of = {i: STAGE_NAMES.get(RUN_LINE.match(lines[i]).group(2),
                                   slug(RUN_LINE.match(lines[i]).group(2))) for i in run_lines}
    before = list(lines)

    def token(name):  # an option as a whole word inside the option strings
        return r'(?<=[ "]){}(?=[ "=])'.format(re.escape(name))

    for change in (c.strip() for c in spec.split(";")):
        if not change:
            continue
        if change.startswith("+"):
            flag, at, stage = change[1:].partition("@")
            targets = [i for i in run_lines if stage_of[i] == stage]
            if not at or not flag or len(targets) != 1:
                raise ValueError("'{}': need +flag@stage, with one run() line for the stage "
                                 "(stages: {})".format(change, ", ".join(stage_of[i] for i in run_lines)))
            i = targets[0]
            if re.search(token(flag), lines[i]):
                raise ValueError("'{}': {} already has {}".format(change, stage, flag))
            end = lines[i].rfind('");')
            if end < 0:
                raise ValueError("'{}': can't find the end of the {} options".format(change, stage))
            lines[i] = lines[i][:end] + " " + flag + lines[i][end:]
        elif change.startswith("-"):
            flag = change[1:]
            # " flag" followed by a space or the end of a string literal (not "flag=...").
            pattern = r" " + re.escape(flag) + r'(?=[ "])'
            found = [(i, m) for i in run_lines for m in re.finditer(pattern, lines[i])]
            if len(found) != 1:
                raise ValueError("'{}': {} must occur exactly once as a flag (found {})".format(
                    change, flag, len(found)))
            i, m = found[0]
            lines[i] = lines[i][:m.start()] + lines[i][m.end():]
        else:
            key, eq, value = change.partition("=")
            key, value = key.strip(), value.strip()
            if not eq or not key or not value:
                raise ValueError("'{}': expected key=value, +flag@stage or -flag".format(change))
            if " " in value and not (value.startswith("[") and value.endswith("]")):
                raise ValueError("'{}': a value with spaces needs [brackets]".format(change))
            pattern = token(key) + r"=(\[[^\]]*\]|[^ \"\]]+)"
            found = [(i, m) for i in run_lines for m in re.finditer(pattern, lines[i])]
            if len(found) != 1:
                raise ValueError("'{}': option {} must occur exactly once (found {})".format(
                    change, key, len(found)))
            i, m = found[0]
            lines[i] = lines[i][:m.start()] + key + "=" + value + lines[i][m.end():]
    changed = [(b, a) for b, a in zip(before, lines) if b != a]
    return "".join(lines), changed


def jar_version(name, prefix):
    match = re.match(re.escape(prefix) + r"-(\d[^/]*)\.jar$", name)
    return match.group(1) if match else None


def fiji_info(fiji_path):
    """Key,value pairs describing the Fiji install, and the full jar list."""
    fiji_dir = os.environ.get("FIJI_DIR") or os.path.dirname(os.path.abspath(fiji_path))
    info = [("fiji_launcher", fiji_path),
            ("fiji_launcher_resolved", os.path.realpath(fiji_path)),
            ("fiji_dir", fiji_dir)]
    jars = sorted(os.path.relpath(p, fiji_dir) for pattern in
                  ("jars/*.jar", "jars/*/*.jar", "plugins/*.jar", "plugins/*/*.jar")
                  for p in glob.glob(os.path.join(fiji_dir, pattern)))
    info.append(("n_jars", str(len(jars))))
    names = [os.path.basename(j) for j in jars]
    for prefix in KEY_JARS:
        versions = sorted({v for v in (jar_version(n, prefix) for n in names) if v})
        info.append(("jar_" + prefix, ";".join(versions) if versions else "absent"))
    return info, jars


def git_commit(repo_dir):
    """The repository's HEAD commit, read from .git without running git ('' if unknown)."""
    try:
        git_dir = os.path.join(repo_dir, ".git")
        with open(os.path.join(git_dir, "HEAD")) as handle:
            head = handle.read().strip()
        if not head.startswith("ref: "):
            return head
        ref = head[5:]
        ref_path = os.path.join(git_dir, ref)
        if os.path.exists(ref_path):
            with open(ref_path) as handle:
                return handle.read().strip()
        with open(os.path.join(git_dir, "packed-refs")) as handle:
            for line in handle:
                if line.strip().endswith(" " + ref):
                    return line.split()[0]
    except OSError:
        pass
    return ""


def write_csv(path, columns, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)
    os.replace(tmp, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile-dir")
    parser.add_argument("--section")
    parser.add_argument("--macro", required=True, help="The pipeline's macro, e.g. ./Run_BigStitcher.ijm")
    parser.add_argument("--fiji", help="The Fiji launcher the stitch will run ($FIJI_PATH)")
    parser.add_argument("--step", default="stitch")
    parser.add_argument("--variant", default=os.environ.get("STITCH_VARIANT", ""),
                        help="Parameter variant from stitch_variants.txt (default: $STITCH_VARIANT)")
    parser.add_argument("--check", action="store_true",
                        help="Only apply --variant to --macro and print the changed lines")
    args = parser.parse_args(argv)

    if args.check:
        try:
            spec = load_variants()[args.variant] if args.variant else ""
        except KeyError:
            print("Error: no stitch variant '{}'; defined: {}".format(
                args.variant, ", ".join(sorted(load_variants()))), file=sys.stderr)
            return 1
        try:
            with open(args.macro) as handle:
                _text, changed = apply_variant(handle.read(), spec)
        except (OSError, ValueError) as exc:
            print("Error: stitch variant '{}': {}".format(args.variant, exc), file=sys.stderr)
            return 1
        print("Stitch variant '{}': {} run() line(s) changed".format(args.variant, len(changed)))
        for old, new in changed:
            print("  - " + old.strip())
            print("  + " + new.strip())
        return 0
    missing = [n for n in ("profile_dir", "section", "fiji") if not getattr(args, n)]
    if missing:
        parser.error("needs " + ", ".join("--" + n.replace("_", "-") for n in missing) + " (or --check)")

    try:
        ident = step_ident(args.section, args.step)
        job_id = os.environ.get("SLURM_JOB_ID", "")
        profile_dir = os.path.abspath(args.profile_dir)
        dirs = {name: os.path.join(profile_dir, name) for name in ("macros", "stages", "runinfo")}
        for path in dirs.values():
            os.makedirs(path, exist_ok=True)
        stages_path = os.path.join(dirs["stages"], ident + ".csv")
        runinfo_path = os.path.join(dirs["runinfo"], ident + ".csv")
        macro_path = os.path.join(dirs["macros"], ident + ".ijm")

        with open(args.macro) as handle:
            original = handle.read()
        spec = ""
        if args.variant:
            variants = load_variants()
            if args.variant not in variants:
                raise ValueError("no stitch variant '{}'".format(args.variant))
            spec = variants[args.variant]
            original, _changed = apply_variant(original, spec)
        text, _stages = timed_macro(original, args.section, job_id, stages_path, runinfo_path)

        # Header rows first; the macro appends data rows to these files.
        write_csv(stages_path, STAGE_COLUMNS, [])
        info, jars = fiji_info(args.fiji)
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        info += [("repo_commit", git_commit(repo_dir)), ("macro_source", os.path.abspath(args.macro)),
                 # WP4: threads requested (submit_all_jobs.sh -u; blank = Java's own count)
                 # and what SLURM allocated. ij_threads, from inside Fiji, shows what Java used.
                 ("stitch_threads", os.environ.get("STITCH_THREADS", "")),
                 ("slurm_cpus_per_task", os.environ.get("SLURM_CPUS_PER_TASK", "")),
                 ("slurm_job_cpus_per_node", os.environ.get("SLURM_JOB_CPUS_PER_NODE", "")),
                 ("slurm_mem_per_node_mb", os.environ.get("SLURM_MEM_PER_NODE", "")),
                 # Parameter sweep (submit_all_jobs.sh -P): blank = upstream's parameters.
                 ("stitch_variant", args.variant),
                 ("stitch_variant_spec", spec)]
        write_csv(runinfo_path, RUNINFO_COLUMNS, [[args.section, job_id, k, v] for k, v in info])
        with open(os.path.join(dirs["runinfo"], ident + "_jars.txt"), "w") as handle:
            handle.write("\n".join(jars) + "\n")
        with open(macro_path, "w") as handle:
            handle.write(text)
    except Exception as exc:  # profiling must never stop the stitch (a variant must, see run_bigstitcher.sh)
        if args.variant:
            print("profiling/stitch_setup.py: error: stitch variant '{}': {}".format(args.variant, exc),
                  file=sys.stderr)
        else:
            print("profiling/stitch_setup.py: warning: {}; running the original macro untimed".format(exc),
                  file=sys.stderr)
        return 1

    print(macro_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A pipeline for stitching BrainSaw microscope tile images into fused sections on an HPC (SLURM) cluster. It's a thin orchestration layer around FIJI/BigStitcher, not a standalone application: Python handles metadata repair and format conversion, shell scripts handle SLURM job submission/dependencies, and an ImageJ macro drives the actual stitching.

## Environment setup

Uses [pixi](https://pixi.prefix.dev/) (see `pixi.toml`/`pixi.lock`), not raw pip/conda.

```shell
ml pixi          # on HPC, load the pixi module first
pixi install      # creates the `bioio` environment from pixi.toml
pixi run python <script>.py ...
```

There are no lint/test commands configured in this repo (no test suite, linter, or CI config exists).

## Pipeline architecture

The pipeline is a SLURM job chain, orchestrated per input subdirectory (one subdirectory = one section):

1. **`submit_all_jobs.sh`** — entry point. For each matching input subdirectory, submits a positions job (`prepare_positions.sh`), then an array job (`ome_convert.sh`, `--dependency=afterok` on the positions job), then a dependent stitching job (`run_bigstitcher.sh`, `--dependency=afterok` on the array job), and optionally a cleanup job (`--dependency=afterany`) that deletes converted files once fused output exists. Directory selection can be filtered by label (`-l`) or restricted to specific section indices (`-n`); tile conversion can be restricted to specific array indices (`-f`).
2. **`prepare_positions.sh`** / **`mat_to_csv.py`** — ensures `tilePositions.csv` exists in the input section directory before conversion starts, converting it from `tilePositions.mat` (BrainSaw's raw stage-position export, key `positionArray`) if the CSV isn't already there. Runs once per section, ahead of the conversion array job, to avoid every array task racing to generate the same file.
3. **`ome_convert.sh`** — SLURM array task. Each array index maps to one raw `.tif` tile in the input directory (files sorted, indexed by `$SLURM_ARRAY_TASK_ID`). Calls `convert_brainsaw_tiffs.py` on that tile plus the section's `tilePositions.csv`.
4. **`convert_brainsaw_tiffs.py`** — repairs missing OME metadata on a single raw tile: parses the tile/z index from the filename's trailing `-(\d{4})_(\d{5})\.tif` (z index, then tile index — the section-name prefix before the dash is arbitrary), looks up that tile's stage position from `tilePositions.csv`, builds OME `Pixels`/`Plane`/`TiffData` metadata (stage position, physical pixel sizes), int16→uint16-safe conversion if needed, and writes an OME-TIFF via `bioio`.
5. **`run_bigstitcher.sh`** — runs FIJI headless (`ml Java/1.8`) against `Run_BigStitcher.ijm` on the converted directory. The job requests `--time=2h`, `--mem=128G`, `--ntasks=1` on the `ncpu` partition (no `--cpus-per-task`), wraps FIJI in `timeout 119m`, and always ends with `exit 0`, so SLURM records timeouts and FIJI failures as COMPLETED. Success has to be judged from the fused output.
6. **`Run_BigStitcher.ijm`** — defines a BigStitcher multi-view dataset from the converted OME-TIFFs (re-saved as multiresolution HDF5), calculates pairwise shifts (phase correlation), filters/optimizes shifts globally, then fuses and saves per-timepoint/channel TIFF stacks to the output directory.

Key invariant: **stage positions and tile/z indices are correlated by row position** in `tilePositions.csv` (`positions.iloc[tile_index - 1]`), not by any ID column — the CSV row order must match the tile numbering encoded in filenames.

`input-test/` and `output-test/` are small real example datasets (two sections) used to demonstrate/verify the pipeline end-to-end; `output-test` shows the expected final fused output shape.

## Profiling fork

This repo is a fork of [brainsaw-data-processing](https://github.com/FrancisCrickInstitute/brainsaw-data-processing), extended per `brainsaw_profiling_fork_plan.md` to measure CPU core-hours, peak RAM and peak disk per step. **With profiling off, the pipeline must behave exactly like upstream**: every hook in an upstream file is inert unless `PROFILE_DIR` is set. New code lives in `profiling/`.

**Enabling it:** `./submit_all_jobs.sh ... -p <profile_dir>`. `submit_all_jobs.sh` refuses a profiling dir inside the input base dir, creates `<profile_dir>/steps/`, and appends `PROFILE_DIR=<abs path>` to each step job's `--export` list. Afterwards, `python3 profiling/collect_steps.py <profile_dir>` merges the per-step files into `<profile_dir>/steps.csv` (safe to re-run at any time).

**Upstream files touched (all inert without `PROFILE_DIR`):**
- `submit_all_jobs.sh`: `-p` flag; `$profile_export` appended to the three `--export` lists (empty string without `-p`).
- `prepare_positions.sh`, `ome_convert.sh`, `run_bigstitcher.sh`: a `profile=()` array, set to a `profiling/wrap.py ... --` prefix only when `PROFILE_DIR` is set, placed in front of the step's command (`"${profile[@]}" <command>`). In `run_bigstitcher.sh` the prefix wraps the whole `timeout 119m fiji ...`, and the job still ends with `exit 0`.
- `run_bigstitcher.sh` (WP2): `macro=./Run_BigStitcher.ijm`. Only when `PROFILE_DIR` is set, it's replaced with the path that `profiling/stitch_setup.py` prints, if that script succeeds. Fiji is called with `-macro "$macro"`, so without profiling the command is exactly upstream's.
- `convert_brainsaw_tiffs.py`: not a hook but a bug fix that is meant to go upstream too. `load_positions` skips a header row if there is one (see "Input data gotcha" below).
- Not instrumented: the optional cleanup job (an inline `--wrap` in `submit_all_jobs.sh`), and positions jobs skipped because `tilePositions.csv` already exists.

**`profiling/wrap.py` (WP1):** runs the step command as a child, waits with `wait4()`, and exits with the child's status (signal deaths as 128+N), so `afterok` dependencies behave as before. It must run under the nodes' system `python3` (standard library only, Python ≥ 3.6, Linux only) so it doesn't depend on pixi. It never stops a step from running: if recording fails it warns on stderr. It writes one CSV per step to `<profile_dir>/steps/<section>__<step>__<jobid>[_<taskid>].csv` (atomically, via a temp file), never to one shared file, because concurrent appends from array tasks aren't safe on network filesystems.

Each step's row is written three times, because SLURM can kill the wrapper. On `scancel`, the time limit or an out-of-memory kill, SLURM sends SIGTERM to every process in the job. The batch script's `bash` exits at once, and SLURM then kills what's left, which can include `wrap.py`. This happened to job 65927549 (2026-12-08), which left no row. The three writes:
1. **Provisional row at start:** `exit_code` empty, `error` = `incomplete: ...`.
2. **Interim row on the first SIGTERM/SIGINT/SIGHUP,** written before forwarding the signal. It adds `end_utc` and `wall_s` up to the signal. The CPU, memory and I/O columns stay empty, because they only come from reaping the child.
3. **Full row** when the command ends.

An empty `exit_code` in `steps.csv` means the step is still running or was killed. `collect_steps.py` counts these as "incomplete".

**Stage timing and software record (`profiling/stitch_setup.py`, WP2):**
- **The timed macro is generated, not hand-copied.** The plan asked for a copy of the macro, but a copy can drift from upstream's parameters. Instead, at stitch-job start, `stitch_setup.py` generates the timed macro from `Run_BigStitcher.ijm`:
  - every line starting with `run("...")` is kept byte for byte, with a `getTime()` before it and a `profStage(...)` call after it;
  - one `profRunInfo()` call goes after the last stage, followed by helper functions at the end of the file;
  - every added line ends with `// [profiling]`, and the generator checks that removing those lines gives back the original;
  - a `run(...)` call spanning several lines is refused. The script then exits 1, and the original macro runs untimed.
- **Files written** (`<ident>` = `<section>__stitch__<jobid>`, the same name as the steps row):
  - `macros/<ident>.ijm`: the macro that was actually run.
  - `stages/<ident>.csv`: the macro appends one row as each stage ends, so a killed stitch keeps the stages it finished. Columns: `section, slurm_job_id, stage_index, stage` (`define_resave`, `pairwise_shifts`, `filter`, `optimize`, `fusion`; other commands get a slug of their name), `command, start_ms, end_ms` (epoch ms, from `getTime()`), `duration_s`. Each stage also prints `PROFILE_STAGE,<stage>,<ms>` to the job log.
  - `runinfo/<ident>.csv` (key, value):
    - written by Python before Fiji starts: launcher path and resolved path, Fiji dir, `n_jars`, the versions of key jars (BigStitcher, multiview-reconstruction, bigdataviewer-core, spim_data, n5, n5-hdf5, imglib2, ij, imagej, formats-api), `repo_commit` (read from `.git`) and `macro_source`;
    - appended from inside Fiji after the last stage: `imagej_version`, `java_version`, `java_vendor`, `java_home`, `max_heap_bytes` (`IJ.maxMemory()`) and `ij_threads` (`call("ij.Prefs.getThreads")`). These are placed after the last stage, so if one of those calls fails it costs only those fields, not the stitch.
  - `runinfo/<ident>_jars.txt`: every jar in `jars/` and `plugins/`.
- **Merging:** `collect_steps.py` now also writes `stages.csv` and `runinfo.csv`.
- **Self-test on a node:** generate from `profiling/timing_selftest.ijm` (two `run("Collect Garbage")` calls), run the result through the Fiji launcher, and check `stages/` and `runinfo/`.

`steps.csv` columns:
- identity: `section`, `step` (`positions`/`convert`/`stitch`), `slurm_job_id`, `array_job_id`, `array_task_id`, `node`
- allocation: `alloc_cpus` (`SLURM_CPUS_PER_TASK`, else `SLURM_JOB_CPUS_PER_NODE`), `affinity_cpus` (CPUs the process may actually use; compare with `alloc_cpus` to see cgroup confinement), `req_mem_gb`
- time: `start_utc`, `end_utc`, `wall_s` (command only; excludes module loads and queueing), `user_s`, `sys_s` (whole command tree, from rusage)
- memory: `max_rss_mb`, the largest single process in the tree, not a sum
- I/O (deltas of `/proc/self/io`, whole tree): `fs_read_bytes`/`fs_write_bytes` (storage-level, often 0 on network filesystems), `io_rchar`/`io_wchar` (syscall-level)
- data: `input_bytes` (`--input` paths before the run), `output_bytes` (`--output` paths after), apparent sizes, directories summed recursively, missing = 0
- outcome: `exit_code`, `timed_out` (1 when the wrapped command is `timeout` and it returned 124), `error` (empty on success; otherwise the exit status or signal, and any SIGTERM/SIGINT/SIGHUP the wrapper received, e.g. at the SLURM time limit)
- `command`: the exact command run

**HPC findings from the first smoke test (2026-12-06, one 525-tile section, jobs 65849703/65849704):**
- `python3` on the nodes was 3.13.1, but that came from Dave's conda `(base)` env on `PATH`, not a system Python: profiling relies on it being active in jobs.
- **Why `python3` is your conda one (my reading of SLURM's docs, consistent with what we saw):** `submit_all_jobs.sh` uses `--export=VAR=...` lists without `ALL`, which makes SLURM imply `--get-user-env`. Each job then rebuilds the user's login environment on its node (a login shell, with a time limit) instead of inheriting the submission shell's environment. That's why jobs get conda `(base)`.
- **Gotcha, seen 2026-12-08 on array 65932704:** when that rebuild times out, SLURM requeues the task and holds it. `squeue` then shows `(user env retrieval failed requeued held)`, which happened to 2 of 525 tasks. Release them with `scontrol release <jobid>_<task>`; the stitch's `afterok` waits until then. Upstream behaves the same way. The rebuild happens before `wrap.py` starts, so it isn't counted in `wall_s`.
- `/proc/self/io` is readable, but `fs_read_bytes`/`fs_write_bytes` are ~0 on nemo (network FS): use `io_rchar`/`io_wchar` for I/O volume.
- With `--ntasks=1` and no `--cpus-per-task`, SLURM still allocated 2 CPUs to conversion tasks (`--mem=4G`) and 6 to the stitch (`--mem=128G`), apparently scaled with memory; `affinity_cpus` equalled `alloc_cpus` in every row, so cgroups confine jobs to their allocation.
- `wall_s` is ~10 s below sacct `Elapsed` (module load and job start-up); stitch `max_rss_mb` (696) agreed with sacct `MaxRSS` (711 MB).
- Conversion: ~44 s wall, ~4 s CPU, ~245 MB peak RSS per tile; ~147 MB read per task against a 14.6 MB tile (mostly the Python env); output 6.8 MB.
- **Input data gotcha: headers in `tilePositions.csv`.**
  - The section's file had a header row (`positionArray_1..4`). Under upstream's `header=None` read, tile 1 crashes, and every other tile silently gets its neighbour's position.
  - Dave removed that header, keeping a backup alongside as `tilePositions.with_header.csv.bak`.
  - The brain `delaune_220501_hml_old_young_female_male` has 262 sections of 525 tiles each, 1.9 TB raw, and 261 of its CSVs have the header. These files match the pipeline before commit `ab333b1` (2026-07-17), which read columns by name. That commit switched to `header=None`, to match `mat_to_csv.py`, which writes no header.
  - **Fix (2026-12-08):** `convert_brainsaw_tiffs.py` `load_positions` now checks the first line. If it isn't numeric, the line is skipped (`skiprows=1`), and the rest is read with `header=None` exactly as before.
    - The header is never used for column names. The files have **6 columns** (`1,1,19.79858,6.87695,19.798711,6.876459`; the code uses columns 2 and 3). With a header of fewer names than that, pandas turns the extra leading columns into the index and shifts every column.
    - This shifting bit the first version of the fix (`header=0`) in an HPC test: tile 1 got `19798.711` instead of `19798.58`.
  - Tested locally in the pixi env with 6-column data: no header, a 4-name header, a 6-name header and a quoted header all give the reference positions.
  - Confirmed on the HPC (2026-12-08): with a header added, section 0001 tile 1 gave `X=19798.58, Y=-6876.95` and tile 300 gave `X=11074.436, Y=-6876.95`, identical to the header-less file.
  - The real headers have 6 names (`positionArray_1..6`, e.g. section 0002), so `header=0` would also have worked on this data. `skiprows` is used anyway, because it doesn't depend on the header's width.
  - This is a bug fix to an upstream file, not a profiling hook, so it should go upstream as well, keeping the fork's diff to hooks.

- First stitch attempts exited 0 with no output: the Fiji at `-j` had no working BigStitcher (an old `spim.fiji` plugin crashed with `VerifyError`; later, BigStitcher jars compiled for Java 21 couldn't load under Java 1.8). Fiji exits 0 even after macro errors, so only the presence of fused output shows success (WP3).

**Fiji / Java on the nodes (`profiling/fiji_java21.sh`):** current BigStitcher (3.1.2, multiview-reconstruction 10.0.1, ImageJ 1.54p in the Fiji installed 2026-12-06) needs Java 21. The old `ImageJ-linux64` launcher can't start Java 9+, and the new `fiji-linux-x64` (Jaunch) needs glibc ≥ 2.34, which the `ncpu` nodes lack. `profiling/fiji_java21.sh` builds the java command `fiji-linux-x64` would (from Fiji's `config/jaunch/fiji.toml`, Linux x64, headless), loads `Java/21` itself (overriding `run_bigstitcher.sh`'s `Java/1.8`), and `exec`s java, so no upstream script changes. It takes the same `--headless -macro <file> <args>` arguments; finds Fiji from `FIJI_DIR` or the directory it's invoked from (so symlink it into `Fiji.app` and point `-j` at the symlink, since `FIJI_DIR` isn't in the jobs' `--export` list); heap is `FIJI_HEAP` or `-XX:MaxRAMPercentage=75` of the job's cgroup limit (Jaunch would use 75% of node RAM); `--dry-run` prints the command. `profiling/check_fiji.ijm` prints which class each BigStitcher command resolves to. This differs from upstream's environment (Java 8 + old launcher), so record which Fiji/BigStitcher version every profiling run used.

Confirmed on a node (2026-12-06): `fiji_java21.sh` starts Fiji (ImageJ 2.16.0/1.54p) under Java 21. `-batch` must not be put *in front of* `-macro` (ImageJ then treats `-macro` as the macro file name). Instead, `-macro` is replaced by `-batch`, so ImageJ exits when the macro ends (see "First successful stitch"). A `JavaScriptScriptLanguage` "Cannot create plugin" error at start-up is harmless (no JavaScript engine in Java 15+).

**Fiji gotcha: `plugins/SPIM_Registration-5.0.26.jar`**, still shipped with current Fiji, registers `Define Multi-View Dataset` to the old `spim.fiji.plugin.Define_Multi_View_Dataset`, which takes precedence over multiview-reconstruction's current plugin and crashes. Move it out of `Fiji.app` (Dave moved it to `../Fiji-disabled-jars/`). The Fiji updater may restore it: re-run `check_fiji.ijm` after any update, and expect all five commands to resolve to `net.preibisch.*`.

**First stitch with `fiji_java21.sh` (2026-12-06, same section, 528 step rows):** Fiji started under Java 21 and all five commands resolved to `net.preibisch.*`. The job still failed while resaving to HDF5 in `Define Multi-View Dataset` (`Generic_Resave_HDF5` → `bdv.export.WriteSequenceToHdf5$HDF5DatasetIO.createDataset`), with `NoClassDefFoundError: org/janelia/saalfeldlab/n5/codec/DataCodecInfo`. Without the dataset XML, every later macro step failed too. Fiji still exited 0: the stitch row shows 98 s wall, 41 s user, 21 s sys, 1229 MB peak RSS and `io_rchar` 39 GB, and the only output was a 14.6 KB `.h5` in `<stitched>/<section>-fused/`. Delete that file before rerunning.

**Fiji gotcha: the Java-8 update site.** The Fiji install had four active update sites: ImageJ, Fiji, BigStitcher and Java-8. Within each site every file was up to date, but the sites conflict with each other:
- **BigStitcher** supplies the Java 21 builds `BigStitcher-3.1.2`, `multiview-reconstruction-10.0.1`, `bigdataviewer-core-10.6.12` and `bigdataviewer-n5-1.0.3`. `bigdataviewer-core` 10.6.x needs N5 4.x, which provides `DataCodecInfo`.
- **Java-8** pins Java-8-compatible versions:
  - `jars/n5-3.5.1.jar`, the cause of the error above;
  - `plugins/bigdataviewer_fiji-6.3.0.jar`, a duplicate of `jars/bigdataviewer_fiji-6.4.1.jar`;
  - `plugins/SPIM_Registration-5.0.26.jar`, the jar that shadowed `Define Multi-View Dataset`, so the updater would restore it;
  - `SPIM_Opener-2.0.2`, `HDF5_Vibez-1.1.1`, `jhdf5-19.04.1` and other n5-* jars.

The command-line updater works through `fiji_java21.sh --update <command>`, for example `list-update-sites`, `list-from-site <site>`, `show jars/n5.jar` and `list-not-uptodate`. Each call re-checksums the whole install, which takes about a minute. `--update help` lists every command. Sites are switched off with `deactivate-update-site <nick>` (keeps the entry) or `remove-update-site <nick>` (deletes it). Update-site settings are stored in `Fiji.app/db.xml.gz`.

**Deactivating Java-8 doesn't fix the install (2026-12-07).** Dave backed up the install to `Fiji.app.bak-2026-12-07` (`cp -a`, alongside `Fiji.app`), then ran `deactivate-update-site Java-8`. That left ImageJ, Fiji and BigStitcher active. `update` was **not** run. `list-not-uptodate` then showed that the active `ImageJ` (`https://update.imagej.net/`) and `Fiji` (`https://update.fiji.sc/`) sites serve 2014–2016 versions:
- `imagej-2.0.0-rc-43`, `TrackMate_-2.8.1`, `bio-formats 5.1.10`, `scijava-common-2.50.1` and so on;
- `UPDATEABLE`, i.e. `update` would *downgrade* them: `imglib2-2.5.0`, `imglib2-roi-0.4.2`, `mpicbg-1.1.1` and `spim_data-2.0.1`;
- `NOT_INSTALLED`, i.e. `update` would reinstall it: `plugins/SPIM_Registration-3.0.5.jar`;
- `MODIFIED`: almost every installed jar, because the updater no longer recognises the versions that came from Java-8.

No BigStitcher-site files were listed, so those are up to date.

Inference, supported by the fresh install below but not yet confirmed: the install's core (ImageJ 2.16.0 / 1.54p and its libraries) came from the Java-8 site, which overrode the old `ImageJ`/`Fiji` sites. The 2026-12-06 download looks like the Java-8 ("stable") Fiji distribution, with BigStitcher's Java 21 jars added on top. Removing Java-8 loses the core, and keeping it keeps `n5-3.5.1`. The current Java 21 core is probably on the disabled `Fiji-Latest` site (`https://sites.imagej.net/Fiji/`), but this hasn't been checked.

**The fresh install (2026-12-07) has the same problem.** This is before BigStitcher was added:
- Active update sites: ImageJ, Fiji and Java-8.
- ImageJ 2.16.0/1.54p.
- Problem jars: `jars/n5-3.5.1`, `jars/bigdataviewer-core-10.6.4`, `plugins/bigdataviewer_fiji-6.3.0` and `plugins/SPIM_Registration-5.0.26`.
- `check_fiji.ijm`: `Define Multi-View Dataset` resolves to `spim.fiji.*`, and the other four commands are MISSING.
- No bundled Java: `java/linux64` is absent.

So this download is also the Java-8 ("stable") distribution, which supports the inference above. Adding the BigStitcher site would recreate the same broken mix. Its `fiji.toml` options match `fiji_java21.sh` for Linux x64; the `java-version-minimum=1.8` and `recommended=1.8.0_172` values appear in it too, so they don't identify which distribution it is.

**Working install: Fiji "Latest" (2026-12-08).** This is the Fiji used for profiling runs from now on.
- **Download:** `fiji-latest-linux64-jdk.zip` from `https://downloads.imagej.net/fiji/archive/latest/20261123-0817/`. Its SHA-256 matched the published `.sha256`.
- **Location:** unzipped to `/nemo/stp/lm/working/barryd/hpc/fiji-latest-20261123/Fiji`. It unpacks to `Fiji/`, not `Fiji.app/`.
- **Java:** the zip bundles Zulu JDK 21.0.13.1 in `java/linux64/`. `fiji_java21.sh` still uses `module load Java/21` instead.
- **Update sites:** it ships with **Fiji-Latest** (`https://sites.imagej.net/Fiji/`) as the only active site, with no Java-8 site. BigStitcher (`https://sites.imagej.net/BigStitcher/`) was then added and `update` run. That only installed a few extras; the BigStitcher jars came from Fiji-Latest.
- **Versions:** ImageJ 2.18.0/1.54p, BigStitcher 3.0.8, multiview-reconstruction 9.0.11, bigdataviewer-core 10.6.11 and n5 4.0.1 (which contains `DataCodecInfo`). There is no `bigdataviewer_fiji` jar in `plugins/`.
- **BigStitcher site versions:** the site offers BigStitcher 3.1.2, multiview-reconstruction 10.0.1 and bigdataviewer-core 10.6.12, but `list-not-uptodate` reported nothing to update after the site was added. So this install uses Fiji-Latest's own consistent set.
- **`SPIM_Registration`:** Fiji-Latest still ships `plugins/SPIM_Registration-5.0.26.jar`, and it again shadowed `Define Multi-View Dataset`. It was moved to `/nemo/stp/lm/working/barryd/hpc/Fiji-disabled-jars/`.
- **Check:** `check_fiji.ijm` then showed all five commands as `net.preibisch.*`.
- **Harmless log noise:** an `[INFO] Overriding BigStitcher` line at start-up, and a `java.util.prefs` warning about a removed `cellCounter` prefs file.
- **Lesson:** the Fiji "stable" download (the one installed as `Fiji.app` on 2026-12-06 and 07) is the Java-8 distribution and can't run current BigStitcher. Use "latest".

**First successful stitch (2026-12-08, job 65927549, new Fiji, `-p ./prof2`):**
- **Output:** all macro steps ran. The run wrote `<section>_dataset.h5` (4.23 GB), `<section>_dataset.xml` (plus `~1`–`~3` backups) and two fused stacks, `fused_fused_tp_0_ch_0.tif` and `fused_fused_tp_0_ch_1.tif`, each 4.86 GB (18756 × 21615 × 6 z, 16-bit). The log ended with `DONE.` at 12:24:38.
- **1050 setups:** the two fused channels explain the 1050 setups. 525 tiles × 2 channels = 1050 views, so the count is not a bug.
- **Hang:** the JVM then stayed alive after the macro finished, and the job sat idle until `timeout`. The cause was that `fiji_java21.sh` passed `-macro`, which doesn't exit ImageJ. It now passes `-batch <file> <arg>`, which does (fixed 2026-12-08, confirmed in job 65932705). As a result, this run's `wall_s` includes the idle time; use the log timestamps for the real stitch time.

**First clean end-to-end profile (2026-12-08):** jobs 65932704 (conversion array) and 65932705 (stitch), `-p ./prof3`. One 525-tile, 2-channel section, on the new Fiji with the `-batch` fix. Before the run, the conversion and stitch outputs were cleared. The positions step was skipped because `tilePositions.csv` already exists. All 526 rows had exit 0, none timed out and none were incomplete.

| | Conversion (525 tasks, 51 nodes) | Stitch |
|---|---|---|
| Allocation | 2 CPUs, 4 GB per task | 6 CPUs, 128 GB |
| Wall | median 23 s (13–39 s) | 1709 s (28.5 min) |
| CPU (user + sys) | median 4.6 s; ~10% of allocation | 3033 s; ~30% of allocation (~1.8 cores) |
| Peak RSS | ~245 MB | 25.5 GB (20% of request) |
| Core-h allocated / used | 6.79 / 0.69 | 2.85 / 0.84 |
| `io_rchar` | 147 MB per task | 112 GB (31× the 3.58 GB input) |
| Output | 6.8 MB per tile, 3.58 GB total | 14.0 GB (`.h5` 4.23 GB + 2 × 4.89 GB fused) |

- **Per section:** about 9.6 core-h allocated against about 1.5 used, and about 17.6 GB written to scratch. The 7.68 GB of raw input is only read.
- **Exit and timing:** Fiji exited one second after the last fused TIFF was saved (14:45:20), so the `-batch` fix works. Two conversion tasks were held by the env-retrieval failure. Releasing them let them finish, but they delayed the stitch start from about 13:40 to 14:16.
- **Run-to-run difference:** the fused TIFFs were 4,889,677,711 bytes, against 4,864,931,598 in job 65927549. The fused bounding box differs slightly between runs, so outputs aren't byte-identical.

To undo the deactivation, copy `db.xml.gz` back from the backup (`cp ../Fiji.app.bak-2026-12-07/db.xml.gz Fiji.app/`), then check that `list-update-sites | grep -v DISABLED` shows ImageJ, Fiji, Java-8 and BigStitcher again.

**20-section baseline run (acceptance criterion 2, started 2026-12-08):**
- **Sections:** brain `delaune_220501_hml_old_young_female_male`, 20 sections spread evenly: `-n` indices 8, 21, …, 255, every 13th of the sorted subdirectories.
- **Batches:** batch 1 is `-n 8,21,34,47,60`; the other 15 follow once batch 1's stage rows check out.
- **Settings:** `-x`, `-p ./prof_brain`, `-c ./conv -s ./stitched` on `/nemo/stp`. `/tmp` and `$TMPDIR` are node-local (`/dev/mapper/system-tmp`), so they can't hold `-c` or `-s`: conversion and stitch run on different nodes.
- **Outputs:** converted and stitched outputs are temporary, deleted after the run. Only `prof_brain` is kept.
- **Batch 1 results (stitch jobs 65971645, 65971731, 65971826, 65971915, 65971925):** 3 of 5 sections fused (0020, 0033, 0059).
  - **The two failures:**
    - BigStitcher's global optimisation failed in 0007 (final avg error 920 px) and 0046 (491 px).
    - The fused bounding box blew up to 58213 × 44055 × 7 and 35575 × 70065 × 6, against about 18300 × 20100–21900 × 6 normally.
    - Fusion then threw `RuntimeException: Number of elements in ArrayImg too big … > 2147483647` within 1–8 s.
    - Fiji still exited 0, so `steps.csv` shows exit 0 with no error (WP3).
    - This is the pipeline's real behaviour on this data with upstream parameters, not a profiling problem. The sections are kept as failures in the data.
    - `-x` correctly kept their converted tiles (no fused output).
  - **Stage timings (WP2) on the good sections:** `define_resave` ~530–560 s, `pairwise_shifts` ~27–29 s, `filter` <1 s, `optimize` ~245–266 s, `fusion` ~221–224 s. The failed sections spent 290–400 s in `optimize`.

**Still open:**
- The Fiji install is fixed (see "Working install" above). The old `Fiji.app` and `Fiji.app.bak-2026-12-07` are no longer needed for profiling.
- Rerun the stitch on the new install, after deleting the partial `.h5`:
  ```
  bash ./submit_all_jobs.sh -i <rawData> -c ./conv -s ./stitched -j <new Fiji>/fiji-java21.sh -n 2 -p ./prof -l <label>
  ```
  `<new Fiji>/fiji-java21.sh` is a symlink to `profiling/fiji_java21.sh`.
- WP2 stage timing is confirmed in real stitches (batch 1, 2026-12-08). Before that, the node self-test passed (2026-12-08), recording:
  - 2 stage rows;
  - all run-info fields: ImageJ 2.18.0/1.54p, Java 21.0.2 (Eclipse Adoptium, from `module load Java/21`, not Fiji's bundled Zulu 21.0.13.1), and `max_heap_bytes` 6442450944, i.e. 75% of the 8 GB `srun` limit, so the heap follows the cgroup limit;
  - `ij_threads` 4.

  Inside a SLURM allocation (here an interactive session), `slurm_job_id` and the file name take that job's ID.
- "Missing plane" warnings (about 10,500 in the 2026-12-06 log, 29,450 in job 65927549), where Bio-Formats falls back to `TiffReader` for the plane count. The 1050 setups turned out to be 525 tiles × 2 channels.
  - **Likely cause (upstream, found 2026-12-08):** each conversion logs `UserWarning: Unrecognized fields for type ...TiffData: {'the_z','the_t','the_c'}` and `...Pixels: {'tiff_data'}`. So `ome_types` silently drops all the TiffData that `build_ome_metadata` builds, and the converted tiles carry no plane-to-IFD mapping.
  - The `ome_types` field names are probably `tiff_data_blocks` and `first_z`/`first_c`/`first_t` (not yet checked against the installed version).
  - Dave has deprioritised this: it doesn't affect the profiling numbers. A fix would be upstream's.
- Find out why the stitch reads 112 GB from a 4 GB dataset. Repeated re-reads of the HDF5 during pairwise shifts and fusion are the likely cause.
- Test the provisional and interim rows on a node by `scancel`-ing a running step. So far they've only been tested on Windows with `wait4` stubbed.
- Job 65927549 left no profiling row. Take its figures from sacct, and the real stitch end (12:24:38) from the log. Its log has 29,450 "missing plane" warnings, and no macro errors or exceptions.

## Conventions specific to this repo

- All pipeline scripts assume execution from the repository root (paths like `./ome_convert.sh`, `./Run_BigStitcher.ijm` are relative).
- SLURM scripts pass parameters between jobs via `--export` environment variables (`INPUT_DIR`, `OUTPUT_DIR`, `FIJI_PATH`), not command-line args.
- FIJI must be run headless. Upstream's `run_bigstitcher.sh` loads `Java/1.8` (`ml Java/1.8`), which the upstream BigStitcher/FIJI version requires. Profiling runs instead point `-j` at `profiling/fiji_java21.sh`, which loads `Java/21` itself, as current BigStitcher needs (see "Fiji / Java on the nodes" above). Don't change `run_bigstitcher.sh`'s `ml Java/1.8`.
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
- Not instrumented: the optional cleanup job (an inline `--wrap` in `submit_all_jobs.sh`), and positions jobs skipped because `tilePositions.csv` already exists.

**`profiling/wrap.py` (WP1):** runs the step command as a child, waits with `wait4()`, and exits with the child's status (signal deaths as 128+N), so `afterok` dependencies behave as before. It must run under the nodes' system `python3` (standard library only, Python ≥ 3.6, Linux only) so it doesn't depend on pixi. It never stops a step from running: if recording fails it warns on stderr. It writes one CSV per step to `<profile_dir>/steps/<section>__<step>__<jobid>[_<taskid>].csv` (atomically, via a temp file), never to one shared file, because concurrent appends from array tasks aren't safe on network filesystems.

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
- `/proc/self/io` is readable, but `fs_read_bytes`/`fs_write_bytes` are ~0 on nemo (network FS): use `io_rchar`/`io_wchar` for I/O volume.
- With `--ntasks=1` and no `--cpus-per-task`, SLURM still allocated 2 CPUs to conversion tasks (`--mem=4G`) and 6 to the stitch (`--mem=128G`), apparently scaled with memory; `affinity_cpus` equalled `alloc_cpus` in every row, so cgroups confine jobs to their allocation.
- `wall_s` is ~10 s below sacct `Elapsed` (module load and job start-up); stitch `max_rss_mb` (696) agreed with sacct `MaxRSS` (711 MB).
- Conversion: ~44 s wall, ~4 s CPU, ~245 MB peak RSS per tile; ~147 MB read per task against a 14.6 MB tile (mostly the Python env); output 6.8 MB.
- Input data gotcha: that section's `tilePositions.csv` had a header row (`positionArray_1..4`), which makes tile 1 fail and silently shifts every other tile's position by one row. Dave removed it (backup kept alongside as `tilePositions.with_header.csv.bak`). Other sections may have the same header.

- First stitch attempts exited 0 with no output: the Fiji at `-j` had no working BigStitcher (an old `spim.fiji` plugin crashed with `VerifyError`; later, BigStitcher jars compiled for Java 21 couldn't load under Java 1.8). Fiji exits 0 even after macro errors, so only the presence of fused output shows success (WP3).

**Fiji / Java on the nodes (`profiling/fiji_java21.sh`):** current BigStitcher (3.1.2, multiview-reconstruction 10.0.1, ImageJ 1.54p in the Fiji installed 2026-12-06) needs Java 21. The old `ImageJ-linux64` launcher can't start Java 9+, and the new `fiji-linux-x64` (Jaunch) needs glibc ≥ 2.34, which the `ncpu` nodes lack. `profiling/fiji_java21.sh` builds the java command `fiji-linux-x64` would (from Fiji's `config/jaunch/fiji.toml`, Linux x64, headless), loads `Java/21` itself (overriding `run_bigstitcher.sh`'s `Java/1.8`), and `exec`s java, so no upstream script changes. It takes the same `--headless -macro <file> <args>` arguments; finds Fiji from `FIJI_DIR` or the directory it's invoked from (so symlink it into `Fiji.app` and point `-j` at the symlink, since `FIJI_DIR` isn't in the jobs' `--export` list); heap is `FIJI_HEAP` or `-XX:MaxRAMPercentage=75` of the job's cgroup limit (Jaunch would use 75% of node RAM); `--dry-run` prints the command. `profiling/check_fiji.ijm` prints which class each BigStitcher command resolves to. This differs from upstream's environment (Java 8 + old launcher), so record which Fiji/BigStitcher version every profiling run used.

Confirmed on a node (2026-12-06): `fiji_java21.sh` starts Fiji (ImageJ 2.16.0/1.54p) under Java 21. Jaunch's headless `-batch` argument must *not* be passed (ImageJ then treats `-macro` as the macro file name). A `JavaScriptScriptLanguage` "Cannot create plugin" error at start-up is harmless (no JavaScript engine in Java 15+).

**Fiji gotcha: `plugins/SPIM_Registration-5.0.26.jar`**, still shipped with current Fiji, registers `Define Multi-View Dataset` to the old `spim.fiji.plugin.Define_Multi_View_Dataset`, which takes precedence over multiview-reconstruction's current plugin and crashes. Move it out of `Fiji.app` (Dave moved it to `../Fiji-disabled-jars/`). The Fiji updater may restore it: re-run `check_fiji.ijm` after any update, and expect all five commands to resolve to `net.preibisch.*`.

**First stitch with `fiji_java21.sh` (2026-12-06, same section, 528 step rows):** Fiji started under Java 21 and all five commands resolved to `net.preibisch.*`. The job still failed while resaving to HDF5 in `Define Multi-View Dataset` (`Generic_Resave_HDF5` → `bdv.export.WriteSequenceToHdf5$HDF5DatasetIO.createDataset`), with `NoClassDefFoundError: org/janelia/saalfeldlab/n5/codec/DataCodecInfo`. Without the dataset XML, every later macro step failed too. Fiji still exited 0: the stitch row shows 98 s wall, 41 s user, 21 s sys, 1229 MB peak RSS and `io_rchar` 39 GB, and the only output was a 14.6 KB `.h5` in `<stitched>/<section>-fused/`. Delete that file before rerunning.

**Fiji gotcha: the Java-8 update site.** The Fiji install had four active update sites: ImageJ, Fiji, BigStitcher and Java-8. Within each site every file was up to date, but the sites conflict with each other:
- **BigStitcher** supplies the Java 21 builds `BigStitcher-3.1.2`, `multiview-reconstruction-10.0.1`, `bigdataviewer-core-10.6.12` and `bigdataviewer-n5-1.0.3`. `bigdataviewer-core` 10.6.x needs N5 4.x, which provides `DataCodecInfo`.
- **Java-8** pins Java-8-compatible versions:
  - `jars/n5-3.5.1.jar`, the cause of the error above;
  - `plugins/bigdataviewer_fiji-6.3.0.jar`, a duplicate of `jars/bigdataviewer_fiji-6.4.1.jar`;
  - `plugins/SPIM_Registration-5.0.26.jar`, the jar that shadowed `Define Multi-View Dataset`, so the updater would restore it;
  - `SPIM_Opener-2.0.2`, `HDF5_Vibez-1.1.1`, `jhdf5-19.04.1` and other n5-* jars.

The command-line updater works through `fiji_java21.sh --update <command>`, for example `list-update-sites`, `list-from-site <site>`, `show jars/n5.jar` and `list-not-uptodate`. Each call re-checksums the whole install, which takes about a minute.

**Still open:**
- Fix the Fiji install by disabling the Java-8 site and updating. Before running `update`, back up `Fiji.app`, confirm the updater's command for removing a site (check `--update help`), and preview with `list-not-uptodate`, expecting `jars/n5` to move to 4.x. After updating:
  - rerun `check_fiji.ijm` (all five commands should be `net.preibisch.*`);
  - check there is a single `n5-4.x` jar, and no `bigdataviewer_fiji` or `SPIM_Registration` jar in `plugins/`.
- Rerun the stitch, after deleting the partial `.h5`:
  ```
  bash ./submit_all_jobs.sh -i <rawData> -c ./conv -s ./stitched -j <Fiji.app>/fiji-java21.sh -n 2 -p ./prof -l <label>
  ```
  `<Fiji.app>/fiji-java21.sh` is a symlink to `profiling/fiji_java21.sh`.
- Once the dataset XML exists, check why BigStitcher reported `setup 1 / 1050` for 525 tiles, and why it logged about 10,500 "missing plane" warnings, with Bio-Formats falling back to `TiffReader` for the plane count. The likely cause is how the converted OME-TIFFs' `TiffData` maps planes to TIFF pages, which may make each file look like two views.
- `io_rchar` (39 GB) is about 11× the section's 3.58 GB of converted input. Explain why once a stitch completes.

## Conventions specific to this repo

- All pipeline scripts assume execution from the repository root (paths like `./ome_convert.sh`, `./Run_BigStitcher.ijm` are relative).
- SLURM scripts pass parameters between jobs via `--export` environment variables (`INPUT_DIR`, `OUTPUT_DIR`, `FIJI_PATH`), not command-line args.
- FIJI must be run headless. Upstream's `run_bigstitcher.sh` loads `Java/1.8` (`ml Java/1.8`), which the upstream BigStitcher/FIJI version requires. Profiling runs instead point `-j` at `profiling/fiji_java21.sh`, which loads `Java/21` itself, as current BigStitcher needs (see "Fiji / Java on the nodes" above). Don't change `run_bigstitcher.sh`'s `ml Java/1.8`.
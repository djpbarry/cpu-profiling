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

## Visual checks (JKAW216, done 2026-12-13)

Every quality measure before this came from the transforms in the dataset XMLs, so Dave inspected fused stacks by eye (paths relative to the HPC repo copy, `/nemo/stp/lm/working/barryd/hpc/projects/stps/lm/barryd/cpu-profiling`, which is `Z:\working\barryd\hpc\projects\stps\lm\barryd\cpu-profiling` on his desktop).

**Overall verdict (Dave):** JKAW216's stitches are OK but not great. Errors are visible, and some sections show a lot of movement in z, but the overall structure is right. So the stitch costs measured here are the costs of usable output, with that caveat.

| Stack | Verdict |
|---|---|
| `sweep/st_baseline2/JKAW216-0150-fused` | OK |
| `sweep/st_filter-shift2/JKAW216-0150-fused` | OK |
| `sweep/st_baseline2/JKAW216-0223-fused` (avg error 48 px) | not great |
| `sweep/st_filter-shift2/JKAW216-0223-fused` | OK |
| `sweep/st_opt-nodrop2/JKAW216-0150-fused` | not great |
| `ladder/stitched/JKAW216-0201-fused` (most whole-stack z jumps) | not great |
| `ladder/stitched/JKAW216-0214-fused` (steepest z gradient) | not great |

(`fused_fused_tp_0_ch_0.tif` in each.)

- **`filter-shift` looked at least as good as `baseline`:** as good on 0150, and better on 0223, where `baseline` wasn't great. So its 4× lower stitch cost on 0150 doesn't come at a visible cost in quality, on these two sections. It's the candidate parameter change to propose upstream.
- **`opt-nodrop` looked worse,** consistent with its x/y neighbour measures; drop it as a candidate.
- **The ladder's z outliers are visible:** both sections flagged by `z_offsets.py` looked not great, so its neighbour measures do pick out poor stitches.
- **Not done:** StitchIt's reference stitch, `stitchedImages_100` under `/nemo/project/proj-lm-kohlj/working/brainsaw_data/JKAW216/`, read-only. Optional now.
- **Dropped (Dave, 2026-12-13): `delaune`'s stitching quality.** It's out of the README already. Its fused 0020 looked empty: a flat offset of about 1,090 counts with very sparse signal. Don't spend more time on it.
**Disk to free once the checks are done** (temporary outputs, not needed for the figures):
- [ ] `sweep/st_opt-oneround2/JKAW216-0150-fused/fused_fused_tp_0_ch_0.tif` is **714 GB**, the failed `opt-oneround` stitch (1,447 planes). Delete it now unless it's wanted as an example. Its outcome and steps rows are already recorded in `sweep/prof`.
- Keep each `*_dataset.xml` before deleting a stitch directory, as with the `delaune` baseline.

## Profiling fork

This repo is a fork of [brainsaw-data-processing](https://github.com/FrancisCrickInstitute/brainsaw-data-processing), extended per `brainsaw_profiling_fork_plan.md` to measure CPU core-hours, peak RAM and peak disk per step. **With profiling off, the pipeline must behave exactly like upstream**: every hook in an upstream file is inert unless `PROFILE_DIR` is set. New code lives in `profiling/`. The only exceptions are parent-repo changes 1–6 listed next (change 7 is a setting with no code change in the fork), which must be ported upstream so the two stay in step.

**Enabling it:** `./submit_all_jobs.sh ... -p <profile_dir>`. `submit_all_jobs.sh` refuses a profiling dir inside the input base dir, creates `<profile_dir>/steps/`, and appends `PROFILE_DIR=<abs path>` to each step job's `--export` list. Afterwards, `python3 profiling/collect_steps.py <profile_dir>` merges the per-step files into `<profile_dir>/steps.csv` (safe to re-run at any time).

**⚠ Changes that MUST also go to the parent repo ([brainsaw-data-processing](https://github.com/FrancisCrickInstitute/brainsaw-data-processing)).** These are not profiling hooks. They are bug fixes and opt-in features that the pipeline itself needs, made here first. Until they're ported, upstream has the bugs and lacks the options, so port them (or offer them as PRs) and record here when each one lands:
1. **`tilePositions.csv` header skip** in `convert_brainsaw_tiffs.py` (`load_positions`). A bug fix: without it, a header row crashes tile 1 and silently shifts every other tile's position. See "Input data gotcha" below.
2. **`fix_scanimage_averaging`** in `convert_brainsaw_tiffs.py`. A bug fix: ScanImage stacks saved with frame averaging (e.g. JKAW216) are otherwise read as T=2, Z=4 instead of T=1, Z=8. See "Candidate second dataset: JKAW216" below.
3. **`submit_all_jobs.sh -t <positions_dir>`**, plus `POSITIONS_CSV` in `prepare_positions.sh`/`ome_convert.sh` and `mat_to_csv.py --output`. A feature: lets the pipeline run on **read-only raw data**, which is the normal case for shared project storage. Upstream can't run on such data at all: the positions job has to write `tilePositions.csv` into the raw section directory.
4. **`submit_all_jobs.sh -r <pixel_size_xy_um>`**, plus `PIXEL_SIZE_XY` in `ome_convert.sh`. A feature: upstream never passes `--pixel-size-xy`, so every tile is calibrated as 1.0 µm/px whatever the scope setting (0.98 for JKAW216, 0.999 for `delaune`).

5. **Array-spec compression and submission guard** in `submit_all_jobs.sh` (2026-12-09). A bug fix. Upstream passed `--array` a comma list of every tile index, which `sbatch` refuses at about 1,000 tiles (`allocation failure: Pathname of a file, directory or other parameter too long`, confirmed on nemo with `--test-only` and 1,218 indices). With the conversion job ID then empty, upstream submitted the stitch with no dependency, on an empty directory. The fix:
   - `compress_indices` turns the missing tiles into ranges, e.g. `0-1217` or `3-4,6-9`: the same tasks, in a short string;
   - a failed positions or conversion `sbatch` now skips the section with an error, instead of submitting an unguarded stitch.

   Tested locally with a stub `sbatch` that refuses `--array` values over 4,000 characters: a 1,218-tile section, a partly converted one and a 3-tile one all get correct ranges and `afterok` stitches, and a failed conversion submission submits no stitch. `-f` lists are passed through as given.

6. **Batch conversion: several tiles per Python process** (`submit_all_jobs.sh -k K -m batch`, `TILES_PER_TASK`/`CONVERT_MODE` in `ome_convert.sh`, `convert_brainsaw_tiffs.py --tile`; agreed with Dave 2026-12-10). A cost fix. Converting a tile takes about 0.1 s, but each conversion task spends about 28 s starting `pixi run python` and its imports, plus 15–20 s of SLURM job start-up. So at one tile per task, conversion is 90–99% of a section's allocation, and nearly all of that is start-up. Batch with K = 128 cut conversion's true allocation (sacct) from 7.05 to 0.09 core-h on 266 tiles, about 78× less, with no loss of turnaround. See "WP6 sweep results" below.
   - **Before proposing it,** settle the default K and check that `delaune` gains as much (see "WP6 follow-ups" in "Still open").
   - Loop mode (`-m loop`) was only for the experiment and needn't go upstream.
   - The fixed `Image:0`/`Pixels:0` IDs in `build_ome_metadata` must go with it, or batch tiles after the first get mismatched IDs.
7. **Stitch on 2 CPUs: request `--mem` ≤ 56 GB in `run_bigstitcher.sh`, not 128 GB** (agreed with Dave 2026-12-10). A cost fix. On nemo's `ncpu` (`MaxMemPerCPU=28000`), 128 GB forces 6 CPUs; ≤ 56 GB gives 2. Upstream sets no thread count, so Java's pools follow the allocation.
   - WP4 on JKAW216-0177 (1,053 tiles): 1.14 core-h at 2 CPUs against 1.65 at 6 (31% less), at about twice the turnaround (34 against 16.5 min). Peak RSS was 12–16 GB at 2 CPUs. See "WP4 sweep results".
   - The fork has no code for this: `-g`/`-u` (WP4) are profiling options. Upstream would just change `#SBATCH --mem=128G`.
   - **Before proposing it:**
     - choose the value: 48 GB was tested (heap 36 GB);
     - check the largest JKAW216 section (0120, 1,364 tiles; about 70 min expected) fits the 119-min timeout at 2 CPUs;
     - check a `delaune` section, whose stitch peaked at 21–24 GB RSS (6 CPUs) and has 4× the bytes per tile;
     - ~~compare the WP4 outputs at 2 and 6 CPUs against the run-to-run variation~~ **done 2026-12-12:** no difference beyond it; see "WP4 output comparison";
     - say it depends on nemo's `MaxMemPerCPU`; on another cluster, set `--cpus-per-task=2` as well.

Changes 1–5 keep upstream's behaviour when not triggered: no header, no averaging, no `-t`, no `-r`, and the same set of array tasks, now written as ranges. Change 6 is inert without `-k`; whether upstream should make it the default is part of the proposal. Change 7 deliberately changes upstream's default: the stitch's output shouldn't change, only its allocation and turnaround.

**Upstream files touched by profiling hooks (all inert without `PROFILE_DIR`, except WP4 and WP6, which are inert without their own options):**
- `submit_all_jobs.sh`: `-p` flag; `$profile_export` appended to the three `--export` lists (empty string without `-p`).
- `prepare_positions.sh`, `ome_convert.sh`, `run_bigstitcher.sh`: a `profile=()` array, set to a `profiling/wrap.py ... --` prefix only when `PROFILE_DIR` is set, placed in front of the step's command (`"${profile[@]}" <command>`). In `run_bigstitcher.sh` the prefix wraps the whole `timeout 119m fiji ...`, and the job still ends with `exit 0`.
- `run_bigstitcher.sh` (WP2): `macro=./Run_BigStitcher.ijm`. Only when `PROFILE_DIR` is set, it's replaced with the path that `profiling/stitch_setup.py` prints, if that script succeeds. Fiji is called with `-macro "$macro"`, so without profiling the command is exactly upstream's.
- `run_bigstitcher.sh` (WP3): `rc=$?` after the Fiji command. Only when `PROFILE_DIR` is set, it then runs `profiling/stitch_check.py` and ends with `exit "$rc"`; otherwise it reaches upstream's `exit 0`. The plan's separate `--strict-exit` flag was folded into `PROFILE_DIR`, since the plan says profiling runs always set it. Nothing depends on the stitch with `afterok` (cleanup uses `afterany`), so a non-zero exit changes only SLURM's recorded state.
- WP4 (2026-12-10), inert without `-u`/`-g`: `submit_all_jobs.sh -u N`/`-g M` (`STITCH_THREADS`, `--cpus-per-task`, `--mem` on the stitch only). See "WP4: stitch threads and memory" below.
- WP6 (2026-12-09), inert without `-k`; see "WP6: tiles per conversion task" below:
  - `submit_all_jobs.sh -k`/`-m`;
  - `ome_convert.sh`: `TILES_PER_TASK`/`CONVERT_MODE`;
  - `convert_brainsaw_tiffs.py --tile`.
- Parameter sweep (2026-12-11), inert without `-P`; see "Stitching parameter sweep" below:
  - `submit_all_jobs.sh -P <variant>`: needs `-p`; checked against the macro at submission; adds `STITCH_VARIANT` to the stitch's `--export` list only;
  - `run_bigstitcher.sh`: inside the `PROFILE_DIR` block, exits 1 without running Fiji if `STITCH_VARIANT` is set but the variant couldn't be applied.
- Not instrumented: the optional cleanup job (an inline `--wrap` in `submit_all_jobs.sh`), and positions jobs skipped because `tilePositions.csv` already exists.

**Details of the parent-repo changes 3 and 4 (the bug fixes 1 and 2 are described where they were found):**
- **`-t <positions_dir>` (2026-12-09; parent-repo change 3).** Needed because Dave has no write access to JKAW216's raw data on `proj-lm-kohlj`.
  - A `tilePositions.csv` *already* in the input section directory is still used as is, read-only, with no positions job. Only when there isn't one does the generated CSV go to `<positions_dir>/<section>/tilePositions.csv`.
  - That path is passed as `POSITIONS_CSV` in the positions and conversion jobs' `--export` lists, only in that case. `prepare_positions.sh` then calls `mat_to_csv.py --output "$POSITIONS_CSV"` (new optional argument; creates the directory), and `ome_convert.sh` reads `${POSITIONS_CSV:-${INPUT_DIR}/tilePositions.csv}`.
  - Not the converted directory, because BigStitcher's automatic loader is pointed at that whole directory and could take a CSV for an image. A separate directory also survives `-x` cleanup.
  - Tested locally with a stub `sbatch`/`ml`/`pixi`:
    - without `-t`, every `sbatch` call and job command is identical to the previous commit;
    - with `-t`, only sections without a CSV are redirected;
    - a rerun skips the positions job and points conversion at the redirected CSV;
    - `mat_to_csv.py --output` on JKAW216's `.mat` gives a byte-identical CSV.
- **`-r <pixel_size_xy_um>` (2026-12-09; parent-repo change 4).**
  - `submit_all_jobs.sh` checks the value is a positive number, then appends `PIXEL_SIZE_XY=<value>` to the conversion jobs' `--export` list. `ome_convert.sh` passes `--pixel-size-xy` to `convert_brainsaw_tiffs.py` only when that is set.
  - Take the value from the acquisition recipe's `VoxelSize` / `micronsPerPixel`.
  - **Z is deliberately not exposed.** `Run_BigStitcher.ijm`'s fusion doesn't ask BigStitcher to preserve anisotropy, so a real z spacing (5 µm for JKAW216, 8 µm for `delaune`, against the 1.0 default) would probably make fusion resample each stack about 5–8× in z, a large change to cost and output. That needs its own decision, and a test.
  - With `-r 0.98` the z/xy anisotropy is 1.0/0.98 = 1.02, so fusion's z sampling barely changes.
  - Tested locally (2026-12-09):
    - without `-r`, every `sbatch` call and job command is identical to the previous commit;
    - `-r abc` is refused before anything is submitted;
    - with `-r 0.98` the conversion command gains `--pixel-size-xy 0.98`;
    - a JKAW216 tile converted with it reads back as `PhysicalPixelSizes(Z=1.0, Y=0.98, X=0.98)`.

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

**Honest stitch status (`profiling/stitch_check.py`, WP3, 2026-12-09):** Fiji exits 0 even when BigStitcher fails, so the exit code can't say whether a stitch worked.
- **What it records:** after Fiji exits, `stitch_check.py` writes `outcome/<ident>.csv` (same name as the steps row) with facts, not a verdict:
  - `stitch_exit_code`; `fused_files`/`fused_bytes` (`*.tif` in the output dir, what upstream's cleanup looks for);
  - `fused_width/height/depth` of the largest, from its TIFF header. BigStitcher's fused stacks are ImageJ TIFFs over 4 GB: big-endian classic TIFF with one IFD, depth only in the description (`images=N`), so the IFD chain can't be counted;
  - `grid_width/height`: the tiles' extent at their stage positions, from the dataset XML (each view's transforms minus `Stitching Transform`), and `bbox_ratio` = max(fused / grid) over x and y;
  - `grid_depth` and `depth_ratio` = fused depth / grid depth (added 2026-12-10, as the last two columns so older files still line up). Every tile of a section has the same stage z, so `grid_depth` is the planes per tile;
  - `avg_error_px`: the last `Avg Error` in the job log, found with `scontrol show job` (blank if not found);
  - `error`: anything it couldn't determine. It always exits 0.
- **Backfilling a past stitch:** pass `--job-id <id> --log slurm-<id>.out --exit-code 0` while its output dir still exists.
- **Status:** `collect_steps.py` adds a `status` column to `steps.csv` (`step_status`) and merges `outcome.csv`:
  - `incomplete` (empty `exit_code`), `timeout`, `failed` (non-zero exit), for every step;
  - stitch: `no_output` (no fused TIFF), `oversized` (`bbox_ratio` > `OVERSIZED_RATIO` = 1.5), `z_spread` (`depth_ratio` > `Z_SPREAD_RATIO` = 1.5), `ok`, or `unchecked` (no outcome file, or size couldn't be judged; never counted as `ok`);
  - `z_spread` needs `depth_ratio`, so outcome files written before 2026-12-10 can't show it. Re-run `stitch_check.py` on such a stitch (backfill form, while its output dir exists) to add it.
  - **Measured 2026-12-10** on every existing stitch (read-only over Z:): all 15 `delaune` stitches with output are 6 planes from 5-plane tiles (1.2), the 2 oversized ones included, so the z and x/y checks don't overlap. JKAW216 0260/0120/0150 are 2.125/2.75/3.25, so all three would be `z_spread`. 1.5 allows up to 12 fused planes from 8-plane tiles.
  - positions/convert: `no_output` if `output_bytes` is 0, else `ok`.
  - Thresholds live in `collect_steps.py`, so they can be changed and re-applied without rerunning anything.
- **Tested** locally by backfilling the 20 baseline stitches (reading `stitched/` and the logs over the Z: mount, into a local copy of `prof_brain`), then for real on the HPC: 13 `ok`, 5 `no_output`, 2 `oversized`, matching the log analysis exactly. Good stitches have `bbox_ratio` 1.05–1.13; 0098 and 0163 have 3.38 and 5.17. Also tested: status rules for every case, TIFF reading (little/big-endian, BigTIFF, ImageJ), and a stitch with no output dir. Confirmed inside SLURM jobs in the first JKAW216 run (2026-12-09).
- **Self-test on a node:** generate from `profiling/timing_selftest.ijm` (two `run("Collect Garbage")` calls), run the result through the Fiji launcher, and check `stages/` and `runinfo/`.

**Historical harvest (`profiling/harvest_sacct.py`, WP8 and WP4's historical `AllocCPUS`, written 2026-12-09):**
- **What it does:**
  - Runs `sacct` once for jobs named `brainsaw-positions`/`brainsaw-conv`/`brainsaw-stitch` and saves the raw output (`sacct_raw.txt`, query on line 1). `--sacct-file` re-processes a saved harvest without running `sacct` again.
  - Writes `jobs.csv` (one row per job or array task: queue wait, elapsed, AllocCPUS, TotalCPU, CPU efficiency, core-h allocated/used, MaxRSS, ReqMem) and `sections.csv` (per section: raw bytes and tiles now on disk, conversion and stitch core-h, last stitch's status).
  - Prints a summary, including the distribution of stitch `AllocCPUS` and CPU used ÷ allocated.
  - **nemo limits `sacct`'s date range** (`sacct: error: Too wide of a date range in query`, slurmdbd's `MaxQueryTimeRange`; seen 2026-12-09 for 2026-01-01 → now). So the script queries in windows: 30 days at first, halved on that error, down to 1 hour if necessary. Duplicate lines from jobs that span two windows are dropped, and the last line per job or step wins. `sacct`'s own error message is printed if a query fails for any other reason.
- **Finding the section:** `sacct` doesn't record `INPUT_DIR`, so each job's log is read for it, using lines that upstream code prints (so old logs have them too):
  - positions: `Converting <dir>/tilePositions.mat`;
  - convert: `Job <n> processing: <raw tile>`;
  - stitch: `Reading input files from <converted dir>` and `Output will be saved in <fused dir>`.

  Logs are looked for at `sacct`'s `StdOut` (expanding `%j`/`%A`/`%a`, if this Slurm reports it), then as `slurm-<id>.out` / `slurm-<array>_<task>.out` in `WorkDir` and any `--log-dir`. `WorkDir`, `StdOut` and `SubmitLine` are requested only if `sacct --helpformat` lists them.
- **Stitch status:** the same rules as `collect_steps.step_status`, with `stitch_check.check()` run on the fused directory *as it is now*. A deleted output gives `output_gone` and a missing log gives `unknown`; neither counts as a failure. SLURM state maps to `incomplete`/`timeout`/`failed` first.
- **`profiled`:** 1 if the log contains `profiling/wrap.py: recorded`, so fork runs can be separated from upstream ones.
- **Tested** locally (2026-12-09) on a synthetic `sacct` dump that uses real baseline job IDs, reading their real logs and outputs through `--path-map /nemo/stp/lm=Z:`: sections, statuses (`ok`, `no_output`, `oversized`, `timeout`, `incomplete`), step-only CPU, old `4Gn` `ReqMem`, and pending array ranges all came out right. **Not yet run against real `sacct`.** Unknowns there:
  - which fields nemo's `sacct` has;
  - whether `--allusers` is permitted;
  - how far back accounting goes;
  - which users ran upstream.

**First harvest (2026-12-09, `prof_harvest/`, Dave's jobs only, no `--all-users`, 2026-01-01 → now):** 30-day windows were accepted (12 queries, 341,155 lines). 113,717 jobs: 51 positions, 113,569 conversion tasks (137 arrays), 97 stitches; all May–July development runs plus December's profiling runs.
- **Most history can't be tied to sections:** logs are gone for 91% of conversion tasks and 72% of stitches. 27 sections were identified: the 20 baseline ones, plus 7 upstream stitches of `delaune_260702_btl_hml_syb_gfp` (July 2026; logs in `/nemo/stp/lm/working/barryd/hpc/projects/labs/miguel-aliaga/elisa/brainsaw-tiff-converter/`, data under `/nemo/project/proj-miguel-aliaga-brainsaw/working/barryd/OMERO_Import_Test/`).
- **Upstream stitches idle until the timeout (the `-macro` hang):**
  - Historical stitch wall times cluster exactly at timeouts: 15 jobs at about 3,550 s (June) and all 7 July upstream stitches at 7,150 s (`timeout 119m`).
  - Yet 6 of the 7 July ones produced fused output.
  - Job 50363881's log shows why: start 14:05:22, BigStitcher `DONE.` at 14:47:22, then idle until the timeout at 16:04:32 (42 min of work, 77 min idle).
  - So upstream, as run, costs a fixed ~2 h × 6 CPUs = ~12 core-h allocated per stitch whatever the data, with CPU used ÷ allocated about 0.07. This is the same hang `fiji_java21.sh` avoids with `-batch`, so **the fork's stitch figures (~1.8 core-h) exclude it**. Report it as a separate upstream cost, and propose the fix upstream (make the upstream launch exit when the macro ends).
- **Historical stitch allocation (WP4):** 10 CPUs/256 GB early in June, then 2 CPUs/16 GB (10 OUT_OF_MEMORY at 16 GB), then 6 CPUs/128 GB from late June on: the current upstream setting, and what the baseline used. 2 jobs were cancelled before starting (0 CPUs). CPU used ÷ allocated never exceeded 0.38.
- **Conversion failures come in whole arrays:**
  - 40 of 137 arrays failed entirely (51,005 FAILED + 5,548 CANCELLED tasks); none failed partly. That points to systematic causes (environment, paths, inputs), not flaky tiles.
  - Failed tasks ran a median 45 s, so they cost real allocation: 1,715 of 3,526 conversion core-h allocated (49%) went to failed arrays.
  - This is development history, so not representative of production. It still argues for an upstream pre-flight check: convert one tile before submitting the array.
- **Bigger sections exist:** July arrays of 3,520 tasks (20 arrays, 13 failed) suggest sections of 3,520 tiles, about 7× the 525-tile sections. These are useful for WP5's size ladder, if their raw data and logs can be found.

`steps.csv` columns:
- identity: `section`, `step` (`positions`/`convert`/`stitch`), `slurm_job_id`, `array_job_id`, `array_task_id`, `node`
- allocation: `alloc_cpus` (`SLURM_JOB_CPUS_PER_NODE`, the real allocation, else `SLURM_CPUS_PER_TASK`; the order was swapped for WP4, and no earlier job set `--cpus-per-task`), `affinity_cpus` (CPUs the process may actually use; compare with `alloc_cpus` to see cgroup confinement), `req_mem_gb`
- time: `start_utc`, `end_utc`, `wall_s` (command only; excludes module loads and queueing), `user_s`, `sys_s` (whole command tree, from rusage)
- memory: `max_rss_mb`, the largest single process in the tree, not a sum
- I/O (deltas of `/proc/self/io`, whole tree): `fs_read_bytes`/`fs_write_bytes` (storage-level, often 0 on network filesystems), `io_rchar`/`io_wchar` (syscall-level)
- data: `input_bytes` (`--input` paths before the run), `output_bytes` (`--output` paths after), apparent sizes, directories summed recursively, missing = 0
- outcome: `exit_code`, `timed_out` (1 when the wrapped command is `timeout` and it returned 124), `error` (empty on success; otherwise the exit status or signal, and any SIGTERM/SIGINT/SIGHUP the wrapper received, e.g. at the SLURM time limit)
- `command`: the exact command run
- `status`: added by `collect_steps.py`, not by `wrap.py` (see "Honest stitch status" above)

**HPC findings from the first smoke test (2026-12-06, one 525-tile section, jobs 65849703/65849704):**
- `python3` on the nodes was 3.13.1, but that came from Dave's conda `(base)` env on `PATH`, not a system Python: profiling relies on it being active in jobs.
- **Why `python3` is your conda one (my reading of SLURM's docs, consistent with what we saw):** `submit_all_jobs.sh` uses `--export=VAR=...` lists without `ALL`, which makes SLURM imply `--get-user-env`. Each job then rebuilds the user's login environment on its node (a login shell, with a time limit) instead of inheriting the submission shell's environment. That's why jobs get conda `(base)`.
- **Gotcha, seen 2026-12-08 on array 65932704:** when that rebuild times out, SLURM requeues the task and holds it. `squeue` then shows `(user env retrieval failed requeued held)`, which happened to 2 of 525 tasks. Release them with `scontrol release <jobid>_<task>`; the stitch's `afterok` waits until then. Upstream behaves the same way. The rebuild happens before `wrap.py` starts, so it isn't counted in `wall_s`.
- `/proc/self/io` is readable, but `fs_read_bytes`/`fs_write_bytes` are ~0 on nemo (network FS): use `io_rchar`/`io_wchar` for I/O volume.
- With `--ntasks=1` and no `--cpus-per-task`, SLURM still allocated 2 CPUs to conversion tasks (`--mem=4G`) and 6 to the stitch (`--mem=128G`), apparently scaled with memory; `affinity_cpus` equalled `alloc_cpus` in every row, so cgroups confine jobs to their allocation.
- `wall_s` is ~10 s below sacct `Elapsed` (module load and job start-up); stitch `max_rss_mb` (696) agreed with sacct `MaxRSS` (711 MB).
- Conversion: ~44 s wall, ~4 s CPU, ~245 MB peak RSS per tile; ~147 MB read per task against a 14.6 MB tile (mostly the Python env); output 6.8 MB.
- **Input data gotcha: headers in `tilePositions.csv`.**
  - The section's file had a header row (`positionArray_1..6`). Under upstream's `header=None` read, tile 1 crashes, and every other tile silently gets its neighbour's position.
  - Dave removed that header, keeping a backup alongside as `tilePositions.with_header.csv.bak`.
  - The brain `delaune_220501_hml_old_young_female_male` has 262 sections of 525 tiles each, 1.9 TB raw, and 261 of its CSVs have the header. Not yet known whether the one without is the smoke-test section Dave edited. These files match the pipeline before commit `ab333b1` (2026-07-17), which read columns by name. That commit switched to `header=None`, to match `mat_to_csv.py`, which writes no header.
  - **Fix (2026-12-08):** `convert_brainsaw_tiffs.py` `load_positions` now checks the first line. If it isn't numeric, the line is skipped (`skiprows=1`), and the rest is read with `header=None` exactly as before.
    - The header is never used for column names. The files have **6 columns** (`1,1,19.79858,6.87695,19.798711,6.876459`; the code uses columns 2 and 3). With a header of fewer names than that, pandas turns the extra leading columns into the index and shifts every column.
    - This shifting bit the first version of the fix (`header=0`) in an HPC test: tile 1 got `19798.711` instead of `19798.58`.
  - Tested locally in the pixi env with 6-column data: no header, a 4-name header, a 6-name header and a quoted header all give the reference positions.
  - Confirmed on the HPC (2026-12-08): with a header added, section 0001 tile 1 gave `X=19798.58, Y=-6876.95` and tile 300 gave `X=11074.436, Y=-6876.95`, identical to the header-less file.
  - The real headers all have 6 names, so `header=0` would also have worked on this data. `skiprows` is used anyway, because it doesn't depend on the header's width.
  - This is a bug fix to an upstream file, not a profiling hook, so it should go upstream as well, keeping the fork's diff to hooks.

- First stitch attempts exited 0 with no output: the Fiji at `-j` had no working BigStitcher (an old `spim.fiji` plugin crashed with `VerifyError`; later, BigStitcher jars compiled for Java 21 couldn't load under Java 1.8). Fiji exits 0 even after macro errors, so only the presence of fused output shows success (WP3).

**Fiji / Java on the nodes (`profiling/fiji_java21.sh`):** current BigStitcher needs Java 21 (the profiling install is Fiji "Latest": BigStitcher 3.0.8, multiview-reconstruction 9.0.11, ImageJ 2.18.0/1.54p; see "Working install" below). The old `ImageJ-linux64` launcher can't start Java 9+, and the new `fiji-linux-x64` (Jaunch) needs glibc ≥ 2.34, which the `ncpu` nodes lack. `profiling/fiji_java21.sh` builds the java command `fiji-linux-x64` would (from Fiji's `config/jaunch/fiji.toml`, Linux x64, headless), loads `Java/21` itself (overriding `run_bigstitcher.sh`'s `Java/1.8`), and `exec`s java, so no upstream script changes. It takes the same `--headless -macro <file> <args>` arguments; finds Fiji from `FIJI_DIR` or the directory it's invoked from (so symlink it into the Fiji directory, `Fiji/` for the Latest install, and point `-j` at the symlink, since `FIJI_DIR` isn't in the jobs' `--export` list); heap is `FIJI_HEAP` or `-XX:MaxRAMPercentage=75` of the job's cgroup limit (Jaunch would use 75% of node RAM); `--dry-run` prints the command. `profiling/check_fiji.ijm` prints which class each BigStitcher command resolves to. This differs from upstream's environment (Java 8 + old launcher), so record which Fiji/BigStitcher version every profiling run used.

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

To undo the deactivation, copy `db.xml.gz` back from the backup (`cp ../Fiji.app.bak-2026-12-07/db.xml.gz Fiji.app/`), then check that `list-update-sites | grep -v DISABLED` shows ImageJ, Fiji, Java-8 and BigStitcher again. (Moot now that profiling uses the "Latest" install below; the old `Fiji.app` and its backup are no longer needed.)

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
- **Superseded as the reference:** this stitch (1709 s, 25.5 GB RSS, 9.6 core-h per section) was slower than any of the 20-section baseline below. Use the baseline's figures.

**WP2 node self-test (2026-12-08):** generated from `profiling/timing_selftest.ijm`, it recorded 2 stage rows and every run-info field: ImageJ 2.18.0/1.54p; Java 21.0.2 (Eclipse Adoptium, from `module load Java/21`, not Fiji's bundled Zulu 21.0.13.1); `max_heap_bytes` 6442450944, i.e. 75% of the 8 GB `srun` limit, so the heap follows the cgroup limit; `ij_threads` 4. Inside a SLURM allocation (here an interactive session), `slurm_job_id` and the file name take that job's ID. WP2 is now confirmed in real stitches too (the baseline below).

**20-section baseline run (acceptance criterion 2, 2026-12-08, complete):**
- **Sections:** brain `delaune_220501_hml_old_young_female_male`, 20 sections spread evenly: `-n` indices 8, 21, …, 255, every 13th of the sorted subdirectories. `-n` counts from 1 and section names from 0000, so `-n 8` is section 0007.
- **Batches:** batch 1 was `-n 8,21,34,47,60` (sections 0007–0059, run alone); the other 15 (0072–0254) were submitted together about 50 min later and overlapped.
- **Settings:** `-x`, `-p ./prof_brain`, `-c ./conv -s ./stitched` on `/nemo/stp`, repo commit `dc33116` (so conversion ran in the *old* pixi environment; see "Conversion environment upgrade" below). `/tmp` and `$TMPDIR` are node-local (`/dev/mapper/system-tmp`), so they can't hold `-c` or `-s`: conversion and stitch run on different nodes.
- **Outputs:** converted and stitched outputs are temporary, to be deleted. Only `prof_brain` is kept. **Before deleting `stitched/`, copy the 20 `*_dataset.xml` files (about 1.4 MB each) into `prof_brain`:** they hold the pairwise links and final tile transforms that the alignment analysis below came from. They were still in `stitched/` on 2026-12-09.
- **Rows:** 10,520 (20 × 525 conversions + 20 stitches), all exit 0, none timed out, none incomplete; 100 stage rows; identical run info in all 20 stitches (ImageJ 2.18.0/1.54p, Java 21.0.2, `ij_threads` 6, `max_heap_bytes` 96 GiB, i.e. 75% of the 128 GB request).
- **Stitch jobs:** 65971645, 65971731, 65971826, 65971915, 65971925, 65977062, 65977148, 65977238, 65977241, 65977323, 65977405, 65977566, 65977569, 65977729, 65977733, 65977896, 65977990, 65978622, 65978631, 65978634 (sections in order). Logs are `slurm-<jobid>.out` in the HPC repo copy.

**Outcomes. Only 13 of 20 stitched cleanly, although every row says exit 0** (from the final `Avg Error` and fused size in each stitch log):

| Outcome | Sections | Log |
|---|---|---|
| Good (13) | 0020, 0033, 0059, 0072, 0085, 0111, 0150, 0189, 0202, 0215, 0228, 0241, 0254 | avg error ≤ 0.05 px; fused about 17,600–18,800 × 20,100–21,900 × 6 |
| Fusion crashed (5) | 0007, 0046, 0124, 0137, 0176 | avg error 264–920 px; bounding box up to 168,816 × 145,309 × 7; `RuntimeException: Number of elements in ArrayImg too big … > 2147483647` within 1–14 s of fusion starting |
| Wrong output, no error (2) | 0098, 0163 | avg error 185 and 187 px; bounding box 26,929 × 67,301 and 86,432 × 22,224, under the 2³¹ limit, so fusion "succeeded": about 50 GB of fused TIFFs each, 54 and 73 GB peak RSS |

- The failures are BigStitcher's global optimisation failing with upstream's parameters, not a profiling problem. They stay in the data as failures.
- `-x` kept the converted tiles of the 5 crashed sections (no fused output), but not of 0098/0163, which did produce fused output.
- Nothing in the original `steps.csv` distinguished the three classes. The WP3 `status` column now does, once the outcomes are backfilled (see "Still open").

**Costs (13 good sections; `prof_brain/steps.csv`, `stages.csv`):**
- **Per section:** median 17.6 core-h allocated (mean 15.9), 1.45 core-h used. Conversion is about 90% of the allocation.
- **Conversion:** per task, median 50 s wall, 5.8 s CPU (about 6% of the 2 CPUs), 247 MB peak RSS, 148 MB `io_rchar`, 6.8 MB output. Median wall was 35 s in batch 1 and 56 s in the overlapping batch 2+, with CPU unchanged: the extra time is waiting on shared storage. 61 nodes in total.
- **Stitch:** median about 1,100 s wall, about 2,100 s CPU (about 32% of 6 CPUs), 21–24 GB peak RSS, about 122 GB `io_rchar` (34× the 3.6 GB input).
- **Stages:** `define_resave` 526–560 s in batch 1, 534–699 s in the overlapping batch 2+; `pairwise_shifts` 24–40 s; `filter` < 1 s; `optimize` 245–421 s; `fusion` 221–255 s. Failed sections: `optimize` 264–481 s; `fusion` < 15 s (crashed) or 373–379 s (oversized).
- **Time outside the five stages:** 8–51 s per stitch (JVM start-up, Fiji init). So `wall_s` ≈ stage sum, and the prof3 stitch was simply slower, not carrying hidden overhead.
- **Disk per section:** 3.6 GB converted + about 13.5 GB stitched (`.h5` 4.3 GB + 2 fused channels); 7.68 GB raw input is only read. The oversized sections wrote about 50 GB.
- **Whole brain (262 sections), scaled from the good sections:** about 4,150 core-h allocated, about 380 used.

**Alignment analysis (2026-12-09, from the 20 dataset XMLs):** the stitching is poor in *all* sections, including the 13 "good" ones.
- **Geometry:** tiles are 854 × 854 px on a 793.15 px grid (21 × 25), so neighbours overlap by only about 61 px (7%), about 30 px after the pairwise step's 2× downsampling. The voxel size is 1.0 µm, because `ome_convert.sh` doesn't pass `--pixel-size-xy` and the default is 1.0. `output-test` has the same tile size, grid and voxel size.
- **The pairwise links are mostly junk:**
  - About 525 links per section survive `min_r=0.2`, and 65% of them are diagonal neighbours sharing only a 61 × 61 px corner.
  - For direct neighbours, the shift *along* the overlap strip has a median of 330–470 px; fewer than 3% are under 30 px. The shift across the strip piles up at 30–53 px, the edge of the strip.
  - Correlation (median r about 0.6) is no higher for small shifts than for large ones, so the r filter can't separate good links from bad.
- **Good and failed sections look the same:** link statistics are indistinguishable between them. The failures aren't sections with worse links; the optimiser just lost to them there.
- **The "good" sections are displaced too:** after removing the global offset, the median tile ended up about 400 px from its stage position, 86–98% moved more than 100 px, and the furthest moved 1,300–2,000 px. The displacement is random, not a scale or axis error (a linear fit of final against stage position gives a scale of 0.95–1.03 with no shear), and fused images are about 10% larger than the stage grid (about 16,700 × 19,900). In `output-test` (3 tiles per section) tiles moved only 5–27 px.
- **Cause (Dave, 2026-12-09):** this brain is mostly background. A few areas have real signal, like the crop in `input-test`, but much of each 21 × 25 grid is empty, and phase correlation in a 30 px strip of empty background finds noise. So the problem is how the parameters handle background tiles, and any whole-brain BrainSaw run would probably behave the same.
- **The shift limit already exists but is off:** in `Run_BigStitcher.ijm`'s `Filter pairwise shifts` call, `max_shift_in_x/y/z=0 max_displacement=0` are passed, but only `filter_by_link_quality` is enabled. The limits apply only with their checkbox keys, probably `filter_by_shift_in_each_dimension` / `filter_by_total_shift_magnitude` (confirm the exact names with Fiji's macro recorder).
- **Proposed parameter changes (not made; untested):**
  - Enable the per-dimension shift limit at about 30 px in x and y (half the overlap), keeping r ≥ 0.2. On this data that removes almost every link, and the two-round optimisation places unconnected tiles by stage metadata, which is probably better than the current result.
  - ~~Check the real pixel size~~ **Done (2026-12-09): not the cause.** See "`delaune`'s acquisition recipe" below.
  - Possibly exclude corner pairs (`minimal_overlap` is 0) and compute pairwise shifts at full resolution.
  - These are upstream changes, like the `tilePositions` fix: with profiling off the pipeline would no longer match today's upstream.

**`delaune`'s acquisition recipe (confirmed 2026-12-09):**
- **Where:** `/nemo/project/proj-miguel-aliaga-brainsaw/data/recipe_delaune_hml_mcherry_16sept_1_260916_104611.yml`, the parent of the brain directory. Despite the file name, its `sample.ID` is `delaune_220501_hml_old_young_female_male`, and its `FrontLeft` (19.79858, 6.87695) is tile 1's stage position. The "220501" in the brain name isn't a date; acquisition started 2026-05-01.
- **Settings:**
  - `tiled: manual ROI`: the full 21 × 25 grid, hence the background;
  - 262 sections, 40 µm thick;
  - 854 × 854 px tiles at **0.999 µm/px** (FOV 852.8 µm), 0.7931 mm step, `overlapProportion` 0.07, so the overlap really is about 60 px;
  - 5 optical planes 8 µm apart (the pipeline assumes 1 µm; affects only z scaling within a stitch);
  - channels 1 and 2; ScanImage 2023.0.0; no frame averaging (`averageEveryNframes` 1), consistent with its tiles reading correctly.
- **So pixel size doesn't explain the misalignment:** the 1.0 µm default is 0.1% off (< 1 px per tile step).
- **Rotation:** `StitchingParameters.affineMat` has the same 1.5° rotation (0.0262 rad) as JKAW216, so it's an instrument property. Across an 854 px tile it skews content by up to about 22 px, a third of the overlap. BigStitcher's translation-only model can't correct it, so it may degrade phase correlation, but background tiles remain the main explanation.

**What the baseline is good for:**
- Keep it as the baseline for **upstream as it stands**; don't swap in a cleaner dataset, which would hide a problem real whole-brain runs have.
- **Reliable regardless of alignment:** conversion (independent of image content), `define_resave` and `pairwise_shifts` (scale with tile count and size), and per-section disk for converted output and the `.h5`.
- **Dependent on alignment, report with that caveat:** `optimize` time (depends on how many bad links are dropped), fusion time, RAM and output size (scale with the bounding box, which is about 10% too large even in good sections), and the 35% failure rate, which is itself a real cost (reruns).
- Once parameters are fixed, rerun a few sections of **this same brain** (a good, a crashed and an oversized one) for representative `optimize`/fusion figures and a before/after comparison on identical data. A dataset known to stitch well is useful as a control, not as a replacement.

**Conversion environment upgrade (2026-12-09, commit `c7571e4`, kept deliberately):** `pixi.lock` was re-solved, changing the environment `ome_convert.sh` runs in (`pixi run --frozen`). Every run before it, including the 20-section baseline, used the old lock.

| Package (linux-64) | Before (`dc33116`) | After (`c7571e4`) |
|---|---|---|
| python | 3.13.13 | 3.13.18 |
| bioio | 3.3.0 / 3.4.0 | 3.7.1 |
| bioio_base | 3.3.0 / 3.4.0 | 3.6.0 |
| bioio_ome_tiff | 1.4.0 | 1.5.0 |
| ome_types | 0.6.3 | 0.7.0 |
| tifffile | 2026.4.11 / 2026.7.14 | 2026.11.26 |
| numpy | 2.4.4 / 2.5.1 | 2.5.5 |
| pandas | 3.1.2 | 3.1.2 |

(Where two versions are listed, the old lock held both, for different platforms or dependency sets.)
- Conversion figures from runs after this aren't strictly comparable with the baseline's. Label each run with its lock commit (`repo_commit` in run info is recorded only for stitches).
- Run `pixi install` once on a login node after pulling, before submitting. Otherwise the first conversion tasks of the array all try to install the new environment at once on the shared filesystem.
- Check the next conversion log for the `ome_types` `Unrecognized fields for type ...TiffData` warning: 0.7.0 may behave differently (see "Missing plane" below).

**Candidate second dataset: JKAW216 (checked 2026-12-09, from Dave's desktop mount):**
- **Where:**
  - HPC: `/nemo/project/proj-lm-kohlj/working/brainsaw_data/JKAW216/rawData`;
  - Dave's desktop: `Y:\working\brainsaw_data\JKAW216\rawData`.
  - The brain directory also has the acquisition recipe (`recipe_JKAW216_240806_152457.yml`), `scanSettings.mat`, `acqLog_JKAW216.txt` and StitchIt's own outputs (`stitchedImages_100`, `downsampled_stacks`): a reference stitch to compare against.
- **Acquisition (recipe):**
  - BakingTray/ScanImage 2020, Nikon 16×, 2024-08-06; 305 sections, 40 µm thick.
  - `scanmode: tiled: auto-ROI`: only tissue is imaged, unlike `delaune`'s full 21 × 25 grids, which are mostly background.
  - Tiles are 290 × 290 px at **0.98 µm/px** (FOV 284.3 µm), on a 264.37 µm stage step, so `overlapProportion` 0.07, about 20 px of overlap (10 px at the pairwise step's 2× downsampling).
  - 8 optical planes 5 µm apart; 2 channels active, but only channel 2 saved (`channelSave = 2`), 2 frames averaged per plane.
  - StitchIt's parameters include an `affineMat` with a 0.0262 rad (1.5°) rotation, which BigStitcher's translation-only model ignores.
- **Size:** 307 section directories (305 sections). Sampling every 10th: 266–1,364 tiles per section (median 980), 0.37–1.89 GB, about 1.38 MB per tile. So roughly 1.3 GB per section and ~400 GB per brain, against `delaune`'s 525 tiles and 7.68 GB per section.
- **Format** matches the pipeline: `JKAW216-NNNN_TTTTT.tif` and `tilePositions.mat` per section, with no CSV, so the positions step would run. `mat_to_csv.py` gives 6 columns with no header, one row per tile (1,218 for section 0150), positions in mm.
- **Conversion problem:** tested locally on section 0150's first tile, in a scratch copy.
  - bioio (via `bioio_tifffile` → `tifffile`'s ScanImage parser) reads the 8 pages as **T=2, C=1, Z=4**. `tifffile`'s series is `(4, 2, 290, 290)` `ZTYX`, from `framesPerSlice = 2`, ignoring that `logAverageFactor = 2` already averaged each pair; the page frame numbers are 2, 4, …, 16. The truth is 8 z-planes, 1 timepoint (`numSlices = 8`, recipe 8 × 5 µm).
  - Unfixed, `convert_brainsaw_tiffs.py` would write 2 timepoints of 4 planes, and BigStitcher would stitch each "timepoint" separately.
  - **Fixed in the fork (2026-12-09), still to be fixed upstream:** `fix_scanimage_averaging` reads the ScanImage settings with `tifffile` (`framesPerSlice`, `logAverageFactor`, `actualNumSlices`, `actualNumVolumes`, `channelSave`). Only when frames were averaged down to one per slice, *and* bioio's shape disagrees with those settings while holding the same number of pixels, does it rebuild the stack from the pages in ScanImage's order (volume, slice, channel). Every other file is returned untouched, so files that already read correctly can't change.
    - Tested on section 0150's first tile: the output is `(1, 1, 8, 290, 290)`, every converted plane *z* equals raw page *z* exactly, and stage Z is now 150 × 8 = 1200.
    - `tifffile.imread` itself returns the misread `(4, 2, 290, 290)`, so check planes against `TiffFile(...).pages`, not `imread`.
    - `tifffile` comes in through `bioio-tifffile`, so `pixi.toml` is unchanged.
  - `delaune` tiles read correctly as `(1, 2, 5, 854, 854)`. Not yet checked on a raw `delaune` tile that the fix leaves them untouched (no raw `delaune` data on the desktop mounts).
- **Local-only gotcha:** on Windows the converter crashes printing `→` (cp1252 console); set `PYTHONIOENCODING=utf-8`. Not an issue on the Linux nodes.
- **Pixel size:** at 0.98 µm/px the pipeline's 1.0 default is 2% off for this scope configuration (zoom 3×), about 5.4 px per tile step: a quarter of the 20 px overlap. Unlike `delaune` (0.999 µm/px), this matters. Use `submit_all_jobs.sh -r 0.98` (parent-repo change 4) to pass the real value. It should change alignment, not cost; compare one section with and without it to check.

**First JKAW216 run (2026-12-09, `-p ./prof_jk`, sections 0120/0150/0260, 1.0 µm default pixel size):**
- **0120 and 0150 (about 1,200 tiles each) were never converted. This is an upstream `submit_all_jobs.sh` bug.**
  - Their job IDs go straight from positions to stitch (66195929→66195930, 66195931→66195932), with no conversion array in between.
  - `--array` is given a comma list of every index: about 5,800 characters for 1,200 tiles, against about 2,500 for `delaune`'s 525, which worked.
  - With `conv_job_id` empty, the script treats the section as "nothing to convert" and submits the stitch **with no dependency**. Both stitches ran immediately, logged `Invalide input path …/conv_jk/JKAW216-0120`, and exited 0. WP3 marked them `no_output` (`no dataset XML`).
  - Confirmed: `sbatch --test-only --array=$(seq -s, 0 1217)` gives `allocation failure: Pathname of a file, directory or other parameter too long`. Fixed by parent-repo change 5 (array ranges and the submission guard), and 0120/0150 were rerun with it (see below).
- **0260 (266 tiles) worked end to end:**
  - positions step and `-t` (3 CSVs in `positions_jk/`, raw data untouched);
  - ScanImage fix (log: `re-read as T=1, C=1, Z=8 (framesPerSlice=2 averaged by 2); bioio read (2, 1, 4)`, stage Z 2080);
  - WP3 in-job check (`outcome/` written, log found via `scontrol`).
  - ome_types 0.7.0 still only warns about and drops the TiffData fields.
- **0260's costs:**
  - **Conversion** (266 tasks, 48 nodes): median wall **141 s** (113–164), median CPU about 4.8 s (about 2% of 2 CPUs), 165 MB RSS, 51 MB `io_rchar`; 1.38 MB in, about 0.87 MB out per tile; **20.5 core-h allocated, 0.39 used**.
  - **Stitch:** 144 s wall, 265 s CPU, 2.7 GB RSS, 27 GB `io_rchar` (128× the 214 MB input), 0.97 GB out, 0.24 core-h allocated.
  - **Stages:** resave 43 s, shifts 5.5 s, filter 0.1 s, optimize 56 s, fusion 14 s.
  - **Outcome:** fused 4072 × 5218 × 17, `bbox_ratio` 1.093, final avg error 26.9 px (against about 20 px of overlap). Compare with StitchIt's reference stitch before calling it good.
- **Conversion is 99% of the allocation.** A JKAW216 tile takes 141 s of wall time against `delaune`'s 23–50 s, although it is a tenth of the size and needs about 5 s of CPU. So the time goes on something other than conversion: pixi start-up, the shared filesystem with 266 tasks starting at once, or the first run of the re-solved environment. WP6 separates these. A first check: `srun -p ncpu --time=5 bash -c 'time pixi run --frozen python -c pass'`.

**0120 and 0150 rerun with parent-repo change 5 (2026-12-09, stitch jobs 66201753 and 66201827, same `prof_jk`, 1.0 µm default):** conversion arrays were submitted as ranges with `afterok` stitches. All 3 sections are now `ok` (0120/0150's earlier `no_output` rows remain as a record). Totals: 2,856 rows, 2,848 conversions ok.

| Section | Tiles | Raw GB | Conv. median wall / CPU per tile | Conv. core-h | Stitch wall | Stitch CPU | Stitch core-h | Peak RSS | `io_rchar` | Out GB | Avg error | Fused (x × y × z) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 0260 | 266 | 0.37 | 141 s / 4.8 s | 20.5 | 144 s | 265 s | 0.24 | 2.7 GB | 27 GB | 0.97 | 27 px | 4072 × 5218 × 17 |
| 0150 | 1,218 | 1.68 | 48 s / 5.6 s | 31.9 | 1,640 s | 5,766 s | 2.73 | 10.6 GB | 136 GB | 6.06 | 43 px | 8117 × 11414 × 26 |
| 0120 | 1,364 | 1.89 | 60 s / 6.2 s | 48.1 | 3,127 s | 11,329 s | 5.21 | 10.0 GB | 149 GB | 5.97 | 61 px | 8843 × 11824 × 22 |

- **Stages (s), 0260 / 0150 / 0120:**
  - `define_resave`: 43 / 278 / 335
  - `pairwise_shifts`: 6 / 21 / 27
  - `filter`: < 1
  - `optimize`: **56 / 1,268 / 2,657**
  - `fusion`: 14 / 61 / 66
- **Conversion is 90–99% of the allocation, and it is overhead.** Each tile allocates 2 CPUs for 48–60 s (141 s for 0260, the first run on the re-solved environment; unexplained) and uses about 6 s of CPU.
  - Per TB raw: 0120 cost 53.3 core-h for 1.89 GB, about **28,000 core-h/TB**, against `delaune`'s about 2,100 core-h/TB (15.9 per 7.68 GB). The tiles are 10× smaller, but each still pays the per-task start-up.
  - **WP6 (tiles per task) is the priority.**
- **`optimize` grows much faster than tile count** (56 s → 21 min → 44 min for 266 → 1,218 → 1,364 tiles). "Iterative dropping of bad links" reruns the global optimisation for every link it drops, so this depends on alignment quality as well as size. It's relevant to WP5.
- **The stitch uses more of its CPUs than `delaune`'s:** 0120 averaged 3.6 of 6 cores (`delaune` about 1.8). Relevant to WP4.
- **Alignment is doubtful:**
  - final avg errors of 27–61 px against about 20 px of overlap;
  - fused depth **17–26 planes from 8-plane stacks**, so tiles were displaced in z by up to about 18 planes (phase correlation in z on 8 planes at 2× downsampling).
  - `bbox_ratio` (x/y only) is 1.06–1.09 and so doesn't catch it. Now caught by `depth_ratio` / `z_spread` (2026-12-10; see WP3). Still to do: compare with StitchIt's reference stitch.
  - **Revised 2026-12-11:** depth measures extent, not quality. See "Z offsets per tile".

**WP6: tiles per conversion task (written 2026-12-09, swept on the HPC 2026-12-10; results below).** This measures how much of conversion's 48–141 s per tile is overhead rather than conversion. It's an opt-in experiment, not a parent-repo change, unless the results justify proposing one.

- **`submit_all_jobs.sh -k K [-m batch|loop]`:**
  - Array task N converts tiles N·K … N·K+K−1, in sorted order.
  - The array spec lists every task that holds a missing tile, compressed to ranges, so a task's already-converted tiles are converted again.
  - Exports `TILES_PER_TASK` and `CONVERT_MODE`, and sets `--time` to 10 min + K × 3 min (loop) or K × 1 min (batch); nemo's default is 1 h.
  - Refuses `-k` with `-f`, and `-m` without `-k`.
- **The two modes:**
  - `loop`: one `pixi run python convert_brainsaw_tiffs.py` per tile, K of them in one task (inside one `bash -c`). This saves SLURM scheduling and job start-up, including the `--get-user-env` rebuild, per tile.
  - `batch` (the default): one `pixi run python` for all K tiles, via `convert_brainsaw_tiffs.py <in> <out> <csv> --tile <in2> <out2> …`. This also saves pixi start-up, Python start-up and imports per tile.
  - Both attempt every tile and exit 1 if any failed, so the stitch's `afterok` still holds.
- **Unchanged without the new options:** without `--tile` the converter does exactly what it did before (the code was moved into `convert_tile()`), and without `TILES_PER_TASK`, `ome_convert.sh` runs upstream's command.
- **Profiling:** one `wrap.py` row per task, with every tile as `--input`/`--output`. A new `n_inputs` column gives the number of tiles; it is blank in older rows.
- **Analysis:** fit wall = a + b·K per mode. Then a = fixed cost per task, and b = cost per tile; `loop`'s b includes pixi and Python start-up, `batch`'s doesn't.
- **Tested locally (2026-12-09)** with stub `sbatch`/`pixi`/`ml`/`python3`:
  - without `-k`, the `sbatch` calls and the conversion commands (with and without profiling, `-r` and `-t`) are identical to `HEAD`'s;
  - `-k 4` on 10 tiles gives `--array=0-2`, and a partly converted section resumes the right tasks;
  - batch mode gives one `pixi` call with `--tile` pairs; loop mode gives K calls;
  - a failing tile gives exit 1 after every tile has been attempted, and a task past the last tile fails;
  - bad options are refused.
- **The `--tile` path, tested locally (2026-12-10)** on JKAW216-0150 tiles 1–3 (raw tiles read over Y:):
  - **Found and fixed a bug.** Batch tiles 2 and 3 had the same pixels as single-tile runs but different metadata: `Image:1`/`Pixels:1` and `Image:2`/`Pixels:2`, beside the hard-coded `Channel:0:*`. `ome_types` numbers auto-generated IDs with a counter that lasts for the whole process.
  - `build_ome_metadata` now sets `id="Image:0"` and `id="Pixels:0"`. A single-tile run already generated exactly these IDs, so upstream-mode output doesn't change: tile 1's file is byte-identical to before the fix.
  - After the fix, batch and single-tile output have identical pixels and identical OME-XML for all three tiles.

**WP6 sweep results (2026-12-10, section 0260, 266 tiles, `wp6/prof_*`; command in "Still open"):** all 7 runs `ok`: 358 conversion tasks and 7 stitches. Analysed from copies merged locally. Figures are from `wall_s`, which leaves out job start-up; see the sacct follow-up.

| Run | Tasks | Median wall per task | Wall per tile | CPU per tile | Core-h alloc / used | `io_rchar` per tile | First start to last end |
|---|---|---|---|---|---|---|---|
| K = 1 (control) | 266 | 30 s | 27.6 s | 4.73 s | 4.08 / 0.35 | 51 MB | 0.9 min |
| loop, K = 8 | 34 | 53 s | 7.3 s | 3.28 s | 1.07 / 0.24 | 51 MB | 1.4 min |
| loop, K = 32 | 9 | 122 s | 4.4 s | 3.07 s | 0.66 / 0.23 | 51 MB | 3.6 min |
| loop, K = 128 | 3 | 640 s | 5.9 s | 3.09 s | 0.87 / 0.23 | 51 MB | 14.4 min |
| batch, K = 8 | 34 | 29 s | 3.9 s | 0.57 s | 0.57 / 0.04 | 16 MB | 0.7 min |
| batch, K = 32 | 9 | 32 s | 1.1 s | 0.21 s | 0.16 / 0.02 | 12.5 MB | 0.6 min |
| batch, K = 128 | 3 | 40 s | 0.4 s | 0.12 s | **0.06** / 0.01 | 11.6 MB | 0.7 min |

- **True allocation, from sacct** (`prof_harvest_wp6`, 2026-12-10; `Elapsed` × AllocCPUS, so including job start-up):

  | Run | Median `Elapsed` per task | Core-h from sacct | Core-h from `wall_s` | Start-up outside `wall_s`, per task |
  |---|---|---|---|---|
  | K = 1 | 49 s | **7.05** | 4.08 | 20 s |
  | loop, K = 8 / 32 / 128 | 71 / 140 / 657 s | 1.40 / 0.75 / 0.91 | 1.07 / 0.66 / 0.87 | 17–20 s |
  | batch, K = 8 / 32 / 128 | 48 / 48 / 56 s | 0.91 / 0.24 / **0.09** | 0.57 / 0.16 / 0.06 | 16–18 s |

  - Each task pays 15–20 s of SLURM job start-up (including the `--get-user-env` rebuild) before `wrap.py` starts. That's more than the 10 s seen in the smoke test, and `wall_s` misses it.
  - So the true saving is larger: **7.05 → 0.09 core-h, about 78×** at K = 128, and about 29× at K = 32.
  - A K = 1 task really takes 49 s, of which about 0.1 s is converting the tile.
  - The 7 stitches: 133–155 s `Elapsed`, 0.22–0.26 core-h each. With batch at K = 128, the stitch is about 73% of the section's allocation.
  - **Whole JKAW216 brain** (about 300,000 tiles), from sacct: conversion about **7,950 core-h at K = 1**, against about **100 core-h batched at K = 128**.
- **Fits of wall time per task against tiles per task** (K = 1 in both):
  - batch: **27.7 s + 0.11 s per tile**;
  - loop: 20.5 s + 5.3 s per tile.
- **Converting a tile takes about 0.1 s.** Everything else is start-up:
  - about 28 s per task for a cold `pixi run python` and the imports on a fresh node;
  - about 5 s for each later, warm one in loop mode.
  - Per-tile CPU falls from 4.7 s to 0.12 s, and `io_rchar` from 51 to 12 MB (the environment, read again for each process).
- **So conversion's cost is almost all start-up, and batch mode removes it:** 0.06 core-h at K = 128 against 4.08 at K = 1 by `wall_s`, about 70× less (78× by sacct; see above), with no loss of turnaround. Every batch run finished within 0.7 min of starting.
  - Loop mode saves only the SLURM side (scheduling, the `--get-user-env` rebuild). Its gain over K = 1 stops at K ≈ 32, and at K = 128 each task is serial for over 10 min.
  - With batching, the stitch (about 0.22 core-h) becomes most of the section's cost; at K = 1 conversion was 95%.
- **The first run's 141 s per tile was transient:** the same section and command, K = 1, took a median 30 s this time (113–164 s then). It wasn't the conversion, which is 0.1 s. It was start-up under different filesystem conditions, or the first use of the re-solved environment. Expect per-task overhead to vary between about 30 and 140 s.
- **Whole JKAW216 brain:** see the sacct figures above (about 7,950 core-h at K = 1, about 100 batched at K = 128, for about 300,000 tiles). By `wall_s` alone, which leaves out job start-up, they'd be about 4,600 and 70. WP5 later counted 279,417 tiles, giving about 7,400 at K = 1.
- **Stitch cost was reproducible:** 125–142 s wall and 255–266 s CPU across the 7 identical stitches, about ±6%. That's a noise floor for WP4/WP5. Their peak RSS varied more, from 1.9 to 2.7 GB.
- **Stitch output isn't deterministic.** The 7 stitches had identical inputs, since conversion is bit-identical across modes, but gave two results:
  - k1, loop_8, loop_32, batch_32 and batch_128: 16 planes, about 4071 × 5240, avg error about 26.93 px, `depth_ratio` 2.0;
  - loop_128 and batch_8: 17 planes, 4072 × 5218, avg error about 26.87 px, `depth_ratio` 2.125. This matches the first 0260 run.
  - Probably multithreading in BigStitcher's pairwise shifts or optimisation; the same was seen on `delaune` (fused sizes differed between two runs of one section).
  - Too small to change status or cost, but compare outputs between runs by these measures, never byte for byte.
- **Choosing K** (for an upstream default): larger K cuts start-up further, but a failed tile fails its whole task's `afterok` and a rerun redoes the task. Batch at K = 32–128 costs 0.06–0.16 core-h per 266 tiles, against 4.08 at K = 1. Batch time per task is 28 s + 0.11 s × K, so even K = 1,000 is under 3 min.

**Decision (Dave, 2026-12-09): JKAW216 is the benchmark dataset from now on** (WP4 thread scaling, WP5 size ladder, and later runs). The `delaune` 20-section run stays as the "upstream as it stands" baseline.

**Refocus (Dave, 2026-12-10).** Compared with gpu-benchmark, this repo had spent five days on side questions without producing its headline number. The plan from now on, in order, is to finish the deliverable:
1. **WP5:** a size ladder of whole JKAW216 sections, giving core-h per TB raw for conversion and stitching.
2. **WP4:** thread scaling. Add `--cpus N` (SLURM CPUs and Fiji threads), then sweep one section of about 1,000 tiles at N = 1–32 with 2 repeats, in one submission. **Done 2026-12-10** (see "WP4 sweep results").
3. **WP7:** the storage multiplier, mostly from existing `steps.csv` rows.
4. **WP9:** `summarise.py` → `cpu_intensity_summary.csv` and one figure, porting gpu-benchmark's `fit_scaling.py`.

**Write-up (Dave, 2026-12-11):** the results are written up in `README.md` ("Results: one whole brain, JKAW216"). **`delaune` is left out of the README,** because 7 of its 20 sections failed to stitch; its data and findings stay here. The whole-brain table in the README combines:
- conversion from sacct, so including job start-up: about 7,400 core-h at K = 1, and about 250 batched at K = 32 (from WP6's per-tile rate; the ladder's own runs suggest about 170);
- the stitch at 6 CPUs, 470 core-h (the WP5 power law);
- upstream's idle stitch, 305 × 12 core-h, about 3,700. This replaces the stitch's own cost rather than adding to it, because each idle stitch runs to the 2 h timeout;
- the 2-CPU estimate, about 320.

`docs/cpu_intensity.png` was redrawn without `delaune` on 2026-12-11:
- **Command,** run locally from copies of `ladder/prof` and `wp4/prof` merged with `collect_steps.py`:
  `summarise.py --run JKAW216=ladder/prof --run JKAW216=wp4/prof --section-sizes JKAW216=jkaw_sections.csv`.
- **Section sizes:** `jkaw_sections.csv` was recreated over Y: with a read-only `scandir`: 305 sections, 279,417 tiles, 386.3 GB.
- **Axis:** `summarise.py`'s size-panel ticks now follow the data's range, instead of being fixed at 0.3–8 GB for `delaune`.
- **Gotcha: pooling.** `summarise.py` pools runs by dataset, so WP4's second conversion of 0177 is added to the conversion rate, giving 250 rather than 226 core-h/TB. WP4's 0177 may also displace the ladder's 0177 in the storage figures, but that's unconfirmed. Together they give 4.06/3.4× rather than 4.46/3.83×.
  - The stitching, fit and thread rows are unaffected.
  - The README's conversion and storage figures are the ladder's alone (`--run JKAW216=ladder/prof`): 226 core-h/TB, 87 core-h for the brain, 4.46× / 3.83×. They match the earlier analysis.

Everything else in "Still open" below is **parked as findings**, not worked on, unless it blocks one of these: alignment and `z_spread` (a caveat on stitch results), porting the seven parent-repo changes, the `delaune` batch check, the WP8 follow-ups, "missing plane", the 112 GB of stitch reads, and acceptance criterion 1 (stitch output isn't deterministic, so byte-identical output can't be shown).

**WP5 ladder (run 2026-12-10; results below):** 11 whole sections from the back half of the brain, where tile count falls steadily. Tile counts were taken for all 305 sections over Y: (read-only): 260–1,364 tiles (median 1,008), 279,417 tiles and 386 GB in all. About 980 tiles at the front, a peak of 1,364 around 0120, down to 260 at the back.

| Section | 0260 | 0270 | 0247 | 0241 | 0232 | 0223 | 0214 | 0201 | 0177 | 0150 | 0120 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Tiles | 266 | 336 | 414 | 500 | 588 | 690 | 800 | 910 | 1,053 | 1,218 | 1,364 |
| `-n` | 261 | 271 | 248 | 242 | 233 | 224 | 215 | 202 | 178 | 151 | 121 |

- **Settings:**
  - `-r 0.98`, the real pixel size;
  - no `-u`/`-g`: upstream's stitch allocation, 128 GB and 6 CPUs;
  - batch conversion with `-k 32`, which is close to batching's cost floor while keeping each task's failure small;
  - `-x` cleanup;
  - one run, no repeats, since the WP6 stitches agree within ±6%.
- **Includes 0120/0150/0260 from `prof_jk`,** so this run also gives the pixel-size comparison.
- **Command** (repo root, after `git pull`; `positions_jk` already holds 0120/0150/0260's CSVs, and positions jobs make the rest):
  ```
  J=/nemo/stp/lm/working/barryd/hpc/fiji-latest-20261123/Fiji/fiji-java21.sh
  I=/nemo/project/proj-lm-kohlj/working/brainsaw_data/JKAW216/rawData
  bash ./submit_all_jobs.sh -i $I -t ./positions_jk -j $J -r 0.98 -k 32 -m batch -x \
    -n 261,271,248,242,233,224,215,202,178,151,121 \
    -c ./ladder/conv -s ./ladder/stitched -p ./ladder/prof
  ```
- **Expected cost:** conversion about 0.24 core-h per 266 tiles (sacct, batch K = 32), about 7 core-h for the ladder's 8,139 tiles. Stitches from about 0.25 core-h (266 tiles) to about 5 core-h (1,364 tiles), about 25 core-h in all, dominated by `optimize` on the big sections. 0120's stitch took 52 min of its 2 h limit.
- **Expected status:** probably `z_spread` for most sections, as in `prof_jk`. That's recorded as a caveat, not fixed.
- **Submitted by Dave 2026-12-10, all finished.**

**WP5 ladder results (2026-12-10, `ladder/prof`, analysed from a local copy):** 259 conversion tasks, 8 positions jobs and 11 stitches, all exit 0. Every stitch is `z_spread` (`depth_ratio` 1.8–4.0). Core-h from `wall_s` × allocated CPUs (6 for every stitch).

| Section | Tiles | Raw GB | Conv. core-h | Stitch wall | Stitch CPU | Cores used | Stitch core-h | Peak RSS | Out GB | `optimize` | Avg error |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 0260 | 266 | 0.37 | 0.16 | 117 s | 201 s | 1.7 | 0.20 | 2.6 GB | 0.89 | 31 s | 3.5 px |
| 0270 | 336 | 0.46 | 0.09 | 154 s | 295 s | 1.9 | 0.26 | 2.8 GB | 1.22 | 53 s | 2.7 px |
| 0247 | 414 | 0.57 | 0.11 | 232 s | 544 s | 2.3 | 0.39 | 3.8 GB | 1.56 | 119 s | 35.3 px |
| 0241 | 500 | 0.69 | 0.13 | 226 s | 508 s | 2.2 | 0.38 | 3.4 GB | 1.70 | 94 s | 3.5 px |
| 0232 | 588 | 0.81 | 0.17 | 355 s | 985 s | 2.8 | 0.59 | 4.4 GB | 2.36 | 219 s | 52.6 px |
| 0223 | 690 | 0.95 | 0.18 | 472 s | 1,338 s | 2.8 | 0.79 | 6.2 GB | 3.66 | 298 s | 48.7 px |
| 0214 | 800 | 1.11 | 0.19 | 686 s | 2,128 s | 3.1 | 1.14 | 8.6 GB | 4.88 | 466 s | 0.1 px |
| 0201 | 910 | 1.26 | 0.24 | 821 s | 2,668 s | 3.2 | 1.37 | 9.8 GB | 4.96 | 590 s | 12.4 px |
| 0177 | 1,053 | 1.46 | 0.24 | 991 s | 3,236 s | 3.3 | 1.65 | 11.9 GB | 5.73 | 734 s | 59.2 px |
| 0150 | 1,218 | 1.68 | 0.50 | 1,480 s | 5,453 s | 3.7 | 2.47 | 11.4 GB | 6.79 | 1,173 s | 17.6 px |
| 0120 | 1,364 | 1.89 | 0.54 | 1,955 s | 6,954 s | 3.6 | 3.26 | 13.3 GB | 7.23 | 1,596 s | 47.6 px |

- **Stitch cost grows faster than linearly with section size:**
  - a log–log slope of **1.72** for core-h against raw bytes;
  - by stage: `define_resave` 1.05, `pairwise_shifts` 0.91 and `fusion` 1.10 are linear; **`optimize` is 2.37**.
  - `optimize` is 26% of the smallest section's wall time and 82% of the largest's.
  - So no single core-h-per-TB slope describes stitching: the linear fit has R² 0.94 but a negative intercept (−0.81 core-h).
  - A power law fits well: core-h = 2.85 × 10⁻¹⁶ × bytes^1.72, R² 0.98 on the log scale, every section within 24%.
  - `optimize` also depends on alignment quality, since iterative link dropping reruns the optimisation. So this exponent is for this data and these parameters.
- **Whole JKAW216 brain** (305 sections, 386 GB): the power law summed over the real section sizes (counted over Y:) gives:
  - **stitch about 470 core-h** (488 by the linear fit; most sections are 900–1,300 tiles, where the two agree);
  - **conversion about 87 core-h** (batch K = 32, `wall_s`; sacct would add roughly 17 s × 2 CPUs per task, about 80 core-h);
  - **total about 1,440 core-h per TB raw at upstream's 6 CPUs**: about 1,210 stitch and 230 conversion.
  - Upstream as it stands would need about **7,400 core-h for conversion alone** at one tile per task (sacct rate from WP6). Its stitches, idling until the 2 h timeout as the July harvest showed, would cost about 12 core-h each, about 3,700 core-h for 305 sections. That replaces the measured 470 rather than adding to it, because each stitch runs to the timeout either way.
- **The stitch's allocation is far bigger than it needs:**
  - peak RSS was 2.6–13.3 GB against the 128 GB request;
  - it used 1.7–3.7 of its 6 CPUs.
  - This is what WP4 tests.
- **Conversion** (batch K = 32) was 17% of the ladder's core-h (2.54 of 15.0). Its fit is poor (R² 0.81), because per-task start-up dominates and varies: 0150 and 0120 cost 0.50–0.54 core-h against 0.24 for 0177.
- **Pixel size (0.98 vs 1.0 µm,** `ladder` vs `prof_jk`, one run each):

  | Section | Wall | `optimize` | Avg error | `depth_ratio` |
  |---|---|---|---|---|
  | 0260 | 144 → 117 s | 56 → 31 s | 26.9 → 3.5 px | 2.13 → 1.84 |
  | 0150 | 1,640 → 1,480 s | 1,268 → 1,173 s | 42.9 → 17.6 px | 3.25 → 3.68 |
  | 0120 | 3,127 → 1,955 s | 2,657 → 1,596 s | 61.5 → 47.6 px | 2.75 → 3.43 |

  - Avg error improved in all three, and `optimize` was faster in all three. 0120's stitch time fell by 37%.
  - The z spread didn't improve.
  - With one run each, and `optimize` depending on which links get dropped, this can't separate a pixel-size effect from run-to-run variation. Identical stitches varied ±6% in WP6, but that was on the smallest section.

**Z offsets per tile (`profiling/z_offsets.py`, 2026-12-11).** Dave questioned the README's caveat that `z_spread` means poor alignment: a tile can genuinely sit at a different depth.
- **What the script does:** it reads dataset XMLs and takes each tile's z offset as its `Stitching Transform` z translation, in planes, relative to the section median. It reports per section:
  - the spread of offsets;
  - a plane fitted against stage x/y (slopes in planes per tile step, R², residual SD);
  - offset differences between direct neighbours (not diagonal ones).
- **Run** locally over Z:, read-only, on the 11 `ladder/stitched` XMLs. With `--out`/`--tiles` it writes per-section and per-tile CSVs. Standard library only. Usage:
  ```
  python3 profiling/z_offsets.py ladder/stitched --out z.csv --tiles z_tiles.csv
  ```
- **Neighbours mostly agree:** their z offsets differ by a median 0.02–0.4 planes. The 95th percentile is 2–7 planes.
- **Pairs that differ by a large amount:**
  - ≥ half a stack (4 planes): 3.5–11% of pairs in the 7 sections of ≥ 588 tiles; 0.3–2.3% in the 4 smaller ones.
  - ≥ a whole stack: up to 4% (0201). No real match can produce that, because the two stacks would share no depth.
- **Absolute offsets:**
  - median |offset| 0.05–4.4 planes;
  - range 6–23 planes, set by a few tiles: the 5–95% range is 2.5–14 planes;
  - at most 4% of tiles sit a whole stack or more from the median.
- **Large-scale gradient:**
  - a fitted plane explains up to 70% of the variance (0150, 0214), and the tilt across a section is up to 16 planes;
  - but the direction flips between nearby sections (0201 −0.22 planes per step in y, 0214 +0.42), so a fixed instrument tilt is unlikely;
  - a global optimisation over many slightly noisy links can also produce smooth drift. Unresolved.
- **x/y, from the same tile CSV** (scratch script, not committed): neighbouring tiles were moved relative to each other by a median 9–17 px. 43–73% of pairs moved more than 10 px, and the 95th percentile was 29–258 px, against about 20 px of overlap (tile step 269.8 px).
- **So:**
  - `depth_ratio`/`z_spread` measure extent, not quality;
  - the defensible claim is that a minority of placements are implausible, in z and especially in x/y.
  - The README caveat was reworded to say this.
  - `z_spread` is unchanged in `collect_steps.py`; a neighbour-based measure would make a better flag if this is ever revisited.
  - **Not yet confirmed visually.** All of this comes from the transforms. Look at the fused stacks at the seams of the outlying tiles: which tiles are outliers is in the `--tiles` CSV. That would show whether they're really misplaced, and whether the smooth gradient is real.

**WP7 and WP9: `profiling/summarise.py` (written 2026-12-10).** Standard library only, so it runs under the nodes' `python3` as well as pixi.
- **Usage:** `python3 profiling/summarise.py --run DATASET=PROFILE_DIR [--run ...] [--section-sizes DATASET=CSV] --outdir DIR`, after `collect_steps.py` on each directory. `--section-sizes` takes a CSV with `section,raw_bytes` for a whole brain, such as the JKAW216 tile count; that table lives in the scratchpad, so recreate it with the same `os.scandir` loop if needed.
- **`cpu_intensity_summary.csv`:** one row per (dataset, task family, config), with config being the conversion mode and K, or stitch threads.
  - Columns are the plan's WP9 list, plus `raw_tb`, `cpu_efficiency`, the linear fit, `loglog_exponent`, `brain_core_h(_per_TB_raw)`, `statuses`, `source` and `notes`.
  - The plan asks for "the same schema as gpu-benchmark phase 2's `intensity_summary.csv`", but **no such file exists in gpu-benchmark** (checked 2026-12-10). So the plan's own column list is used. Ask Dave where phase 2 lives if it matters.
  - **What counts:** stitches with status `ok` or `z_spread`, and the conversion tasks of those sections. Other statuses are listed in `statuses`. Core-h are `wall_s` × allocated CPUs, so SLURM start-up isn't included.
  - **`brain_core_h_per_TB_raw`:** for stitching, the power-law fit summed over the brain's real section sizes, because its cost is superlinear. For conversion, the pooled rate × the brain's bytes.
- **`storage_by_section.csv` (WP7):**
  - raw, converted, stitched (`.h5` + XML + fused) and fused bytes;
  - peak scratch = converted + stitched;
  - `storage_multiplier` = peak ÷ raw, and after cleanup = stitched ÷ raw.
- **`scaling_fit.csv`:** a linear fit (a + b × raw bytes, as gpu-benchmark) and a power-law fit per group.
- **`cpu_intensity.png`:** core-h/TB against threads; stitch core-h against raw GB per section, with the power-law fit; and against tiles per section. Needs matplotlib, which Dave added to `pixi.toml` on 2026-12-10 (`pixi run --frozen python profiling/summarise.py ...`); without it the figure is skipped with a warning.
- **First run (2026-12-10; ladder + `delaune` baseline, local copies):**

  | Dataset | Step | Config | Core-h/TB (pooled) | Brain-weighted | CPU used/TB | Storage ×, peak / after cleanup |
  |---|---|---|---|---|---|---|
  | JKAW216 | conversion | batch K = 32 | 226 (168–424) | 226 (87 core-h) | 43 | 4.5 / 3.8 |
  | JKAW216 | stitching | 6 CPUs | 1,109 (532–1,728) | **1,211** (468 core-h) | 600 | 4.5 / 3.8 |
  | `delaune` | conversion | upstream K = 1 | 1,810 (1,106–2,693) | | 110 | 2.2 / 1.8 |
  | `delaune` | stitching | 6 CPUs | 254 (228–300) | | 79 | 2.2 / 1.8 |

  - **Per TB, JKAW216 stitching costs 4–5× `delaune`'s, but per tile `delaune` costs more.** At 525 tiles, a `delaune` section costs about 2 core-h, about 4× a JKAW216 section of that size. Neither bytes nor tiles explain stitch cost alone. The stages split it:
    - **`define_resave` and `fusion` follow bytes:** `delaune` resave 526–560 s at 7.7 GB, against JKAW216 0232's 95 s at 0.8 GB.
    - **`optimize` follows tiles (links), and superlinearly:** `delaune` 245–421 s at 525 tiles, close to JKAW216 0232's 219 s at 588 tiles.
    - JKAW216's 290² × 8 tiles are 10× smaller than `delaune`'s 854² × 10 (2 channels), so a TB holds about 10× more tiles, and `optimize` dominates.
    - **For the demand model:** a per-TB rate carries over only between datasets with similar tile size and section size. A two-term model would generalise: bytes × a resave/fusion rate, plus a function of tile count for `optimize`. It can be fitted from `stages.csv` across both datasets.
  - **JKAW216's storage multiplier is inflated by `z_spread`:** its fused stacks have 28–30 planes from 8-plane tiles, uncompressed 16-bit. For 0120, the fused output is 5.9 GB against 1.9 GB raw. With every tile at one depth, the fused output would be about a third of that (see "Z offsets per tile" for how much of the depth is plausible). `delaune` (`depth_ratio` 1.2) gives the cleaner figure of 2.2×.
  - The `delaune` sections are all the same size (525 tiles), so they give no fit.

**WP4: stitch threads and memory (written and run 2026-12-10; results below).** Inert without the new options.
- **`submit_all_jobs.sh -u N`:** the stitch gets `--cpus-per-task=N` and `STITCH_THREADS=N` in its `--export` list.
  - `profiling/fiji_java21.sh` turns `STITCH_THREADS` into `-XX:ActiveProcessorCount=N`. Java then reports N processors, so every thread pool sized from `availableProcessors()` uses N: BigStitcher's, ImageJ's default thread count, the common ForkJoinPool and the GC.
  - This holds even if SLURM allocates more CPUs to cover the memory request. 128 GB brought 6 CPUs, so `-u 1` with the default memory probably still allocates 6.
  - It replaces the plan's `run("Memory & Threads...")`, which would only set ImageJ's own count, and avoids editing `run_bigstitcher.sh`.
- **`submit_all_jobs.sh -g M`:** `--mem=M` for the stitch instead of 128G. Lowering it is the only way to get fewer than 6 CPUs allocated. The JVM heap follows, at 75% of the limit.
- **Recorded:**
  - `runinfo` gains `stitch_threads`, `slurm_cpus_per_task`, `slurm_job_cpus_per_node` and `slurm_mem_per_node_mb`. `ij_threads`, from inside Fiji, shows what Java actually used.
  - `wrap.py`'s `alloc_cpus` now prefers `SLURM_JOB_CPUS_PER_NODE`, the real allocation, over `SLURM_CPUS_PER_TASK`, the request. No earlier job set `--cpus-per-task`, so earlier rows are unaffected.
- **Tested locally (2026-12-10)** with a stub `sbatch`:
  - without `-u`/`-g`, every `sbatch` call is identical to `HEAD`'s;
  - `-u 8 -g 32G` adds `STITCH_THREADS=8`, `--cpus-per-task=8` and `--mem=32G` to the stitch only;
  - `-u 0` and `-g lots` are refused before anything is submitted;
  - `fiji_java21.sh --dry-run` adds `-XX:ActiveProcessorCount=4` only when `STITCH_THREADS=4`.
  - Confirmed on the HPC (sweep below): `ij_threads` = N, and the allocation followed N.
- **Limit:** `run_bigstitcher.sh` hard-codes `timeout 119m`, so a single-threaded stitch must finish within 2 h. That rules out the biggest sections at N = 1.
- **`ncpu` partition (Dave, 2026-12-10):**
  - 91 nodes of **256 CPUs and 2 TB** each;
  - `DefMemPerCPU=12000`, **`MaxMemPerCPU=28000`** (MB).
  - That explains the allocations seen so far: SLURM adds CPUs until memory ÷ CPUs ≤ 28,000 MB, then rounds up to an even number. So 128G gave 6 CPUs (5 needed), and conversion's 4G gave 2.
  - The even rounding is inferred, probably from whole cores with 2 hardware threads each. A SLURM "CPU" is then a hardware thread, and N = 2 is one physical core.
  - **Consequences:** N = 1 can't be allocated (`-u 1` is billed for 2 CPUs, with Java limited to 1 thread), and getting N CPUs needs `--mem` ≤ N × 28,000 MB.
- **Sweep plan (section 0177, 1,053 tiles):** close to the brain's median of 1,008 tiles. In the ladder, its 6-CPU stitch took 991 s wall and 3,236 s CPU, peaking at 11.9 GB.
  - N = 1, 2, 4, 8, 16, 32, with 2 repeats each, all at **`-g 48G`**. That's under 2 × 28,000 MB, so the allocation follows N from 2 up, and the heap stays at 36 GB for every N.
  - N = 1 should take about an hour, inside the 119-min timeout.
  - **Convert once, stitch 12 times:**
    - phase 1 converts into `wp4/conv`, without `-x`, plus the first stitch;
    - phase 2, once all 1,053 tiles exist, submits the other 11. Conversion is skipped (resume) and so is positions (the CSV is in `positions_jk`).
    - Each stitch gets its own `-s`, because a finished one would be skipped. All share `-p ./wp4/prof`; rows are told apart by job ID and `stitch_threads` in the run info.
    - **Never `-x` here:** the first finished stitch's cleanup would delete the shared converted tiles.
  - **Expected cost:** roughly 18 core-h per repeat, mostly N = 16 and 32, so about 36 core-h in all.
  - **Check afterwards:**
    - sacct `AllocCPUS` = max(2, N rounded up to even);
    - run info `ij_threads` = N;
    - CPU used ÷ wall ≤ N.
  - The 11 phase-2 stitches run at the same time and read the same converted tiles, so filesystem contention may add noise. The repeats show how much.

**WP4 sweep results (2026-12-10, section 0177, 1,053 tiles, `-g 48G`, `wp4/prof`, analysed from a local copy):** 12 stitches, all `z_spread` (as every JKAW216 stitch), all started at 15:19 together.
- **Phase 1's stitch (job 66250445, `-u 8`) never ran:** exit 126, `Permission denied` on `fiji-java21.sh`. `profiling/fiji_java21.sh` had always been committed as `100644`; it was only executable on the HPC through a hand `chmod`, and pulling WP4's change to it rewrote it without the bit. Fixed by committing it as `100755` (`6bf41d0`, from the HPC). Its row stays in `wp4/prof` as `failed`; both u=8 repeats were resubmitted in phase 2.
- **Allocation was as predicted:** `alloc_cpus` = max(2, N), `ij_threads` = N, heap 36 GB for every N.

| N (`-u`) | CPUs alloc | Wall (s) | CPU (s) | Cores used | Core-h | Peak RSS | `define_resave` | `optimize` | `fusion` | Parallel eff. |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 2 | 2,066 / 2,054 | 3,372 / 3,382 | 1.6 | 1.15 / 1.14 | 15–16 GB | 205 | 1,709 | 100 | 1.00 |
| 2 | 2 | 2,213 / 2,059 | 3,758 / 3,486 | 1.7 | 1.23 / 1.14 | 12–13 GB | 204 | 1,787 | 99 | 0.97 |
| 4 | 4 | 1,304 / 1,319 | 3,466 / 3,581 | 2.7 | 1.45 / 1.47 | 8–9 GB | 197 | 1,026 | 56 | 0.79 |
| 6 (ladder, 128 GB) | 6 | 991 | 3,236 | 3.3 | 1.65 | 11.9 GB | 177 | 734 | 53 | 0.69 |
| 8 | 8 | 964 / 952 | 3,568 / 3,596 | 3.7 | 2.14 / 2.11 | 9–10 GB | 194 | 688 | 46 | 0.54 |
| 16 | 16 | 872 / 986 | 4,550 / 5,828 | 5.2–5.9 | 3.87 / 4.38 | 9–11 GB | 192 | 662 | 46 | 0.28 |
| 32 | 32 | 1,165 / 1,177 | 13,529 / 13,915 | 11.7 | 10.35 / 10.46 | 9–10 GB | 191 | 910 | 47 | 0.11 |

(Stages are the mean of the two repeats; parallel efficiency = core-h at N = 1 ÷ core-h at N, median of the repeats, from `summarise.py`.)
- **Cheapest is the smallest allocation, 2 CPUs:** 1.14 core-h, against 1.65 at upstream's 6 CPUs (31% less) and 10.4 at 32. Turnaround roughly doubles: 34 min against 16.5.
- **`-u 1` gains nothing over `-u 2`:** SLURM allocates 2 CPUs either way, and with `ActiveProcessorCount=1` Java still used 1.6 cores (JIT and GC threads aren't all limited by it).
- **Wall time stops improving at about 8 threads** (16 min), and gets worse at 32, where CPU time quadruples: `optimize` takes longer (910 s against 662 at 16) while burning 11.7 cores. Probably thread contention in the optimiser.
- **By stage:** `define_resave` doesn't scale at all (about 195 s at every N; it's I/O); `fusion` scales to about 4 threads (100 → 56 → 46 s); `optimize` is most of the time and scales to about 8.
- **Memory:** peak RSS 8–16 GB, highest at N = 1–2. So `-g 48G` leaves plenty of room; 32 GB would probably do for this section, but the largest section (0120) peaked at 13.3 GB at 6 CPUs and hasn't been measured at 2.
- **Noise:** repeats agree within 1–3%, except N = 2 (7%) and N = 16 (13%). `define_resave` was about 10% slower than the ladder's (195 against 177 s), probably from 12 stitches reading the same tiles at once.
- **Whole JKAW216 brain at 2 CPUs:** scaling the brain-weighted 468 core-h by 1.14 / 1.65 gives about **320 core-h** (about 830 core-h/TB), assuming the saving holds across section sizes. That isn't measured: `optimize`'s share grows with size, and it scales better than the other stages, so the saving may be smaller on big sections. The largest section (0120) would take roughly 1955 s × 2.1 ≈ 70 min at 2 CPUs, inside the 119-min timeout.
- **WP4 output comparison (2026-12-12):**
  - **Data:** the 12 WP4 stitches of 0177 plus the ladder's 6-CPU stitch (128 GB, 96 GB heap), read-only over Z:. Each stitch's output directory was found from the `Output will be saved in` line in its log. Scratch script, not committed: `outcome/` figures plus `z_offsets.py` on each `wp4/st_u*_r*` dataset XML, and neighbour x/y differences.
  - **Results:**

    | | 2 CPUs (u1, u2; 4 runs) | 6 CPUs (ladder; 1 run) | 4–32 CPUs (8 runs) |
    |---|---|---|---|
    | Fused x × y | 7358–7496 × 10941–10996 | 7365 × 10902 | 7352–7389 × 10945–11034 |
    | Fused depth (planes) | 23, 26, 30, 30 | 29 | 23–26 |
    | Avg error | 53–63 px | 59 px | 57–64 px |
    | z range | 14.0–20.7 | 18.7 | 13.7–16.4 |
    | Neighbour Δz median / p95 | 0.02–0.07 / 3.7–4.4 | 0.02 / 3.8 | 0.02–0.15 / 3.7–4.4 |
    | Pairs Δz ≥ half a stack | 4–7% | 4% | 3–7% |
    | Neighbour Δxy median; pairs > 10 px | 14.0–14.5 px; 68% | 14.4 px; 68% | 14.1–14.6 px; 68–69% |
    | Neighbour Δxy p95 | 81–111 px | 136 px | 93–148 px |

  - **Conclusion:** 2 CPUs gives no output change beyond run-to-run variation. Both u2 stitches were 30 planes deep, the deepest, but the ladder's 6-CPU stitch was 29, and the two u1 stitches, also on 2 CPUs, were 23 and 26.
  - **Caveats:**
    - one section only;
    - the 6-CPU reference is a single run, with a different heap (96 GB against 36 GB) and its own conversion, though batched conversion is bit-identical;
    - there was no 6-CPU run at 48 GB.
  - The run info's `stitch_threads` came out blank in this read, so each run's thread count was taken from its directory name.
- **Now parent-repo change 7** (2-CPU stitch; Dave, 2026-12-10): request `--mem` ≤ 56 GB for the stitch instead of 128 GB. See the list at the top of "Profiling fork" for what to check before proposing it.

**Stitching parameter sweep (written 2026-12-11; run 2026-12-12; results below, visual check in "Visual checks" near the top; job IDs in "Still open").** Do upstream's stitching parameters set the stitch's cost per TB? `optimize` is 26–82% of stitch time and the only superlinear stage (about bytes^2.4). It drops bad links one at a time and re-optimises after each, and upstream filters links only by `min_r=0.2` (the shift limits are passed as 0, i.e. off). So the parameters plausibly change both the cost and the 1.72 exponent.
- **Mechanism:**
  - `profiling/stitch_variants.txt` defines named variants as changes to `Run_BigStitcher.ijm`'s run() options: `key=value`, `+flag@stage` and `-flag`.
  - `submit_all_jobs.sh -P <name>` passes the name as `STITCH_VARIANT`. A name, not the option strings, because SLURM's `--export` list is comma-separated and the strings contain spaces and brackets.
  - `stitch_setup.py` applies the variant to the original macro, then generates the timed macro from it, checking it against the variant. It records `stitch_variant` and `stitch_variant_spec` in the run info. `Run_BigStitcher.ijm` itself is never edited.
- **Never silently upstream:**
  - every change must apply exactly as written (a key must occur exactly once in the run() lines, a flag must be absent before `+` or present once before `-`), or `apply_variant` raises;
  - `submit_all_jobs.sh` runs `stitch_setup.py --check` before submitting anything, and prints the changed lines;
  - in the job, `run_bigstitcher.sh` refuses to run Fiji if the variant didn't apply, rather than falling back to the original macro under the variant's name.
- **Option strings,** read from the jars in the Fiji "Latest" install (2026-12-11):
  - the filter dialog (BigStitcher-3.0.8, `SimpleRemoveLinkPopup`): `filter_by_link_quality` with `min_r`/`max_r`; `filter_by_shift_in_each_dimension` with `max_shift_in_x/y/z`; `filter_by_total_shift_magnitude` with `max_displacement`;
  - the optimisation strategies (multiview-reconstruction-9.0.11, `GlobalOptimizationParameters`): `One-Round`, `One-Round with iterative dropping of bad links`, `Two-Round using metadata to align unconnected Tiles` (lower-case "metadata"), and upstream's `Two-Round using Metadata to align unconnected Tiles and iterative dropping of bad links`.
  - Not yet confirmed with Fiji's macro recorder; a mismatch would probably show as Fiji ignoring the option, so check each variant's stitch log.
- **Variants** (one change each from upstream):

  | Variant | Change |
  |---|---|
  | `baseline` | none (a labelled upstream run) |
  | `opt-nodrop` | Two-Round with metadata, no iterative dropping |
  | `opt-oneround` | One-Round with iterative dropping |
  | `filter-r50` | `min_r=0.5` |
  | `filter-shift` | shift limit on: ±10 in x/y (half the ~20 px overlap), ±2 in z |
  | `pairwise-full` | pairwise shifts without 2× downsampling |

  Shift limits are in BigStitcher's global units: with `-r 0.98` and z at 1.0 µm, about 1 px in x/y and 1 plane in z.
- **`summarise.py`:**
  - a variant gets its own config (`variant <name>`, plus threads if set);
  - `baseline` counts as upstream's parameters and pools with the ladder;
  - variants are left out of the upstream size fit in the figure;
  - storage prefers a stitch with upstream's parameters. Output on the existing ladder and WP4 data is byte-identical to before.
- **Tested locally (2026-12-11):**
  - every variant applies to the real `Run_BigStitcher.ijm`, changes one run() line, and passes `timed_macro`'s check;
  - 9 malformed changes are refused;
  - a job-style run records the variant in the run info;
  - stub shell tests: without `-P` the `sbatch` calls match `HEAD`; `-P` without `-p`, an unknown variant and a bad name are refused before any submission; `-P` reaches only the stitch's `--export` list; a variant that fails in the job exits 1 without calling Fiji.
- **Design:**
  - three sizes, so the exponent can be compared: 0260 (266 tiles, `-n 261`), 0223 (690, `-n 224`) and 0150 (1,218, `-n 151`);
  - `-r 0.98`, batch `-k 32`, upstream's 6 CPUs, so `baseline` lines up with the ladder;
  - convert once into `sweep/conv` and stitch each variant into its own `-s`, as in WP4;
  - **never `-x`**, because the first finished stitch's cleanup would delete the shared tiles.
  - The phase-2 stitches run together, so compare variants with `baseline` from phase 2 (same contention). Phase 1's `baseline` against phase 2's shows the noise.
- **Commands** (repo root, after `git pull`):
  ```
  J=/nemo/stp/lm/working/barryd/hpc/fiji-latest-20261123/Fiji/fiji-java21.sh
  I=/nemo/project/proj-lm-kohlj/working/brainsaw_data/JKAW216/rawData
  # Phase 1: convert the three sections once, plus a baseline stitch.
  bash ./submit_all_jobs.sh -i $I -t ./positions_jk -j $J -r 0.98 -k 32 -m batch -n 261,224,151 \
    -c ./sweep/conv -s ./sweep/st_baseline1 -p ./sweep/prof -P baseline
  # Phase 2, once phase 1's conversions have finished (conversion is then skipped):
  for v in baseline opt-nodrop opt-oneround filter-r50 filter-shift pairwise-full; do
    bash ./submit_all_jobs.sh -i $I -t ./positions_jk -j $J -r 0.98 -k 32 -m batch -n 261,224,151 \
      -c ./sweep/conv -s ./sweep/st_${v}2 -p ./sweep/prof -P $v
  done
  ```
- **Expected cost:** about 3.5 core-h per variant over the three sections, so about 28 core-h for 8 sets, plus about 1 core-h of conversion.
- **Analysis, per variant and section:**
  - cost: wall, core-h, stage times (`optimize` above all), and the exponent across the three sizes;
  - quality: avg error, `depth_ratio`, `bbox_ratio` (in `outcome.csv`), and `z_offsets.py` on each `sweep/st_*` directory: neighbour differences in z and x/y.
  - A cheaper variant only counts as a saving if its placements are no worse.
- **Results (2026-12-12; all 21 stitches exit 0; analysed read-only over Z: with scratch scripts `sweep_check.py` and `sweep_compare.py`, not committed):**
  - **Every variant's options took effect.** Checked from each dataset XML's `PairwiseResult`s and each stitch log:
    - `filter-r50`: the lowest kept r is 0.500;
    - `filter-shift`: every kept shift is ≤ 10 px in x/y and ≤ 2 planes in z;
    - `opt-nodrop`: no `Removed link` lines in its logs;
    - `pairwise-full`: different r values, and its pairwise stage takes 4–5× longer.

    The XML keeps only links that survived both the filter and the optimiser's dropping. So links after filtering = XML count + `Removed link` lines; for `baseline` that's 708 / 1,879 / 3,547.
  - **Pairwise shifts are corrections to the stage positions, and `baseline` keeps corrections of up to 284 px** in x/y, more than a tile step (270 px), against about 20 px of overlap.
  - **Noise:** `baseline` phase 1 against phase 2 differed by 3–16% in wall time. 0150's fused depth was 30 against 27 planes.
  - **Results by variant** (sections 0260 / 0223 / 0150; core-h = `wall_s` × 6 CPUs):

    | Variant | Core-h | `optimize` (s) | Fused depth (planes) | Neighbour Δxy median (px) | Neighbour Δxy p95 (px) | Neighbour Δz p95 (planes) |
    |---|---|---|---|---|---|---|
    | `baseline` (phase 2) | 0.20 / 0.80 / 2.47 | 31 / 292 / 1,160 | 15 / 22 / 27 | 8.6 / 16.9 / 13.2 | 246 / 64 / 61 | 2.3 / 5.8 / 4.0 |
    | `opt-nodrop` | 0.13 / 0.31 / 0.65 | 1 / 12 / 87 | 14 / 14 / 16 | 18.7 / 23.0 / 19.4 | 128 / 118 / 114 | 1.6 / 1.3 / 1.4 |
    | `opt-oneround` | 0.17 / 0.78 / **7.08** | 33 / 295 / 958 | 15 / 46 / **1,447** | 8.6 / 16.6 / 13.2 | 246 / 61 / 63 | 2.4 / 4.6 / 4.0 |
    | `filter-r50` | 0.13 / 0.34 / 0.91 | 11 / 41 / 254 | 19 / 19 / 24 | 13.7 / 16.8 / 13.3 | 160 / 249 / 189 | 2.4 / 2.3 / 2.7 |
    | `filter-shift` | **0.12 / 0.30 / 0.61** | 1 / 20 / 74 | 14 / 17 / 19 | **4.9 / 6.6 / 5.4** | **10 / 22 / 13** | 1.4 / 1.8 / 1.7 |
    | `pairwise-full` | 0.16 / 0.40 / 0.99 | 8 / 30 / 217 | 42 / 42 / 52 | 12.0 / 15.9 / 13.9 | 104 / 176 / 246 | 8.0 / 9.8 / 9.0 |

  - **Cost exponents across the three sizes:** three points each, so rough. Log–log slope of core-h against raw bytes:
    - `baseline` 1.64 (the ladder gave 1.72);
    - `filter-shift` 1.06, `opt-nodrop` 1.05, `pairwise-full` 1.18, `filter-r50` 1.26.

    So the superlinear growth comes from the optimiser dropping bad links one at a time: remove the bad links up front, or don't drop them, and cost grows about linearly.
  - **`opt-oneround` fails on large sections.** Without the second round, groups of tiles with no links between them aren't placed by stage metadata.
    - On 0150 the fused stack is 12,751 × 20,765 × 1,447 (`bbox_ratio` 1.83, `depth_ratio` 177), with 98.5 GB peak RSS, 3,046 s of fusion and 7.08 core-h.
    - Its log's final avg error is the lowest of all (0.05 px), so **avg error can't judge a stitch, or compare optimisation strategies**.
  - **`filter-shift` is the cheapest:** about 4× less than `baseline` on 0150 (0.61 against 2.47 core-h). On every neighbour measure it also stays closest to the stage grid.
  - **Caveat: that "quality" is partly circular.** These measures count how far tiles moved relative to the stage positions. `filter-shift` forbids moves over 10 px per link, so it scores well by construction. They show the result is consistent with the stage grid, not that it's correctly aligned.
    - What isn't circular: `baseline` keeps links of up to 284 px correction against 20 px of overlap, which can't be real matches.
    - `filter-shift` isn't confirmed better until fused images are inspected at tile seams, against `baseline`'s. StitchIt's reference stitch, which uses stage positions only, is another comparison.
  - `opt-nodrop` is nearly as cheap (0.65 core-h on 0150) and the tidiest in z (14–16 planes). But its neighbouring tiles move the most relative to each other in x/y (median 19–23 px), because it keeps every junk link.
  - `pairwise-full` makes z placement worse: 42–52 planes, and neighbour Δz p95 8–10 planes. Full z resolution lets phase correlation find spurious z shifts of up to 5 planes per link.
  - **Rough whole-brain effect,** not fitted: at `filter-shift`'s 0.36 core-h per GB (0150), JKAW216's 386 GB would stitch for about 140 core-h at 6 CPUs, against about 470 for `baseline`. It hasn't been run at 2 CPUs or on the largest sections.
- **Links kept after filtering** can be counted after the fact: the XML's `PairwiseResult` count plus the log's `Removed link` lines, as above. Nothing records it automatically.
- *(Before the run:)* the number of links kept after filtering wasn't recorded. Possibly readable from the dataset XML; worth adding to `z_offsets.py` if the sweep shows the filter matters.

**Still open:**
- **Run the stitching parameter sweep.** **Phase 1 submitted 2026-12-12.** The submission printed `baseline: 0 run() line(s) changed`, and positions were skipped for all three sections. Job IDs (conversion → stitch):
  - 0260: 66448911 → 66448912 (tasks 0–8);
  - 0223: 66448921 → 66448922 (tasks 0–21);
  - 0150: 66448945 → 66448946 (tasks 0–38).

  **Phase 1 finished (2026-12-12):** 70 conversion tasks and 3 stitches, all exit 0. The `baseline` stitches matched the ladder's runs of the same sections:

  | Section | Wall (ladder) | `optimize` (ladder) | Avg error (ladder) | Fused |
  |---|---|---|---|---|
  | 0260 | 104 s (117) | 31 s (31) | 3.5 px (3.5) | 4052 × 5216 × 15 |
  | 0223 | 454 s (472) | 292 s (298) | 48.2 px (48.7) | 6547 × 8380 × 23 |
  | 0150 | 1,447 s (1,480) | 1,133 s (1,173) | 13.3 px (17.6) | 8151 × 11436 × 30 |

  **Phase 2 submitted 2026-12-12:** 18 stitches. Every variant printed exactly its intended one-line change (`baseline` none), and conversion and positions were skipped for every section. Stitch job IDs (0260 / 0223 / 0150):

  | Variant | 0260 | 0223 | 0150 |
  |---|---|---|---|
  | `baseline` | 66451155 | 66451158 | 66451160 |
  | `opt-nodrop` | 66451161 | 66451162 | 66451165 |
  | `opt-oneround` | 66451166 | 66451167 | 66451171 |
  | `filter-r50` | 66451172 | 66451175 | 66451176 |
  | `filter-shift` | 66451177 | 66451178 | 66451182 |
  | `pairwise-full` | 66451183 | 66451184 | 66451189 |

  `pairwise-full` also sets `downsample_in_z=1`, because upstream downsamples z by 2 as well. So any slowdown in it partly comes from the extra z resolution.

  **Phase 2 finished and analysed 2026-12-12:** see "Results" under "Stitching parameter sweep". Still to do:
  - ~~inspect `filter-shift` against `baseline` visually~~ **done 2026-12-13:** `filter-shift` looked at least as good (see "Visual checks" near the top);
  - ~~decide whether to propose a parameter change upstream~~ **2026-12-13:** the README now proposes `filter-shift` as a fourth cost fix, in a new "Stitching parameters" section. It's deliberately left out of the summary table, because it hasn't been combined with the other three fixes or fitted across sizes. To make it a parent-repo change, rerun it with the 2-CPU stitch on the ladder sizes, 0120 included;
  - ~~run `collect_steps.py sweep/prof`~~ **done 2026-12-13** (70 convert ok; 20 stitches `z_spread`, 1 `oversized`). `summarise.py` over ladder + WP4 + sweep (local copies; `ladder/prof` and `wp4/prof` had never been merged on the HPC) gives log–log exponents of 1.70 for upstream (17 stitches), against `filter-shift` 1.08, `opt-nodrop` 1.03, `pairwise-full` 1.17, `filter-r50` 1.24; whole-brain at 6 CPUs, power law summed over real section sizes: upstream 466 core-h, `filter-shift` 132, `opt-nodrop` 139, `filter-r50` 179, `pairwise-full` 200. These replace the hand-calculated 1.64/1.06/140 above.

  The plan as written before the run (steps 1–3 below are done):
  1. **Confirm Fiji used each variant's options,** from its stitch log (`slurm-<jobid>.out`):
     - `opt-nodrop` should show no link-dropping rounds;
     - `filter-r50` and `filter-shift` should remove more links than `baseline`.
  2. **Compare each variant with phase 2's `baseline` on cost:** wall time, core-h, stage times (`optimize` above all) and the exponent across the three sizes. Phase 1's `baseline` against phase 2's shows the noise.
  3. **Compare them on quality:** `outcome/` (avg error, fused size, `depth_ratio`), plus `z_offsets.py` on each `sweep/st_*` directory, with neighbour x/y differences as in the WP4 comparison.

  Run `collect_steps.py sweep/prof` on a local copy first. The analysis plan and option-name caveat are in "Stitching parameter sweep" above.
- **WP6 follow-ups** (sweep done 2026-12-10; results in "WP6 sweep results" above):
  - ~~Get the true allocation from sacct~~ **Done 2026-12-10** (see "True allocation, from sacct" in the results).
    - That harvest first showed loop_128's two full tasks as `upstream`. Fixed in `harvest_sacct.py`: the profiled mark is the log's last line, and only stitch logs were searched past the first 256 KB, while a 128-tile loop task logs 263 KB. Now any log longer than that is searched in full.
    - Re-running locally from the saved `sacct_raw.txt` gives `profiled 358, upstream 0`.
  - **Batch mode is parent-repo change 6** (Dave, 2026-12-10). Before proposing it, choose the default K; see the results for the trade-offs.
  - Check whether `delaune` gains as much. Its per-tile CPU (5.8 s) matches JKAW216's start-up cost, so probably yes. One section with `-k 32` against the baseline would show it.
- **The sweep that was run** (on 0260, 266 tiles): K = 8, 32, 128 in both modes, plus a fresh K = 1 control, all submitted together so they share conditions. Each has its own `-c`/`-s`/`-p`, because resume skips converted tiles and fused sections.
    ```
    J=/nemo/stp/lm/working/barryd/hpc/fiji-latest-20261123/Fiji/fiji-java21.sh
    I=/nemo/project/proj-lm-kohlj/working/brainsaw_data/JKAW216/rawData
    bash ./submit_all_jobs.sh -i $I -t ./positions_jk -j $J -n 261 -x -c ./wp6/conv_k1 -s ./wp6/st_k1 -p ./wp6/prof_k1
    for m in loop batch; do for k in 8 32 128; do
      bash ./submit_all_jobs.sh -i $I -t ./positions_jk -j $J -n 261 -x -k $k -m $m \
        -c ./wp6/conv_${m}_$k -s ./wp6/st_${m}_$k -p ./wp6/prof_${m}_$k
    done; done
    ```
    That's 7 sections' worth of stitches (each about 0.24 core-h) as a side effect.
    - No `-r`, deliberately: this keeps the sweep comparable with `prof_jk`'s 0260 (1.0 µm), and pixel size shouldn't affect conversion cost.
    - K = 128 gives only 3 tasks (128 + 128 + 10 tiles), so its fit rests on 2 full tasks. That's enough to estimate the per-tile slope b, but not its spread.
    - **Submitted 2026-12-10**, from a checkout without `depth_ratio`, then backfilled (below).
- **`depth_ratio` backfilled for JKAW216 (done 2026-12-10):** `prof_jk` gives `stitch: 3 z_spread, 2 no_output`, and every `wp6/prof_*` gives `stitch: 1 z_spread`. To backfill other stitches, use a `for` loop over `section:jobid` pairs, not a heredoc: a pasted heredoc whose `EOF` line didn't match left the shell waiting for input.
  ```
  for sj in 0120:66201753 0150:66201827 0260:66195955; do
    s=${sj%:*}; j=${sj#*:}
    python3 profiling/stitch_check.py --profile-dir prof_jk --section JKAW216-$s \
      --output stitched_jk/JKAW216-$s-fused --exit-code 0 --job-id $j --log slurm-$j.out
  done
  python3 profiling/collect_steps.py prof_jk
  ```
  The sweep's stitch job IDs: k1 66247207, loop_8 66247310, loop_32 66247313, loop_128 66247316, batch_8 66247319, batch_32 66247419, batch_128 66247422 (`--output wp6/st_<run>/JKAW216-0260-fused`). `-x` deletes the converted tiles, not the stitched output, so a backfill works after cleanup.
- **⚠ Port the seven parent-repo changes** (header skip, `fix_scanimage_averaging`, `-t`, `-r`, array ranges and submission guard, batch conversion, 2-CPU stitch) to [brainsaw-data-processing](https://github.com/FrancisCrickInstitute/brainsaw-data-processing). See the list at the top of "Profiling fork". None has been ported yet.
- **Pixel size on JKAW216: compared (2026-12-10)** in "WP5 ladder results": avg error and `optimize` time improved in all three sections at 0.98 µm, z spread didn't. One run each, so not separable from run-to-run variation; a repeat pair would settle it if it ever matters.
- **`-n` on JKAW216: `-n N` is section N−1** (`-n 121,151,261` gave 0120, 0150, 0260). Sections are numbered 0001–0305, so the offset isn't from numbering. It's because `submit_all_jobs.sh` lists directories with `find | sort`, which sorts by locale, ignoring case, so `rawData/averageDir` comes first (`-n 1`). `stitchitPreProcessingFiles` sorts last. Neither has `.tif` tiles, so `submit_all_jobs.sh` skips both ("no .tif tiles found"), but they still take up `-n` indices.
- **Check that the ScanImage fix leaves `delaune` untouched,** on the HPC from the repo root (should print `True`):
  ```
  pixi run --frozen python -c "from pathlib import Path; import numpy as np; from bioio import BioImage; from convert_brainsaw_tiffs import fix_scanimage_averaging as f; p = Path('/nemo/project/proj-miguel-aliaga-brainsaw/data/delaune_220501_hml_old_young_female_male/rawData/delaune_220501_hml_old_young_female_male-0007/delaune_220501_hml_old_young_female_male-0007_00001.tif'); d = np.asarray(BioImage(p).data); print(d.shape, f(p, d) is d)"
  ```
- **WP3 on the HPC:**
  - **Done (2026-12-09):** the baseline was backfilled into the real `prof_brain` with the loop below, and `collect_steps.py prof_brain` gave `stitch: 13 ok, 5 no_output, 2 oversized` and `convert: 10500 ok`, identical to the local test. So acceptance criterion 2 (≥ 20 sections with honest `status`) is met. Kept for reference, for backfilling other past stitches:
    ```
    B=delaune_220501_hml_old_young_female_male
    while read s j; do
      python3 profiling/stitch_check.py --profile-dir prof_brain --section $B-$s \
        --output stitched/$B-$s-fused --exit-code 0 --job-id $j --log slurm-$j.out
    done <<'EOF'
    0007 65971645
    0020 65971731
    0033 65971826
    0046 65971915
    0059 65971925
    0072 65977062
    0085 65977148
    0098 65977238
    0111 65977241
    0124 65977323
    0137 65977405
    0150 65977566
    0163 65977569
    0176 65977729
    0189 65977733
    0202 65977896
    0215 65977990
    0228 65978622
    0241 65978631
    0254 65978634
    EOF
    ```
  - **Confirmed inside real jobs (2026-12-09, `prof_jk`):** each stitch wrote `outcome/` and found its log through `scontrol`. Still unseen: a stitch whose Fiji command exits non-zero, which should show as FAILED in sacct. None has happened yet, because Fiji exits 0 even when BigStitcher fails.
- **WP8:** the first harvest is done (Dave's jobs; see "First harvest"). Still to do:
  - Try `--all-users` (and `--log-dir` for other users' logs), to see whether anyone else runs the pipeline in production.
  - Check what the 3,520-task July arrays were (raw data location, tiles per section).
  - Check whether every upstream stitch ran into its timeout, or only these.
- **Alignment (upstream's concern, outside the fork's scope):** pixel size is ruled out (0.999 µm/px). Candidates left are background tiles (main) and the 1.5° rotation. Try the shift limit (above) on one good, one crashed and one oversized section. Look at a "good" fused image (e.g. 0020) at the tile seams to confirm by eye that it's misaligned.
- Whether the one header-less `tilePositions.csv` in the brain is the smoke-test section Dave edited (Dave to check).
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
# Plan: fork brainsaw-data-processing for CPU profiling

Brief for the coding agent. Source repo: `https://github.com/FrancisCrickInstitute/brainsaw-data-processing`.
Read its `README.md` and `CLAUDE.md` first. The companion GPU work is in
`https://github.com/djpbarry/gpu-benchmark`; reuse its conventions where stated below.

---

## 1. Purpose

A national model of compute demand for UK research imaging needs **CPU core-hours per TB of raw
data** for the main non-GPU processing steps. GPU segmentation is already measured in
gpu-benchmark. Tile stitching is the obvious CPU counterpart: a standard step for large
light-microscopy datasets, and here a production pipeline already running on the Crick HPC.

The fork measures three things for each step: compute (core-hours), memory (peak RAM) and
storage (peak disk). It **must not change the pipeline's scientific output**.

The results should be comparable with one published anchor. PetaKit5D (Ruan et al., *Nat.
Methods* 2024, doi:10.1038/s41592-024-02475-4) reports that ZarrStitcher stitched a 108 TB
dataset in 1.7 h on 480 CPU cores, 11.8× faster than BigStitcher. Record the BigStitcher
configuration from their Table S2 *(check)*, so the comparison is like for like.

## 2. The existing pipeline (verified by reading the code)

- **SLURM chain per section** (one input subdirectory = one section):
  1. `prepare_positions.sh` (`mat_to_csv.py`) makes sure `tilePositions.csv` exists.
  2. `ome_convert.sh` is an array job with **one task per tile**: `--mem=4G`, `ncpu` partition,
     calling `convert_brainsaw_tiffs.py`. It repairs OME metadata (stage position, pixel size),
     converts int16 → uint16 (+1000 offset) and writes an OME-TIFF.
  3. `run_bigstitcher.sh` runs Fiji headless on `Run_BigStitcher.ijm`: `--mem=128G`,
     `--ntasks=1`, `--time=2h`, `ncpu`, run as `timeout 119m … ; exit 0`.
  4. An optional cleanup job deletes the converted files once fused output exists.
- **`Run_BigStitcher.ijm` stages:**
  - define the multi-view dataset, re-saving as multiresolution HDF5 (subsampling {1,2,4},
    deflate);
  - pairwise shifts (phase correlation, 2× downsampled);
  - filter shifts (r ≥ 0.2);
  - two-round global optimisation;
  - fusion (avg-blending, 16-bit, compressed TIFF).
- **Demo data:** tiles are 854 × 854 × 10, int16, single channel. Each section's
  `tilePositions.csv` has 609 rows. Raw tiles are tracked with Git LFS and aren't in the
  repository archive.
- **Problems that affect profiling:**
  - The stitch job sets no `--cpus-per-task`, so it probably gets the cluster default (often 1).
    BigStitcher is multithreaded.
  - `exit 0` after `timeout` means timeouts and crashes are recorded by SLURM as COMPLETED.
  - The JVM heap and Fiji's thread count aren't tied to the SLURM allocation.
  - Each 14.6 MB tile pays SLURM scheduling plus pixi/Python start-up costs, which may outweigh
    the conversion itself.

## 3. Principles for the fork

1. **Fork, then add an opt-in profiling layer.** With profiling off, the fork must run exactly
   like upstream and produce byte-identical fused output on the same input. (The HDF5 may differ
   in timestamps only *(check)*.)
2. **Keep the diff against upstream small.** Put new code in new files (`profiling/`). Touch the
   original scripts only where a hook is unavoidable, and document every such change. Keep an
   `upstream` remote so upstream fixes can be merged.
3. **Two kinds of change, kept separate:**
   - **instrumentation**, which never changes behaviour;
   - **fixes** (exit status, CPU allocation, batching), each behind a flag and benchmarked
     against the unfixed baseline.
4. **Write outputs only to a profiling directory given on the command line,** never into input
   data.
5. **Follow gpu-benchmark's conventions:**
   - a core-hour is elapsed time × allocated cores, i.e. what the allocation costs;
   - CPU actually used (user + sys) is recorded alongside, for efficiency;
   - normalise by raw bytes, uncompressed, all channels;
   - write CSV rows as each step finishes; failures become rows with an error, never silent gaps;
   - no estimated or hard-coded results.

## 4. Work packages

### WP1. Per-step instrumentation (`profiling/wrap.sh`)
- Wrap each step's command (positions, each conversion task, the Fiji run, cleanup) with
  GNU `/usr/bin/time -v` *(check it's installed on the nodes; otherwise read `/proc` /
  `getrusage` from a small Python wrapper)*.
- Write one row per step to `PROFILE_DIR/steps.csv`. Columns:
  - identity: `section`, `step`, `slurm_job_id`, `array_task_id`, `node`;
  - allocation: `alloc_cpus` (from `SLURM_CPUS_PER_TASK` / `SLURM_JOB_CPUS_PER_NODE`),
    `req_mem_gb`;
  - time: `wall_s`, `user_s`, `sys_s`;
  - memory: `max_rss_mb`;
  - I/O: `fs_read_bytes`, `fs_write_bytes` (from `/proc/self/io` where available);
  - data: `input_bytes`, `output_bytes`;
  - outcome: `exit_code`, `timed_out`.
- Record queue wait per job (submit → start) from `sacct` after the fact (WP6).

### WP2. Stage timing inside BigStitcher (`Run_BigStitcher_profiled.ijm`)
- A copy of the macro with `getTime()` timestamps around each `run(...)` call. It prints
  machine-readable lines (`PROFILE_STAGE,<name>,<ms>`) to the log. Its parameters must be
  identical to the original.
- Parse them into `stages.csv`: `define_resave`, `pairwise_shifts`, `filter`, `optimize`,
  `fusion`.
- Optionally sample the JVM's resident memory and CPU per stage at 1 Hz from outside, with
  `ps`/`pidstat` on the Java PID *(check availability)*.

### WP3. Honest exit status (flag `--strict-exit`)
- In the profiled stitch script, propagate Fiji's exit code instead of `exit 0`.
  `timeout` returns 124.
- Set `status` to `ok` / `timeout` / `failed` / `no_output`. Decide it from the fused TIFF's
  presence and the exit code, not from SLURM state.
- Default off, so upstream behaviour is unchanged; profiling runs always set it.

### WP4. CPU allocation and thread scaling
- Add `--cpus N` and `--heap G` to the profiled stitch submission. Pass `--cpus-per-task=N`
  to SLURM. Set Fiji's thread count from the macro (`run("Memory & Threads...", "parallel=N")`
  *(check the exact command)*) and the JVM heap via the launcher (`--mem=` *(check)*) to just
  below `--mem`.
- **Thread-scaling sweep on one full section:** N = 1, 2, 4, 8, 16, 32 (up to a node), 2
  repeats each. Report:
  - wall time;
  - core-hours (wall × N);
  - parallel efficiency (T1 / (N · TN));
  - peak RSS.
- **First, report what upstream gets today:** the `AllocCPUS` of past `brainsaw-stitch` jobs,
  and whether cgroups confine Fiji to them (CPU used against allocated).

### WP5. Size ladder and per-TB fit
- Natural unit: tiles per section. Run stitching on contiguous tile subsets of one section
  (e.g. 6, 24, 96, 300, 609 tiles, chosen as spatial blocks so overlaps are realistic). Also run
  whole sections across a whole brain if time allows.
- Fit `wall_s = a + b × raw_bytes` at a fixed thread count, as in gpu-benchmark's
  `fit_scaling.py`. Report the fixed cost, the per-TB slope (core-h per TB raw), R² and the
  log–log exponent. Repeat at the most efficient thread count from WP4.
- Reuse or port `fit_scaling.py` rather than writing a new fitter.

### WP6. Conversion step: overhead and batching
- Measure per-task overhead:
  - SLURM queue wait (`Submit` → `Start`);
  - pixi start-up;
  - time inside `convert_image`.
- Add `--tiles-per-task K` (default 1, i.e. upstream behaviour) so one array task converts K
  tiles in one Python process.
- Compare K = 1, 8, 32, 128 on total core-hours, makespan (first submit to last finish) and
  scheduler load (number of tasks). Converted output must be identical.

### WP7. Storage footprint
- Record bytes on disk at each stage:
  - raw tiles;
  - converted OME-TIFFs;
  - HDF5 re-save, including its pyramid levels;
  - fused TIFFs;
  - peak concurrent total (before cleanup).
- Report the **storage multiplier** (peak ÷ raw) and the steady state after cleanup.

### WP8. Retrospective harvest (`profiling/harvest_sacct.py`)
- Pull `sacct` for historical jobs named `brainsaw-positions`, `brainsaw-conv` and
  `brainsaw-stitch`:
  - `JobID, JobName, State, Submit, Start, End, Elapsed, AllocCPUS, TotalCPU, MaxRSS, ReqMem, NodeList`.
- Join to section raw bytes, computed from the input directories still on disk.
- **Count a section as successful only if fused output exists** (see WP3).
- This gives real-world variation across many past runs at no new compute cost. It can't give
  stage breakdowns or thread scaling.

### WP9. Summary for the demand model (`profiling/summarise.py`)
- Write `cpu_intensity_summary.csv`, one row per (step, thread count, dataset), in the same
  schema as gpu-benchmark phase 2's `intensity_summary.csv`. Values:
  - `task_family`: `stitching` or `format_conversion`;
  - `data_class`: `high-end LM (serial two-photon tomography)`.
- Columns:
  - `core_h_per_TB_raw` (with low/high where a spread exists);
  - `cpu_used_h_per_TB_raw`;
  - `peak_rss_gb_per_raw_gb`;
  - `storage_multiplier`;
  - `wall_h_per_section`;
  - `parallel_efficiency`;
  - `fixed_cost_s`;
  - `n_points`, `notes`.
- One figure: core-hours per TB against thread count, and time against raw bytes, with the
  PetaKit5D anchor marked if its configuration matches.

### WP10 (optional). Direct comparison with a published stitcher
- If practical, stitch the same section with PetaKit5D's ZarrStitcher *(check its licensing and
  MATLAB Runtime requirements on the HPC)*. This compares directly with the published 11.8× gap.
- If it isn't practical, record why and stop. Don't substitute another tool without logging the
  decision.

## 5. Data

- Use real BrainSaw sections from Crick storage: at least one whole brain, or ≥ 20 sections,
  plus one section for the WP4/WP5 sweeps.
- Record:
  - tile dimensions, dtype, channels and tile overlap;
  - pixel sizes (note that `convert_brainsaw_tiffs.py` defaults both to 1.0 µm);
  - sections per brain and tiles per section.
- The repository's Git LFS demo tiles *(check that they exist on the LFS server)* are fine for
  a smoke test, not for profiling.
- Profiling outputs and converted copies go to scratch, given on the command line. Delete
  converted copies after each run unless WP7 needs them.

## 6. Acceptance criteria

1. With profiling off, the fork reproduces upstream fused output on the same input.
2. `steps.csv` and `stages.csv` exist for ≥ 20 sections, with honest `status` values.
3. The thread-scaling table covers N = 1…32 on one section, plus the historical `AllocCPUS`
   finding.
4. The size-ladder fit gives core-h per TB raw, fixed cost and R² for stitching.
5. The batching comparison for conversion covers K = 1, 8, 32, 128, with identical outputs.
6. The storage multiplier is measured.
7. `cpu_intensity_summary.csv` exists, and every row traces back to `steps.csv` / `stages.csv`
   / sacct.
8. The fork's `CLAUDE.md` documents the fork, every upstream file touched, the flags, the output
   schema, and every *(check)* item resolved.

## 7. Out of scope

- Converting core-hours into national demand (done downstream).
- Changing stitching parameters or algorithms (except optional WP10).
- Upstreaming fixes. Propose them to upstream separately once measured, e.g. setting
  `--cpus-per-task`, strict exit codes, tile batching.

## 8. Questions for the repo owner before starting

1. The cluster's default CPUs per task on `ncpu`, and whether cgroups enforce it.
2. Where the raw BrainSaw data lives, and which brains or sections may be used.
3. Fork into a personal account or a Crick-org repo, and under what name (suggested:
   `brainsaw-profiling`).

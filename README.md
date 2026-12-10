# CPU Profiling of BrainSaw Tile Stitching

[![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)](https://www.python.org/downloads/)
[![Pixi Badge](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/prefix-dev/pixi/main/assets/badge/v0.json)](https://pixi.sh)
[![BigStitcher](https://img.shields.io/badge/BigStitcher-3.x-orange.svg)](https://imagej.net/plugins/bigstitcher/)
![Commit activity](https://img.shields.io/github/commit-activity/y/djpbarry/cpu-profiling?style=plastic)
![GitHub](https://img.shields.io/github/license/djpbarry/cpu-profiling?color=green&style=plastic)

How many CPU core-hours does stitching serial two-photon tomography data take? This repo is a fork
of the Crick's [BrainSaw stitching pipeline](https://github.com/FrancisCrickInstitute/brainsaw-data-processing)
(tile conversion in Python, then [BigStitcher](https://imagej.net/plugins/bigstitcher/) in Fiji,
as a SLURM job chain). It adds an opt-in profiling layer that records the **core-hours, peak memory
and disk** of every step, and turns them into **core-hours per terabyte of raw data**. It is the
CPU counterpart of [gpu-benchmark](https://github.com/djpbarry/gpu-benchmark).

With profiling off, the pipeline runs as upstream does. The exceptions are a few bug fixes and
opt-in options that should also go upstream (listed in `CLAUDE.md`).

## Example results

> **These are results for two brains on one cluster:** the Crick's `ncpu` SLURM partition (256-CPU
> nodes), BigStitcher 3.0.8 in Fiji "Latest" under Java 21, upstream's stitching parameters.
> Costs depend on tile size, section size and image content, so measure your own (steps 3–5).
> Stitching quality is poor on both brains (see "Things to know"); the costs are real, the
> alignments are not good.

![Stitching cost against threads, section size and tiles](docs/cpu_intensity.png)

| Brain | Tiles per section | Step | Configuration | Core-h per TB raw |
|---|---|---|---|---|
| JKAW216 (305 sections, 386 GB) | 260–1,364 (290 × 290 × 8) | conversion | 32 tiles per task | 226 |
| | | stitching | 6 CPUs, 128 GB (upstream) | **1,211** (brain-weighted) |
| `delaune` (262 sections, 1.9 TB) | 525 (854 × 854 × 5, 2 channels) | conversion | 1 tile per task (upstream) | 1,810 |
| | | stitching | 6 CPUs, 128 GB (upstream) | 254 |

- **Converting a tile takes about 0.1 s; starting the task takes about 45 s.** Upstream converts one
  tile per SLURM task, so conversion is almost all start-up (SLURM, pixi, Python imports).
  Converting 128 tiles per task cut conversion's allocation about 78× (7.05 → 0.09 core-h for a
  266-tile section, from sacct), with no loss of turnaround. For a whole JKAW216 brain: about
  7,400 core-h at one tile per task, against about 90 at 128 tiles per task.
- **Stitching cost grows faster than section size.** Resaving to HDF5 and fusion grow linearly with
  bytes, but the global optimisation grows with tile count, with an exponent of about 2.4. On
  JKAW216's largest sections it is 82% of the stitch. Overall, stitch core-h grows as raw
  bytes^1.72, so the whole-brain figure sums a power-law fit over the brain's real section sizes.
- **A per-TB rate only carries over to similar tiles.** Per TB, JKAW216 stitching costs about 5×
  `delaune`'s, because its tiles are 10× smaller, so a TB holds 10× more of them. Per tile,
  `delaune` costs more, because each tile carries more bytes.
- **Upstream's stitch allocation is far bigger than it needs.** Peak memory was 2.6–24 GB against a
  128 GB request, and BigStitcher used 1.7–3.7 of its 6 CPUs. On a 1,053-tile section (left panel),
  the cheapest allocation was the smallest, 2 CPUs: 1.14 core-h against 1.65 at upstream's 6 (31%
  less), with turnaround going from 16 to 34 minutes. Wall time stopped improving at about 8
  threads, and at 32 the stitch was slower and cost 9× as much. Resaving to HDF5 didn't speed up
  at all; the global optimisation scaled to about 8 threads. Requesting 2 CPUs' worth of memory
  for the stitch is one of the changes proposed upstream.
- **Disk:** peak scratch is about 2.2× the raw data for `delaune` and 4.5× for JKAW216 (inflated by
  misalignment in z, below), 1.8× and 3.8× after the converted tiles are deleted.

## Tutorial

### 1. Install

You need an HPC with SLURM, [pixi](https://pixi.sh) and Fiji with BigStitcher.

```bash
ml git pixi
git clone https://github.com/djpbarry/cpu-profiling.git
cd cpu-profiling
pixi install
```

- **Fiji:** use the **"Latest"** download (`fiji-latest-linux64-jdk.zip`), then add the BigStitcher
  update site. The "stable" download is the Java 8 distribution, which can't run current
  BigStitcher.
- **Move `plugins/SPIM_Registration-*.jar` out of Fiji.** It registers an old `Define Multi-View
  Dataset` that takes precedence over BigStitcher's and crashes. `profiling/check_fiji.ijm` prints
  which class each BigStitcher command resolves to; all five should be `net.preibisch.*`.
- **Java 21 on old nodes:** current Fiji's launcher needs glibc ≥ 2.34. `profiling/fiji_java21.sh`
  starts Fiji under Java 21 without it. Link it into the Fiji directory and pass the link to `-j`:
  ```bash
  ln -s "$PWD/profiling/fiji_java21.sh" /path/to/Fiji/fiji-java21.sh
  ```

### 2. Run the pipeline

From the repository directory (scripts use relative paths):

```bash
./submit_all_jobs.sh -i <raw_brain_dir> -c <converted_dir> -s <stitched_dir> -j <fiji_launcher> [options]
```

For each section directory (one subdirectory of `-i` per section), this submits a positions job
(`tilePositions.mat` → CSV), a conversion array job, a stitching job and, with `-x`, a cleanup job.
It is resumable: rerunning skips stitched sections and converted tiles.

| Flag | Meaning |
|---|---|
| `-i`, `-c`, `-s`, `-j` | raw input, converted output, stitched output, Fiji launcher (required) |
| `-l TEXT` | only section directories whose name contains TEXT |
| `-n 1,3,5` | only these section directories, counted from 1 in sorted order (non-section folders such as `averageDir` count too) |
| `-f 246,247` | only these tile indices |
| `-x` | delete converted tiles once a section's fused output exists |
| `-p DIR` | **profiling:** record every step's cost in DIR (step 3) |
| `-t DIR` | write generated `tilePositions.csv` files to DIR instead of the raw data (for read-only raw data) |
| `-r 0.98` | XY pixel size in µm (default 1.0); take it from the acquisition recipe |
| `-k 32` `-m batch` | convert 32 tiles per task in one Python process (`-m loop`: one process per tile) |
| `-u 8` `-g 48G` | stitch with 8 threads and 48 GB, instead of upstream's 128 GB |

Example, for a read-only brain, profiled, with batched conversion:

```bash
./submit_all_jobs.sh -i /data/JKAW216/rawData -c ./conv -s ./stitched -t ./positions \
    -j /path/to/Fiji/fiji-java21.sh -r 0.98 -k 32 -n 151 -x -p ./prof
```

### 3. Profile a run

With `-p DIR`, each step runs under `profiling/wrap.py`, which writes one CSV row per step to
`DIR/steps/`; the stitch also records stage times, software versions and what it produced.
When the jobs have finished:

```bash
python3 profiling/collect_steps.py DIR
```

This merges them into `DIR/steps.csv`, `stages.csv`, `runinfo.csv` and `outcome.csv`, and prints
each step's status. Fiji exits 0 even when BigStitcher fails, so the status of a stitch is judged
from its output: `ok`, `no_output`, `oversized` (fused image much larger than the tile grid),
`z_spread` (much deeper than the tiles), `timeout` or `failed`.

### 4. Measure how cost scales

- **Section size:** profile whole sections across the brain's range of sizes in one submission.
  Pass `-n` a list of sections; size is in tiles per section.
- **Threads:** convert one section once, then stitch it repeatedly with `-u N` and a fixed `-g`,
  each with its own `-s` and the same `-c` (no `-x`, which would delete the shared tiles).
  SLURM may allocate more CPUs than N to cover the memory request; check `MaxMemPerCPU` with
  `scontrol show partition`.
- **Tiles per conversion task:** run the same section with `-k 1, 8, 32, 128`, each with its own
  `-c`, `-s` and `-p`.

### 5. Summarise

```bash
pixi run python profiling/summarise.py --run JKAW216=ladder/prof --run delaune=prof_brain \
    --section-sizes JKAW216=jkaw_sections.csv --outdir summary/
```

- **`cpu_intensity_summary.csv`**, one row per dataset, step and configuration:
  - `core_h_per_TB_raw` (with `_low`/`_high` across sections) and `cpu_used_h_per_TB_raw`;
  - `brain_core_h_per_TB_raw`: the fit summed over every section of a whole brain
    (`--section-sizes`, a CSV of `section,raw_bytes`);
  - `peak_rss_gb`, `storage_multiplier`, `wall_h_per_section`, `parallel_efficiency`;
  - `loglog_exponent`, the linear fit, `statuses` and `notes`.
- **`storage_by_section.csv`**: raw, converted, HDF5 and fused bytes for each section.
- **`scaling_fit.csv`**: linear and power-law fits of core-h against raw bytes.
- **`cpu_intensity.png`**: the figure above.

`profiling/harvest_sacct.py OUTDIR --start 2026-12-01` does the same accounting for past jobs from
`sacct`, including the time SLURM spends starting each job, which the profiling rows leave out.

## Things to know

- **A core-hour means wall time × allocated CPUs,** whether or not they are busy, because that is
  what an allocation costs. CPU actually used is reported beside it.
- **Upstream's stitches sat idle until their 2-hour timeout.** Fiji's `-macro` doesn't exit when the
  macro ends. In past upstream runs this cost about 12 core-h per section whatever the data.
  `fiji_java21.sh` uses `-batch` instead, so the figures here leave that out.
- **The stitching is poor on both brains, with upstream's parameters.** On `delaune`, 7 of 20
  sections failed (5 crashed in fusion, 2 produced huge, wrong images), and even the good ones have
  tiles hundreds of pixels from their stage positions. Most of each section is background, and the
  tiles overlap by only 7%. On JKAW216, every section has tiles displaced in z (`z_spread`), which
  makes fused stacks 2–4× deeper than the tiles. Costs are reported anyway; the alignment is a
  separate, upstream problem.
- **Stitching isn't deterministic.** Identical inputs gave slightly different fused sizes and
  errors. Compare runs by their measures, never byte for byte. Stitch time varied by about ±6%.
- **ScanImage frame averaging** (e.g. JKAW216) makes bioio read 8-plane stacks as 2 timepoints of 4
  planes. The converter detects and fixes this.
- **The profiling records leave out SLURM job start-up** (15–20 s per job here). Use
  `harvest_sacct.py` for the billed allocation.

## Data

- **JKAW216**: a mouse brain imaged with BakingTray/ScanImage (auto-ROI tiling), 305 sections of
  260–1,364 tiles, each 290 × 290 px × 8 planes at 0.98 µm/px, one channel. Crick storage
  (`proj-lm-kohlj`), read-only.
- **`delaune_220501_hml_old_young_female_male`**: 262 sections of 525 tiles (a full 21 × 25 grid,
  mostly background), each 854 × 854 px × 5 planes × 2 channels at 0.999 µm/px. Crick storage.
- **`input-test/`, `output-test/`**: two small sections from upstream, to check the pipeline runs.

## Files

| file | purpose |
|---|---|
| `submit_all_jobs.sh` | submits the SLURM job chain for each section |
| `prepare_positions.sh`, `mat_to_csv.py` | stage positions: `tilePositions.mat` → CSV |
| `ome_convert.sh`, `convert_brainsaw_tiffs.py` | conversion: adds OME metadata to each raw tile |
| `run_bigstitcher.sh`, `Run_BigStitcher.ijm` | stitching in Fiji/BigStitcher |
| `profiling/wrap.py` | records one step's time, CPU, memory, I/O and data sizes |
| `profiling/stitch_setup.py`, `stitch_check.py` | times BigStitcher's stages; records what a stitch produced |
| `profiling/collect_steps.py` | merges a profiling directory and assigns each step a status |
| `profiling/summarise.py` | core-h per TB, storage and fits; draws the figure |
| `profiling/harvest_sacct.py` | the same accounting for past jobs, from `sacct` |
| `profiling/fiji_java21.sh` | starts current Fiji under Java 21 on nodes with old glibc |
| `profiling/check_fiji.ijm`, `timing_selftest.ijm` | checks of a Fiji install and of stage timing |
| `brainsaw_profiling_fork_plan.md` | the plan this fork follows |
| `CLAUDE.md` | design notes, results so far, decision log |

## Licence and citation

GNU GPL v3 (see `LICENSE`). The pipeline itself is from
[FrancisCrickInstitute/brainsaw-data-processing](https://github.com/FrancisCrickInstitute/brainsaw-data-processing).
If you use this, please also cite BigStitcher: Hörl et al., *BigStitcher: reconstructing
high-resolution image datasets of cleared and expanded samples*, *Nature Methods* (2019).

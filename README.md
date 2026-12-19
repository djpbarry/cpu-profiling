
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

## Results: one whole brain, JKAW216

> **Scope.** One mouse brain (JKAW216: 305 sections, 279,417 tiles, 386 GB raw), on one cluster:
> the Crick's `ncpu` SLURM partition (256-CPU nodes, `MaxMemPerCPU` 28 GB). Fiji "Latest" with
> BigStitcher 3.0.8 under Java 21, with upstream's stitching parameters. Measured in December 2026
> on 11 whole sections spanning the brain's range of sizes, plus sweeps of threads and tiles per
> task. Costs depend on tile size, section size and image content, so treat these as one data
> point and measure your own (steps 3–5). Checked by eye, the stitched sections are usable but not
> clean: errors are visible, and some sections have tiles displaced in depth (see "Caveats").

### Summary

**Stitching JKAW216 as upstream runs it would cost about 11,000 core-hours. Three changes bring that
to about 570, roughly 20× less.** None of them should change the stitched output beyond BigStitcher's
run-to-run variation: batched conversion gives bit-identical tiles, and the stitch exiting runs the same macro.
The 2-CPU stitch's output was compared with the 6-CPU one on one section (1,053 tiles, 13 stitches at
2–32 CPUs). Fused size, average error and tile placements all fall within the spread between repeats
of the same setting.

![Whole-brain core-hours: upstream, then each fix added in turn](docs/headline.png)

A fourth change, discarding implausible tile matches before the global optimisation, cut the
stitch's cost by 1.7–4× on three sections, with no visible loss of quality (see "Stitching
parameters" below). It isn't in the chart, because it hasn't been combined with the other three
or run across the whole brain.

<details>
<summary>The same numbers as a table, with core-hours per TB</summary>

| Configuration | Conversion | Stitching | Total core-h | Core-h per TB raw |
|---|---|---|---|---|
| Upstream as run: 1 tile per conversion task; the stitch idles until its 2 h timeout | ~7,400 | ~3,700 | **~11,100** | ~29,000 |
| … stitch exits when BigStitcher finishes | ~7,400 | ~470 | ~7,900 | ~20,400 |
| … and 32 tiles per conversion task, in one Python process | ~250 | ~470 | ~720 | ~1,900 |
| … and the stitch on 2 CPUs instead of 6 | ~250 | ~320 | **~570** | **~1,500** |

</details>

- A core-hour is wall time × allocated CPUs, busy or not, because that's what an allocation
  costs. Conversion figures include SLURM's job start-up (from `sacct`). For the stitch, start-up
  is negligible.
- **Measured vs estimated:**
  - The stitch at 6 CPUs is measured: a power-law fit to 11 sections, summed over all 305 sections' real sizes.
  - The idle-stitch row is inferred from past upstream runs, in which every stitch ran to its timeout: 2 h × 6 CPUs per section.
  - The 2-CPU row scales the 6-CPU figure by the saving measured on one 1,053-tile section; it isn't measured across sizes.
  - Conversion at 32 tiles per task is about 250 core-h from the per-tile rate in the tiles-per-task sweep, and about 170 from the 11 sections' own runs. Start-up time varies between runs.

### Conversion is almost all start-up

Converting one tile takes about **0.1 s**. Upstream submits one SLURM task per tile, and each task
first spends about 15–20 s in SLURM job start-up, then about 28 s starting `pixi run python` and
importing its libraries. Same section (266 tiles) in every run below, from `sacct`:

![Conversion core-hours against tiles per task](docs/conversion.png)

<details>
<summary>The same numbers as a table</summary>

| Tiles per task | Mode | Median time per task | Core-h for the section |
|---|---|---|---|
| 1 (upstream) | – | 49 s | 7.05 |
| 8 / 32 / 128 | one process per tile (`-m loop`) | 71 / 140 / 657 s | 1.40 / 0.75 / 0.91 |
| 8 / 32 / 128 | one process per task (`-m batch`) | 48 / 48 / 56 s | 0.91 / 0.24 / **0.09** |

</details>

- **Batching cuts conversion's cost about 78×** at 128 tiles per task, with no loss of
  turnaround: every batched run finished within a minute of starting.
- **Batch time per task ≈ 28 s + 0.11 s per tile**, so even 1,000 tiles per task takes under 3 minutes.
- **Only one process per task helps much.** Packing several processes into a task (`loop`) saves SLURM's start-up but not Python's, and stops improving at about 32 tiles per task.
- **The output is identical:** batched conversion gives bit-identical tiles.

### Stitching cost grows faster than section size

Each section was stitched once at upstream's allocation (6 CPUs, 128 GB). On the left, the orange
squares are the same sections stitched with the shift filter described [below](#stitching-parameters-discard-implausible-matches-first),
which removes the superlinear growth. On the right, the time goes to the global optimisation as sections grow.

![Stitch cost against section size, and where the time goes](docs/stitching.png)

<details>
<summary>Per-section table</summary>

| Tiles | Raw GB | Wall (min) | Core-h | Peak RSS (GB) | Global optimisation's share of wall |
|---|---|---|---|---|---|
| 266 | 0.37 | 2.0 | 0.20 | 2.6 | 26% |
| 336 | 0.46 | 2.6 | 0.26 | 2.8 | 34% |
| 414 | 0.57 | 3.9 | 0.39 | 3.8 | 51% |
| 500 | 0.69 | 3.8 | 0.38 | 3.4 | 42% |
| 588 | 0.81 | 5.9 | 0.59 | 4.4 | 62% |
| 690 | 0.95 | 7.9 | 0.79 | 6.2 | 63% |
| 800 | 1.11 | 11.4 | 1.14 | 8.6 | 68% |
| 910 | 1.26 | 13.7 | 1.37 | 9.8 | 72% |
| 1,053 | 1.46 | 16.5 | 1.65 | 11.9 | 74% |
| 1,218 | 1.68 | 24.7 | 2.47 | 11.4 | 79% |
| 1,364 | 1.89 | 32.6 | 3.26 | 13.3 | 82% |

</details>

- **Stitch core-h grows as raw bytes^1.72** (R² 0.98 on log scales; every section within 24% of the fit).
- **Most stages grow linearly:** BigStitcher's resave to HDF5, its pairwise shifts and fusion all grow in proportion to the data.
- **The global optimisation grows as about the 2.4th power, and dominates large sections.** It drops bad links one at a time and re-optimises after each, so its time also depends on how good the alignment is.
- **So no single core-h per TB describes stitching.** The whole-brain figure sums the fit over every section's real size; most JKAW216 sections have 900–1,300 tiles.
- **A per-TB rate carries over only to data with similar tiles.** The optimisation's cost follows the number of tiles, not bytes, so a brain with larger tiles has fewer per TB, and stitches more cheaply per TB.

### Upstream's stitch allocation is far bigger than it needs

Peak memory was 2.6–13.3 GB against a 128 GB request, and BigStitcher kept 1.7–3.7 of its 6 CPUs
busy. One 1,053-tile section, stitched twice at each thread count, all with 48 GB (blue dots; the
orange square is upstream's 6 CPUs):

![Stitch cost and turnaround against threads](docs/threads.png)

<details>
<summary>The same numbers as a table</summary>

| Threads | CPUs allocated | Wall (min) | Core-h | CPUs busy | Peak RSS (GB) |
|---|---|---|---|---|---|
| 1 | 2 | 34 | 1.15 | 1.6 | 15–16 |
| **2** | **2** | **34** | **1.14** | 1.7 | 12–13 |
| 4 | 4 | 22 | 1.46 | 2.7 | 8–9 |
| 6 (upstream, 128 GB) | 6 | 16.5 | 1.65 | 3.3 | 11.9 |
| 8 | 8 | 16 | 2.13 | 3.7 | 9–10 |
| 16 | 16 | 15 | 4.1 | 5.2–5.9 | 9–11 |
| 32 | 32 | 19 | 10.4 | 11.7 | 9–10 |

</details>

- **The smallest allocation is the cheapest: 2 CPUs cost 31% fewer core-h than upstream's 6,** with turnaround going from 16.5 to 34 minutes. One thread gains nothing, because SLURM allocates 2 CPUs (one physical core) either way.
- **Wall time stops improving at about 8 threads.** At 32 the stitch is slower and costs 9× as much.
- **By stage:**
  - resaving to HDF5 doesn't speed up at all; it is I/O-bound;
  - fusion scales to about 4 threads;
  - the global optimisation scales to about 8.
- **How to get 2 CPUs:** on this partition SLURM allocates CPUs to cover the memory request (28 GB per CPU), so upstream's 128 GB forces 6 CPUs. Requesting ≤ 56 GB gives 2.
- **Untested:** the largest section (1,364 tiles) should take about 70 minutes at 2 CPUs, inside the 2 h limit, but this hasn't been run.

### Stitching parameters: discard implausible matches first

Upstream's macro keeps every pairwise match with a correlation of at least 0.2. Some kept matches
move a tile by up to 284 px from its stage position, though neighbouring tiles overlap by only
about 20 px, so they can't be real matches. The global optimisation then drops bad matches one at
a time and re-optimises after each. That repeated re-optimisation is what makes stitching cost grow
faster than section size.

`filter-shift` turns on a filter already in the macro's `Filter pairwise shifts` step, which upstream
passes but leaves off: discard any match that moves a tile more than 10 px in x or y (half the
overlap) or 2 planes in z. Three sections, at upstream's 6 CPUs, with each variant changing one
setting of upstream's macro (orange is the shift filter):

![Stitch core-hours of each parameter variant on three sections](docs/variants.png)

<details>
<summary>Upstream against the shift filter, in more detail</summary>

| Tiles | Upstream: wall, core-h | `filter-shift`: wall, core-h | Global optimisation (s), upstream → `filter-shift` | Fused depth (planes), upstream → `filter-shift` |
|---|---|---|---|---|
| 266 | 2.0 min, 0.20 | 1.2 min, 0.12 | 31 → 1 | 15 → 14 |
| 690 | 8.0 min, 0.80 | 3.0 min, 0.30 | 292 → 20 | 22 → 17 |
| 1,218 | 24.7 min, 2.47 | 6.1 min, 0.61 | 1,160 → 74 | 27 → 19 |

</details>

- **Cost grows about linearly with section size:** as bytes^1.08, against 1.70 for upstream (fitted to all 17 stitches at upstream's parameters). Three points only for `filter-shift`, so this is rough.
- **Checked by eye,** the filtered stitches looked at least as good as upstream's: the same on the 1,218-tile section, and better on the 690-tile one, where upstream's wasn't great.
- **Whole brain, roughly:** a power law through the three sections, summed over every section's real size, gives about 130 core-h at 6 CPUs, against about 470 for upstream. Three points extrapolated to 305 sections, and not combined with the 2-CPU stitch.
- **Other variants tried, one change each:**
  - not dropping bad matches is as cheap, but its stitch looked worse;
  - a correlation threshold of 0.5 sat in between;
  - pairwise shifts at full resolution spread tiles further in depth (42–52 planes);
  - a single round of optimisation, without placing unlinked tiles by stage position, broke the 1,218-tile section: a fused stack 1,447 planes deep, 98 GB of memory and a 714 GB file.
- **The average error that BigStitcher reports can't judge a stitch.** The broken single-round stitch reported the lowest of any run, 0.05 px.

### Disk

Peak scratch is about **4.5× the raw data**: converted tiles, BigStitcher's HDF5 copy and the
fused stacks. Deleting the converted tiles (`-x`) brings that down to 3.8×. Both include the fused stacks'
extra depth: BigStitcher placed tiles at different depths (see Caveats), so the fused stacks are
2–4× deeper than the tiles. With every tile at one depth they would be about a third of their
size. The raw data is only read.

### Caveats

- **Some tile placements are implausible.** The fused stacks have 15–30 planes from 8-plane tiles. Depth alone doesn't mean a poor stitch, because a tile can genuinely sit at a different depth from its neighbours. So `profiling/z_offsets.py` read each tile's z offset from BigStitcher's stitching transform (the shift from its stage position), relative to the section's median offset, in all 11 ladder sections:
  - **Most neighbours agree.** Neighbouring tiles' z offsets differ by a median of 0.02–0.4 planes.
  - **The extra depth comes from two sources:**
    - a smooth gradient across the section, of up to 16 planes, whose direction changes between nearby sections;
    - a minority of tiles. In the seven sections of 588 tiles or more, 3.5–11% of neighbouring pairs differ by half a stack or more, and up to 4% by a whole stack. A real match can't produce a whole-stack offset, because the two stacks would then share no depth.
  - **In x/y:** neighbouring tiles were moved a median 9–17 px relative to each other, and the worst 5% by 29–258 px, against about 20 px of overlap.

  **Checked by eye:** the two sections these measures flagged worst looked not great, and the stitches overall looked usable: errors were visible and some sections had a lot of movement in depth, but the overall structure was right. These placements come from upstream's stitching parameters. They also affect cost: the global optimisation's time depends on how many bad links it drops, so the 1.72 exponent holds only for these parameters (see "Stitching parameters").
- **Stitching isn't deterministic.** Identical inputs gave slightly different fused sizes and errors. Stitch time varied by about ±6% between identical runs, and up to 13% at high thread counts.
- **One brain, one cluster.** The per-TB rates depend on tile size, section size, tissue content and the partition's memory-per-CPU rule.

### Proposed upstream changes

Changes are proposed to [brainsaw-data-processing](https://github.com/FrancisCrickInstitute/brainsaw-data-processing), the pipeline this fork profiles.
- **Cost fixes, the three in the summary table:**
  - have the stitch exit when the macro ends (Fiji `-batch`, not `-macro`);
  - convert many tiles per task, in one Python process;
  - request ≤ 56 GB for the stitch.
- **A fourth cost fix, not in the table:** turn on the macro's shift filter (`filter-shift`, above). It's tested on three sections only.
- **Bug fixes found along the way** (listed in `CLAUDE.md`):
  - a header row in `tilePositions.csv` silently shifted every tile's position;
  - sections over about 1,000 tiles were never converted, because `sbatch` refuses the long `--array` list. Their stitches then ran with no dependency, on an empty directory;
  - ScanImage stacks saved with frame averaging were read as 2 timepoints.
- **Options:** read-only raw data (`-t`) and the real pixel size (`-r`).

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
| `-P NAME` | stitch with a named parameter variant from `profiling/stitch_variants.txt` (needs `-p`) |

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
pixi run python profiling/summarise.py --run JKAW216=ladder/prof --run JKAW216=wp4/prof \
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
- **`cpu_intensity.png`**: core-h per TB against threads, and stitch cost against section size.

The figures in this README come from `profiling/readme_figures.py`, which reads the merged
profile directories:

```bash
pixi run python profiling/readme_figures.py --ladder ladder/prof --wp4 wp4/prof --sweep sweep/prof \
    --section-sizes jkaw_sections.csv --outdir docs
```

(`--section-sizes` takes `section,raw_bytes,tiles`. The headline and conversion charts use
numbers written into the script, from `sacct` and from the estimates above.)

`profiling/harvest_sacct.py OUTDIR --start 2026-12-01` does the same accounting for past jobs from
`sacct`, including the time SLURM spends starting each job, which the profiling rows leave out.

## Things to know

- **A core-hour means wall time × allocated CPUs,** whether or not they are busy, because that is
  what an allocation costs. CPU actually used is reported beside it.
- **Upstream's stitches sat idle until their 2-hour timeout.** Fiji's `-macro` doesn't exit when the
  macro ends. In past upstream runs this cost about 12 core-h per section whatever the data.
  `fiji_java21.sh` uses `-batch` instead, so the measured figures leave that out.
- **Compare stitches by their measures, never byte for byte:** stitching isn't deterministic (see
  "Caveats").
- **ScanImage frame averaging** (e.g. JKAW216) makes bioio read 8-plane stacks as 2 timepoints of 4
  planes. The converter detects and fixes this.
- **The profiling records leave out SLURM job start-up** (15–20 s per job here). Use
  `harvest_sacct.py` for the billed allocation.

## Data

- **JKAW216**: a mouse brain imaged with BakingTray/ScanImage (auto-ROI tiling), 305 sections of
  260–1,364 tiles, each 290 × 290 px × 8 planes at 0.98 µm/px, one channel. Crick storage
  (`proj-lm-kohlj`), read-only.
- **`input-test/`, `output-test/`**: two small sections from upstream, to check the pipeline runs.

## Files

| file | purpose |
|---|---|
| `submit_all_jobs.sh` | submits the SLURM job chain for each section |
| `prepare_positions.sh`, `mat_to_csv.py` | stage positions: `tilePositions.mat` → CSV |
| `ome_convert.sh`, `convert_brainsaw_tiffs.py` | conversion: adds OME metadata to each raw tile |
| `run_bigstitcher.sh`, `Run_BigStitcher.ijm` | stitching in Fiji/BigStitcher |
| `profiling/wrap.py` | records one step's time, CPU, memory, I/O and data sizes |
| `profiling/stitch_setup.py`, `stitch_check.py` | times BigStitcher's stages and applies `-P` variants; records what a stitch produced |
| `profiling/stitch_variants.txt` | named stitching-parameter variants for `-P` |
| `profiling/z_offsets.py` | where BigStitcher placed each tile in z, from the dataset XMLs |
| `profiling/collect_steps.py` | merges a profiling directory and assigns each step a status |
| `profiling/summarise.py` | core-h per TB, storage and fits; draws a summary figure |
| `profiling/readme_figures.py` | draws this README's figures from merged profile directories |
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

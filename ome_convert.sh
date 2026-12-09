#!/bin/bash
#SBATCH --job-name=brainsaw-conv
#SBATCH --ntasks=1
#SBATCH --mem=4G
#SBATCH --partition=ncpu
# Note: --array and --export are set dynamically by the submission script

ml pixi

mkdir -p "$OUTPUT_DIR"

mapfile -t files < <(printf '%s\n' "$INPUT_DIR"/*.tif | sort)

# Fork (submit_all_jobs.sh -t): POSITIONS_CSV, if set, is where the positions job
# wrote the CSV; unset, it's read from the raw section directory as upstream.
positions="${POSITIONS_CSV:-${INPUT_DIR}/tilePositions.csv}"

# Fork (submit_all_jobs.sh -r): PIXEL_SIZE_XY, if set, is passed to the converter;
# unset, it uses its default (1.0 um) as upstream.
pixel_arg=()
[ -n "$PIXEL_SIZE_XY" ] && pixel_arg=(--pixel-size-xy "$PIXEL_SIZE_XY")

if [ -z "$TILES_PER_TASK" ]; then
    f="${files[$SLURM_ARRAY_TASK_ID]}"
    basename=$(basename "$f" .tif)
    output="$OUTPUT_DIR/${basename}.ome.tif"

    echo "Job $SLURM_ARRAY_TASK_ID processing: $f"

    # Profiling hook (fork): with PROFILE_DIR set, run the step under profiling/wrap.py,
    # which records its cost and passes its exit status through. Unset, the array is
    # empty and the step runs exactly as upstream.
    profile=()
    [ -n "$PROFILE_DIR" ] && profile=(python3 ./profiling/wrap.py --profile-dir "$PROFILE_DIR"
        --section "$(basename "$INPUT_DIR")" --step convert --input "$f" --output "$output" --)

    "${profile[@]}" pixi run --frozen python ./convert_brainsaw_tiffs.py "$f" "$output" "$positions" "${pixel_arg[@]}"
    exit
fi

# Fork (submit_all_jobs.sh -k K -m loop|batch, WP6): task N converts tiles N*K .. N*K+K-1
# (0-based, in sorted order; the last task may get fewer).
#   loop:  one `pixi run python convert_brainsaw_tiffs.py` per tile, as upstream, but
#          K of them in one SLURM task (saves scheduling and job start-up per tile);
#   batch: one `pixi run python` for all K tiles, via --tile (also saves pixi and
#          Python start-up and imports per tile).
# Every tile is attempted; the task exits 1 if any failed, so the stitch's afterok
# dependency still holds it back.
first=$((SLURM_ARRAY_TASK_ID * TILES_PER_TASK))
inputs=("${files[@]:$first:$TILES_PER_TASK}")
if [ "${#inputs[@]}" -eq 0 ]; then
    echo "Task $SLURM_ARRAY_TASK_ID: no tiles from index $first (only ${#files[@]} tiles)"
    exit 1
fi
outputs=()
for f in "${inputs[@]}"; do
    outputs+=("$OUTPUT_DIR/$(basename "$f" .tif).ome.tif")
done
echo "Job $SLURM_ARRAY_TASK_ID processing ${#inputs[@]} tiles (${CONVERT_MODE:-batch} mode): ${inputs[0]} .. ${inputs[-1]}"
for f in "${inputs[@]}"; do echo "Job $SLURM_ARRAY_TASK_ID processing: $f"; done  # as upstream, one line per tile

# Profiling hook (fork): one row for the whole task, with every tile as --input/--output.
profile=()
if [ -n "$PROFILE_DIR" ]; then
    profile=(python3 ./profiling/wrap.py --profile-dir "$PROFILE_DIR"
        --section "$(basename "$INPUT_DIR")" --step convert)
    for i in "${!inputs[@]}"; do profile+=(--input "${inputs[$i]}" --output "${outputs[$i]}"); done
    profile+=(--)
fi

if [ "${CONVERT_MODE:-batch}" = "loop" ]; then
    # The loop runs inside one `bash -c`, so the profiling wrapper times the whole task.
    # Arguments: positions CSV, number of pixel-size args, those args, then input/output pairs.
    pairs=()
    for i in "${!inputs[@]}"; do pairs+=("${inputs[$i]}" "${outputs[$i]}"); done
    "${profile[@]}" bash -c '
        positions=$1; npix=$2; shift 2
        pixel_arg=("${@:1:npix}"); shift "$npix"
        status=0
        while [ $# -gt 0 ]; do
            pixi run --frozen python ./convert_brainsaw_tiffs.py "$1" "$2" "$positions" "${pixel_arg[@]}" || status=1
            shift 2
        done
        exit $status' _ "$positions" "${#pixel_arg[@]}" "${pixel_arg[@]}" "${pairs[@]}"
else
    tile_args=()
    for i in "${!inputs[@]}"; do
        [ "$i" -eq 0 ] && continue
        tile_args+=(--tile "${inputs[$i]}" "${outputs[$i]}")
    done
    "${profile[@]}" pixi run --frozen python ./convert_brainsaw_tiffs.py "${inputs[0]}" "${outputs[0]}" "$positions" \
        "${pixel_arg[@]}" "${tile_args[@]}"
fi

#!/bin/bash
#SBATCH --job-name=brainsaw-conv
#SBATCH --ntasks=1
#SBATCH --mem=4G
#SBATCH --partition=ncpu
# Note: --array and --export are set dynamically by the submission script

ml pixi

mkdir -p "$OUTPUT_DIR"

mapfile -t files < <(printf '%s\n' "$INPUT_DIR"/*.tif | sort)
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

# Fork (submit_all_jobs.sh -r): PIXEL_SIZE_XY, if set, is passed to the converter;
# unset, it uses its default (1.0 um) as upstream.
pixel_arg=()
[ -n "$PIXEL_SIZE_XY" ] && pixel_arg=(--pixel-size-xy "$PIXEL_SIZE_XY")

# Fork (submit_all_jobs.sh -t): POSITIONS_CSV, if set, is where the positions job
# wrote the CSV; unset, it's read from the raw section directory as upstream.
"${profile[@]}" pixi run --frozen python ./convert_brainsaw_tiffs.py "$f" "$output" "${POSITIONS_CSV:-${INPUT_DIR}/tilePositions.csv}" "${pixel_arg[@]}"
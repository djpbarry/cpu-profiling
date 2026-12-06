#!/bin/bash
#SBATCH --job-name=brainsaw-positions
#SBATCH --ntasks=1
#SBATCH --mem=1G
#SBATCH --partition=ncpu
# Note: --export is set dynamically by the submission script

ml pixi

# Profiling hook (fork): with PROFILE_DIR set, run the step under profiling/wrap.py,
# which records its cost and passes its exit status through. Unset, the array is
# empty and the step runs exactly as upstream.
profile=()
[ -n "$PROFILE_DIR" ] && profile=(python3 ./profiling/wrap.py --profile-dir "$PROFILE_DIR"
    --section "$(basename "$INPUT_DIR")" --step positions
    --input "${INPUT_DIR}/tilePositions.mat" --output "${INPUT_DIR}/tilePositions.csv" --)

"${profile[@]}" pixi run --frozen python ./mat_to_csv.py "$INPUT_DIR"
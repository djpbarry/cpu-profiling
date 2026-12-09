#!/bin/bash
#SBATCH --job-name=brainsaw-positions
#SBATCH --ntasks=1
#SBATCH --mem=1G
#SBATCH --partition=ncpu
# Note: --export is set dynamically by the submission script

ml pixi

# Fork (submit_all_jobs.sh -t): with POSITIONS_CSV set, write the CSV there instead
# of into the (possibly read-only) raw section directory. Unset, the command is
# exactly upstream's.
positions_csv="${POSITIONS_CSV:-${INPUT_DIR}/tilePositions.csv}"
csv_arg=()
[ -n "$POSITIONS_CSV" ] && csv_arg=(--output "$POSITIONS_CSV")

# Profiling hook (fork): with PROFILE_DIR set, run the step under profiling/wrap.py,
# which records its cost and passes its exit status through. Unset, the array is
# empty and the step runs exactly as upstream.
profile=()
[ -n "$PROFILE_DIR" ] && profile=(python3 ./profiling/wrap.py --profile-dir "$PROFILE_DIR"
    --section "$(basename "$INPUT_DIR")" --step positions
    --input "${INPUT_DIR}/tilePositions.mat" --output "$positions_csv" --)

"${profile[@]}" pixi run --frozen python ./mat_to_csv.py "$INPUT_DIR" "${csv_arg[@]}"
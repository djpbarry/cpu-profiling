#!/bin/bash
#SBATCH --job-name=brainsaw-stitch
#SBATCH --ntasks=1
#SBATCH --time=0-02:00:00
#SBATCH --mem=128G
#SBATCH --partition=ncpu

ml Java/1.8

mkdir -p "$OUTPUT_DIR"

# Profiling hook (fork): with PROFILE_DIR set, run the step under profiling/wrap.py,
# which records its cost and exit status (124 = timeout fired). Unset, the array is
# empty and the step runs exactly as upstream. The job still ends with `exit 0` (WP3).
profile=()
[ -n "$PROFILE_DIR" ] && profile=(python3 ./profiling/wrap.py --profile-dir "$PROFILE_DIR"
    --section "$(basename "$INPUT_DIR")" --step stitch --input "$INPUT_DIR" --output "$OUTPUT_DIR" --)

"${profile[@]}" timeout 119m "$FIJI_PATH" --headless -macro ./Run_BigStitcher.ijm "$INPUT_DIR,$OUTPUT_DIR"

exit 0

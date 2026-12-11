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
# empty and the step runs exactly as upstream.
profile=()
[ -n "$PROFILE_DIR" ] && profile=(python3 ./profiling/wrap.py --profile-dir "$PROFILE_DIR"
    --section "$(basename "$INPUT_DIR")" --step stitch --input "$INPUT_DIR" --output "$OUTPUT_DIR" --)

# Profiling hook (fork, WP2): with PROFILE_DIR set, run a copy of the macro generated
# from Run_BigStitcher.ijm with stage timers added (same parameters), and record the
# Fiji/Java versions. If that fails, or PROFILE_DIR is unset, the original macro runs.
macro=./Run_BigStitcher.ijm
if [ -n "$PROFILE_DIR" ]; then
    timed=$(python3 ./profiling/stitch_setup.py --profile-dir "$PROFILE_DIR" \
        --section "$(basename "$INPUT_DIR")" --macro "$macro" --fiji "$FIJI_PATH") && macro="$timed"
    # Fork (submit_all_jobs.sh -P): a parameter variant must never fall back to the
    # original macro, which would record upstream's parameters under the variant's name.
    if [ -n "$STITCH_VARIANT" ] && [ "$macro" = ./Run_BigStitcher.ijm ]; then
        echo "Error: stitch variant '$STITCH_VARIANT' couldn't be applied; not stitching" >&2
        exit 1
    fi
fi

"${profile[@]}" timeout 119m "$FIJI_PATH" --headless -macro "$macro" "$INPUT_DIR,$OUTPUT_DIR"
rc=$?

# Profiling hook (fork, WP3): with PROFILE_DIR set, record what the stitch produced
# (fused TIFFs, their size against the tile grid, BigStitcher's final error), and
# end with the command's exit status (124 = timeout) instead of 0, so SLURM's state
# is honest too. Unset, the job ends with `exit 0` exactly as upstream.
if [ -n "$PROFILE_DIR" ]; then
    python3 ./profiling/stitch_check.py --profile-dir "$PROFILE_DIR" \
        --section "$(basename "$INPUT_DIR")" --output "$OUTPUT_DIR" --exit-code "$rc"
    exit "$rc"
fi

exit 0

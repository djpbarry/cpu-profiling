#!/bin/bash

usage() {
    echo "Usage: ./submit_all_jobs.sh -i <input_base_dir> -c <converted_base_dir> -s <stitched_base_dir> -j <fiji_path> [-l label_filter] [-f array_indices] [-n section_indices] [-x] [-p profile_dir] [-t positions_base_dir] [-r pixel_size_xy_um]"
    echo "  -i  Input base directory (required)"
    echo "  -c  Converted files base directory (required)"
    echo "  -s  Stitched output base directory (required)"
    echo "  -j  Path to FIJI executable (required)"
    echo "  -l  Only process subdirectories containing this text (optional, e.g. 'hml_old')"
    echo "  -f  File indices to process (optional, e.g. '246,247,248')"
    echo "  -n  Section indices to process (optional, e.g. '1,3,5')"
    echo "  -x  Delete converted files after successful stitching (optional)"
    echo "  -p  Profiling output directory (optional; fork only). Records each step's cost there."
    echo "  -t  Positions directory (optional; fork only). A tilePositions.csv generated from"
    echo "      tilePositions.mat goes to <dir>/<section>/ instead of the (read-only?) input."
    echo "  -r  XY pixel size in microns (optional; fork only, e.g. 0.98 from the acquisition"
    echo "      recipe's VoxelSize). Default: convert_brainsaw_tiffs.py's 1.0."
    echo "  -k  Tiles per conversion task (optional; fork only, WP6). Default: one tile per task."
    echo "  -m  With -k: 'batch' (default; one Python process for all K tiles) or 'loop'"
    echo "      (one Python process per tile, K in one task)."
    echo "  -u  Stitch threads (optional; fork only, WP4): --cpus-per-task=N, and Java/Fiji"
    echo "      limited to N processors. Default: upstream's allocation and Java's own count."
    echo "  -g  Stitch memory (optional; fork only, WP4), e.g. 32G. Default: upstream's 128G."
    echo "  -P  Stitch parameter variant (optional; fork only, needs -p): a name from"
    echo "      profiling/stitch_variants.txt. Default: Run_BigStitcher.ijm's parameters."
    exit 1
}

# Compress ascending integers (arguments) into a SLURM array spec of ranges, e.g.
# 0 1 2 3 7 9 10 -> "0-3,7,9-10". The same tasks as a plain comma list, but short:
# sbatch refuses an --array value of a few thousand characters ("parameter too
# long"), which a comma list of every tile reaches at about 1,000 tiles.
compress_indices() {
    local spec="" start="" prev=""
    for i in "$@"; do
        if [ -n "$prev" ] && [ "$i" -eq $((prev + 1)) ]; then
            prev=$i
            continue
        fi
        [ -n "$start" ] && spec+="${spec:+,}$start$([ "$prev" -ne "$start" ] && echo "-$prev")"
        start=$i
        prev=$i
    done
    [ -n "$start" ] && spec+="${spec:+,}$start$([ "$prev" -ne "$start" ] && echo "-$prev")"
    echo "$spec"
}

# Parse flags
INPUT_BASE_DIR=""
CONVERTED_BASE_DIR=""
STITCHED_BASE_DIR=""
FIJI_PATH=""
LABEL_FILTER=""
ARRAY_INDICES=""
SECTION_INDICES=""
CLEANUP=false
PROFILE_DIR=""
POSITIONS_BASE_DIR=""
PIXEL_SIZE_XY=""
TILES_PER_TASK=""
CONVERT_MODE=""
STITCH_THREADS=""
STITCH_MEM=""
STITCH_VARIANT=""

while getopts "i:c:s:j:l:f:n:xp:t:r:k:m:u:g:P:" opt; do
    case $opt in
        i) INPUT_BASE_DIR="$OPTARG" ;;
        c) CONVERTED_BASE_DIR="$OPTARG" ;;
        s) STITCHED_BASE_DIR="$OPTARG" ;;
        j) FIJI_PATH="$OPTARG" ;;
        l) LABEL_FILTER="$OPTARG" ;;
        f) ARRAY_INDICES="$OPTARG" ;;
        n) SECTION_INDICES="$OPTARG" ;;
        x) CLEANUP=true ;;
        p) PROFILE_DIR="$OPTARG" ;;
        t) POSITIONS_BASE_DIR="$OPTARG" ;;
        r) PIXEL_SIZE_XY="$OPTARG" ;;
        k) TILES_PER_TASK="$OPTARG" ;;
        m) CONVERT_MODE="$OPTARG" ;;
        u) STITCH_THREADS="$OPTARG" ;;
        g) STITCH_MEM="$OPTARG" ;;
        P) STITCH_VARIANT="$OPTARG" ;;
        *) usage ;;
    esac
done

# Fork (-u/-g, WP4): the stitch's CPUs, threads and memory. Without them, both stay
# empty and the stitch submission is exactly upstream's.
#   -u N: --cpus-per-task=N, and STITCH_THREADS=N in the job, which
#         profiling/fiji_java21.sh turns into -XX:ActiveProcessorCount=N, so Java
#         (and the thread pools BigStitcher and ImageJ size from it) sees N
#         processors even if SLURM allocates more to cover the memory request.
#   -g M: --mem=M instead of run_bigstitcher.sh's 128G.
stitch_export=""
stitch_extra=()
if [ -n "$STITCH_THREADS" ]; then
    if ! [[ "$STITCH_THREADS" =~ ^[1-9][0-9]*$ ]]; then
        echo "Error: -u must be a positive whole number of threads (got '$STITCH_THREADS')"
        exit 1
    fi
    stitch_export=",STITCH_THREADS=$STITCH_THREADS"
    stitch_extra+=(--cpus-per-task="$STITCH_THREADS")
fi
if [ -n "$STITCH_MEM" ]; then
    if ! [[ "$STITCH_MEM" =~ ^[1-9][0-9]*[KMGT]?$ ]]; then
        echo "Error: -g must be a SLURM memory size such as 32G (got '$STITCH_MEM')"
        exit 1
    fi
    stitch_extra+=(--mem="$STITCH_MEM")
fi

# Fork (-r): pass the XY pixel size to the conversion jobs. Without -r this stays
# empty, so the conversion --export list is exactly upstream's.
pixel_export=""
if [ -n "$PIXEL_SIZE_XY" ]; then
    if ! [[ "$PIXEL_SIZE_XY" =~ ^[0-9]*\.?[0-9]+$ ]]; then
        echo "Error: -r must be a positive number of microns (got '$PIXEL_SIZE_XY')"
        exit 1
    fi
    pixel_export=",PIXEL_SIZE_XY=$PIXEL_SIZE_XY"
fi

# Fork (-k/-m, WP6): K tiles per conversion task. Without -k all of this stays empty,
# and the conversion submission is exactly upstream's: one tile per array task.
batch_export=""
batch_args=()
if [ -n "$TILES_PER_TASK" ]; then
    if ! [[ "$TILES_PER_TASK" =~ ^[1-9][0-9]*$ ]]; then
        echo "Error: -k must be a positive whole number of tiles per task (got '$TILES_PER_TASK')"
        exit 1
    fi
    CONVERT_MODE="${CONVERT_MODE:-batch}"
    if [ "$CONVERT_MODE" != "batch" ] && [ "$CONVERT_MODE" != "loop" ]; then
        echo "Error: -m must be 'batch' or 'loop' (got '$CONVERT_MODE')"
        exit 1
    fi
    if [ -n "$ARRAY_INDICES" ]; then
        echo "Error: -f (tile indices) can't be combined with -k (tiles per task)"
        exit 1
    fi
    batch_export=",TILES_PER_TASK=$TILES_PER_TASK,CONVERT_MODE=$CONVERT_MODE"
    # Without --time, nemo applies a 1 h default, which K tiles in one task can
    # exceed. Generous: about 3 min per tile in loop mode (one tile took up to
    # 164 s), 1 min per tile in batch mode, plus 10 min.
    per_tile=$([ "$CONVERT_MODE" = "loop" ] && echo 3 || echo 1)
    batch_args=(--time=$((10 + TILES_PER_TASK * per_tile)))
elif [ -n "$CONVERT_MODE" ]; then
    echo "Error: -m only applies with -k"
    exit 1
fi

# Check required arguments
if [ -z "$INPUT_BASE_DIR" ] || [ -z "$CONVERTED_BASE_DIR" ] || [ -z "$STITCHED_BASE_DIR" ] || [ -z "$FIJI_PATH" ]; then
    echo "Error: -i, -c, -s and -j are required"
    usage
fi

# Fork (-P, parameter sweep): a named variant of the stitching parameters, applied by
# profiling/stitch_setup.py to the timed macro, so it needs profiling. Checked here
# against Run_BigStitcher.ijm before anything is submitted. Without -P nothing changes.
if [ -n "$STITCH_VARIANT" ]; then
    if [ -z "$PROFILE_DIR" ]; then
        echo "Error: -P (stitch variant) needs -p (profiling directory)"
        exit 1
    fi
    if ! [[ "$STITCH_VARIANT" =~ ^[A-Za-z0-9_-]+$ ]]; then
        echo "Error: -P must be a variant name from profiling/stitch_variants.txt (got '$STITCH_VARIANT')"
        exit 1
    fi
    python3 ./profiling/stitch_setup.py --check --variant "$STITCH_VARIANT" --macro ./Run_BigStitcher.ijm || exit 1
    stitch_export+=",STITCH_VARIANT=$STITCH_VARIANT"
fi

# Profiling (fork): pass PROFILE_DIR to every step job. Without -p this stays
# empty and the --export lists below are exactly upstream's.
profile_export=""
if [ -n "$PROFILE_DIR" ]; then
    PROFILE_DIR=$(realpath -m "$PROFILE_DIR")
    input_abs=$(realpath -m "$INPUT_BASE_DIR")
    if [[ "$PROFILE_DIR/" == "$input_abs/"* ]]; then
        echo "Error: profiling directory must not be inside the input directory ($input_abs)"
        exit 1
    fi
    mkdir -p "$PROFILE_DIR/steps" || exit 1
    profile_export=",PROFILE_DIR=$PROFILE_DIR"
    echo "Profiling enabled: step records will be written to $PROFILE_DIR/steps"
fi

# Build list of directories to process, optionally filtered by label
if [ -n "$SECTION_INDICES" ]; then
    dirs=()
    IFS=',' read -ra sections <<< "$SECTION_INDICES"
    for i in "${sections[@]}"; do
        dirs+=("$(find "$INPUT_BASE_DIR" -mindepth 1 -maxdepth 1 -type d | sort | sed -n "${i}p")")
    done
else
    mapfile -t dirs < <(find "$INPUT_BASE_DIR" -mindepth 1 -maxdepth 1 -type d | sort)
fi

for INPUT_DIR in "${dirs[@]}"; do

    # Skip directories that don't contain the label filter string
    if [ -n "$LABEL_FILTER" ] && [[ "$INPUT_DIR" != *"$LABEL_FILTER"* ]]; then
        echo "Skipping $INPUT_DIR - does not match label filter '$LABEL_FILTER'"
        continue
    fi

    mapfile -t input_files < <(printf '%s\n' "$INPUT_DIR"/*.tif | sort)
    num_files=${#input_files[@]}
    if [ "$num_files" -eq 0 ]; then
        echo "Skipping $INPUT_DIR - no .tif tiles found (not a section directory)"
        continue
    fi

    dirname=$(basename "$INPUT_DIR")
    CONVERTED_DIR="${CONVERTED_BASE_DIR}/${dirname}"
    STITCHED_DIR="${STITCHED_BASE_DIR}/${dirname}-fused"

    # Resume support: on a default (unfiltered) run, a section whose fused
    # output already exists is fully done - skip the whole chain for it.
    if [ -z "$ARRAY_INDICES" ] && ls "$STITCHED_DIR"/*.tif >/dev/null 2>&1; then
        echo "Skipping $INPUT_DIR - fused output already exists in $STITCHED_DIR"
        continue
    fi

    if [ -n "$ARRAY_INDICES" ]; then
        # Explicit -f always reprocesses exactly what was asked for, regardless
        # of what's already been converted.
        array_spec="$ARRAY_INDICES"
    else
        # Resume support: only (re)convert tiles that aren't already converted.
        missing_indices=()
        for ((i = 0; i < num_files; i++)); do
            base=$(basename "${input_files[$i]}" .tif)
            [ -f "${CONVERTED_DIR}/${base}.ome.tif" ] || missing_indices+=("$i")
        done
        if [ "${#missing_indices[@]}" -eq 0 ]; then
            array_spec=""
        elif [ -n "$TILES_PER_TASK" ]; then
            # Fork (-k): task N converts tiles N*K .. N*K+K-1, so submit every task
            # that holds a missing tile (its already-converted tiles are redone).
            chunks=()
            last_chunk=""
            for i in "${missing_indices[@]}"; do
                chunk=$((i / TILES_PER_TASK))
                [ "$chunk" = "$last_chunk" ] || chunks+=("$chunk")
                last_chunk=$chunk
            done
            array_spec=$(compress_indices "${chunks[@]}")
        else
            array_spec=$(compress_indices "${missing_indices[@]}")
        fi
    fi

    # Fork (-t): a CSV already in the input directory is used as is (read-only). Only
    # if there isn't one does the generated CSV go to the positions directory, passed
    # to the positions and conversion jobs as POSITIONS_CSV. Without -t, positions_export
    # stays empty and everything is exactly upstream's.
    positions_csv="${INPUT_DIR}/tilePositions.csv"
    positions_export=""
    if [ -n "$POSITIONS_BASE_DIR" ] && [ ! -f "$positions_csv" ]; then
        positions_csv="${POSITIONS_BASE_DIR}/${dirname}/tilePositions.csv"
        positions_export=",POSITIONS_CSV=$positions_csv"
    fi

    positions_job_id=""
    if [ -f "$positions_csv" ]; then
        echo "Skipping positions job for $INPUT_DIR - $positions_csv already exists"
    else
        positions_job_id=$(sbatch --export=INPUT_DIR="$INPUT_DIR""$positions_export""$profile_export" \
                                  --parsable \
                                  prepare_positions.sh)
        if [ $? -ne 0 ] || [ -z "$positions_job_id" ]; then
            echo "Error: positions job submission failed for $INPUT_DIR - skipping this section"
            continue
        fi
        echo "Submitted positions job $positions_job_id for $INPUT_DIR"
    fi

    conv_job_id=""
    if [ -z "$array_spec" ]; then
        echo "Skipping conversion for $INPUT_DIR - all tiles already converted in $CONVERTED_DIR"
    else
        conv_args=(--array="$array_spec" --export=INPUT_DIR="$INPUT_DIR",OUTPUT_DIR="$CONVERTED_DIR""$positions_export""$pixel_export""$batch_export""$profile_export" --parsable "${batch_args[@]}")
        [ -n "$positions_job_id" ] && conv_args+=(--dependency=afterok:"$positions_job_id")
        conv_job_id=$(sbatch "${conv_args[@]}" ome_convert.sh)
        # Without this check, a failed submission leaves conv_job_id empty, which reads
        # as "nothing to convert", and the stitch is submitted with no dependency.
        if [ $? -ne 0 ] || [ -z "$conv_job_id" ]; then
            echo "Error: conversion job submission failed for $INPUT_DIR - skipping this section"
            [ -n "$positions_job_id" ] && echo "  (positions job $positions_job_id was submitted and will still run)"
            continue
        fi
        echo "Submitted conversion job $conv_job_id for $INPUT_DIR (tiles: $array_spec)"
    fi

    stitch_args=(--export=INPUT_DIR="$CONVERTED_DIR",OUTPUT_DIR="$STITCHED_DIR",FIJI_PATH="$FIJI_PATH""$stitch_export""$profile_export" --parsable "${stitch_extra[@]}")
    [ -n "$conv_job_id" ] && stitch_args+=(--dependency=afterok:"$conv_job_id")
    stitch_job_id=$(sbatch "${stitch_args[@]}" run_bigstitcher.sh)
    echo "Submitted stitching job $stitch_job_id for $CONVERTED_DIR"

    if [ "$CLEANUP" = true ]; then
        cleanup_job_id=$(sbatch --dependency=afterany:$stitch_job_id \
                                --parsable \
                                --job-name=brainsaw-cleanup \
                                --ntasks=1 \
                                --mem=1G \
                                --partition=ncpu \
                                --wrap="if ls '$STITCHED_DIR'/*.tif >/dev/null 2>&1; then
                                    echo 'Fused output found in $STITCHED_DIR - removing converted files in $CONVERTED_DIR';
                                    rm -rf '$CONVERTED_DIR' && echo 'Cleanup successful' || echo 'Cleanup failed - rm exited with error';
                                else
                                    echo 'Fused output not found in $STITCHED_DIR - skipping cleanup to avoid data loss';
                                fi")
        echo "Submitted cleanup job $cleanup_job_id for $CONVERTED_DIR"
    fi

done

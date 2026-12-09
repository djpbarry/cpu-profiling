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

while getopts "i:c:s:j:l:f:n:xp:t:r:" opt; do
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
        *) usage ;;
    esac
done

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

# Check required arguments
if [ -z "$INPUT_BASE_DIR" ] || [ -z "$CONVERTED_BASE_DIR" ] || [ -z "$STITCHED_BASE_DIR" ] || [ -z "$FIJI_PATH" ]; then
    echo "Error: -i, -c, -s and -j are required"
    usage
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
        conv_args=(--array="$array_spec" --export=INPUT_DIR="$INPUT_DIR",OUTPUT_DIR="$CONVERTED_DIR""$positions_export""$pixel_export""$profile_export" --parsable)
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

    stitch_args=(--export=INPUT_DIR="$CONVERTED_DIR",OUTPUT_DIR="$STITCHED_DIR",FIJI_PATH="$FIJI_PATH""$profile_export" --parsable)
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

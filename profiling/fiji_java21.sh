#!/bin/bash
# Start a current (Jaunch-era) Fiji under Java 21 without its native launcher.
#
# Why: current Fiji's launcher (fiji-linux-x64) needs glibc >= 2.34, which the
# ncpu nodes don't have, and the old ImageJ-linux64 launcher can't start Java 9+.
# Current BigStitcher (3.x) is compiled for Java 21, so it needs one or the other.
# This script builds the same java command line that fiji-linux-x64 would, from
# Fiji's own config/jaunch/fiji.toml (Linux x64, headless).
#
# Usage: point submit_all_jobs.sh -j at this script (or a symlink to it). It
# accepts the arguments run_bigstitcher.sh passes to Fiji:
#     fiji_java21.sh --headless -macro <file> <args>
# (run as ImageJ `-batch <file> <args>`, so Fiji exits when the macro ends) and execs java, so Fiji's exit status (and profiling/wrap.py's measurements)
# apply to the JVM itself.
#
# Finding Fiji: FIJI_DIR if set, else the directory this script was invoked
# from (not following symlinks), so a symlink inside Fiji.app works:
#     ln -s "$PWD/profiling/fiji_java21.sh" /path/to/Fiji.app/fiji-java21.sh
#     ./submit_all_jobs.sh ... -j /path/to/Fiji.app/fiji-java21.sh
#
# Finding Java: FIJI_JAVA (path to a java binary) if set, else `module load
# Java/21` (replacing the Java/1.8 that run_bigstitcher.sh loads), else `java`
# on PATH. Java must be >= 21.
#
# Heap: FIJI_HEAP (e.g. 100g) if set, else -XX:MaxRAMPercentage=75. That matches
# Fiji's default of 75%, but the JVM applies it to the job's cgroup memory limit
# (the SLURM allocation), not to the node's total RAM as Jaunch would.
#
# --dry-run as the first argument prints the java command instead of running it.
# --update <command> runs Fiji's command-line updater (e.g. list-update-sites,
# list-modified, update), which the native launchers can't start here either.
set -u

dry_run=false
if [ "${1:-}" = "--dry-run" ]; then
    dry_run=true
    shift
fi

app_dir="${FIJI_DIR:-$(cd "$(dirname "$0")" && pwd)}"
if [ ! -d "$app_dir/jars" ] || [ ! -d "$app_dir/plugins" ]; then
    echo "fiji_java21.sh: $app_dir doesn't look like Fiji.app (no jars/ or plugins/)." >&2
    echo "Set FIJI_DIR, or invoke this script through a symlink inside Fiji.app." >&2
    exit 2
fi

# --- Java ---
if [ -n "${FIJI_JAVA:-}" ]; then
    java_bin="$FIJI_JAVA"
else
    if type module >/dev/null 2>&1; then
        module load Java/21 >/dev/null 2>&1 || echo "fiji_java21.sh: warning: 'module load Java/21' failed" >&2
    fi
    java_bin="$(command -v java || true)"
fi
if [ -z "$java_bin" ] || [ ! -x "$java_bin" ]; then
    echo "fiji_java21.sh: no java found; set FIJI_JAVA to a Java 21 binary." >&2
    exit 2
fi
java_spec=$("$java_bin" -XshowSettings:properties -version 2>&1 | sed -n 's/^ *java\.specification\.version = //p')
case "$java_spec" in
    1.*|"") java_major=0 ;;
    *) java_major="${java_spec%%.*}" ;;
esac
if [ "$java_major" -lt 21 ]; then
    echo "fiji_java21.sh: $java_bin is Java '${java_spec:-unknown}', need >= 21 for current BigStitcher." >&2
    exit 2
fi

# --- Classpath, in fiji.toml's order (jvm.classpath, without --plugins) ---
shopt -s nullglob
cp_entries=("$app_dir"/jars/app-launcher*.jar "$app_dir"/jars/*.jar "$app_dir"/jars/*/*.jar
            "$app_dir"/plugins/*.jar "$app_dir"/plugins/*/*.jar)
shopt -u nullglob
classpath=$(IFS=:; echo "${cp_entries[*]}")

# --- JVM options, from fiji.toml jvm.runtime-args (Linux x64, Java 9+, headless) ---
if [ -n "${FIJI_HEAP:-}" ]; then
    heap_opt="-Xmx$FIJI_HEAP"
else
    heap_opt="-XX:MaxRAMPercentage=75"
fi
jvm_opts=(
    "$heap_opt"
    -XX:+UseG1GC
    "--module-path=$app_dir/jars/linux64"
    --add-opens=java.base/java.lang=ALL-UNNAMED
    --add-opens=java.desktop/sun.awt.X11=ALL-UNNAMED
    --add-opens=java.base/java.nio=ALL-UNNAMED
    --add-opens=java.base/java.util=ALL-UNNAMED
    --add-opens=java.desktop/sun.awt=ALL-UNNAMED
    --add-opens=java.desktop/javax.swing=ALL-UNNAMED
    --add-opens=java.desktop/sun.swing=ALL-UNNAMED
    --add-opens=java.desktop/com.sun.java.swing=ALL-UNNAMED
    --add-opens=java.desktop/java.awt=ALL-UNNAMED
    --add-opens=java.base/java.lang.invoke=ALL-UNNAMED
    --add-opens=java.base/java.lang.reflect=ALL-UNNAMED
    --add-opens=java.base/java.net=ALL-UNNAMED
    --add-opens=java.base/java.time=ALL-UNNAMED
    --add-opens=java.base/java.util.concurrent.atomic=ALL-UNNAMED
    --add-opens=java.base/sun.nio.ch=ALL-UNNAMED
    --add-opens=java.base/sun.util.calendar=ALL-UNNAMED
    -Dpython.cachedir.skip=true
    "-Dplugins.dir=$app_dir"
    "-Dimagej.dir=$app_dir"
    "-Dij.dir=$app_dir"
    "-Dfiji.dir=$app_dir"
    "-Dfiji.executable=$0"
    "-Dij.executable=$0"
    "-Djava.library.path=$app_dir/lib/linux64"
    "-Djna.library.path=$app_dir/lib/linux64"
    -Dscijava.app.name=Fiji
    "-Dscijava.app.directory=$app_dir"
    -Dscijava.app.java-version-minimum=1.8
    -Dscijava.app.java-version-recommended=1.8.0_172
    -Dscijava.app.look-and-feel=com.formdev.flatlaf.FlatLightLaf
    "-Dscijava.app.config-file=$app_dir/config/jaunch/fiji.cfg"
    "-Dscijava.app.java-root=$app_dir/java/linux64"
    -Dscijava.app.java-links=https://downloads.imagej.net/java/jdk-urls.txt
    -Dscijava.app.java-platform=linux64
    -Dscijava.context.strict=false
    -Djavafx.allowjs=true
    -Dsun.java2d.uiScale=true
    -Dpython.console.encoding=UTF-8
    # from jvm.toml, --headless:
    -Djava.awt.headless=true
    -Dapple.awt.UIElement=true
)
# Threads (WP4; submit_all_jobs.sh -u N exports STITCH_THREADS=N): Java reports N
# processors, so thread pools sized from availableProcessors() (BigStitcher's,
# ImageJ's default thread count, the common ForkJoinPool, GC) use N. Unset: Java
# counts the CPUs the job's cgroup allows, as before.
if [ -n "${STITCH_THREADS:-}" ]; then
    jvm_opts+=("-XX:ActiveProcessorCount=$STITCH_THREADS")
fi

# --- Arguments ---
# Jaunch consumes --headless (headless mode comes from -Djava.awt.headless above).
# ImageJ's `-batch <file> [arg]` runs the macro and then exits the JVM. `-macro`
# runs it but leaves the JVM running, so the job would hang until `timeout`
# (seen on the HPC 2026-12-08: fusion finished, then the job sat idle). Jaunch
# would add `-batch` in front of `-macro`, but ImageJ then reads "-macro" as the
# macro's file name (seen 2026-12-06). So, as the old launcher did in headless
# mode, `-macro` is replaced by `-batch`.
app_args=()
for arg in "$@"; do
    [ "$arg" = "--headless" ] && continue
    [ "$arg" = "-macro" ] && arg="-batch"
    app_args+=("$arg")
done

if [ "${app_args[0]:-}" = "--update" ]; then
    # Fiji's command-line updater, as fiji.toml's --update mode runs it:
    # main class net.imagej.updater.CommandLine, -Dpatch.ij1=false, info logging,
    # remaining arguments passed through (e.g. list-update-sites, update).
    jvm_opts+=(-Dpatch.ij1=false -Dscijava.log.level=info)
    cmd=("$java_bin" "${jvm_opts[@]}" -cp "$classpath:." net.imagej.updater.CommandLine "${app_args[@]:1}")
else
    main_args=(net.imagej.Main "${app_args[@]}")
    cmd=("$java_bin" "${jvm_opts[@]}" -cp "$classpath" org.scijava.launcher.ClassLauncher "${main_args[@]}")
fi

if [ "$dry_run" = true ]; then
    echo "Fiji dir: $app_dir"
    echo "Java:     $java_bin (Java $java_spec)"
    echo "Classpath entries: ${#cp_entries[@]}"
    for part in "${cmd[@]}"; do
        if [ "$part" = "$classpath" ]; then echo "  <classpath>"; else printf '  %q\n' "$part"; fi
    done
    exit 0
fi

exec "${cmd[@]}"

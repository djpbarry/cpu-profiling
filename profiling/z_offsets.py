#!/usr/bin/env python3
"""Where BigStitcher put each tile in z, relative to its stage position.

Reads BigStitcher dataset XMLs. Each view's z offset is the z translation of its
"Stitching Transform", converted to planes and taken relative to the section's
median. Real offsets (a tilted block, stage travel not parallel to the cut face)
should vary smoothly across the section and stay within a few planes. Noise from
phase correlation should be scattered, and can exceed the stack's own depth,
which no real match can.

Per section it reports:
  - the spread of offsets (range, quantiles, the share beyond the stack depth);
  - a plane fitted to offset against stage x/y: slopes in planes per tile step,
    R^2, and the residual spread;
  - offset differences between direct (not diagonal) neighbours, a local measure
    that a smooth tilt keeps small.

Standard library only, so it runs under the nodes' python3.

Usage:
  python3 profiling/z_offsets.py XML_OR_DIR [...] [--out summary.csv] [--tiles tiles.csv]
A directory is searched recursively for *_dataset.xml.
"""

import argparse
import csv
import math
import os
import sys
import xml.etree.ElementTree as ET

STITCH = "Stitching Transform"


def affine(text):
    v = [float(x) for x in text.split()]
    return [v[0:4], v[4:8], v[8:12]]


def compose(m, a):
    return [[sum(m[r][k] * a[k][c] for k in range(3)) + (m[r][3] if c == 3 else 0)
             for c in range(4)] for r in range(3)]


def quantile(values, q):
    s = sorted(values)
    if not s:
        return float("nan")
    i = (len(s) - 1) * q
    lo, hi = int(math.floor(i)), int(math.ceil(i))
    return s[lo] + (s[hi] - s[lo]) * (i - lo)


def solve3(a, b):
    """Solve a 3x3 linear system by Gaussian elimination (None if singular)."""
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(3):
        p = max(range(c, 3), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-12:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(3):
            if r != c:
                f = m[r][c] / m[c][c]
                m[r] = [m[r][k] - f * m[c][k] for k in range(4)]
    return [m[i][3] / m[i][i] for i in range(3)]


def read_tiles(xml_path):
    """One record per tile (first setup of each tile, first timepoint)."""
    root = ET.parse(xml_path).getroot()
    setups = {}
    for s in root.iter("ViewSetup"):
        sid = s.find("id").text.strip()
        tile = s.findtext("attributes/tile")
        size = [float(x) for x in s.find("size").text.split()]
        setups[sid] = (tile.strip() if tile is not None else sid, size)
    timepoint = None
    tiles = {}
    for reg in root.iter("ViewRegistration"):
        sid = reg.get("setup")
        if sid not in setups:
            continue
        tp = reg.get("timepoint")
        if timepoint is None:
            timepoint = tp
        if tp != timepoint:
            continue
        tile, size = setups[sid]
        if tile in tiles:
            continue
        meta = [[1.0, 0, 0, 0], [0, 1.0, 0, 0], [0, 0, 1.0, 0]]
        shift = [0.0, 0.0, 0.0]
        for vt in reg.findall("ViewTransform"):
            a = affine(vt.find("affine").text)
            if (vt.findtext("Name") or "").strip() == STITCH:
                # Outermost and translation-only, so translations add up.
                shift = [shift[i] + a[i][3] for i in range(3)]
            else:
                meta = compose(meta, a)
        # World units per plane in z (calibration and any z scaling).
        z_per_plane = meta[2][2] or 1.0
        tiles[tile] = {
            "tile": tile,
            "stage_x": meta[0][3],
            "stage_y": meta[1][3],
            "dx": shift[0],
            "dy": shift[1],
            "dz_planes": shift[2] / z_per_plane,
            "depth": size[2],
        }
    return list(tiles.values())


def analyse(xml_path, tiles):
    n = len(tiles)
    depth = tiles[0]["depth"]
    med = quantile([t["dz_planes"] for t in tiles], 0.5)
    for t in tiles:
        t["z_rel"] = t["dz_planes"] - med
    z = [t["z_rel"] for t in tiles]

    # Tile step: the most common nearest-neighbour distance (use the median).
    nn = []
    for i, a in enumerate(tiles):
        best = min((math.hypot(a["stage_x"] - b["stage_x"], a["stage_y"] - b["stage_y"])
                    for j, b in enumerate(tiles) if j != i), default=float("nan"))
        nn.append(best)
    step = quantile([d for d in nn if d > 0], 0.5)

    # Plane fit: z_rel = c0 + cx * x + cy * y, with x and y in tile steps.
    xs = [(t["stage_x"] - tiles[0]["stage_x"]) / step for t in tiles]
    ys = [(t["stage_y"] - tiles[0]["stage_y"]) / step for t in tiles]
    rows = [[1.0, x, y] for x, y in zip(xs, ys)]
    ata = [[sum(r[i] * r[j] for r in rows) for j in range(3)] for i in range(3)]
    atb = [sum(r[i] * zz for r, zz in zip(rows, z)) for i in range(3)]
    coef = solve3(ata, atb) if n >= 3 else None
    if coef:
        fit = [coef[0] + coef[1] * x + coef[2] * y for x, y in zip(xs, ys)]
        resid = [zz - f for zz, f in zip(z, fit)]
        mean = sum(z) / n
        ss_tot = sum((zz - mean) ** 2 for zz in z)
        ss_res = sum(r * r for r in resid)
        r2 = 1 - ss_res / ss_tot if ss_tot > 0 else float("nan")
        resid_sd = math.sqrt(ss_res / max(n - 3, 1))
        for t, f in zip(tiles, fit):
            t["z_fit"] = f
    else:
        r2 = resid_sd = float("nan")
        coef = [float("nan")] * 3

    # Direct neighbours: about one step apart, along one axis.
    diffs = []
    for i in range(n):
        for j in range(i + 1, n):
            ddx = abs(tiles[i]["stage_x"] - tiles[j]["stage_x"])
            ddy = abs(tiles[i]["stage_y"] - tiles[j]["stage_y"])
            if max(ddx, ddy) < 1.5 * step and min(ddx, ddy) < 0.25 * step:
                diffs.append(abs(tiles[i]["z_rel"] - tiles[j]["z_rel"]))

    absz = [abs(v) for v in z]
    return {
        "xml": xml_path,
        "section": os.path.basename(xml_path).replace("_dataset.xml", ""),
        "tiles": n,
        "tile_planes": int(depth),
        "z_min": min(z),
        "z_max": max(z),
        "z_range": max(z) - min(z),
        "z_p05": quantile(z, 0.05),
        "z_p95": quantile(z, 0.95),
        "abs_z_median": quantile(absz, 0.5),
        "frac_abs_z_ge_depth": sum(v >= depth for v in absz) / n,
        "fit_slope_x": coef[1],
        "fit_slope_y": coef[2],
        "fit_tilt_range": (max(t.get("z_fit", 0) for t in tiles)
                           - min(t.get("z_fit", 0) for t in tiles)),
        "fit_r2": r2,
        "fit_resid_sd": resid_sd,
        "neighbour_pairs": len(diffs),
        "nb_dz_median": quantile(diffs, 0.5),
        "nb_dz_p95": quantile(diffs, 0.95),
        "frac_nb_dz_ge_half_depth": (sum(d >= depth / 2 for d in diffs) / len(diffs)
                                     if diffs else float("nan")),
        "frac_nb_dz_ge_depth": (sum(d >= depth for d in diffs) / len(diffs)
                                if diffs else float("nan")),
        "abs_xy_shift_median": quantile(
            [math.hypot(t["dx"] - quantile([u["dx"] for u in tiles], 0.5),
                        t["dy"] - quantile([u["dy"] for u in tiles], 0.5)) for t in tiles], 0.5),
    }


def find_xmls(paths):
    for p in paths:
        if os.path.isdir(p):
            for d, _, files in os.walk(p):
                for f in sorted(files):
                    if f.endswith("_dataset.xml"):
                        yield os.path.join(d, f)
        else:
            yield p


def fmt(v):
    return "{:.3f}".format(v) if isinstance(v, float) else v


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="+", help="dataset XMLs, or directories to search")
    ap.add_argument("--out", help="write the per-section summary here (CSV)")
    ap.add_argument("--tiles", help="write per-tile offsets here (CSV)")
    args = ap.parse_args(argv)

    summaries, tile_rows = [], []
    for xml in find_xmls(args.paths):
        try:
            tiles = read_tiles(xml)
            if len(tiles) < 2:
                raise ValueError("fewer than 2 tiles")
            s = analyse(xml, tiles)
        except Exception as e:  # keep going over the other sections
            print("{}: {}".format(xml, e), file=sys.stderr)
            continue
        summaries.append(s)
        for t in tiles:
            tile_rows.append(dict(section=s["section"], **t))

    if not summaries:
        print("no dataset XMLs analysed", file=sys.stderr)
        return 1
    cols = list(summaries[0])
    show = ["section", "tiles", "tile_planes", "z_range", "frac_abs_z_ge_depth",
            "fit_tilt_range", "fit_r2", "fit_resid_sd", "nb_dz_median", "nb_dz_p95",
            "frac_nb_dz_ge_half_depth"]
    w = csv.writer(sys.stdout)
    w.writerow(show)
    for s in summaries:
        w.writerow([fmt(s[c]) for c in show])
    if args.out:
        with open(args.out, "w", newline="") as f:
            cw = csv.DictWriter(f, fieldnames=cols)
            cw.writeheader()
            cw.writerows({k: fmt(v) for k, v in s.items()} for s in summaries)
    if args.tiles:
        tcols = ["section", "tile", "stage_x", "stage_y", "dx", "dy", "dz_planes",
                 "z_rel", "z_fit", "depth"]
        with open(args.tiles, "w", newline="") as f:
            cw = csv.DictWriter(f, fieldnames=tcols, extrasaction="ignore")
            cw.writeheader()
            cw.writerows({k: fmt(r.get(k, "")) for k in tcols} for r in tile_rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())

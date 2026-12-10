import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd
import tifffile
from bioio import BioImage
from bioio.writers import OmeTiffWriter
from ome_types import OME
from ome_types.model import Image, Pixels, Plane, Channel, TiffData
from ome_types.model.simple_types import UnitsLength, PixelType


def parse_filename(path: Path):
    """Extract tile index and z index from filename."""
    match = re.search(r'-(\d{4})_(\d{5})\.tif$', path.name)
    if not match:
        raise ValueError(f"Could not parse filename: {path.name}")
    z_index = int(match.group(1))
    tile_index = int(match.group(2))
    return tile_index, z_index


def _is_numeric_row(line: str) -> bool:
    try:
        [float(field.strip().strip('"')) for field in line.split(',')]
        return True
    except ValueError:
        return False


def load_positions(csv_path: Path) -> pd.DataFrame:
    """Read tilePositions.csv, with or without a header row.

    mat_to_csv.py writes no header, but some BrainSaw exports start with one
    (positionArray_1,...). Either way, columns are used by position and row N is
    tile N+1, so a header row is skipped and the rest is read exactly as a
    header-less file. The header is never used for column names: if it has
    fewer names than the data has columns, pandas would turn the extra leading
    columns into the index and shift every column.
    """
    with open(csv_path) as handle:
        first_line = handle.readline()
    skip = 0 if _is_numeric_row(first_line) else 1
    return pd.read_csv(csv_path, header=None, skiprows=skip)


def fix_scanimage_averaging(path: Path, data: np.ndarray) -> np.ndarray:
    """Undo a misreading of ScanImage stacks whose frames were averaged when saved.

    When ScanImage takes several frames per slice (framesPerSlice) and averages
    them before saving (logAverageFactor), each saved page is one slice. tifffile's
    ScanImage parser (used by bioio) ignores the averaging, so an 8-slice stack
    with framesPerSlice = logAverageFactor = 2 reads as T=2, Z=4 instead of T=1,
    Z=8 (seen in JKAW216). In that case the stack is rebuilt from the pages in
    ScanImage's order (volume, slice, channel). Any other file is returned
    unchanged, so stacks that read correctly (e.g. delaune) are not touched.
    """
    with tifffile.TiffFile(path) as tif:
        frame_data = (tif.scanimage_metadata or {}).get("FrameData", {})
        frames = frame_data.get("SI.hStackManager.framesPerSlice")
        averaging = frame_data.get("SI.hScan2D.logAverageFactor")
        slices = frame_data.get("SI.hStackManager.actualNumSlices")
        volumes = frame_data.get("SI.hStackManager.actualNumVolumes") or 1
        saved = frame_data.get("SI.hChannels.channelSave")
        if not (frames and averaging and slices) or averaging <= 1 or frames % averaging:
            return data
        if frames // averaging != 1:
            return data  # several frames kept per slice: a layout this fix doesn't handle
        channels = len(saved) if isinstance(saved, (list, tuple)) else 1
        expected = (volumes, channels, slices)
        if data.shape[:3] == expected:
            return data  # already read correctly
        if data.size != volumes * channels * slices * data.shape[3] * data.shape[4]:
            return data  # not the known misreading
        pages = tif.asarray(key=range(len(tif.pages)))
    if pages.shape[0] != volumes * slices * channels:
        return data
    stack = pages.reshape(volumes, slices, channels, *pages.shape[1:]).transpose(0, 2, 1, 3, 4)
    print(f"ScanImage stack re-read as T={volumes}, C={channels}, Z={slices} "
          f"(framesPerSlice={frames} averaged by {averaging}); bioio read {data.shape[:3]}")
    return np.ascontiguousarray(stack)


def get_stage_position(positions: pd.DataFrame, tile_index: int, z_index: int,
                       num_z_slices: int, pixel_size_z: float):
    row = positions.iloc[tile_index - 1]
    mm_to_um = 1000
    return (
        float(row.iloc[2]) * mm_to_um,
        float(-1 * row.iloc[3]) * mm_to_um,
        float(z_index * num_z_slices * pixel_size_z),
    )


def build_ome_metadata(data: np.ndarray, stage_x: float, stage_y: float, stage_z: float,
                       pixel_size_xy: float, pixel_size_z: float) -> OME:
    t, c, z, y, x = data.shape

    channels = [
        Channel(id=f"Channel:0:{ci}", samples_per_pixel=1)
        for ci in range(c)
    ]

    planes = []
    tiff_data = []
    ifd = 0
    for ti in range(t):
        for ci in range(c):
            for zi in range(z):
                planes.append(Plane(
                    the_t=ti,
                    the_c=ci,
                    the_z=zi,
                    position_x=stage_x,
                    position_y=stage_y,
                    position_z=stage_z + (zi * pixel_size_z),
                    position_x_unit=UnitsLength.MICROMETER,
                    position_y_unit=UnitsLength.MICROMETER,
                    position_z_unit=UnitsLength.MICROMETER,
                ))
                tiff_data.append(TiffData(
                    ifd=ifd,
                    the_t=ti,
                    the_c=ci,
                    the_z=zi,
                    plane_count=1,
                ))
                ifd += 1

    # Fixed IDs (fork, WP6): ome_types numbers auto-generated IDs with a counter that
    # lasts for the whole process, so with several tiles per process (--tile) the
    # second tile would get Image:1/Pixels:1 (beside Channel:0:*). With one tile per
    # process, as upstream, these are the IDs it generates anyway.
    pixels = Pixels(
        id="Pixels:0",
        dimension_order="XYZCT",
        type=PixelType.UINT16,
        size_x=x, size_y=y, size_z=z, size_c=c, size_t=t,
        physical_size_x=pixel_size_xy,
        physical_size_y=pixel_size_xy,
        physical_size_z=pixel_size_z,
        physical_size_x_unit=UnitsLength.MICROMETER,
        physical_size_y_unit=UnitsLength.MICROMETER,
        physical_size_z_unit=UnitsLength.MICROMETER,
        channels=channels,
        planes=planes,
        tiff_data=tiff_data,
    )

    return OME(images=[Image(id="Image:0", pixels=pixels)])


def convert_image(data: np.ndarray, output_path: Path, stage_x: float, stage_y: float,
                  stage_z: float, pixel_size_xy: float, pixel_size_z: float):
    print(f"Shape: {data.shape}, dtype: {data.dtype}")
    print(f"min: {data.min()}, max: {data.max()}, mean: {data.mean():.2f}")

    if data.dtype == np.int16:
        print("Converting int16 → uint16")
        data = data.astype(np.int32) + 1000
        data = data.astype(np.uint16)
        print(f"After conversion - min: {data.min()}, max: {data.max()}")

    ome = build_ome_metadata(data, stage_x, stage_y, stage_z, pixel_size_xy, pixel_size_z)

    print(f"Saving {output_path}")
    OmeTiffWriter.save(data, output_path, dim_order="TCZYX", ome_xml=ome.to_xml(), overwrite=True)


def convert_tile(input_path: Path, output_path: Path, positions_path: Path,
                 pixel_size_xy: float, pixel_size_z: float):
    # Parse filename for indices
    tile_index, z_index = parse_filename(input_path)
    print(f"Tile index: {tile_index}, Z index: {z_index}")

    # Load image
    print(f"Opening {input_path}")
    img = BioImage(input_path)
    data = fix_scanimage_averaging(input_path, np.asarray(img.data))
    num_z_slices = data.shape[2]  # TCZYX → index 2 is Z

    # Compute stage position
    positions = load_positions(positions_path)
    stage_x, stage_y, stage_z = get_stage_position(positions, tile_index, z_index,
                                                   num_z_slices, pixel_size_z)
    print(f"Stage position: X={stage_x}, Y={stage_y}, Z={stage_z}")

    convert_image(data, output_path, stage_x, stage_y, stage_z, pixel_size_xy, pixel_size_z)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Convert BrainSaw TIFFs to OME-TIFF format")
    parser.add_argument("input", type=Path, help="Input TIFF file")
    parser.add_argument("output", type=Path, help="Output OME-TIFF file")
    parser.add_argument("positions", type=Path, help="Stage positions CSV file")
    parser.add_argument("--pixel-size-xy", type=float, default=1.0, help="XY pixel size in microns")
    parser.add_argument("--pixel-size-z", type=float, default=1.0, help="Z step size in microns")
    parser.add_argument("--tile", nargs=2, type=Path, action="append", default=[],
                        metavar=("INPUT", "OUTPUT"),
                        help="Another tile to convert in the same process (repeatable). Saves "
                             "the interpreter and import start-up per tile (submit_all_jobs.sh "
                             "-k K -m batch). Every tile is attempted; exits 1 if any failed.")
    args = parser.parse_args()

    if not args.tile:
        # One tile, exactly as before.
        convert_tile(args.input, args.output, args.positions, args.pixel_size_xy, args.pixel_size_z)
    else:
        import sys
        import time
        import traceback
        tiles = [(args.input, args.output)] + [tuple(pair) for pair in args.tile]
        failed = []
        for number, (input_path, output_path) in enumerate(tiles, 1):
            print(f"=== Tile {number}/{len(tiles)}: {input_path}")
            start = time.monotonic()
            try:
                convert_tile(input_path, output_path, args.positions, args.pixel_size_xy, args.pixel_size_z)
            except Exception:
                traceback.print_exc()
                failed.append(input_path)
            print(f"=== Tile {number}/{len(tiles)} took {time.monotonic() - start:.2f} s")
        if failed:
            print(f"{len(failed)} of {len(tiles)} tiles failed: " + ", ".join(str(p) for p in failed))
            sys.exit(1)

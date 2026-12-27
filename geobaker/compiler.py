"""Public Python API. All data access happens before asset generation."""

from pathlib import Path

from .assets import build
from .grid import Grid
from .pack import MapReader, write_pack
from .sources import cached, local, read_reference


def compile_map(
    *,
    bbox,
    output,
    resolution=1024,
    dem=None,
    landcover=None,
    population=None,
    reference=None,
    cache=None,
    offline=False,
    preset="city-builder",
    pack_options=None,
):
    """Build a square WGS84 map and return its quality report.

    bbox is west, south, east, north. Use three local rasters, one previously
    exported reference, or no paths for the public data cache.
    Pass pack_options={} or a dict of codec options to produce a GBK1 file.
    """
    if preset != "city-builder":
        raise ValueError(f"Unknown preset: {preset}")
    output = Path(output)
    if output.exists():
        raise FileExistsError(f"Choose a new output directory: {output}")
    grid = Grid(tuple(float(v) for v in bbox), resolution)
    paths = (dem, landcover, population)
    if any(p is not None for p in paths):
        if None in paths or reference is not None:
            raise ValueError(
                "Supply --dem, --landcover and --population together, or only --reference."
            )
        data, sources = local(grid, [Path(p) for p in paths])
    elif reference is not None:
        if not Path(reference).is_file():
            raise ValueError("Missing reference file")
        if Path(reference).suffix.lower() == ".gbk":
            with MapReader(reference) as reader:
                if (
                    reader.grid.size != grid.size
                    or not reader.grid.transform.almost_equals(
                        grid.transform, precision=1e-10
                    )
                ):
                    raise ValueError("Expected the original GBK1 extent and dimensions")
                data, sources = reader.read(), reader.decoded_sources()
        else:
            data, sources = read_reference(Path(reference), grid)
    else:
        root = Path(cache) if cache is not None else Path.home() / ".cache" / "geobaker"
        if output.resolve() in (root.resolve(), *root.resolve().parents):
            raise ValueError("Cache must be outside the output directory")
        data, sources = cached(grid, root, offline)
    if pack_options is not None:
        return write_pack(grid, data, sources, output, **pack_options)
    return build(grid, data, sources, output)

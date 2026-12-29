"""Public Python API. All data access happens before asset generation."""

from pathlib import Path

from .assets import build
from .grid import Grid, MetricGrid
from .pack import MapReader, write_pack
from .population import check_radius
from .sources import LOCAL_POP, cached, local, read_reference


def compile_map(
    *,
    bbox=None,
    center=None,
    size_km=None,
    meters_per_pixel=None,
    output,
    resolution=None,
    dem=None,
    landcover=None,
    population=None,
    dem_source=None,
    cover_year=None,
    population_source=None,
    population_year=None,
    reference=None,
    cache=None,
    offline=False,
    preset="city-builder",
    pack_options=None,
    redistribute_pixels=0,
):
    """Build WGS84 square assets or a rectangular UTM map using center, size_km and meters_per_pixel.

    bbox is west, south, east, north. Use three local rasters, one previously
    exported reference, or no paths for the public data cache. An explicit
    local population product can also be paired with online terrain and cover.
    Pass pack_options={} or a dict of codec options to produce a GBK file.
    """
    check_radius(redistribute_pixels)
    if redistribute_pixels and pack_options is not None:
        raise ValueError(
            "Redistribution changes game assets only. GBK1 and GBK2 store unmodified reference data."
        )
    if preset != "city-builder":
        raise ValueError(f"Unknown preset: {preset}")
    output = Path(output)
    if output.exists():
        raise FileExistsError(f"Choose a new output directory: {output}")
    if any(a is not None for a in (center, size_km, meters_per_pixel)):
        if bbox is not None or resolution is not None:
            raise ValueError(
                "Metric builds require a center without --bbox or --resolution"
            )
        grid = MetricGrid.centered(center, size_km, meters_per_pixel)
    elif bbox is not None:
        grid = Grid(
            tuple(float(v) for v in bbox), 1024 if resolution is None else resolution
        )
    else:
        raise ValueError("Specify --bbox or --center")
    paths = (dem, landcover, population)
    selection = (dem_source, cover_year, population_source, population_year)
    mixed = (
        population_source in LOCAL_POP
        and population is not None
        and dem is None
        and landcover is None
    )
    if population_source in LOCAL_POP and (
        population is None or population_year is not None
    ):
        raise ValueError(
            "Local population products require --population and no --population-year"
        )
    if reference is not None and any(v is not None for v in (*paths, *selection)):
        raise ValueError("Source choices cannot override --reference")
    if any(p is not None for p in paths) and not mixed:
        if (
            None in paths
            or dem_source is not None
            or cover_year is not None
            or population_year is not None
            or (population_source is not None and population_source not in LOCAL_POP)
        ):
            raise ValueError(
                "Supply three local rasters without online selectors, or select a local population product explicitly"
            )
        data, sources = local(grid, [Path(p) for p in paths], population_source)
    elif reference is not None:
        if not Path(reference).is_file():
            raise ValueError("Missing reference file")
        if Path(reference).suffix.lower() == ".gbk":
            with MapReader(reference) as reader:
                if (
                    reader.grid.crs != grid.crs
                    or reader.grid.width != grid.width
                    or reader.grid.height != grid.height
                    or not reader.grid.transform.almost_equals(
                        grid.transform, precision=1e-10
                    )
                ):
                    raise ValueError(
                        "Expected the original package extent and dimensions"
                    )
                data, sources = reader.read(), reader.decoded_sources()
        else:
            data, sources = read_reference(Path(reference), grid)
    else:
        root = Path(cache) if cache is not None else Path.home() / ".cache" / "geobaker"
        if output.resolve() in (root.resolve(), *root.resolve().parents):
            raise ValueError("Cache must be outside the output directory")
        data, sources = cached(
            grid,
            root,
            offline,
            dem_source="glo30" if dem_source is None else dem_source,
            cover_year=2021 if cover_year is None else cover_year,
            population_source="worldpop-1km"
            if population_source is None
            else population_source,
            population_year=2020 if population_year is None else population_year,
            population_file=Path(population) if mixed else None,
        )
    if pack_options is not None:
        return write_pack(grid, data, sources, output, **pack_options)
    return build(grid, data, sources, output, redistribute_pixels)

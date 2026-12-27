![GeoBaker — Terrain, land cover and population](docs/media/geobaker.png)

**English · [简体中文](README.zh-CN.md) · [Benchmarks](#compression-results) · [Changelog](CHANGELOG.md) · [Legacy QTR](README-QTR.md)**

# GeoBaker 2.0 alpha

Build game maps from real-world elevation, land cover and population density. Export aligned textures with an offline 3D viewer, or pack the same data into a single file you can query by coordinate.

**Python 3.9+** · **CLI and Python API** · **Lossless by default** · [MIT](LICENSE)

[![Rotating relief of the Swiss Alps](docs/media/alps.gif)](docs/media/alps.png)

**Swiss Alps** · Shaded relief rendered separately from the exported elevation grid, with about 2.8× vertical exaggeration. Click for a [still image](docs/media/alps.png).

![Shanghai land cover, built-up mask and permanent water mask](docs/media/shanghai.png)

**Shanghai** · One 1024 × 1024 build, three aligned textures. Orange marks built-up land in the middle panel. Blue marks permanent water on the right. [Build commands and data credits](docs/gallery.md)

## Try it offline

From the repository root, in a Python virtual environment:

```sh
python -m pip install -e .
geobaker demo -o Valley
geobaker verify Valley
```

Open **`Valley/index.html`** in a browser. Move across the map to inspect a cell, switch layers, or rotate the terrain in 3D. The valley is synthetic and needs no network access after installation. Use a fresh output path for each build.

## Build a real map

```sh
geobaker build --bbox 121.25 31.10 121.85 31.55 --resolution 1024 -o Shanghai
```

Coordinates are **west, south, east, north** in WGS84 degrees. The default sources are [Copernicus DEM GLO-30](https://registry.opendata.aws/copernicus-dem/), [ESA WorldCover 2021](https://esa-worldcover.org/en/data-access) and [WorldPop 2020](https://worldpop.arcgis.com/arcgis/rest/services/WorldPop_Population_Density_1km/ImageServer). For repeat builds, use `--offline` with the same bounds and size to require a verified cache hit.

For local data, supply three georeferenced, single-band GeoTIFFs. Use metres for elevation, ESA WorldCover codes for land cover, and **people per km²** for density. Declare missing values in each source.

```sh
geobaker build --bbox 121.25 31.10 121.85 31.55 --dem dem.tif --landcover cover.tif --population density.tif --offline -o Local
```

| Output | What it contains |
|---|---|
| `reference.tif` | Three aligned Float32 bands before game-specific masking |
| `heightmap.png`, `slope.png`, `population.png` | 16-bit textures with decoding rules in `metadata.json` |
| `landcover.png`, `water.png`, `urban.png`, `validity.png` | Class IDs, masks and per-layer coverage |
| `index.html`, `preview.png` | Interactive inspection and a quick overview |
| `quality.json`, `sha256.json` | Missing coverage, density masked over water, quantization bounds and file checksums |

Water is a classification. A lake can sit above sea level, and land can lie below it. The game population texture masks water and unknown cover. The reference preserves the aligned density, including any conflicts.

## Pack a map for offline queries

**GBK1 is experimental.** Keep your source rasters. A package stores the three reference layers and their metadata. Read a point or window without decoding the entire map.

```sh
geobaker pack Valley -o Valley.gbk
geobaker verify Valley.gbk
geobaker sample Valley.gbk 7.2 46.15
geobaker unpack Valley.gbk -o decoded.tif
```

Use `--format pack` on `build` or `demo` to skip texture generation. To trade elevation precision for space, set the maximum additional error in metres. Land cover, population density and missing values remain lossless.

```sh
geobaker pack Shanghai --strategy fast --max-error 1 -o compact.gbk
geobaker pack Shanghai --max-error 1 --target-bytes 500000 -o budget.gbk
```

The byte limit covers the **entire file**. If none of the tested encodings fit, GeoBaker reports the smallest candidate size and stops. Alternatively, `--target-ratio 20` requests at least 20× compression relative to three uncompressed Float32 bands.

### Python

```python
from geobaker import MapReader

with MapReader("Valley.gbk", cache_blocks=24) as world:
    point = world.sample(7.2, 46.15)  # longitude, latitude
    dem = world.window(100, 120, 64, 96, layers=["elevation_m"])[0]
    print(point, dem.shape)  # window arguments are row, column, height, width
```

## Compression results

Two 1024 × 1024 development maps, with **at most 1 m of additional elevation error**. All results include the three numeric layers. The comparison uses the smallest tested combination of tiled GeoTIFFs for each region.

| Region | Best tested GeoTIFF set | GBK1 fast | GBK1 adaptive | Fast size reduction |
|---|---:|---:|---:|---:|
| Shanghai | 469,197 B | 388,806 B | 388,726 B | 17.1% |
| Swiss Alps | 836,262 B | 601,528 B | 600,427 B | 28.1% |

The fast strategy was tuned on these two regions. Results will vary with terrain, source resolution and error tolerance. With **zero** elevation error, adaptive reduced file size by 3.2% and 9.4% respectively. Encoding and query speed are separate trade-offs.

[All results, including lossless runs](docs/benchmarks.csv) · [Comparison script](tools/compare_packs.py) · [Format and methodology in Chinese](docs/codec.md)

## Scope and development

- Builds produce square grids from 2 to 4096 pixels per side. Remote builds cover at most 16 one-degree tiles. Split a region at the antimeridian.
- The preview is downsampled. Use the reference for numeric work. Population totals are estimates over known cells and may change through resampling or masking.
- The code license does not cover third-party datasets. Check the terms and attribution requirements of each source before redistributing maps.
- For QTR5, QTR6 and GeoPack, use the [legacy guide](README-QTR.md) and the hyphenated `geo-baker` command. The new CLI is `geobaker`.

Run the full offline test suite, including legacy tools:

```sh
python -m pip install -e ".[legacy]"
python -m unittest discover -s tests
```

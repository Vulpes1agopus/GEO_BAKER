![GeoBaker — Terrain, land cover and population](docs/media/geobaker.png)

**English · [简体中文](README.zh-CN.md) · [Benchmarks](#compression-results) · [Changelog](CHANGELOG.md) · [Legacy QTR](README-QTR.md)**

# GeoBaker 2.0 alpha

Build game maps from real-world elevation, land cover and population density. Export aligned textures with an offline 3D viewer, or pack the same data into a single file you can query by coordinate.

**Python 3.9+** · **CLI and Python API** · **Lossless by default** · [MIT](LICENSE)

[![Rotating relief of the Swiss Alps](docs/media/alps.gif)](docs/media/alps.png)

**Swiss Alps** · Shaded relief rendered separately from the exported elevation grid, with about 2.8× vertical exaggeration. Click for a [still image](docs/media/alps.png).

![Shanghai land cover, built-up mask and permanent water mask](docs/media/shanghai.png)

**Shanghai** · One 1024 × 1024 build, three aligned textures. Orange marks built-up land in the middle panel. Blue marks permanent water on the right. [Build commands and data credits](docs/gallery.md)

## Reproducible offline release

Lock three local GeoTIFFs, check the recipe, and build a verified directory with standard raster data and an optional GBK package. Population is allocated by source-cell overlap. See the recipe, commands and area models in the [offline release guide](docs/offline-release.md).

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

### Build by real dimensions

~~~sh
geobaker build --center 121.47 31.23 --size-km 12 8 --meters-per-pixel 20 -o ShanghaiUTM
geobaker verify ShanghaiUTM
~~~

The center is longitude then latitude. This creates 600 × 400 square pixels in the local WGS84 UTM zone, with grid north at the top. Each axis must divide exactly into 2–4096 pixels and span at most 500 km. Keep the footprint between 80° S and 84° N and split at the antimeridian. UTM metres and derived areas are projected approximations. A smaller pixel size cannot restore detail absent in the source.

Use these three options together in place of --bbox and --resolution. In metadata.json, grid_extent is the projected rectangle in metres, bbox_wsen is its geographic envelope and transform maps pixel corners into the selected CRS. GeoJSON regions and CSV points still use longitude and latitude. Repeat the geometry to reuse a metric reference. Geographic maps still use GBK1. UTM maps use GBK2, including square UTM maps. Both use .gbk and accept longitude and latitude for point queries. Older GBK1 readers cannot open GBK2. GDAL_HTTP_TIMEOUT sets the native GDAL timeout in seconds per request. If that read fails, the retry resumes interrupted TIFF transfers in small HTTP ranges. The server must support byte ranges and provide a strong ETag or Last-Modified to continue across requests.

~~~sh
geobaker pack ShanghaiUTM -o city.gbk
geobaker sample city.gbk 121.47 31.23
geobaker unpack city.gbk -o city.tif
~~~

### Choose map inputs

~~~sh
geobaker build --bbox 121.43 31.18 121.52 31.26 --resolution 256 --dem-source gedtm30 --cover-year 2020 --population-source worldpop-100m -o ShanghaiDetail
~~~

| Flag | Choices |
|---|---|
| --dem-source | glo30 (default surface model) or [gedtm30](https://zenodo.org/records/15689805) (v1.2 terrain model, approximately 30 m, CC BY 4.0) |
| --cover-year | [WorldCover](https://esa-worldcover.org/en/data-access) 2021 v200 (default) or 2020 v100 |
| --population-source | worldpop-1km (default), [worldpop-100m](https://worldpop.arcgis.com/arcgis/rest/services/WorldPop_Population_Density_100m/ImageServer), or a local product below |
| --population-year | WorldPop only, 2000–2020, default 2020. This does not change the date of other layers. |

For [ASPECT](https://doi.org/10.6084/m9.figshare.27323106), add --population-source aspect --population population_total_pop.tif for the 2020 mainland China density in people per hectare. Do not select a percentage file. For [GHS-POP](https://human-settlement.emergency.copernicus.eu/ghs_pop2023.php), use --population-source ghs-pop-100m --population counts.tif with the original 100 m Mollweide (ESRI:54009) counts only. Both are converted to people/km² by multiplying by 100. Neither product is downloaded automatically. Use online terrain and cover or supply both --dem and --landcover. Check the original units, coverage and NoData before use.

Repeat all source choices and the same local population file for offline cache hits. To avoid depending on the input files, reuse the exported reference. Failures do not trigger substitution. A finer grid does not guarantee more accurate estimates or population conservation.

For an entirely local build, supply three georeferenced, single-band GeoTIFFs. Use metres for elevation, ESA WorldCover codes for land cover, and **people per km²** for density unless a local product is selected. Declare missing values in each source.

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

### Optional water population redistribution

~~~sh
geobaker build --bbox 121.25 31.10 121.85 31.55 --resolution 1024 --reference Shanghai/reference.tif --offline --redistribute-pixels 10 -o ShanghaiLand
geobaker stats ShanghaiLand
~~~

Radius zero keeps the default mask. A positive radius R splits each water cell's estimated people equally among land pixels with known density in a square of up to (2R+1)² pixels. Conversion in both directions uses spherical cell areas. This heuristic can cross administrative borders or concentrate people on islands. It cannot correct earlier resampling losses. Check quality.json for unallocated water, unknown cover and the decoded PNG total.

Folder statistics include redistribution before quantization in game_land_population. Reference TIFFs and GBK packages retain the aligned input. Specify the radius again when building textures from either.

Water is a classification. A lake can sit above sea level, and land can lie below it. By default the game population texture masks water and unknown cover. The reference preserves the aligned density, including any conflicts.

## Summarize a map or city boundaries

~~~sh
geobaker stats Shanghai --places -o places.json
python -m pip install -e ".[regions]"
geobaker stats Shanghai --regions cities.geojson --facilities points.csv -o regions.json
~~~

Use a map folder, reference TIFF or .gbk. The optional regions extra accepts WGS84 GeoJSON polygon or multipolygon features in a FeatureCollection without a CRS override. Supply longitude first and split antimeridian crossings. The CSV needs lon and lat, with optional category. Each row counts once per matching region. Map points include the west and north edges and exclude the east and south. Shared polygon boundaries can count a point twice.

Add `--area-weighted --union` to count fractional overlaps and produce one deduplicated summary alongside the individual regions.

~~~sh
geobaker stats city.gbk --regions catchments.geojson --area-weighted --union -o catchments.json
~~~

The default selects pixels by their centres. Area weighting intersects each polygon with pixel footprints in the map CRS and assumes uniform density per aligned pixel. Partial pixels use the overlap fraction times cell area. Areas use projected metres for UTM and a spherical row calculation for geographic grids. Check `clipped` and `population_coverage_fraction`, whose denominator is the portion analysed inside the map. A null population indicates missing coverage. The legacy gazetteer includes districts and towns. The output path must be new.

## Sample a route offline

~~~sh
geobaker profile city.gbk route.geojson --step-m 100 -o profile.json
~~~

The input route is a WGS84 GeoJSON LineString, optionally wrapped in a Feature or a single-feature FeatureCollection. Supply longitude first and split routes at the antimeridian. Maps can be supplied as a map folder, reference TIFF or GBK package.

The output includes both endpoints, WGS84 geodesic chainage and surface elevation and cover at each sampled pixel. For the separate segment list, the reader densifies the geodesic into short projected chords and intersects those chords with the pixel grid. This keeps water or missing cells visible between regular samples. Elevation validity and water are independent. The heights describe the input surface and provide no estimate of engineering grade.

## Pack a map for offline queries

**GBK1 and GBK2 are experimental.** Keep your source rasters. A package stores the three reference layers and their metadata. Read a point or window without decoding the entire map.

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

- Geographic builds produce square grids from 2 to 4096 pixels per side. Remote builds cover at most 16 one-degree tiles. Split a region at the antimeridian.
- The preview is downsampled. Use the reference for numeric work. Population totals are estimates over known cells and may change through resampling or masking.
- The code license does not cover third-party datasets. Check the terms and attribution requirements of each source before redistributing maps.
- For QTR5, QTR6 and GeoPack, use the [legacy guide](README-QTR.md) and the hyphenated `geo-baker` command. The new CLI is `geobaker`.

Run the full offline test suite, including legacy tools:

```sh
python -m pip install -e ".[legacy]"
python -m unittest discover -s tests
```

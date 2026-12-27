# Gallery · 图例与数据来源

These commands rebuild the map layers. The GIF and comparison plate are presentation renders, not recordings of the bundled viewer. The commands need network access on first use and fresh output directories.

以下命令生成底图。动图与对比图用导出的数据另行渲染。首次构建需要联网，请使用新的输出目录。

~~~sh
geobaker build --bbox 7.6 46.25 7.99 46.55 --resolution 1024 -o Alps
geobaker build --bbox 121.25 31.10 121.85 31.55 --resolution 1024 -o Shanghai
~~~

## Swiss Alps · 瑞士阿尔卑斯山

![Alpine relief](media/alps.png)

The first band of Alps/reference.tif provides the surface elevations. The camera rotates around the grid with fixed lighting and approximately 2.8× vertical exaggeration. Shading affects the colors. Read exact heights from the grid.

[Copernicus DEM GLO-30](https://registry.opendata.aws/copernicus-dem/) · [Licence, section on modified WorldDEM-30 products](https://dataspace.copernicus.eu/sites/default/files/media/files/2025-06/copernicus_contributing_mission_data_access_v2_cop_dem_licenses.pdf)

> produced using Copernicus WorldDEM-30 © DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018 provided under COPERNICUS by the European Union and ESA; all rights reserved.

The licensor and the entities responsible for Copernicus and its data delivery assume no liability for the DEM. The illustration is for visualization only.

## Shanghai · 上海

![Shanghai layers](media/shanghai.png)

From left to right, preview.png, urban.png (class 50) and water.png (class 80). The masks are recolored and all panels are scaled for display at the approximate ground aspect ratio. North is up. No population estimates are displayed.

Zanaga et al. (2022), [ESA WorldCover 10 m 2021 v200](https://doi.org/10.5281/zenodo.7254221) · [Data and attribution](https://esa-worldcover.org/en/data-access) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)

© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium

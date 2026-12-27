![GeoBaker](docs/media/geobaker.png)

**[English](README.md) · 简体中文 · [压缩算法与格式](docs/codec.md) · [版本记录](CHANGELOG.md)**

# GeoBaker 2.0 alpha

把高程、土地覆盖和人口密度对齐到同一张地图，导出游戏贴图，或生成可以按坐标查询的压缩包。默认无损。允许高程误差时，可为整个文件指定字节上限。

[![瑞士阿尔卑斯山地形旋转展示](docs/media/alps.gif)](docs/media/alps.png)

**瑞士阿尔卑斯山** · 使用导出的高程网格单独渲染，垂直放大约 2.8 倍。[查看高清静帧](docs/media/alps.png)

![上海地表分类、建成区与常年水域](docs/media/shanghai.png)

**上海** · 同一次构建导出的三张 1024 × 1024 贴图。左图为地表分类，中图橙色为建成区，右图蓝色为常年水域。[生成命令与数据署名](docs/gallery.md)

## 第一次使用

在仓库根目录打开终端，建议使用独立的 Python 虚拟环境。

```sh
python -m pip install -e .
geobaker demo -o Valley
geobaker verify Valley
```

双击 `Valley/index.html`。演示地形由数学函数生成，安装后不需要网络。预览最多采样到 512 × 512，3D 使用简化网格。精确数值请读原尺寸文件。命令行也可写成 `python -m geobaker`。

## 可选的地图压缩包

从 2.0.0a2 开始，可直接生成实验性 GBK1 单文件，也可把旧地图目录中的 `reference.tif` 单独打包。包含对齐后的高程、WorldCover 分类、人口密度及来源信息。默认逐格无损，可单独放宽高程误差。生成 PNG 和预览的原有命令仍然可用。

```sh
geobaker demo --format pack -o Valley.gbk
geobaker pack Valley --strategy fast --max-error 1 -o Compact.gbk
geobaker verify Compact.gbk
geobaker sample Compact.gbk 7.2 46.15
geobaker unpack Compact.gbk -o Decoded.tif
```

`--target-bytes` 限制整个包的字节数，`--target-ratio` 指定相对三层 Float32 的最低压缩比。预算无法满足时停止，不自动降低分辨率。详见 [压缩模式、Python 分块读取、对照与限制](docs/codec.md)。

### 压缩结果

在相同的 1024 × 1024 网格上，限制高程误差不超过 1 米，人口密度、地表分类和缺测标记均逐格保留。

| 开发区域 | 测到的最小 GeoTIFF 组合 | GBK1 快速模式 | 体积减少 |
|---|---:|---:|---:|
| 上海 | 469,197 B | 388,806 B | 17.1% |
| 瑞士山区 | 836,262 B | 601,528 B | 28.1% |

这两个区域参与了快速模式的设计，结果只适用于本次对照。GBK1 仍处于实验阶段，请保留原始数据。[完整测试记录](docs/benchmarks.csv)包含无损数据、误差和计时。

## 烘焙真实区域

```sh
geobaker build --bbox 121.25 31.10 121.85 31.55 --resolution 1024 --preset city-builder -o Shanghai
geobaker verify Shanghai
```

- 范围顺序固定为 **西、南、东、北**，单位是度，坐标系 EPSG:4326。跨 180° 时需拆成两次。输出边长为 2 到 4096 像元，默认 1024。实际长宽比见元数据中的中心像元尺寸。
- 联网模式直接读取公开的云优化栅格窗口和人口服务。单次最多覆盖 16 个一度格。服务不可用、远程格缺失或三层没有共同有效区域时停止。不会自动补海洋。
- 只缓存完整且通过检查的对齐栅格。默认位置为 `~/.cache/geobaker`，可用 `--cache` 指定。SQLite 记录输入版本、范围与分辨率生成的键以及文件摘要。换范围或分辨率会生成新条目。
- `--offline` 只允许使用校验通过的缓存或本地输入。缺少缓存时直接退出。缓存不是数据源的永久存档，重要地图请保留 `reference.tif`。
- 输出路径必须尚不存在。构建时先写入同一文件系统的临时目录，回读校验贴图后才发布。已有地图不会被覆盖。

### 自备数据和离线复建

```sh
geobaker build --bbox 121.25 31.10 121.85 31.55 --dem dem.tif --landcover esa.tif --population density.tif --offline -o Local
geobaker build --bbox 121.25 31.10 121.85 31.55 --reference Shanghai/reference.tif --offline -o Rebuilt
```

三份本地输入必须是带坐标系的单波段 GeoTIFF。可用不同投影和分辨率。请先应用比例系数和偏移，正确声明 NoData。密度输入的单位需自行确认。`--reference` 接受相同范围和尺寸的 GeoBaker 参考栅格或 `.gbk` 文件。

| 参数 | 输入含义 | 对齐规则 |
|---|---|---|
| `--dem` | 地表高程，米 | 双线性，保留负高程、有效零值和湖面高程 |
| `--landcover` | ESA WorldCover 编码 | 最近邻，0 为无覆盖，80 为常年水域，50 为建成区 |
| `--population` | 人口密度，人/km² | 平均重采样，禁止直接输入人数/像元 |

### Python

```python
from geobaker import compile_map

report = compile_map(
    bbox=(121.25, 31.10, 121.85, 31.55),
    resolution=1024,
    output="MyMap",
    dem="dem.tif", landcover="esa.tif", population="density.tif",
    offline=True,
)
print(report["common_valid_pixels"])
```

## 交给游戏引擎

所有 PNG 左上角为西北，向右为东，向下为南。按数据贴图导入，关闭 sRGB 颜色转换和有损压缩。离散分类与掩膜使用最近邻采样。高度、坡度和人口须保留 16 位精度。下表中 `u` 是无符号整数像元值除以 65535。

| 文件 | 内容 | 解码 |
|---|---|---|
| heightmap.png | 16 位地表高程 | `min + (max - min) * u` 米。平坦地图取 min |
| population.png | 16 位游戏人口密度 | `expm1(log_max * u)` 人/km²。水域与未知地表写 0 |
| slope.png | 16 位坡度 | `90 * u` 度。仅计算四邻均为有效陆地的中心差分 |
| landcover.png | 8 位地表分类 | 保留 WorldCover 类别，0 表示未知 |
| water.png / urban.png | 8 位掩膜 | 255 表示常年水域或建成区。其他有效像元为 0 |
| validity.png | 8 位有效性 | 位值 1 高程、2 地表、4 源人口、8 坡度 |
| preview.png / index.html | 彩色地表图、交互预览 | 仅用于观察 |

游戏人口遮罩会扣除水面上分摊到的人口密度，不会自动迁移到陆地。按 `(validity & valid_bits) == valid_bits` 判有效，人口需要 6。缺测贴图填 0，不能仅凭 0 判定缺测。

- `reference.tif` 是对齐后、游戏规则处理前的三波段 Float32 栅格。依次为高程、地表分类、人口密度，NaN 表示缺测。
- `metadata.json` 记录地理变换、单位、量化参数、类别、来源。仿射六元组按 a,b,c,d,e,f 排列，像元中心在列、行索引各加 0.5 的位置。
- `quality.json` 记录各层缺测、水面人口冲突、量化误差和按球面像元面积估计的人口。结果只针对有效像元和对齐网格，不保证源人口总数守恒，不适合用于人口普查或工程坡度设计。
- `sha256.json` 用于发现文件缺失和意外修改。`geobaker verify 文件夹` 离线校验摘要、尺寸、位深、有效性和关键图层数值。

## 数据来源和版本边界

联网默认使用 [Copernicus DEM GLO-30](https://registry.opendata.aws/copernicus-dem/)、[ESA WorldCover 2021 v200](https://esa-worldcover.org/en/data-access) 和 [WorldPop 2020 人口密度服务](https://worldpop.arcgis.com/arcgis/rest/services/WorldPop_Population_Density_1km/ImageServer)。人口层约 30 角秒，放大输出不会增加源数据细节。三个图层采集年份可能不同。发布地图前请核对来源、许可和署名要求。[MIT 许可](LICENSE) 仅涉及本项目代码。

旧版 QTR5/QTR6 和 GeoPack 继续使用 `geo-baker` 或 `python -m geo_baker_pkg`。完整旧工具链安装命令为 `python -m pip install -e ".[legacy]"`，见 [旧版说明](README-QTR.md)。新版编译器独立于旧版四叉树。

## 开发

```sh
python -m pip install -e ".[legacy]"
python -m unittest discover -s tests
```

新路径从 `geobaker/compiler.py` 进入。`grid.py` 定义网格与输入约束，`sources.py` 对齐、读取和缓存，`assets.py` 派生游戏贴图，`verify.py` 回读验证，`viewer.py` 生成本地预览。测试不依赖外部服务。

# GBK1 / GBK2 地图压缩实验

版本为 GeoBaker 2.0.0a2。目标是让编译、离线分发和分块读可以独立使用。GBK1 是可替换的实验格式，暂不承诺长期兼容。重要数据请保留原始输入和无损参考层。

## 米制地图

UTM 地图自动写入 GBK2。文件头首四字节为 GBK2，目录与块编码继承 GBK1。元数据用 width、height、crs、west、north、pixel 替换 size 和 bbox。west、north 是左上外角的 UTM 东坐标和北坐标，pixel 是米制像元边长。每行有 ceil(width / 128) 个块，末行和末列可独立缩短。采样输入仍为 WGS84 经度和纬度，投影后按西、北闭合，东、南开放判断范围。

~~~sh
geobaker build --center 121.47 31.23 --size-km 12 8 --meters-per-pixel 20 --format pack -o city.gbk
geobaker verify city.gbk
geobaker sample city.gbk 121.47 31.23
geobaker build --center 121.47 31.23 --size-km 12 8 --meters-per-pixel 20 --reference city.gbk --offline -o CityTextures
~~~

下文的基准数据针对 GBK1，经纬度网格的二进制布局保持不变。

## 操作

```sh
# 一次完成对齐与压缩，默认无损。未指定本地输入时会访问公开数据源。
geobaker build --bbox 121.25 31.10 121.85 31.55 --resolution 1024 --format pack -o full.gbk

# 已有的地图目录也可以单独压缩。以下命令均离线。
geobaker pack Shanghai --strategy fast --max-error 1 -o quick.gbk
geobaker pack Shanghai/reference.tif --max-error 1 --target-bytes 500000 -o budget.gbk
geobaker pack Shanghai --max-error 1 --target-ratio 20 -o ratio.gbk
geobaker sample quick.gbk 121.47 31.23
geobaker verify quick.gbk
geobaker unpack quick.gbk -o decoded.tif

# 解码后重新导出游戏贴图和本地预览，使用原始边界与尺寸。
geobaker build --bbox 121.25 31.10 121.85 31.55 --resolution 1024 --reference quick.gbk --offline -o Preview
```

每个输出路径须为新路径。单独打包仅接受 GeoBaker 生成的三波段参考栅格，其他 GeoTIFF 请使用 build 的三个本地输入参数。GBK1 存的是游戏遮罩前的参考值，可用于生成其他派生图层。人口、水陆和缺测标记在打包时不会为了体积被更改。查询返回人口密度，即使该点位于水面也保留参考值。

| 选项 | 行为 |
|---|---|
| `--max-error Δ` | 相对输入参考高程的最大新增误差，单位米，默认 0。精度不追溯到变换前的原始实况。多次有损转码可能累积误差 |
| `--target-bytes N` | 整个 GBK1 文件不得超过 N 字节，包含目录、来源、校验和实际数据 |
| `--target-ratio R` | 上限为 floor(12 × 宽 × 高 / R)，R 至少为 1。与字节上限互斥，分母不是原 TIFF 文件大小 |
| `--level` | Zstd 等级 1–19，默认 6。与精度和体积预算分别设置 |
| `--strategy fixed` | 水平差分、ZigZag 和字节重排，分类用字节，作为单一策略对照 |
| `--strategy fast` | 高程用二维差分，量化时再试位平面。人口优先合并连续相同行列，分类用原始字节。无预算时优先直接量化，可能比无损略大 |
| `--strategy adaptive` | 默认。逐块测量原始、异或、水平和二维差分、递归父格预测、可用的位平面及行列合并候选的压缩后大小 |
| `--strategy joint` | 在 adaptive 上增加按地表类别稳定分组再差分的候选。命中时读该层需先解码分类块 |

没有预算时按给定精度试算。带预算并允许有损时，测试无损以及 2Δ、Δ、Δ/2、Δ/4、Δ/8 五种量化步长。每个候选都回读检查最大绝对误差，超限或整数溢出时淘汰。再取各块的字节与高程平方误差下凸包，优先升级单位额外字节降低误差最多的块。这是离散启发式，**只保证不超预算**，不保证最小均方误差或刚好填满。失败时报告当前候选中的最小总字节。预算不足时不会输出半成品、放宽误差或丢弃困难块。

## Python

```python
from geobaker import MapReader, compile_map, pack

report = pack("Shanghai", "city.gbk", max_error=1, strategy="fast")
with MapReader("city.gbk", cache_blocks=24) as reader:
    print(reader.grid.bounds, reader.sample(121.47, 31.23))
    dem = reader.window(100, 120, 64, 96, layers=["elevation_m"])[0]
    reader.unpack("city.tif")

compile_map(
    bbox=(121.25, 31.1, 121.85, 31.55), resolution=1024,
    reference="Shanghai/reference.tif", output="small.gbk", offline=True,
    pack_options={"max_error": 1, "target_bytes": 500000},
)
```

单点经度在前。西、北边界包含，东、南边界排除。缺测点返回 None。窗口输入为北起行、西起列、高、宽，结果为 Float32 数组，维度为层、行、列，缺测为 NaN。层名为 elevation_m、worldcover、density_per_km2。每个线程独立打开读取器。单层随机查询只解码命中的 128² 分块及必要的先决层，按块数做 LRU 缓存，默认 24 个块最多约 1.5 MiB 数组净载荷，另有对象和临时内存。编译仍需在内存中保留三层输入，并在临时文件中存储候选帧。没有实现独立原生分辨率、渐进式浏览或无 GDAL 的独立运行库。

## 物理布局

小端序，固定头 `<4sIII`，依次为 GBK1、UTF-8 JSON 长度、目录项数、JSON 拼接目录的 CRC32。JSON 记录正方形网格尺寸、EPSG:4326 西南东北边界、来源和允许的高程误差。每层每块一个目录项 `<cIdI`，依次为变换代号、Zstd 帧字节数、Float64 高程步长和帧 CRC32。按块行、块列、层顺序排列，边缘块按实际尺寸截断。目录后为同序独立帧，通过长度前缀和索引。采用固定长度目录是为了在发布前精确核算完整文件体积。SQLite 仍负责构建缓存。

变换见 [block_codec.py](../geobaker/block_codec.py)，目录与预算分配见 [pack.py](../geobaker/pack.py)。CRC 用于发现意外损坏。verify 校验目录、帧、解码和层值范围；没有原栅格时无法独立证实有损误差上限。

## 本地开发对照

[逐项数据与计时](benchmarks.csv) · [测试脚本](../tools/compare_packs.py)

本次使用 Python 3.14.0、Rasterio 1.5.2 和 GDAL 3.12.2。以西、南、东、北顺序记录的范围为上海 121.25, 31.10, 121.85, 31.55 和瑞士山区 7.60, 46.25, 7.99, 46.55。使用同一份本地缓存输入对比，在线数据更新后体积可能变化。

同一份已对齐的 1024² 数据。三层 Float32 未压缩共 12 MiB。两种格式都包含地理范围、来源及缺测。对照为三份独立分块 GeoTIFF，分类为 uint8，选 128 和 256 块，Zstd 等级 6。测试浮点预测、LERC_ZSTD、量化整型加水平预测等组合。表中报告各组实际测到的最小 GeoTIFF 总大小，统一以 B 为单位。不计派生贴图与查看器。所有输出读回后相对输入逐格检查分类、密度、有效性和最大高程误差。

| 区域 | 高程上限 | 最小 GeoTIFF 组合 | fixed | fast | adaptive | joint |
|---|---:|---:|---:|---:|---:|---:|
| 上海 | 0 m | 2,701,447 | 2,641,697 | 2,620,156 | 2,614,206 | 2,614,206 |
| 瑞士山区 | 0 m | 2,663,290 | 2,647,392 | 2,413,222 | 2,412,121 | 2,412,121 |
| 上海 | 1 m | 469,197 | 430,570 | 388,806 | 388,726 | 388,726 |
| 瑞士山区 | 1 m | 836,262 | 754,346 | 601,528 | 600,427 | 600,427 |

上海 1 m 对照最小为 LERC 高程搭配无损人口和分类，RMSE 约 0.497 m。GBK1 fast 的 RMSE 约 0.490 m。瑞士山区 1 m 最小参考为整型量化加 Zstd，与 fast 的 RMSE 均约 0.577 m。相同最大误差约束下各编码器的误差分布可不同。

1 m 档上海和山区的 fast 编码耗时中位数分别约 122、145 ms，adaptive 约 475、455 ms。相应最小体积的 GeoTIFF 编码约 142、90 ms。计时从内存中的对齐数组开始，GBK1 包括候选回读，GeoTIFF 的核对在计时外，均不包含网络和输入重投影。只测三轮，读取时间是单次全图读回，不适合推断随机访问性能。fast 使用了观察这两个区域后选择的策略，两个区域都属于开发数据。联合预测和递归父格预测在这两份地图中都没有赢得任何块，保留作对照，不据此推算全球收益。

```sh
python tools/compare_packs.py Shanghai/reference.tif --max-error 0 --iterations 3 --json lossless.json
python tools/compare_packs.py Shanghai/reference.tif --max-error 1 --iterations 3 --json bounded.json
```

以上对照需要本机 GDAL 包含 ZSTD 和 LERC_ZSTD 支持。若用新区域评估，另存结果并比较实际 RMSE、峰值误差、编码时间和读取成本。

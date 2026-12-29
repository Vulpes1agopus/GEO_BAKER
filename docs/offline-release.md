# GeoBaker 2.0.0a3 区域离线发行

一个区域目录同时提供可编辑的地图参考层、游戏贴图、交互预览和可选的 GBK 包。用 SHA-256 锁定本地输入，完整构建并验证后才发布到新目录。发行目录记录每个文件的大小和摘要，预算包含整个目录及其清单。

## 从三份本地栅格构建

先安装本项目及区域统计扩展。准备三份单波段 GeoTIFF。以下配方使用经纬度矩形并写出无损 GBK1。把 grid 换成 center、size_km、meters_per_pixel 三个字段即可生成 UTM 地图和 GBK2。

~~~json
{
  "schema": "geobaker.recipe/1",
  "grid": {"bbox": [121.42, 31.20, 121.52, 31.26], "resolution": 384},
  "sources": {
    "dem": {
      "path": "elevation.tif", "dataset": "Local elevation", "version": "v1",
      "unit": "m", "vertical_datum": "unknown"
    },
    "landcover": {
      "path": "landcover.tif", "dataset": "Local WorldCover extract", "version": "2021-v200",
      "unit": "worldcover", "year": 2021
    },
    "population": {
      "path": "population.tif", "dataset": "Local count raster", "version": "2020",
      "unit": "people/cell", "year": 2020
    }
  },
  "output": {"pack": {"strategy": "fast", "max_error": 0}, "max_bytes": 20000000}
}
~~~

按实际源文件填数据集、版本和单位。可加 license 和 attribution，未知的年、许可和高程基准可以省略。锁定后的路径相对于锁文件。移动时把锁文件和栅格一起复制，并保持它们的相对位置。

~~~sh
python -m pip install -e ".[regions]"
geobaker lock recipe.json -o sources.lock.json
geobaker plan sources.lock.json
geobaker build-recipe sources.lock.json -o RegionalMap
geobaker verify RegionalMap
~~~

plan 校验文件和摘要，不联网或写缓存。build-recipe 会再次核对输入，并在临时目录中构建。摘要变化、人口平衡失败、目录超预算和校验失败均会中止发行。输出请用新路径。省略 output.pack 可只输出标准地图目录。发行标记为 local_only，分发权限按各源许可另审。

## 消费和复核

~~~sh
geobaker sample RegionalMap/region.gbk 121.47 31.23
geobaker profile RegionalMap route.geojson --step-m 100 -o profile.json
geobaker stats RegionalMap --regions catchments.geojson --area-weighted --union -o catchments.json
~~~

map/reference.tif 是分块标准栅格。map/index.html 可离线打开。map/population-support.tif 记录每格已知支撑面积比例。用发行目录或内部 map 目录做统计时会读取该比例。独立 GBK 保存三层参考数值，单独查询它时的覆盖面积以有观测的像元计。

人口可输入 people/cell、people/km2 或 people/ha。处理时假设各源像元内均匀，按有效源面积交叠分配人数。经纬度面积采用球面模型，投影数据按源投影平面计算。跨 CRS 时在源坐标系中细分目标格边并计算相交面积。目标人数用整格面积归一化成输出密度，部分覆盖比例另存。quality.json 的 population_balance 分别报告源窗口人数、其中裁切外的人数、交叠得到的预计人数、写回参考层的人数和残差。未知区保持缺测，水域修正仅影响可选的游戏贴图。

## 验收范围

这一版支持单个区域及静态栅格。测试覆盖高度与水域语义、零人口与缺测、人数和密度输入等价、裁切守恒、区域并集、跨块读、断网预检、源变化拒绝、构建中断和完整目录预算。跨换日线需要拆成独立区域。全球发布、单批增量分片更新及多进程任务队列属于后续阶段。GBK 编码仍为实验选项。两地样例用于核对离线生成与读回，不能替代跨机用户验收或压缩留出集基准。

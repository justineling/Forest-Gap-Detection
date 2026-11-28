"""技术入门课第 1 课练习：自己造一张带地理参考的 GeoTIFF，再读回来。

运行（在仓库根目录）：
    .venv/Scripts/python.exe docs/项目讲解/教程/练习代码/basics_1_raster.py
输出写到 tmp/practice/（根目录 tmp/ 已被 .gitignore 忽略）。
"""
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin

out = Path("tmp/practice")
out.mkdir(parents=True, exist_ok=True)
path = out / "tiny.tif"

# 1) 造一张 200 x 100 像素、3 波段的小图；左上角放在东经 111.2°、北纬 1.19°（与本园同一带）
w, h = 200, 100
px = 3e-7                       # 每像素 3e-7 度，约 3.3 cm（与本园正射影像同量级）
transform = from_origin(111.2, 1.19, px, px)
rgb = np.zeros((3, h, w), dtype=np.uint8)
rgb[1, :, :120] = 180           # 左边 120 列偏绿，当作"树冠"
with rasterio.open(path, "w", driver="GTiff", width=w, height=h, count=3,
                   dtype="uint8", crs="EPSG:4326", transform=transform) as ds:
    ds.write(rgb)

# 2) 读回来：元数据都在文件头里，不读像素也能知道
with rasterio.open(path) as ds:
    print("尺寸", ds.width, ds.height, "波段", ds.count, "CRS", ds.crs)
    print("仿射变换 a(像素宽) =", ds.transform.a, " e(像素高) =", ds.transform.e)
    # 3) 像素 -> 坐标：第 0 行第 0 列像素的中心
    print("像素(0,0)中心 =", ds.xy(0, 0))
    # 4) 坐标 -> 像素：东经 111.20003 对应第几列
    print("经度 111.20003 落在列", ds.index(111.20003, 1.19)[1])
    band2 = ds.read(2)
    print("绿波段左半均值", band2[:, :120].mean(), "右半均值", band2[:, 120:].mean())

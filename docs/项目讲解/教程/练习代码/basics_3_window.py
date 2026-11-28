"""技术入门课第 3 课练习：窗口读取、外扩缓冲与金字塔。

运行：.venv/Scripts/python.exe docs/项目讲解/教程/练习代码/basics_3_window.py
第一次运行会在 tmp/practice/ 生成一张约 16 MB 的测试图；每次运行都会重建它，所以结果可重复。
"""
import time
from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.transform import from_origin
from rasterio.windows import Window

big = Path("tmp/practice/big.tif")
big.parent.mkdir(parents=True, exist_ok=True)
# 造一张 4096 x 4096 的单波段图，按 256 x 256 的内部块存储（与本园影像相同的块大小）
data = (np.random.default_rng(0).random((4096, 4096)) * 255).astype("uint8")
with rasterio.open(big, "w", driver="GTiff", width=4096, height=4096, count=1,
                   dtype="uint8", tiled=True, blockxsize=256, blockysize=256,
                   crs="EPSG:32649", transform=from_origin(0, 0, 0.033, 0.033)) as ds:
    ds.write(data, 1)

with rasterio.open(big) as ds:
    print("内部块", ds.block_shapes[0], "金字塔层", ds.overviews(1))
    # 1) 只读左上角 512 x 512：不会把整张图读进内存
    a = ds.read(1, window=Window(col_off=0, row_off=0, width=512, height=512))
    print("窗口读出的形状", a.shape)

    # 2) 一块"核心区" + 向外 128 像素的缓冲区，贴边时夹到影像范围内
    def buf_window(row, col, size, overlap):
        r0, c0 = max(0, row - overlap), max(0, col - overlap)
        r1, c1 = min(ds.height, row + size + overlap), min(ds.width, col + size + overlap)
        return Window(c0, r0, c1 - c0, r1 - r0)

    print("左上角瓦片的读取窗口", buf_window(0, 0, 2048, 128))
    print("右下角瓦片的读取窗口", buf_window(2048, 2048, 2048, 128))

    # 3) 缩略图：没有金字塔时，只能全分辨率读出再缩小
    t = time.perf_counter()
    ds.read(1, out_shape=(64, 64), resampling=Resampling.average)
    print("无金字塔读 64x64 缩略图耗时 %.1f ms" % ((time.perf_counter() - t) * 1000))

# 4) 建金字塔（写进文件内部），再读同样的缩略图
with rasterio.open(big, "r+") as ds:
    ds.build_overviews([2, 4, 8, 16, 32, 64], Resampling.average)
with rasterio.open(big) as ds:
    print("建好后金字塔层", ds.overviews(1))
    t = time.perf_counter()
    ds.read(1, out_shape=(64, 64), resampling=Resampling.average)
    print("有金字塔读 64x64 缩略图耗时 %.1f ms" % ((time.perf_counter() - t) * 1000))
print("建金字塔后文件 %.1f MB（原始像素 %.1f MB）" % (big.stat().st_size / 1e6, 4096 * 4096 / 1e6))

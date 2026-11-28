"""技术入门课第 2 课练习：同一个方块，在经纬度里和在 UTM 里算面积。

运行：.venv/Scripts/python.exe docs/项目讲解/教程/练习代码/basics_2_crs.py
"""
import numpy as np
import shapely
from pyproj import Geod, Transformer
from shapely.geometry import box

# 东经 111.2°、北纬 1.19° 附近一个 0.001° x 0.001° 的方块
sq = box(111.2, 1.19, 111.201, 1.191)
print("经纬度里的 .area（单位是平方度，没有物理意义）=", sq.area)

# 做法 A：用"1 度 = 111,320 米"常数硬换
const = 111320.0
area_const = sq.area * const * const
print("常数换算面积 m² =", round(area_const, 1))

# 做法 B：投影到 UTM 49N（EPSG:32649，本项目的 TARGET_CRS）再算
to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True)
sq_utm = shapely.transform(sq, lambda xy: np.column_stack(to_utm.transform(xy[:, 0], xy[:, 1])))
print("UTM 面积 m² =", round(sq_utm.area, 1))

# 做法 C：椭球面上的大地测量面积（当作裁判）
geod = Geod(ellps="WGS84")
area_geod = abs(geod.geometry_area_perimeter(sq)[0])
print("大地测量面积 m² =", round(area_geod, 1))

print("常数法比大地测量偏大 %.2f%%" % ((area_const / area_geod - 1) * 100))
print("UTM 比大地测量偏差 %.3f%%" % ((sq_utm.area / area_geod - 1) * 100))

# 纬度 1.19° 处每度多少米（为什么常数不准）
_, _, d_lat = geod.inv(111.2, 1.19, 111.2, 1.20)
_, _, d_lon = geod.inv(111.2, 1.19, 111.21, 1.19)
print("此处 1° 纬度 = %.0f m，1° 经度 = %.0f m" % (d_lat * 100, d_lon * 100))

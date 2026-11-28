"""技术入门课第 4 课练习：树冠掩膜 -> 空地掩膜 -> 开运算 -> 多边形。

运行：.venv/Scripts/python.exe docs/项目讲解/教程/练习代码/basics_4_mask.py
"""
import numpy as np
from rasterio import features
from rasterio.transform import from_origin
from scipy import ndimage as ndi
from shapely.geometry import shape

px = 0.1                                  # 每像素 0.1 m，便于心算
canopy = np.ones((200, 300), dtype=bool)  # 先全是树冠
canopy[20:80, 20:80] = False              # 空地 A：6 m x 6 m 的方块
canopy[20:80, 120:180] = False            # 空地 B：同样大小
canopy[45:55, 80:120] = False             # A 与 B 之间一条 1 m 宽、4 m 长的"细颈"
canopy[150:153, 10:290] = False           # 一条 0.3 m 宽、28 m 长的行间缝
gap = ~canopy                             # 取补集：不是树冠的地方就是空地候选

lab, n = ndi.label(gap)
sizes = ndi.sum(gap, lab, range(1, n + 1)) * px * px
print("开运算前连通块数", n, " 各块面积 m²", [round(float(s), 1) for s in sizes])

# 开运算：先腐蚀再膨胀。圆盘结构元半径 r 像素，宽度 < 2r 的部分会被抹掉
r = 8                                     # 0.8 m -> 断开宽度 < 1.6 m 的细颈
yy, xx = np.ogrid[-r:r + 1, -r:r + 1]
disk = xx * xx + yy * yy <= r * r
opened = ndi.binary_opening(gap, structure=disk)
lab2, n2 = ndi.label(opened)
sizes2 = ndi.sum(opened, lab2, range(1, n2 + 1)) * px * px
print("开运算后连通块数", n2, " 各块面积 m²", [round(float(s), 1) for s in sizes2])

transform = from_origin(0, 20, px, px)    # 左上角 (0, 20) 米
polys = [shape(g) for g, _v in features.shapes(opened.astype("uint8"), mask=opened,
                                                transform=transform)]
for i, p in enumerate(sorted(polys, key=lambda q: q.bounds[0])):
    print("多边形 %d：面积 %.1f m²，外接框 %s" % (i, p.area, tuple(round(v, 1) for v in p.bounds)))

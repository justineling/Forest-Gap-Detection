"""技术入门课第 5 课练习：被瓦片切成两半的空地，怎样缝回去。

运行：.venv/Scripts/python.exe docs/项目讲解/教程/练习代码/basics_5_geom.py
"""
import shapely
from shapely.geometry import Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

gap = Polygon([(90, 10), (130, 10), (130, 40), (90, 40)])   # 40 x 30 = 1200 m² 的空地
left_core, right_core = box(0, 0, 100, 100), box(100, 0, 200, 100)

# 1) 每块瓦片只保留落在自己核心区里的部分（矩形裁剪）
a = shapely.clip_by_rect(gap, *left_core.bounds)
b = shapely.clip_by_rect(gap, *right_core.bounds)
print("左半面积", a.area, " 右半面积", b.area, " 两半相加", a.area + b.area)

# 2) 并集缝合：缝上的顶点坐标都等于 x=100，两边完全相等，能合成一块
m = unary_union([a, b])
print("缝合后类型", m.geom_type, " 面积", m.area)

# 3) 旧做法：两块瓦片各把整块空地输出一次，面积算两遍
print("各算一遍的合计", gap.area * 2)

# 4) 无效几何：自交的"8 字形"，直接算面积得到错误答案
bow = Polygon([(0, 0), (10, 10), (10, 0), (0, 10)])
print("8 字形 is_valid =", bow.is_valid, " .area =", bow.area)
fixed = shapely.make_valid(bow)
print("修复后类型", fixed.geom_type, " 面积", fixed.area,
      " 块数", len(getattr(fixed, "geoms", [fixed])))

# 5) 空间索引：在 1 万个小方块里找和查询框相交的
boxes = [box(x, y, x + 1, y + 1) for x in range(0, 200, 2) for y in range(0, 200, 2)]
tree = STRtree(boxes)
hits = tree.query(box(10, 10, 15, 15))
print("方块总数", len(boxes), " 索引候选", len(hits))

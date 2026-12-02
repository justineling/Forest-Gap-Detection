"""构建过程课第 4 课练习：给交付文件"对账"——逐块相加是否等于并集、多边形之间有没有重叠。

运行（仓库根目录）：
    .venv/Scripts/python.exe docs/项目讲解/教程/练习代码/build_4_overlap.py [结果文件]
默认读 output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson（冻结测试基线，兼容旧名 output/_baseline/wgr17-final-gaps.geojson；均没有时换成 output/<job>/<job>-gaps.geojson）。
"""
import json
import sys
from pathlib import Path

import numpy as np
import shapely
from pyproj import Transformer
from shapely.geometry import shape
from shapely.ops import unary_union
from shapely.strtree import STRtree

default_path = next(
    (p for p in (
        Path("output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson"),
        Path("output/_baseline/wgr17-final-gaps.geojson"),
    ) if p.exists()),
    Path("output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson"),
)
path = Path(sys.argv[1]) if len(sys.argv) > 1 else default_path
obj = json.loads(path.read_text(encoding="utf-8"))
# 正式结构是 blocks[].gaps，没有顶层 features（desktop/README.md 已知坑第 9 条）
feats = [g for b in obj["blocks"] for g in b["gaps"]]
to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True)


def utm(geom):
    return shapely.transform(shape(geom), lambda xy: np.column_stack(to_utm.transform(xy[:, 0], xy[:, 1])))


gap_classes = {"open_patch", "vacant_slot", "uncertain", "alley_gap"}
gaps = [utm(f["geometry"]) for f in feats if f["properties"]["class"] in gap_classes]
print("要素总数", len(feats), " 空地四类", len(gaps))

total = sum(g.area for g in gaps)
union = unary_union(gaps).area
print("空地四类 逐块相加 %.0f m² / 并集 %.0f m² / 差 %.0f m²" % (total, union, total - union))

tree = STRtree(gaps)
pairs = 0
ov = 0.0
for i, g in enumerate(gaps):
    for j in tree.query(g):
        if j <= i:
            continue
        a = g.intersection(gaps[j]).area
        if a > 1.0:                      # 与评审文档口径一致：只数 > 1 m² 的重叠
            pairs += 1
            ov += a
print("互相重叠（> 1 m²）的多边形对", pairs, " 重叠面积 %.1f m²" % ov)
seam = sum(1 for f in feats if f["properties"].get("seam_pieces"))
print("由跨缝碎块缝合而成的要素", seam)

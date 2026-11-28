# -*- coding: utf-8 -*-
"""执行单第 14 节：检测侧按位置选 UTM 带，全链路共用一个工作投影。

守的问题
--------
早期检测把 EPSG:32649 写死，放样 / 导出却按要素位置推导带号。本园（111.2°E）
两边恰好都是 49 带，所有测试都过；换到马来半岛（101.7°E，47 带）：

  - 检测写出的 `lattice_origin_utm` 是 49 带数值，
  - 放样把多边形投到 47 带，却把 49 带的原点数值当 47 带原点用，
  - 格网是周期性的，点不会飞出几百公里，但**相位基本随机**（可错开半个株距）。

本测试只用合成数据，秒级，进 check_all --fast。

  A. 影像中心 → 当地 UTM 带（北 / 南半球、地理 / 投影坐标系、无坐标系兜底）
  B. `grid_crs()` 的三种情况（新结果 / 旧结果 / 无格网）
  C. 跨带放样：新结果在 47 带、旧结果在 32649 下，放样点都必须落在格点上；
     反例：旧结果若按位置推导成 47 带，放样点会离开格点（这正是 14.2 的 bug）
  D. ROI 的 GeoJSON 写了别的 UTM 带（32647）时不再被当成经纬度
  E. 工作投影进入检测：`image_bounds_utm` 与 `set_work_crs_from_raster` 一致
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8")

import numpy as np  # noqa: E402
import rasterio  # noqa: E402
from rasterio.io import MemoryFile  # noqa: E402
from rasterio.transform import from_origin  # noqa: E402
from pyproj import Transformer  # noqa: E402
from shapely.geometry import box, mapping  # noqa: E402
from shapely.ops import transform as shp_transform  # noqa: E402

import detect as D  # noqa: E402
import planting_points as PP  # noqa: E402
from grid_prior import GridModel  # noqa: E402

WGS84 = "EPSG:4326"
ok_n = fail_n = 0


def chk(cond: bool, msg: str, detail: str = "") -> None:
    global ok_n, fail_n
    if cond:
        ok_n += 1
        print(f"  [OK  ] {msg}" + (f"  ({detail})" if detail else ""))
    else:
        fail_n += 1
        print(f"  [FAIL] {msg}" + (f"  ({detail})" if detail else ""))


def mem_raster(crs, x0: float, y0: float, res: float, n: int = 64):
    mf = MemoryFile()
    ds = mf.open(driver="GTiff", width=n, height=n, count=1, dtype="uint8",
                 crs=crs, transform=from_origin(x0, y0, res, res))
    ds.write(np.zeros((1, n, n), dtype=np.uint8))
    return mf, ds


# ---------------------------------------------------------------- A
print("\nA. 影像中心 → 当地 UTM 带")
for lon, lat, want in ((111.2, 1.18, "EPSG:32649"),
                       (101.7, 3.14, "EPSG:32647"),
                       (107.6, -6.9, "EPSG:32748")):
    mf, ds = mem_raster(WGS84, lon, lat, 1e-5)
    got = D.utm_crs_for_raster(ds)
    chk(got == want, f"地理坐标影像 ({lon}, {lat}) → {want}", got)
    ds.close(); mf.close()

mf, ds = mem_raster("EPSG:32647", 400000.0, 350000.0, 0.05)
got = D.utm_crs_for_raster(ds)
chk(got == "EPSG:32647", "投影坐标影像（32647 下的影像）→ 32647", got)
ds.close(); mf.close()

mf, ds = mem_raster(None, 0.0, 0.0, 1.0)
got = D.utm_crs_for_raster(ds)
chk(got == D.TARGET_CRS, "无坐标系 → 兜底 32649", got)
ds.close(); mf.close()

# ---------------------------------------------------------------- B
print("\nB. grid_crs()：新结果 / 旧结果 / 无格网")
chk(PP.grid_crs({"crs": "EPSG:32647", "origin_x_m": 1.0}) == "EPSG:32647", "新结果：用 grid.crs")
chk(PP.grid_crs({"origin_x_m": 1.0}) == "EPSG:32649", "旧结果（无 crs、有原点）：按 32649 解释")
chk(PP.grid_crs({}) is None, "空格网：交给调用方按位置推导")
chk(PP.grid_crs(None) is None, "无格网：None")

# ---------------------------------------------------------------- C
print("\nC. 跨带放样：放样点必须落在格点上（101.7°E，3.14°N）")
LON, LAT = 101.7, 3.14
PITCH, ROW, AZ = 8.45, 7.32, 30.0


def scenario(lattice_crs: str, grid_dict_crs: str | None, call_crs: str | None):
    """在 lattice_crs 下建格网与一块 60×60 m 连片空地，返回 (点数, 离格点最大距离 m)。"""
    to_l = Transformer.from_crs(WGS84, lattice_crs, always_xy=True)
    to_w = Transformer.from_crs(lattice_crs, WGS84, always_xy=True)
    ox, oy = to_l.transform(LON, LAT)
    g = GridModel(plant_pitch_m=PITCH, row_pitch_m=ROW, skew_offset_m=PITCH / 2,
                  origin_x_m=ox, origin_y_m=oy, row_azimuth_deg=AZ,
                  quality=0.9, method="test", density_per_ha=1e4 / (PITCH * ROW))
    # 局部相位原点 = 一个真实格点（与检测写法一致：lattice_origin_utm 是 lattice_crs 数值）
    lo = g.node_at(3, 2)
    sq = box(ox + 20, oy + 20, ox + 80, oy + 80)
    feat = {"type": "Feature", "geometry": mapping(shp_transform(to_w.transform, sq)),
            "properties": {"gap_id": "G1", "class": "open_patch",
                           "lattice_origin_utm": [lo[0], lo[1]],
                           "lattice_origin_lonlat": list(to_w.transform(*lo))}}
    gd = {**g.to_dict()}
    if grid_dict_crs:
        gd["crs"] = grid_dict_crs
    target = call_crs if call_crs is not None else PP.grid_crs(gd)
    res = PP.generate_planting_points([feat], g, clearance_m=0.5, target_crs=target)
    worst = 0.0
    for p in res["points"]:
        x, y = to_l.transform(p["lon"], p["lat"])
        worst = max(worst, g.xy_to_grid(x, y)[2])
    return len(res["points"]), worst


n, w = scenario("EPSG:32647", "EPSG:32647", None)
chk(n > 0 and w < 0.01, "新结果（检测在 47 带、grid.crs=32647）：点在格点上", f"{n} 点，最大 {w*100:.3f} cm")
n, w = scenario("EPSG:32649", None, None)
chk(n > 0 and w < 0.01, "旧结果（检测按 32649、无 grid.crs）：按 32649 解释，点在格点上",
    f"{n} 点，最大 {w*100:.3f} cm")
n, w = scenario("EPSG:32649", None, "EPSG:32647")
chk(n > 0 and w > 0.5, "反例：旧结果若按位置推导成 47 带，点会离开格点（14.2 的 bug）",
    f"{n} 点，最大 {w:.2f} m")

# ---------------------------------------------------------------- D
print("\nD. ROI 写了别的 UTM 带")
import process_image as PI  # noqa: E402

to47 = Transformer.from_crs(WGS84, "EPSG:32647", always_xy=True)
cx, cy = to47.transform(LON, LAT)
roi = {"type": "FeatureCollection",
       "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::32647"}},
       "features": [{"type": "Feature", "properties": {},
                     "geometry": mapping(box(cx - 50, cy - 50, cx + 50, cy + 50))}]}
with tempfile.TemporaryDirectory() as td:
    rp = Path(td) / "roi.geojson"
    rp.write_text(json.dumps(roi), encoding="utf-8")
    geom, info = PI.load_roi(str(rp), WGS84)
c = geom.centroid
chk(info["src_crs"] == "EPSG:32647", "识别 urn:ogc:def:crs:EPSG::32647", info["src_crs"])
chk(abs(c.x - LON) < 1e-3 and abs(c.y - LAT) < 1e-3, "转回经纬度后落在原位置",
    f"({c.x:.5f}, {c.y:.5f})")

# ---------------------------------------------------------------- E
print("\nE. 工作投影进入检测")
mf, ds = mem_raster(WGS84, LON, LAT, 1e-5)
D.set_work_crs_from_raster(ds)
chk(PI.work_crs() == "EPSG:32647", "process_image 与 detect 共用同一个工作投影", PI.work_crs())
bx = PI.image_bounds_utm(ds)
# 101.7°E 离 47 带中央经线（99°E）2.7°，东坐标约 80 万米；用 49 带会是约 -26 万米
chk(bx is not None and abs(bx[0] - cx) < 10.0, "image_bounds_utm 用当地带（与 32647 下的东坐标一致）",
    f"x0={bx[0]:.0f}，期望 {cx:.0f}" if bx else "None")
ds.close(); mf.close()
D.set_work_crs(None)
chk(D.work_crs() == D.TARGET_CRS, "set_work_crs(None) 回到兜底")

print(f"\n{'✅' if fail_n == 0 else '❌'} 通过 {ok_n}，失败 {fail_n}")
sys.exit(0 if fail_n == 0 else 1)

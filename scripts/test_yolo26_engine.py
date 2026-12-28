# -*- coding: utf-8 -*-
"""YOLO26 树心安全区空地推算引擎单元测试（Slice B2）。

纯合成三角形油棕林几何、零大影像依赖、秒级运行。守住的核心性质：
1. 满株健康林（10×10 株等边三角形，株距 8.6 m）→ 0 块空地（无瑞士奶酪碎洞）；
2. 扣掉正中 1 棵树 → 检出 1 块空地（约 40~55 m²），质心对准缺株位且与所有活树零碰撞；
3. 扣掉 3×3 共 9 棵树 → 检出 1 块连片空地，由树心直接拟合出株距≈8.6 m 格网，
   放样排坑找回缺株点且 0 撞树；
4. 叠加第 3 片手画排水沟（as="water"）→ 跨沟空地被硬切开且与水体零重叠、沟内 0 放样点。

跑法：.venv/Scripts/python.exe -X utf8 scripts/test_yolo26_engine.py
"""
from __future__ import annotations

import copy
import json
import math
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from pyproj import Transformer
from shapely.geometry import Point, box, mapping, shape
from shapely.ops import transform as shp_transform

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import planting_points as PP  # noqa: E402
import process_image as PI  # noqa: E402
import yolo26_engine as YE  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")
failures = 0
TMP = ROOT / ".tmp" / "test_yolo26_engine"
TMP.mkdir(parents=True, exist_ok=True)


def check(ok: bool, label: str, detail: str = "") -> None:
    global failures
    print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{'  ·  ' + detail if detail else ''}")
    if not ok:
        failures += 1


def make_triangular_grove(
    ox: float, oy: float, nx: int, ny: int, pitch: float = 8.6
) -> tuple[list[tuple[int, int, float, float]], object]:
    """生成规则等边三角形油棕林树心与内缩边界（避开外圈半株边）。"""
    row_h = pitch * math.sin(math.radians(60.0))
    pts = []
    for iy in range(ny):
        for ix in range(nx):
            x = ox + ix * pitch + (iy % 2) * (pitch * 0.5)
            y = oy + iy * row_h
            pts.append((ix, iy, x, y))
    # 内缩半个株距作为有效林内边界
    roi = box(ox + pitch * 0.6, oy + row_h * 0.6, ox + (nx - 1.1) * pitch, oy + (ny - 1.6) * row_h)
    return pts, roi


def main() -> int:
    OX, OY = 522500.0, 130500.0
    PITCH = 8.6
    R_SAFE = YE.auto_safety_radius_m(PITCH)
    check(abs(R_SAFE - 4.472) < 0.01, "等边株距 8.6 m 自动推导安全半径 ≈ 4.47 m", f"R_safe={R_SAFE}")

    # ------------------------------------------------------------------
    print("\n[1] 满株健康油棕林 → 0 块空地（健康林间无瑞士奶酪碎洞）")
    all_pts, roi_full = make_triangular_grove(OX, OY, 12, 12, PITCH)
    xy_full = np.array([[x, y] for _, _, x, y in all_pts], dtype=np.float64)
    gaps_full = YE.compute_safety_zone_gaps(roi_full, xy_full, R_SAFE, min_area_sqm=30.0)
    check(len(gaps_full) == 0, "满株林空地数 = 0", f"gaps={len(gaps_full)}")

    # ------------------------------------------------------------------
    print("\n[2] 缺失单株油棕（正中缺 1 棵）→ 检出 1 块空地且对准缺株中心")
    miss1 = (5, 5)
    miss1_xy = next((x, y) for ix, iy, x, y in all_pts if (ix, iy) == miss1)
    xy_m1 = np.array([[x, y] for ix, iy, x, y in all_pts if (ix, iy) != miss1], dtype=np.float64)
    gaps_m1 = YE.compute_safety_zone_gaps(roi_full, xy_m1, R_SAFE, min_area_sqm=30.0)
    check(len(gaps_m1) == 1, "缺 1 株检出恰好 1 块空地", f"gaps={len(gaps_m1)}")
    if gaps_m1:
        g0 = gaps_m1[0]
        dist_c = g0.centroid.distance(Point(*miss1_xy))
        min_tree_d = min(g0.distance(Point(x, y)) for x, y in xy_m1)
        check(30.0 <= g0.area <= 75.0 and dist_c < 0.3,
              "单株空地面积合理且质心紧贴真实缺株位", f"area={g0.area:.1f} m², err={dist_c:.2f} m")
        check(min_tree_d >= R_SAFE - 0.6,
              "空地多边形与所有周围活树保持安全距离", f"min_dist={min_tree_d:.2f} m")

    # ------------------------------------------------------------------
    print("\n[3] 缺失 3×3 成片（9 棵）→ 树心直接拟合格网 + 放样排坑零撞树")
    big_pts, roi_big = make_triangular_grove(OX, OY, 18, 18, PITCH)
    missing_set = {(ix, iy) for ix in range(7, 10) for iy in range(7, 10)}
    xy_m9 = np.array([[x, y] for ix, iy, x, y in big_pts if (ix, iy) not in missing_set], dtype=np.float64)
    args = SimpleNamespace(
        prior_pitch_m=8.45, target_density=150.0, min_area=30.0,
        node_tol_ratio=0.35, elongate_ratio=2.2, min_coverage_for_slot=0.15,
        allow_off_row=False, forest_mask="", zones="", no_landcover=True,
        no_point_anchor=False, anchor_slot_ratio=0.60,
    )
    grid, _rep = YE.build_grid_from_tree_centers(xy_m9, args, say=lambda *a, **k: None)
    check(abs(grid.plant_pitch_m - PITCH) < 0.15 and getattr(args, "_lattice_tops", None) is not None,
          "直接从树心拟合出等边三角形株距（无需 CHM）", f"pitch={grid.plant_pitch_m:.3f} m vs {PITCH}")

    gaps_m9 = YE.compute_safety_zone_gaps(roi_big, xy_m9, R_SAFE, min_area_sqm=30.0)
    check(len(gaps_m9) == 1 and gaps_m9[0].area > 400.0,
          "3×3 缺株检出 1 块连片空地", f"n={len(gaps_m9)}, area={gaps_m9[0].area if gaps_m9 else 0:.1f} m²")

    to_ll = Transformer.from_crs(PI.work_crs(), "EPSG:4326", always_xy=True).transform
    feats = [
        PI._gap_feature("Y26-0001", p, float(p.area),
                        PI.classify_gaps([PI.gap_geometry(p, "Y26-0001", float(p.area))], grid)[0],
                        shp_transform(to_ll, p))
        for p in gaps_m9
    ]
    pts_res = PP.generate_planting_points(feats, grid, clearance_m=0.5, target_crs=PI.work_crs())
    n_pts = len(pts_res["points"])
    # 校验所有放样点都不撞到任何活树（距活树 ≥ 4.0 m）
    collisions = 0
    for pt in pts_res["points"]:
        dmin = float(np.min(np.hypot(xy_m9[:, 0] - pt["utm_x"], xy_m9[:, 1] - pt["utm_y"])))
        if dmin < 4.0:
            collisions += 1
    check(7 <= n_pts <= 10 and collisions == 0,
          "连片空地放样排坑精准找回缺株点且 0 撞树", f"pts={n_pts}/9, collisions={collisions}")

    # ------------------------------------------------------------------
    print("\n[4] 叠加第 3 片手画排水沟（as=water）→ 硬切空地且沟内 0 放样点")
    gx0, gy0, gx1, gy1 = gaps_m9[0].bounds
    ymid = (gy0 + gy1) * 0.5
    ditch_utm = box(gx0 - 5.0, ymid - 2.0, gx1 + 5.0, ymid + 2.0)
    ditch_ll = shp_transform(to_ll, ditch_utm)
    z_path = TMP / "ditch.geojson"
    z_path.write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [{
            "type": "Feature", "geometry": mapping(ditch_ll),
            "properties": {"zone_id": "X1", "kind": "exclude", "as": "water"},
        }],
    }), encoding="utf-8")
    args.zones = str(z_path)
    out_feats, _cnt, _area = PI.finalize_features(copy.deepcopy(feats), grid, args, "EPSG:4326", say=lambda *a, **k: None)
    waters = [f for f in out_feats if f["properties"]["class"] == "water"]
    pts_after = PP.generate_planting_points(out_feats, grid, clearance_m=0.5, target_crs=PI.work_crs())
    in_ditch = sum(1 for pt in pts_after["points"] if ditch_utm.contains(Point(pt["utm_x"], pt["utm_y"])))
    check(len(waters) == 1 and in_ditch == 0,
          "YOLO26 引擎与第 3 片水体分区无缝联动，沟内 0 放样点",
          f"water={len(waters)}, pts_after={len(pts_after['points'])}, in_ditch={in_ditch}")

    # ------------------------------------------------------------------
    print("\n[5] 野生森林开关（--forest-mode exclude vs include）")
    fmask_ll = shp_transform(to_ll, box(gx0 - 5.0, gy0 - 5.0, gx1 + 5.0, gy1 + 5.0))
    fm_path = TMP / "forest-mask.geojson"
    fm_path.write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "geometry": mapping(fmask_ll), "properties": {"area_ha": 0.1}}],
    }), encoding="utf-8")
    args_ex = SimpleNamespace(**vars(args))
    args_ex.zones = ""
    args_ex.forest_mask = str(fm_path)
    args_ex.forest_mode = "exclude"
    out_ex, _, _ = PI.finalize_features(copy.deepcopy(feats), grid, args_ex, "EPSG:4326", say=lambda *a, **k: None)
    n_def_ex = sum(1 for f in out_ex if f["properties"]["class"] in ("open_patch", "vacant_slot"))
    n_undev_ex = sum(1 for f in out_ex if f["properties"]["class"] == "undeveloped")

    args_in = SimpleNamespace(**vars(args))
    args_in.zones = ""
    args_in.forest_mask = str(fm_path)
    args_in.forest_mode = "include"
    out_in, _, _ = PI.finalize_features(copy.deepcopy(feats), grid, args_in, "EPSG:4326", say=lambda *a, **k: None)
    n_def_in = sum(1 for f in out_in if f["properties"]["class"] in ("open_patch", "vacant_slot"))
    n_undev_in = sum(1 for f in out_in if f["properties"]["class"] == "undeveloped")
    check(n_def_ex == 0 and n_undev_ex >= 1 and n_def_in >= 1 and n_undev_in == 0,
          "exclude 剔除森林为 undeveloped，include 无视森林掩膜保留可补种",
          f"exclude=(def:{n_def_ex},undev:{n_undev_ex}) include=(def:{n_def_in},undev:{n_undev_in})")

    # ------------------------------------------------------------------
    print("\n[6] GPS 小苗安全区融合（含 1.2 m 手持 GPS 抖动 → 不重种小苗且不误压隔壁真缺株）")
    # 在 3×3 缺株空地正中 (8,8) 处放入 1 株带 1.17 m 偏移的 GPS 小苗
    mid_m9_xy = next((x, y) for ix, iy, x, y in big_pts if (ix, iy) == (8, 8))
    seedling_xy = np.array([[mid_m9_xy[0] + 1.1, mid_m9_xy[1] - 0.4]], dtype=np.float64)
    gaps_with_s = YE.compute_safety_zone_gaps(
        roi_big, xy_m9, R_SAFE,
        extra_points_utm=seedling_xy, extra_radius_m=R_SAFE,
        min_area_sqm=30.0,
    )
    feats_s = [
        PI._gap_feature(f"S{i}", p, float(p.area),
                        YE.classify_gaps([YE.gap_geometry(p, f"S{i}", float(p.area))], grid)[0],
                        shp_transform(to_ll, p))
        for i, p in enumerate(gaps_with_s, 1)
    ]
    pts_s = PP.generate_planting_points(feats_s, grid, clearance_m=0.5, target_crs=PI.work_crs())
    n_pts_s = len(pts_s["points"])
    hit_seedling = sum(
        1 for pt in pts_s["points"]
        if math.hypot(pt["utm_x"] - seedling_xy[0, 0], pt["utm_y"] - seedling_xy[0, 1]) < 4.0
    )
    check(
        hit_seedling == 0 and 6 <= n_pts_s <= 8,
        "小苗周边 0 重复补种点，且其余 8 个相邻真缺株位正常保留",
        f"pts_after_1_seedling={n_pts_s}/8, hit_seedling={hit_seedling}",
    )

    shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{'全部通过' if failures == 0 else f'失败 {failures} 项'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

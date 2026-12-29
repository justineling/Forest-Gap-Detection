# -*- coding: utf-8 -*-
"""YOLO26 树心安全区空地推算引擎单元测试（Slice B2）。

纯合成三角形油棕林几何、零大影像依赖、秒级运行。守住的核心性质：
1. 满株健康林（10×10 株等边三角形，株距 8.6 m）→ 0 块空地（无瑞士奶酪碎洞）；
2. 扣掉正中 1 棵树 → 检出 1 块空地（约 40~55 m²），质心对准缺株位且与所有活树零碰撞；
3. 扣掉 3×3 共 9 棵树 → 检出 1 块连片空地，由树心直接拟合出株距≈8.6 m 格网，
   放样排坑找回缺株点且 0 撞树；
4. 叠加第 3 片手画排水沟（as="water"）→ 跨沟空地被硬切开且与水体零重叠、沟内 0 放样点；
7. 图斑外形规整只改边线：锯齿 / 尖角 / 林中小洞被修掉，但补种点、类别、编号不变，窄沟不消失、不越界；
10. 空地里 1~2 米宽的排水沟被认出并让开，枯枝堆影子和小路不误认；没有沟时结果一字不差。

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

import cv2
import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString, Point, Polygon, box, mapping, shape
from shapely.ops import transform as shp_transform
from shapely.ops import unary_union

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import narrow_ditches as ND  # noqa: E402
from grid_prior import GridModel  # noqa: E402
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

    # ------------------------------------------------------------------
    print("\n[7] 图斑外形规整（水体 / 办公区锯齿、单株空缺尖角、野生林小洞）")
    # 7a. 斜向排水沟按 0.35 m 像素描边 → 阶梯锯齿 + 碎洞；规整后顶点大减、碎洞消失、范围基本不变
    px = 0.35
    cells = [box(OX + i * px, OY + j * px, OX + (i + 1) * px, OY + (j + 1) * px)
             for i in range(110) for j in range(110)
             if abs((i - j) * px) < 4.0 and not (50 <= i <= 53 and 50 <= j <= 53)]
    jag = YE.unary_union(cells)
    area_all = box(OX - 10, OY - 10, OX + 60, OY + 60)
    tidy = YE.tidy_mask_polygons("water", [jag], target_utm=area_all, min_area_sqm=30.0)
    n0, n1 = len(jag.exterior.coords), sum(len(q.exterior.coords) for q in tidy)
    iou = tidy[0].intersection(jag).area / tidy[0].union(jag).area if tidy else 0.0
    check(len(tidy) == 1 and n1 * 5 < n0 and not tidy[0].interiors and iou > 0.85,
          "锯齿水沟拉直、碎洞填平，范围基本不变", f"顶点 {n0} → {n1}, IoU={iou:.2f}")
    # 7b. 0.8 m 宽的细沟会被去刺步骤磨没 —— 必须保留原形；规整结果不越出检测范围
    thin = box(OX, OY, OX + 60, OY + 0.8)
    kept = YE.tidy_mask_polygons("water", [thin], target_utm=area_all, min_area_sqm=30.0)
    # 面积刚过 30 m² 门槛的小水沟：去刺会把它磨到门槛以下，不能因此整块丢掉
    small = YE.shp_transform(lambda x, y: (x + 0.5 * y - 0.5 * OY, y), box(OX, OY, OX + 1.8, OY + 17.0))
    small_kept = YE.tidy_mask_polygons("water", [small], target_utm=area_all, min_area_sqm=30.0)
    clip = box(OX - 10, OY - 10, OX + 20, OY + 60)
    inside = YE.tidy_mask_polygons("office", [jag], target_utm=clip, min_area_sqm=30.0)
    check(len(kept) == 1 and kept[0].area > 0.85 * thin.area and len(small_kept) == 1 and all(q.difference(clip).area < 1e-6 for q in inside),
          "细沟与小水沟不消失，规整后不越出检测范围", f"kept={len(kept)}+{len(small_kept)}, 小水沟 {small.area:.1f} m²")
    # 7c. 单株空缺：六边形对准原补种点；压不到水体和用户排除区
    slot = YE.compute_safety_zone_gaps(roi_big, np.array(
        [[x, y] for ix, iy, x, y in big_pts if (ix, iy) != (8, 8)]), R_SAFE, min_area_sqm=30.0)[0]
    lab = PI.classify_gaps([PI.gap_geometry(slot, "V1", float(slot.area))], grid)[0]
    lab = {**lab, "class": "vacant_slot", "class_label": PI.CLASS_LABEL_CN["vacant_slot"]}
    f_slot = PI._gap_feature("V1", slot, float(slot.area), lab, shp_transform(to_ll, slot))
    cx, cy = next((x, y) for ix, iy, x, y in big_pts if (ix, iy) == (8, 8))
    f_slot["properties"]["lattice_origin_utm"] = [cx, cy]      # 正式流程里由局部格网相位写入
    ditch = box(cx - 10, cy - 9, cx + 10, cy - 3.2)
    f_water = PI._unplantable_feature("W1", ditch, float(ditch.area), "water", shp_transform(to_ll, ditch))
    allow = box(cx - 50, cy - 50, cx + 3.4, cy + 50)
    to_m = Transformer.from_crs("EPSG:4326", PI.work_crs(), always_xy=True).transform

    def one_point(fs):
        q = PP.generate_planting_points(fs, grid, clearance_m=0.5, target_crs=PI.work_crs())["points"]
        return (q[0]["utm_x"], q[0]["utm_y"]) if len(q) == 1 else (float("nan"), float("nan"))

    free = YE.tidy_small_gap_shapes([f_slot], grid, "EPSG:4326", say=lambda *a, **k: None)[0]
    cut = YE.tidy_small_gap_shapes([f_slot, f_water], grid, "EPSG:4326", allowed_utm=allow, say=lambda *a, **k: None)
    g_free = shp_transform(to_m, shape(free["geometry"]))
    g_cut = shp_transform(to_m, shape(cut[0]["geometry"]))
    move = max(math.dist(one_point([f_slot]), one_point([free])), math.dist(one_point([f_slot]), one_point(cut)))
    check(len(g_free.exterior.coords) - 1 <= 8 < len(slot.exterior.coords) - 1 and move < 0.3
          and free["properties"]["gap_id"] == "V1" and free["properties"]["class"] == "vacant_slot"
          and abs(free["properties"]["area_sqm"] - g_free.area) < 0.1,
          "单株空缺改成六边形，补种点、编号、类别不变", f"顶点 {len(slot.exterior.coords) - 1} → {len(g_free.exterior.coords) - 1}, 点位移 {move:.2f} m")
    check(g_cut.intersection(ditch).area < 0.05 and g_cut.difference(allow).area < 0.05,
          "六边形不压水体、不伸进用户排除区", f"压水 {g_cut.intersection(ditch).area:.3f} m²")
    # 原块其实占了相邻两个株位：不能缩成一个六边形，把另一棵真缺的抹掉
    pair = [(x, y) for ix, iy, x, y in big_pts if (ix, iy) in ((8, 8), (9, 8))]
    twin = YE.compute_safety_zone_gaps(roi_big, np.array(
        [[x, y] for ix, iy, x, y in big_pts if (ix, iy) not in ((8, 8), (9, 8))]), R_SAFE, min_area_sqm=30.0)[0]
    f_twin = PI._gap_feature("V2", twin, float(twin.area), lab, shp_transform(to_ll, twin))
    f_twin["properties"]["lattice_origin_utm"] = [cx, cy]
    g_twin = shp_transform(to_m, shape(YE.tidy_small_gap_shapes(
        [f_twin], grid, "EPSG:4326", say=lambda *a, **k: None)[0]["geometry"]))
    check(all(g_twin.contains(Point(*c)) for c in pair) and g_twin.area > 0.8 * twin.area,
          "占两个株位的空缺不缩成一个六边形", f"面积 {twin.area:.0f} → {g_twin.area:.0f} m²")
    # 7d. 野生林：小洞填平，大洞与有 GPS 小苗的洞保留，外边界不动
    ring = lambda x, y, r: list(Point(OX + x, OY + y).buffer(r).exterior.coords)  # noqa: E731
    wood = Polygon(box(OX, OY, OX + 200, OY + 200).exterior.coords, [ring(40, 40, 6), ring(100, 100, 25), ring(160, 160, 6), ring(40, 160, 9.5)])
    filled, n_fill = YE.fill_forest_pinholes([wood], target_utm=box(OX, OY, OX + 200, OY + 200),
                                             tree_points_utm=np.array([[OX + 40.0, OY + 40.0], [OX + 36.0, OY + 160.0],
                                                                       [OX + 44.0, OY + 160.0], [OX + 40.0, OY + 166.0]]),
                                             keep_points_utm=np.array([[OX + 160.0, OY + 160.0]]))
    check(n_fill == 1 and len(filled) == 1 and len(filled[0].interiors) == 3
          and filled[0].exterior.equals(wood.exterior),
          "野生林只填小洞：大片空地、3 株以上成片油棕与 GPS 小苗处保留，外边界不变", f"填平 {n_fill} 个, 剩 {len(filled[0].interiors)} 洞")
    # 7e. 小洞里有一条水沟：沟留着，其余填平，不留碎片
    brook = box(OX + 30, OY + 39, OX + 50, OY + 41)
    wet, _n = YE.fill_forest_pinholes([wood], target_utm=box(OX, OY, OX + 200, OY + 200).difference(brook))
    check(len(wet) == 1 and wet[0].intersection(brook).area < brook.area and wet[0].area > filled[0].area
          and all(Polygon(r).area >= 1.0 for r in wet[0].interiors) and wet[0].exterior.equals(wood.exterior),
          "林中小洞里有水沟时只填沟以外的部分，不产生碎片", f"parts={len(wet)}, 洞={len(wet[0].interiors)}")

    # ------------------------------------------------------------------
    print("\n[8] 水体 / 办公区复查（树影、枯枝地和裸土不能当成水或硬化地）")
    # 造一张 0.1 m/px 的假影像，底色是林下灰褐地；每种地物一块，颜色都能骗过低分辨率快扫
    from rasterio.io import MemoryFile
    rng = np.random.default_rng(20261229)
    side = 1200
    img = np.stack([np.full((side, side), v, np.float32) for v in (112, 104, 92)]) + rng.normal(0, 6, (side, side))
    blocks = {   # 名称: (类别, 行, 列, 高, 宽, RGB, 细纹理强度)
        "树影": ("water", 60, 60, 80, 80, (42, 50, 56), 9.0),
        "水塘": ("water", 60, 300, 80, 80, (42, 50, 56), 0.4),
        "窄沟": ("water", 60, 560, 300, 25, (42, 50, 56), 9.0),
        "分割图认定的水": ("water", 60, 800, 80, 80, (42, 50, 56), 9.0),
        "枯枝地": ("office", 500, 60, 90, 90, (180, 178, 175), 24.0),
        "屋顶": ("office", 500, 300, 90, 90, (225, 225, 222), 14.0),
        "压实场地": ("office", 500, 700, 90, 90, (180, 178, 175), 3.0),
        "树间裸土": ("office", 900, 300, 90, 90, (180, 178, 175), 3.0),
    }
    for _c, r0, c0, h, w, color, rough in blocks.values():
        img[:, r0:r0 + h, c0:c0 + w] = np.array(color, np.float32)[:, None, None] + rng.normal(0, rough, (h, w))
    img = np.clip(img, 1, 255).astype(np.uint8)
    low = cv2.resize(np.transpose(img, (1, 2, 0)), (side // 4, side // 4), interpolation=cv2.INTER_AREA)
    masks = {k: np.zeros(low.shape[:2], bool) for k in ("water", "office")}
    seg = np.zeros(low.shape[:2], np.uint8)
    at = {n: (b[1] // 4 + b[3] // 8, b[2] // 4 + b[4] // 8) for n, b in blocks.items()}
    for name, (c, r0, c0, h, w, _rgb, _t) in blocks.items():
        masks[c][r0 // 4:(r0 + h) // 4, c0 // 4:(c0 + w) // 4] = True
        if name == "分割图认定的水":
            seg[r0 // 4:(r0 + h) // 4, c0 // 4:(c0 + w) // 4] = 5
    palm = at["树间裸土"]

    def palm_dist(rows, cols):
        return np.hypot(np.asarray(rows) - palm[0], np.asarray(cols) - palm[1]) * 0.4

    with MemoryFile() as mf:
        with mf.open(driver="GTiff", width=side, height=side, count=3, dtype="uint8") as dst:
            dst.write(img)
        with mf.open() as ds:
            got = YE.recheck_unplantable_masks(ds, masks, low, 0.4, min_area_sqm=30.0, seg=seg,
                                               palm_dist_m=palm_dist, plant_pitch_m=8.9)
    left = {n: bool(masks[b[0]][at[n]]) for n, b in blocks.items()}
    check(not left["树影"] and left["水塘"] and left["分割图认定的水"],
          "树影放回空地；水塘和分割图认定的水留下", str({k: left[k] for k in ("树影", "水塘", "分割图认定的水")}))
    check(left["窄沟"], "窄沟即使看不到平滑水面也留下", f"窄沟={left['窄沟']}")
    check(not left["枯枝地"] and left["屋顶"], "清场后的枯枝地放回空地；屋顶留下",
          f"枯枝地={left['枯枝地']}, 屋顶={left['屋顶']}")
    check(left["压实场地"] and not left["树间裸土"], "同样平滑的浅色地面：空旷处算压实场地，油棕之间算裸土",
          f"压实场地={left['压实场地']}, 树间裸土={left['树间裸土']}")
    check(got["water"][0] == 1 and got["office"][0] == 2 and abs(got["water"][1] - 64.0) < 1e-6,
          "放回的块数和面积如实报告", str(got))

    # ------------------------------------------------------------------
    print("\n[9] 道路复查（路边清场空地要从路网里切出来，路本身不能断）")
    img = np.full((side, side), 100.0, np.float32) + rng.normal(0, 20, (side, side))
    img = np.stack([img, img, img])
    strips = {   # 名称: (行, 列, 高, 宽, RGB, 细纹理强度)
        "路": (200, 0, 60, side, (225, 220, 210), 3.0),
        "树荫断口": (200, 500, 60, 100, (170, 165, 160), 40.0),      # 10 m 长，光靠两头的路肩接不上
        "路边空地": (260, 100, 200, 200, (180, 176, 170), 26.0),     # 和路连成一块
        "孤立空地": (700, 100, 60, 400, (180, 176, 170), 26.0),
        "碎石路": (850, 0, 50, side, (212, 206, 196), 17.0),         # 粗糙一些，但明显更亮
        "浑水河": (1000, 0, 80, side, (190, 165, 140), 2.0),
    }
    road = np.zeros((side // 4, side // 4), bool)
    for r0, c0, h, w, color, rough in strips.values():
        img[:, r0:r0 + h, c0:c0 + w] = np.array(color, np.float32)[:, None, None] + rng.normal(0, rough, (h, w))
        road[r0 // 4:(r0 + h) // 4, c0 // 4:(c0 + w) // 4] = True
    img = np.clip(img, 1, 255).astype(np.uint8)
    low = cv2.resize(np.transpose(img, (1, 2, 0)), (side // 4, side // 4), interpolation=cv2.INTER_AREA)
    masks = {"road": road.copy()}
    with MemoryFile() as mf:
        with mf.open(driver="GTiff", width=side, height=side, count=3, dtype="uint8") as dst:
            dst.write(img)
        with mf.open() as ds:
            got = YE.recheck_unplantable_masks(ds, masks, low, 0.4, min_area_sqm=30.0)
    kept = {n: float(masks["road"][r0 // 4:(r0 + h) // 4, c0 // 4:(c0 + w) // 4].mean())
            for n, (r0, c0, h, w, _c, _r) in strips.items()}
    info = "，".join(f"{n} {v:.0%}" for n, v in kept.items())
    check(kept["路边空地"] < 0.25 and kept["孤立空地"] == 0.0, "路边和孤立的清场空地都放回，只剩一条路肩", info)
    check(kept["路"] == 1.0 and kept["树荫断口"] == 1.0, "路面完整，短断口照样连着", info)
    check(kept["碎石路"] == 1.0 and kept["浑水河"] == 1.0, "较粗糙但够亮的碎石路、平滑的浑水都留下", info)
    n_px = int((road & ~masks["road"]).sum())
    check(got["road"][0] == 2 and abs(got["road"][1] - n_px * 0.16) < 1.0, "道路放回的块数和面积如实报告", str(got))

    # ------------------------------------------------------------------
    print("\n[10] 细排水沟（认沟、不认影子和小路，补种点让开）")
    from rasterio.transform import from_origin
    from scipy.ndimage import gaussian_filter

    px, n = 0.1, 1700                                  # 170 m 见方，0.1 m 一格
    ox, oy = 522000.0, 131170.0                        # 左上角
    lean = math.radians(20.0)                          # 沟朝北偏东 20°
    xx, yy = np.meshgrid((np.arange(n) + 0.5) * px, -(np.arange(n) + 0.5) * px)
    across = (xx - 85) * math.cos(lean) - (yy + 85) * math.sin(lean)      # 离中心多远（横着沟量）
    along = (xx - 85) * math.sin(lean) + (yy + 85) * math.cos(lean)       # 顺着沟量

    def spot(a, b=0.0):
        """横着沟 a 米、顺着沟 b 米处的坐标。"""
        return (ox + 85 + a * math.cos(lean) + b * math.sin(lean), oy - 85 - a * math.sin(lean) + b * math.cos(lean))

    noise = gaussian_filter(rng.normal(0, 1, (n, n)), 1.0)
    ground = 140.0 + 22.0 * noise / noise.std()
    fine = rng.normal(0, 1.5, (n, n))
    lanes = {"黑水沟": (-40.0, -38.5), "灰水沟": (-10.0, -8.0), "影子": (18.0, 19.8), "枯枝堆": (19.8, 23.0),
             "小路": (45.0, 48.0)}
    wobble = 0.5 * np.sin(along * 0.21) + 0.4 * np.sin(along * 1.13) + 0.3 * np.sin(along * 2.9)   # 枯枝堆边线参差
    scene = ground.copy()
    for name, level in (("黑水沟", 45), ("灰水沟", 138), ("小路", 205)):     # 灰水沟和地面一样亮，只是平滑
        scene = np.where((across >= lanes[name][0]) & (across < lanes[name][1]), level + fine, scene)
    scene = np.where((across >= 18.0 + wobble) & (across < 19.8 + wobble), ground * 0.35, scene)
    scene = np.where((across >= 19.8 + wobble) & (across < 23.0 + wobble), 200 + 2.2 * (ground - 140), scene)
    img = np.clip(np.stack([scene * 1.02, scene, scene * 0.96]), 1, 255).astype(np.uint8)
    utm = "EPSG:32649"
    d_grid = SimpleNamespace(row_azimuth_deg=10.0)      # 从正东逆时针 10°：等价方向里有一个是北偏东 20°
    field = box(ox + 5, oy - 165, ox + 165, oy - 5)
    with MemoryFile() as mf:
        with mf.open(driver="GTiff", width=n, height=n, count=3, dtype="uint8", crs=utm,
                     transform=from_origin(ox, oy, px, px)) as dst:
            dst.write(img)
        with mf.open() as ds:
            ditches = ND.find_narrow_ditches(ds, [field], d_grid, utm, workers=2)
            again = ND.find_narrow_ditches(ds, [field], d_grid, utm, workers=1)
    wet = unary_union(ditches) if ditches else Polygon()
    got = {k: float(np.mean([wet.covers(Point(spot((a + b) / 2, t))) for t in np.arange(-60.0, 60.0, 1.0)]))
           for k, (a, b) in lanes.items()}
    info = "，".join(f"{k} {v:.0%}" for k, v in got.items())
    check(got["黑水沟"] > 0.95 and got["灰水沟"] > 0.95, "比地面暗的沟、和地面一样亮的平滑沟都从头认到尾", info)
    check(got["影子"] < 0.05 and got["枯枝堆"] < 0.05 and got["小路"] < 0.05, "枯枝堆的影子和小路不误认成沟", info)
    length = sum(field.intersection(LineString([spot(a, -200), spot(a, 200)])).length for a in (-39.25, -9.0))
    check(wet.area < 2.4 * length, "沟画得不过宽", f"平均 {wet.area / length:.1f} m（实际 1.5 和 2.0 m）")
    check([p.wkt for p in ditches] == [p.wkt for p in again], "用几个线程结果都一样")

    slot_at = Point(spot(-39.25))                       # 让一个格点正好落在黑水沟里
    m_grid = GridModel(plant_pitch_m=8.9, row_pitch_m=8.9 * math.sin(math.radians(60)), row_azimuth_deg=0.0,
                       skew_offset_m=4.45, origin_x_m=slot_at.x, origin_y_m=slot_at.y, quality=0.9,
                       method="synthetic", density_per_ha=145.0)
    to_ll = Transformer.from_crs(utm, "EPSG:4326", always_xy=True).transform
    from_ll = Transformer.from_crs("EPSG:4326", utm, always_xy=True).transform

    def gap(gid, cls, g):
        return PI._gap_feature(gid, g, float(g.area), {"class": cls, "class_label": cls}, shp_transform(to_ll, g))

    gx, gy = spot(-9.0)                                 # 灰水沟中间，P1 被它斜着切开
    fx, fy = spot(33.0, 20.0)
    base = [gap("P1", "open_patch", box(gx - 20, gy - 40, gx + 20, gy + 40)),
            gap("P2", "vacant_slot", slot_at.buffer(5.0)),
            gap("P3", "open_patch", box(fx - 8, fy - 15, fx + 8, fy + 15))]
    pts0 = PP.generate_planting_points(base, m_grid, clearance_m=0.5, target_crs=utm)["points"]
    out, stat = ND.carve_narrow_ditches(copy.deepcopy(base), ditches, m_grid, "EPSG:4326", say=lambda *_: None)
    pts1 = PP.generate_planting_points(out, m_grid, clearance_m=0.5, target_crs=utm)["points"]
    by = {f["properties"]["gap_id"]: f for f in out}
    near = [wet.distance(Point(p["utm_x"], p["utm_y"])) for p in pts1]
    inside0 = [p for p in pts0 if p["gap_id"] == "P1" and wet.distance(Point(p["utm_x"], p["utm_y"])) < 0.5]
    check(len(inside0) > 0 and min(near) >= 0.49, "原来有点落在沟里，扣掉沟以后离沟都不少于 0.5 m",
          f"原来 {len(inside0)} 个，现在最近 {min(near):.2f} m")
    old = {(round(p["utm_x"], 2), round(p["utm_y"], 2)) for p in pts0 if p["gap_id"] != "P2"}
    new = {(round(p["utm_x"], 2), round(p["utm_y"], 2)) for p in pts1 if p["gap_id"] != "P2"}
    far = {q for q in old if wet.distance(Point(q)) > 2.5}
    check(new <= old and far <= new, "离沟远的点一个不动，也没有凭空多出点", f"{len(old)} → {len(new)}")
    check(sum(p["gap_id"] == "P2" for p in pts1) == 1 and by["P2"]["geometry"]["type"] == "Polygon",
          "格点在沟里的单株空缺挪到沟边，仍是 1 株")
    metric = {k: shp_transform(from_ll, shape(f["geometry"])) for k, f in by.items()}
    check(by["P1"]["geometry"]["type"] == "MultiPolygon" and by["P1"]["properties"]["class"] == "open_patch"
          and all(abs(f["properties"]["area_sqm"] - metric[k].area) < 0.5 and metric[k].is_valid for k, f in by.items()),
          "被沟切开的空地还是同一块，面积跟着更新，图形有效")
    added = [f for f in out if f["properties"]["gap_id"].startswith("Y26-D")]
    check(len(added) == stat["ditches"] > 0 and all(f["properties"]["class"] == "water" for f in added)
          and len(by) == len(out) and by["P3"] == base[2], "沟作为水体画出来，编号不重复，没碰到沟的图斑原样保留")
    same, zero = ND.carve_narrow_ditches(base, [], m_grid, "EPSG:4326", say=lambda *_: None)
    check(same is base and zero["ditches"] == 0, "没有沟时结果一字不差")

    shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{'全部通过' if failures == 0 else f'失败 {failures} 项'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

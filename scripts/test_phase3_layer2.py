#!/usr/bin/env python3
"""Phase 3（Layer 2 点锚定矢量裁剪与多单元预计算加速）回归测试。

纯合成几何 + 基线只读抽检（无基线文件时优雅跳过），不修改 `output/_baseline/`。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from pyproj import Transformer
from shapely.geometry import box, mapping
from shapely.ops import unary_union

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import detect as dt  # noqa: E402
import grid_prior as gp  # noqa: E402
import planting_points as pp  # noqa: E402
import process_image as PI  # noqa: E402
from check_baseline import resolve_baseline_gaps  # noqa: E402

failures = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global failures
    tag = "OK  " if ok else "FAIL"
    print(f"  [{tag}] {label}{f'  ·  {detail}' if detail else ''}")
    if not ok:
        failures += 1


SRC = "EPSG:4326"
UTM = "EPSG:32649"
TO_UTM = Transformer.from_crs(SRC, UTM, always_xy=True)
TO_WGS = Transformer.from_crs(UTM, SRC, always_xy=True)


def _to_wgs(g):
    return PI.shp_transform(lambda x, y, z=None: TO_WGS.transform(x, y), g)


def _pts_set(pts_res: dict) -> list[tuple[float, float]]:
    return sorted((round(float(p["utm_x"]), 6), round(float(p["utm_y"]), 6)) for p in pts_res["points"])


def _synthetic_tests() -> None:
    dt.set_work_crs(UTM)
    # 0° 格网：pitch=8.5 m，row=7.36 m，原点放在 (524000, 132000)
    ox, oy = 524000.0, 132000.0
    pitch, row = 8.5, 8.5 * np.sqrt(3.0) / 2.0
    grid = gp.GridModel(
        plant_pitch_m=pitch, row_pitch_m=row, skew_offset_m=pitch / 2.0,
        origin_x_m=ox, origin_y_m=oy, row_azimuth_deg=0.0,
        quality=0.85, method=gp.PERIODOGRAM_METHOD, density_per_ha=1e4 / (pitch * row),
    )
    args = SimpleNamespace(point_anchor=True, anchor_slot_ratio=0.60, allow_off_row=False)

    print("\n1. 哑铃形大空地：剪除无点细过道并干净拆分为 2 块，点位 100% 保留")
    left_blob = box(ox - 5.0, oy - 5.0, ox + 13.5, oy + 12.0)        # 覆盖 (0,0)(8.5,0)(4.25,7.36)...
    corridor = box(ox + 13.5, oy + 3.0, ox + 40.0, oy + 4.4)        # 宽 1.4 m 长 26.5 m 无点走廊
    right_blob = box(ox + 40.0, oy - 5.0, ox + 55.0, oy + 12.0)     # 右侧真补种团块
    dumbbell = unary_union([left_blob, corridor, right_blob])
    f_dumb = {
        "type": "Feature",
        "geometry": mapping(_to_wgs(dumbbell)),
        "properties": {"gap_id": "DUMB-1", "class": "open_patch", "area_sqm": float(dumbbell.area)},
    }
    res_before = pp.generate_planting_points([f_dumb], grid, clearance_m=0.5, target_crs=UTM, allow_off_row=False)
    clipped = PI.point_anchored_clip_features([f_dumb], grid, args, SRC, say=lambda _m: None)
    res_after = pp.generate_planting_points(clipped, grid, clearance_m=0.5, target_crs=UTM, allow_off_row=False)
    est_before = float(dumbbell.area) / 1e4 * grid.density_per_ha / max(1, res_before["total"])
    est_after = sum(f["properties"]["area_sqm"] for f in clipped) / 1e4 * grid.density_per_ha / max(1, res_after["total"])
    check(
        len(clipped) == 2
        and {f["properties"]["gap_id"] for f in clipped} == {"DUMB-1-P1", "DUMB-1-P2"}
        and all(f["properties"].get("point_anchored") is True for f in clipped)
        and _pts_set(res_before) == _pts_set(res_after),
        "★ 哑铃空地拆出 -P1/-P2，走廊剪除且重新排坑坐标逐点完全一致",
        f"pts={res_after['total']}, est/pts {est_before:.2f}x -> {est_after:.2f}x",
    )

    print("\n2. 单块无点余翼修剪 & 保持原 gap_id")
    main_box = box(ox - 5.0, oy - 5.0, ox + 13.5, oy + 12.0)
    wing = box(ox + 13.5, oy + 3.2, ox + 35.0, oy + 4.4)  # 21.5 m 无点余翼（宽 1.2 m）
    with_wing = unary_union([main_box, wing])
    f_wing = {
        "type": "Feature",
        "geometry": mapping(_to_wgs(with_wing)),
        "properties": {"gap_id": "WING-1", "class": "open_patch", "area_sqm": float(with_wing.area)},
    }
    r_w0 = pp.generate_planting_points([f_wing], grid, clearance_m=0.5, target_crs=UTM)
    c_wing = PI.point_anchored_clip_features([f_wing], grid, args, SRC, say=lambda _m: None)
    r_w1 = pp.generate_planting_points(c_wing, grid, clearance_m=0.5, target_crs=UTM)
    check(
        len(c_wing) == 1
        and c_wing[0]["properties"]["gap_id"] == "WING-1"
        and c_wing[0]["properties"]["area_sqm"] < float(with_wing.area) - 10.0
        and c_wing[0]["properties"]["gap_point_count"] == r_w0["total"]
        and _pts_set(r_w0) == _pts_set(r_w1),
        "★ 单块保留原 gap_id、无点余翼被剪掉且点位 100% 幂等",
        f"{with_wing.area:.1f} -> {c_wing[0]['properties']['area_sqm']:.1f} m², pts={r_w1['total']}",
    )

    print("\n3. 非 open_patch 类别几何保护与 gap_point_count 回写")
    slot_g = box(ox + 60.0 - 2.0, oy - 2.0, ox + 60.0 + 2.0, oy + 2.0)
    unc_g = box(ox + 80.0 - 4.0, oy - 4.0, ox + 80.0 + 4.0, oy + 4.0)
    road_g = box(ox + 100.0, oy, ox + 120.0, oy + 4.0)
    others = [
        {"type": "Feature", "geometry": mapping(_to_wgs(slot_g)), "properties": {"gap_id": "VS-1", "class": "vacant_slot", "area_sqm": float(slot_g.area)}},
        {"type": "Feature", "geometry": mapping(_to_wgs(unc_g)), "properties": {"gap_id": "UN-1", "class": "uncertain", "area_sqm": float(unc_g.area)}},
        {"type": "Feature", "geometry": mapping(_to_wgs(road_g)), "properties": {"gap_id": "RD-1", "class": "road", "area_sqm": float(road_g.area)}},
    ]
    c_oth = PI.point_anchored_clip_features(others, grid, args, SRC, say=lambda _m: None)
    check(
        [f["geometry"] for f in c_oth] == [f["geometry"] for f in others]
        and "gap_point_count" in c_oth[0]["properties"]
        and "gap_point_count" in c_oth[1]["properties"]
        and "gap_point_count" not in c_oth[2]["properties"],
        "vacant_slot/uncertain/road 几何丝毫未改且正确回写 gap_point_count",
        f"vs_pts={c_oth[0]['properties']['gap_point_count']}, un_pts={c_oth[1]['properties']['gap_point_count']}",
    )

    print("\n4. lattice_cells 多单元大块拆分：子块裁剪对应单元且与预计算加速逐点一致")
    cell_x0 = int(ox // PI.LATTICE_CELL_M)
    cell_y0 = int(oy // PI.LATTICE_CELL_M)
    bx_split = (cell_x0 + 1) * PI.LATTICE_CELL_M
    # 左侧块在 cell_x0 内，中间 1.2 m 无点窄条跨进 cell_x0 + 1，右侧块在 cell_x0 + 1 内
    c_left = box(bx_split - 24.0, oy - 5.0, bx_split - 6.0, oy + 12.0)
    c_mid = box(bx_split - 6.0, oy + 3.2, bx_split + 8.0, oy + 4.4)
    c_right = box(bx_split + 8.0, oy - 5.0, bx_split + 26.0, oy + 12.0)
    c_poly = unary_union([c_left, c_mid, c_right])
    cells_prop = []
    for cx_i in (cell_x0, cell_x0 + 1):
        cx0, cx1 = cx_i * PI.LATTICE_CELL_M, (cx_i + 1) * PI.LATTICE_CELL_M
        cy0, cy1 = cell_y0 * PI.LATTICE_CELL_M, (cell_y0 + 1) * PI.LATTICE_CELL_M
        ll_corners = [TO_WGS.transform(px, py) for px, py in ((cx0, cy0), (cx1, cy0), (cx1, cy1), (cx0, cy1))]
        rect_ll = [min(p[0] for p in ll_corners), min(p[1] for p in ll_corners),
                   max(p[0] for p in ll_corners), max(p[1] for p in ll_corners)]
        o_u = (ox + (0.0 if cx_i == cell_x0 else 2.0), oy + (0.0 if cx_i == cell_x0 else 1.5))
        cells_prop.append({
            "cell": [cx_i, cell_y0],
            "origin_utm": [o_u[0], o_u[1]],
            "origin_lonlat": list(TO_WGS.transform(*o_u)),
            "rect_lonlat": rect_ll,
            "coherence": 0.9,
            "support": 30,
            "source": "own",
        })
    f_cells = {
        "type": "Feature",
        "geometry": mapping(_to_wgs(c_poly)),
        "properties": {
            "gap_id": "CELL-1", "class": "open_patch", "area_sqm": float(c_poly.area),
            "lattice_phase": "cells", "lattice_cells": cells_prop,
        },
    }
    rc0 = pp.generate_planting_points([f_cells], grid, clearance_m=0.5, target_crs=UTM)
    cc_clip = PI.point_anchored_clip_features([f_cells], grid, args, SRC, say=lambda _m: None)
    rc1 = pp.generate_planting_points(cc_clip, grid, clearance_m=0.5, target_crs=UTM)
    check(
        len(cc_clip) == 2
        and all(len(f["properties"]["lattice_cells"]) == 1 for f in cc_clip)
        and _pts_set(rc0) == _pts_set(rc1),
        "★ 多单元拆分后子块精确裁剪 lattice_cells 且重新排坑逐点一致",
        f"pts={rc1['total']}, parts={[f['properties']['gap_id'] for f in cc_clip]}",
    )

    print("\n5. 关闭开关 / 无 point_anchor 的 SimpleNamespace 原样直通")
    off_args = SimpleNamespace(point_anchor=False)
    bare_args = SimpleNamespace()
    check(
        PI.point_anchored_clip_features([f_dumb], grid, off_args, SRC) == [f_dumb]
        and PI.point_anchored_clip_features([f_dumb], grid, bare_args, SRC) == [f_dumb],
        "point_anchor=False 与旧测试 SimpleNamespace() 100% 原样直通（不破坏缝合不变量）",
    )

    print("\n5b. 方案 1：正六边形棱角拼装、去除针眼碎洞且不越过道路")
    from shapely.geometry import shape as shp_shape
    # 1) 单点开阔区 → 严格 6 顶点正六边形（绝非 48 顶点圆形）
    one_pt_box = box(ox - 6.0, oy - 6.0, ox + 6.0, oy + 6.0)
    f_one = {
        "type": "Feature",
        "geometry": mapping(_to_wgs(one_pt_box)),
        "properties": {"gap_id": "HEX-ONE", "class": "open_patch", "area_sqm": float(one_pt_box.area)},
    }
    c_one = PI.point_anchored_clip_features([f_one], grid, args, SRC, say=lambda _m: None)
    one_utm = PI.shp_transform(lambda x, y, z=None: TO_UTM.transform(x, y), shp_shape(c_one[0]["geometry"]))
    one_v = len(one_utm.exterior.coords) - 1
    check(one_v == 6, "★ 单点正六边形棱角精确为 6 顶点（替代 48 顶点圆形）", f"verts={one_v}")

    # 2) 多点块带 6.25 m² 针眼小洞 + 紧邻道路 → 消洞、简洁棱角、0 越路、点位 100% 幂等
    ext_hex = box(ox - 8.0, oy - 8.0, ox + 4.0, oy + 8.0)
    pinhole_in = box(ox - 3.0, oy + 1.5, ox - 0.5, oy + 4.0)  # 6.25 m² < 25 m²
    open_with_hole = ext_hex.difference(pinhole_in)
    adj_road = box(ox + 4.0, oy - 8.0, ox + 8.0, oy + 8.0)
    f_hex = {
        "type": "Feature",
        "geometry": mapping(_to_wgs(open_with_hole)),
        "properties": {"gap_id": "HEX-1", "class": "open_patch", "area_sqm": float(open_with_hole.area)},
    }
    f_rd = {
        "type": "Feature",
        "geometry": mapping(_to_wgs(adj_road)),
        "properties": {"gap_id": "RD-HEX", "class": "road", "area_sqm": float(adj_road.area)},
    }
    r_h0 = pp.generate_planting_points([f_hex, f_rd], grid, clearance_m=0.5, target_crs=UTM)
    c_hex = PI.point_anchored_clip_features([f_hex, f_rd], grid, args, SRC, say=lambda _m: None)
    r_h1 = pp.generate_planting_points(c_hex, grid, clearance_m=0.5, target_crs=UTM)
    hex_poly_utm = PI.shp_transform(lambda x, y, z=None: TO_UTM.transform(x, y), shp_shape(c_hex[0]["geometry"]))
    n_ext_v = len(hex_poly_utm.exterior.coords) - 1
    rd_ov = float(hex_poly_utm.intersection(adj_road).area)
    check(
        n_ext_v <= 18 and len(hex_poly_utm.interiors) == 0 and rd_ov < 1e-3 and _pts_set(r_h0) == _pts_set(r_h1),
        "★ 多点六边形拼装简洁（≤18 顶点、无针眼洞、0 越路）且点位 100% 幂等",
        f"verts={n_ext_v}, holes={len(hex_poly_utm.interiors)}, road_ov={rd_ov:.4f} m², pts={r_h1['total']}",
    )


def _baseline_probe() -> None:
    print("\n6. 冻结基线只读验证（WGR17 v2 上 Layer 2 点位保留率与面积收敛）")
    base_p = resolve_baseline_gaps(ROOT)
    if base_p is None:
        print("  [SKIP] 本机无冻结基线文件，跳过基线只读探针")
        return
    d = json.loads(base_p.read_text(encoding="utf-8"))
    feats = [f for b in d["blocks"] for f in b["gaps"]]
    pg = d["planting_grid"]
    crs = d.get("area_crs") or pg.get("crs") or UTM
    dt.set_work_crs(crs)
    grid = gp.GridModel(
        plant_pitch_m=pg["plant_pitch_m"], row_pitch_m=pg["row_pitch_m"],
        skew_offset_m=pg["skew_offset_m"], origin_x_m=pg["origin_x_m"], origin_y_m=pg["origin_y_m"],
        row_azimuth_deg=pg["row_azimuth_deg"], quality=pg.get("quality", 0.5),
        method=pg.get("method", ""), density_per_ha=pg.get("density_per_ha", 150.0),
    )
    args = SimpleNamespace(point_anchor=True, anchor_slot_ratio=0.60, allow_off_row=False)
    res0 = pp.generate_planting_points(feats, grid, clearance_m=0.5, target_crs=crs, allow_off_row=False)
    clipped = PI.point_anchored_clip_features(feats, grid, args, SRC, say=lambda _m: None, pts_res=res0)
    res1 = pp.generate_planting_points(clipped, grid, clearance_m=0.5, target_crs=crs, allow_off_row=False)
    retain_pct = res1["total"] / max(1, res0["total"]) * 100.0
    dens = float(pg.get("density_per_ha") or 150.0)
    plant_area = sum(
        f["properties"]["area_sqm"] for f in clipped
        if f["properties"].get("class") in ("vacant_slot", "open_patch", "uncertain")
    )
    est_ratio = (plant_area / 1e4 * dens) / max(1, res1["total"])
    check(
        retain_pct >= 99.5 and 0.90 <= est_ratio <= 1.15,
        "★ WGR17 冻结基线 Layer 2 裁剪点位保留 ≥99.5% 且面积估株比收敛至 ~1:1",
        f"pts {res0['total']}->{res1['total']} ({retain_pct:.2f}%), est/pts={est_ratio:.2f}x",
    )


def main() -> int:
    _synthetic_tests()
    _baseline_probe()
    print(f"\n{'✅ Phase 3 自测全部通过' if failures == 0 else f'❌ {failures} 项失败'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

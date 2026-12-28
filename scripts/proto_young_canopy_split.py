#!/usr/bin/env python3
"""幼龄/混龄油棕林「虚拟郁闭（Layer 1）+ 点锚定裁剪（Layer 2）」只读离线原型对比脚本。

目的与背景
----------
针对 WGR15 出现的「60.52 ha / 6,045 个树冠洞」巨型瑞士奶酪多边形问题：
  1. 在不改动任何生产脚本、不修改 `output/_baseline/` 或 `output/wgr15/` 原始结果的前提下，
     在栅格层对可种植多边形分别跑：
       - Baseline：现行算法产出（含原多边形 + `generate_planting_points()`）
       - Layer 1（树位占领域 / 虚拟郁闭封缝）：把面积 1.5 m² ~ π·R_occ² 的活树冠洞在质心外扩到
         成人树位占领半径 R_occ = occ_ratio × pitch，切碎健康幼林间的正常裸土连通网
       - Layer 1 + Layer 2（点锚定裁剪 / Point-Anchored Patching）：用 Layer 1 产出的有效补种点
         按 R_slot = slot_ratio × pitch 扩张为标准种植单元并集，再与 Layer 1 合法空地求交，
         使交付斑块严格锚定有效补种点（块内无大片无点区、面积/点数≈1:1、保留起种门槛灵活性）
  2. 同时在 WGR17 冻结基线（成熟闭郁林）上跑同套规则，验证对成熟林无显著副作用。
  3. 叠加真实 WGR15.tif 航拍底图导出 2 组代表性窗口三联对比 PNG 与 `proto-summary.json`。

用法
----
    .venv/Scripts/python.exe scripts/proto_young_canopy_split.py
    .venv/Scripts/python.exe scripts/proto_young_canopy_split.py --occ-ratios 0.42 0.45 0.48
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pyproj
import rasterio
from PIL import Image, ImageDraw, ImageFont
from rasterio import features as rio_features
from rasterio.transform import from_origin
from rasterio.windows import from_bounds
from scipy.ndimage import maximum_filter
import shapely
from shapely.geometry import Polygon, MultiPolygon, box as shp_box, mapping, shape

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import check_baseline  # noqa: E402
import grid_prior  # noqa: E402
import planting_points as pp  # noqa: E402


def _fast_proj(tr: pyproj.Transformer, geom: Any) -> Any:
    return shapely.transform(geom, lambda xy: np.column_stack(tr.transform(xy[:, 0], xy[:, 1])))


DEFAULT_OUT_DIR = (
    ROOT
    / "docs"
    / "项目讲解"
    / "ai-explained"
    / "2026-12-03-young-canopy-architecture-refactor"
    / "assets"
)
DEFAULT_WGR15_GAPS = ROOT / "output" / "wgr15" / "wgr15-gaps.geojson"
DEFAULT_WGR15_CHM = ROOT / "output" / "wgr15" / "wgr15-chm.tif"
DEFAULT_WGR15_TIF = Path(os.environ.get("FGD_WGR15_TIF") or (ROOT / "drone data" / "WGR15" / "WGR15.tif"))


def _load_geojson(path: Path) -> tuple[dict, list[dict]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    feats = data.get("features") or [
        g for b in data.get("blocks", []) for g in (b.get("gaps", {}) if isinstance(b.get("gaps"), list) else b.get("gaps", {}).get("features", []))
    ]
    return data, feats


def _grid_from_dict(d: dict) -> grid_prior.GridModel:
    fields = {f.name for f in dataclasses.fields(grid_prior.GridModel)}
    kw = {k: v for k, v in d.items() if k in fields}
    return grid_prior.GridModel(**kw)


def _hole_stats_summary(geom_utm: Polygon | MultiPolygon) -> dict:
    polys = [geom_utm] if isinstance(geom_utm, Polygon) else list(geom_utm.geoms)
    areas = []
    for poly in polys:
        for ring in poly.interiors:
            areas.append(abs(Polygon(ring).area))
    if not areas:
        return {"count": 0, "median_radius_m": 0.0}
    arr = np.asarray(areas, dtype=np.float64)
    rad = np.sqrt(arr / math.pi)
    return {
        "count": int(len(arr)),
        "tiny_lt_1_5_sqm": int((arr < 1.5).sum()),
        "median_radius_m": round(float(np.median(rad)), 2),
        "p90_radius_m": round(float(np.percentile(rad, 90)), 2),
    }


def _rasterize_polys_utm(
    geoms_utm: list[Any],
    res_m: float = 0.5,
    pad_m: float = 12.0,
) -> tuple[np.ndarray, rasterio.Affine, float, float, int, int]:
    minx = min(g.bounds[0] for g in geoms_utm) - pad_m
    miny = min(g.bounds[1] for g in geoms_utm) - pad_m
    maxx = max(g.bounds[2] for g in geoms_utm) + pad_m
    maxy = max(g.bounds[3] for g in geoms_utm) + pad_m
    w = int(math.ceil((maxx - minx) / res_m))
    h = int(math.ceil((maxy - miny) / res_m))
    # Rasterio from_origin(west, north, xsize, ysize)
    aff = from_origin(minx, maxy, res_m, res_m)
    mask = rio_features.rasterize(
        [(g, 1) for g in geoms_utm],
        out_shape=(h, w),
        transform=aff,
        fill=0,
        dtype=np.uint8,
    )
    return mask, aff, minx, maxy, w, h


def _expand_young_holes_mask(
    geoms_utm: list[Any],
    mask_gap: np.ndarray,
    aff: rasterio.Affine,
    r_occ_m: float,
    res_m: float,
    min_hole_area_sqm: float = 1.5,
) -> tuple[np.ndarray, dict]:
    """Layer 1：只对等效半径 < R_occ 的确认幼树冠洞补齐到 R_occ（成熟大洞不动）。

    另：把相邻幼树连成的小串（面积在 π·R_occ² ~ 2.5·π·R_occ² 之间且仍显著瘦窄的洞）
    保留原状不暴力全扩，仅对单株确认幼树洞（1.5 m² ~ π·R_occ²）以质心画半径 R_occ 的占领圆盘。
    返回 (layer1_mask_u8, info)。
    """
    h, w = mask_gap.shape
    occ_u8 = np.zeros((h, w), dtype=np.uint8)
    max_single_area = math.pi * (r_occ_m ** 2)
    r_px = max(1, int(round(r_occ_m / res_m)))

    total_holes = 0
    expanded_holes = 0
    skipped_tiny = 0
    skipped_large = 0

    for g in geoms_utm:
        polys = [g] if isinstance(g, Polygon) else list(g.geoms)
        for poly in polys:
            for ring in poly.interiors:
                total_holes += 1
                hp = Polygon(ring)
                area = abs(hp.area)
                if area < min_hole_area_sqm:
                    skipped_tiny += 1
                    continue
                if area >= max_single_area:
                    skipped_large += 1
                    continue
                expanded_holes += 1
                c = hp.centroid
                col = int(round((c.x - aff.c) / res_m))
                row = int(round((aff.f - c.y) / res_m))
                if 0 <= col < w and 0 <= row < h:
                    cv2.circle(occ_u8, (col, row), r_px, 1, thickness=-1)

    l1 = np.where((mask_gap > 0) & (occ_u8 == 0), 1, 0).astype(np.uint8)
    # 轻微开运算去掉宽度 < ~1.5 m 的残留细毛刺（3×3 @ 0.5 m/px ≈ 1.5 m 直径核）
    k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    l1_clean = cv2.morphologyEx(l1, cv2.MORPH_OPEN, k3)
    return l1_clean, {
        "total_holes": total_holes,
        "expanded_young_holes": expanded_holes,
        "skipped_tiny_lt_1_5": skipped_tiny,
        "skipped_large_ge_adult": skipped_large,
    }


def _vectorize_mask_to_features(
    mask_u8: np.ndarray,
    aff: rasterio.Affine,
    tr_to_wgs: pyproj.Transformer,
    *,
    prefix: str,
    unit_area_sqm: float,
    template_props: dict | None = None,
    min_area_sqm: float = 30.0,
) -> tuple[list[dict], list[Polygon]]:
    """把二值掩膜矢量化为 GeoJSON features 与 UTM polygons（面积 >= min_area_sqm）。"""
    feats: list[dict] = []
    polys_utm: list[Polygon] = []
    idx = 0
    base_cells = (template_props or {}).get("lattice_cells") or []

    for geom_dict, val in rio_features.shapes(mask_u8, mask=mask_u8 > 0, transform=aff):
        if int(val) != 1:
            continue
        g_utm = shape(geom_dict)
        if g_utm.is_empty:
            continue
        if not g_utm.is_valid:
            g_utm = g_utm.buffer(0)
        area = float(g_utm.area)
        if area < min_area_sqm:
            continue
        # 轻度 Douglas-Peucker 简化（0.35 m），与主流程 simplify=0.3 m 接近
        g_utm_s = g_utm.simplify(0.35, preserve_topology=True)
        if g_utm_s.is_empty or g_utm_s.area < min_area_sqm:
            continue
        g_wgs = _fast_proj(tr_to_wgs, g_utm_s)
        idx += 1
        gid = f"{prefix}-{idx:04d}"

        # 只挂载外接框重叠该小块的 lattice_cells，避免 808 单元全挂在每块上拖慢点数枚举
        b_wgs = g_wgs.bounds
        local_cells = []
        for c in base_cells:
            rect = c.get("rect_lonlat")
            if not rect:
                continue
            if not (rect[2] < b_wgs[0] or rect[0] > b_wgs[2] or rect[3] < b_wgs[1] or rect[1] > b_wgs[3]):
                local_cells.append(c)

        props: dict[str, Any] = {
            "gap_id": gid,
            "class": "open_patch",
            "class_label": "连片空地",
            "area_sqm": round(float(g_utm_s.area), 2),
            "centroid_utm": [round(float(g_utm_s.centroid.x), 2), round(float(g_utm_s.centroid.y), 2)],
        }
        if local_cells:
            props["lattice_phase"] = "cells"
            props["lattice_cells"] = local_cells
        elif template_props and template_props.get("lattice_origin_utm"):
            props["lattice_origin_utm"] = template_props["lattice_origin_utm"]

        feats.append({
            "type": "Feature",
            "geometry": mapping(g_wgs),
            "properties": props,
        })
        polys_utm.append(g_utm_s)
    return feats, polys_utm


def _anchor_mask_by_points(
    l1_mask: np.ndarray,
    aff: rasterio.Affine,
    pts: list[dict],
    r_slot_m: float,
    res_m: float,
) -> np.ndarray:
    """Layer 2（点锚定裁剪）：每个有效补种点扩张 R_slot 圆盘并集，与 Layer 1 合法空地求交。"""
    h, w = l1_mask.shape
    slot_u8 = np.zeros((h, w), dtype=np.uint8)
    r_px = max(1, int(round(r_slot_m / res_m)))
    for pt in pts:
        col = int(round((float(pt["utm_x"]) - aff.c) / res_m))
        row = int(round((aff.f - float(pt["utm_y"])) / res_m))
        if 0 <= col < w and 0 <= row < h:
            cv2.circle(slot_u8, (col, row), r_px, 1, thickness=-1)
    return np.where((l1_mask > 0) & (slot_u8 > 0), 1, 0).astype(np.uint8)


def _fast_generate_planting_points(
    feats: list[dict],
    grid: grid_prior.GridModel,
    *,
    clearance_m: float = 0.5,
    allow_off_row: bool = False,
) -> dict:
    """等价封装 pp.generate_planting_points：把 >10 个 80m 单元的巨块先拆成带 1m 缓冲的单元子多边形再排坑，避开原函数对同一大块反复做 N 次 buffer(-clearance) 的 O(N) 卡顿。"""
    tr_to_utm = pyproj.Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True)
    tr_to_wgs = pyproj.Transformer.from_crs("EPSG:32649", "EPSG:4326", always_xy=True)
    small_feats: list[dict] = []
    expanded_pieces: list[dict] = []

    for f in feats:
        pr = f.get("properties") or {}
        cells = pr.get("lattice_cells") or []
        if len(cells) <= 10:
            small_feats.append(f)
            continue
        poly_utm = _fast_proj(tr_to_utm, shape(f["geometry"]))
        gid_orig = str(pr.get("gap_id") or "BIG")
        pad = clearance_m + 0.5
        for idx, c in enumerate(cells):
            rect = c.get("rect_lonlat")
            org = c.get("origin_utm")
            if not rect or not org:
                continue
            corners = [
                tr_to_utm.transform(px, py)
                for px, py in (
                    (rect[0], rect[1]),
                    (rect[2], rect[1]),
                    (rect[2], rect[3]),
                    (rect[0], rect[3]),
                )
            ]
            cb = shp_box(
                min(p[0] for p in corners),
                min(p[1] for p in corners),
                max(p[0] for p in corners),
                max(p[1] for p in corners),
            )
            clipped = poly_utm.intersection(cb.buffer(pad))
            if clipped.is_empty or clipped.area < 1.0:
                continue
            expanded_pieces.append({
                "type": "Feature",
                "geometry": mapping(_fast_proj(tr_to_wgs, clipped)),
                "properties": {
                    "gap_id": f"{gid_orig}__cell{idx}",
                    "_orig_gap_id": gid_orig,
                    "_rect": tuple(rect),
                    "class": pr.get("class", "open_patch"),
                    "area_sqm": float(clipped.area),
                    "lattice_origin_utm": org,
                },
            })

    if not expanded_pieces:
        return pp.generate_planting_points(small_feats, grid, clearance_m=clearance_m, allow_off_row=allow_off_row)

    res_small = pp.generate_planting_points(small_feats, grid, clearance_m=clearance_m, allow_off_row=allow_off_row) if small_feats else {"points": [], "total": 0}
    res_big = pp.generate_planting_points(expanded_pieces, grid, clearance_m=clearance_m, allow_off_row=allow_off_row)

    # 还原 _orig_gap_id，并按单元格 rect + 全局 dedup 去重（避免 1m 扩边与交界处重复收点）
    rect_by_subid = {p["properties"]["gap_id"]: p["properties"]["_rect"] for p in expanded_pieces}
    orig_by_subid = {p["properties"]["gap_id"]: p["properties"]["_orig_gap_id"] for p in expanded_pieces}
    dedup = pp._PointDedup(pp.dedup_radius(
        float(grid.plant_pitch_m),
        float(grid.row_pitch_m),
        float(getattr(grid, "skew_offset_m", 0.5 * float(grid.plant_pitch_m))),
    ))
    merged_pts: list[dict] = []
    for p in res_small["points"]:
        dedup.add(float(p["utm_x"]), float(p["utm_y"]))
        merged_pts.append(p)
    for p in res_big["points"]:
        subid = str(p["gap_id"])
        rect = rect_by_subid.get(subid)
        if rect and not (rect[0] <= p["lon"] <= rect[2] and rect[1] <= p["lat"] <= rect[3]):
            continue
        x, y = float(p["utm_x"]), float(p["utm_y"])
        if dedup.too_close(x, y):
            continue
        dedup.add(x, y)
        p_copy = dict(p)
        p_copy["gap_id"] = orig_by_subid.get(subid, subid)
        merged_pts.append(p_copy)
    return {"points": merged_pts, "total": len(merged_pts)}


def _feature_stats(
    feats: list[dict],
    pts_res: dict,
    unit_area_sqm: float,
) -> dict:
    areas = np.array([float(f["properties"]["area_sqm"]) for f in feats], dtype=np.float64) if feats else np.zeros(0)
    pts_by_gid: dict[str, int] = {}
    for p in pts_res["points"]:
        gid = str(p["gap_id"])
        pts_by_gid[gid] = pts_by_gid.get(gid, 0) + 1

    def _vertex_count(f: dict) -> int:
        g = f["geometry"]
        if g["type"] == "Polygon":
            return sum(len(r) for r in g["coordinates"])
        return sum(len(r) for poly in g["coordinates"] for r in poly)

    total_area = float(areas.sum()) if len(areas) else 0.0
    max_area = float(areas.max()) if len(areas) else 0.0
    est_by_area = total_area / max(unit_area_sqm, 1e-6)
    n_pts = int(pts_res["total"])
    ratio = est_by_area / max(n_pts, 1)

    ge3_gids = {g for g, c in pts_by_gid.items() if c >= 3}
    ge5_gids = {g for g, c in pts_by_gid.items() if c >= 5}
    return {
        "patch_count": int(len(feats)),
        "patches_with_points": int(len(pts_by_gid)),
        "total_area_ha": round(total_area / 1e4, 2),
        "max_patch_ha": round(max_area / 1e4, 3),
        "median_patch_sqm": round(float(np.median(areas)), 1) if len(areas) else 0.0,
        "total_vertices": int(sum(_vertex_count(f) for f in feats)),
        "planting_points": n_pts,
        "est_by_area_trees": int(round(est_by_area)),
        "area_vs_points_ratio": round(ratio, 2),
        "ge_3_pts_patches": int(len(ge3_gids)),
        "ge_3_pts_total": int(sum(pts_by_gid[g] for g in ge3_gids)),
        "ge_5_pts_patches": int(len(ge5_gids)),
        "ge_5_pts_total": int(sum(pts_by_gid[g] for g in ge5_gids)),
    }


def _find_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in (
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    ):
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _render_window_triptych(
    out_path: Path,
    title: str,
    center_utm: tuple[float, float],
    half_size_m: float,
    tif_path: Path | None,
    tr_to_wgs: pyproj.Transformer,
    tr_to_utm: pyproj.Transformer,
    panels: list[tuple[str, str, list[Any], list[tuple[float, float]]]],
) -> None:
    """绘制同一 UTM 正方形窗口的三联对比图（底图叠加半透明空地+边框+绿点）。"""
    cx, cy = center_utm
    minx, maxx = cx - half_size_m, cx + half_size_m
    miny, maxy = cy - half_size_m, cy + half_size_m
    panel_px = 520
    scale = panel_px / (2.0 * half_size_m)

    # 读取航拍 RGB 背景
    bg_rgb = np.full((panel_px, panel_px, 3), 28, dtype=np.uint8)
    if tif_path and tif_path.exists():
        try:
            with rasterio.open(tif_path) as src:
                b_geo = pyproj.Transformer.from_crs(
                    "EPSG:32649", src.crs, always_xy=True
                ).transform_bounds(minx, miny, maxx, maxy)
                win = from_bounds(*b_geo, transform=src.transform)
                arr = src.read([1, 2, 3], window=win, out_shape=(3, panel_px, panel_px))
                bg_rgb = np.transpose(arr, (1, 2, 0)).astype(np.uint8)
        except Exception:
            pass

    def _to_px(x: float, y: float) -> tuple[int, int]:
        px = int(round((x - minx) * scale))
        py = int(round((maxy - y) * scale))
        return px, py

    def _draw_poly_on(overlay: np.ndarray, outline_img: np.ndarray, poly: Polygon, fill_col: tuple, line_col: tuple) -> None:
        ext = np.array([_to_px(x, y) for x, y in poly.exterior.coords], dtype=np.int32)
        if len(ext) < 3:
            return
        pts_list = [ext]
        holes = []
        for ring in poly.interiors:
            hr = np.array([_to_px(x, y) for x, y in ring.coords], dtype=np.int32)
            if len(hr) >= 3:
                holes.append(hr)
        # Fill exterior minus holes via mask
        m_tmp = np.zeros((panel_px, panel_px), dtype=np.uint8)
        cv2.fillPoly(m_tmp, pts_list, 1)
        if holes:
            cv2.fillPoly(m_tmp, holes, 0)
        overlay[m_tmp > 0] = fill_col
        cv2.polylines(outline_img, pts_list, True, line_col, 2, cv2.LINE_AA)
        for hr in holes:
            cv2.polylines(outline_img, [hr], True, (255, 196, 86), 1, cv2.LINE_AA)

    pad = 12
    header_h = 46
    cap_h = 54
    canvas_w = panel_px * len(panels) + pad * (len(panels) + 1)
    canvas_h = header_h + panel_px + cap_h + pad
    canvas = np.full((canvas_h, canvas_w, 3), 18, dtype=np.uint8)

    from shapely.geometry import box as shp_box

    win_box = shp_box(minx, miny, maxx, maxy)
    panel_colors = [
        ((245, 158, 11), (255, 191, 71)),   # Baseline: 琥珀橙
        ((56, 189, 248), (125, 211, 252)),  # Layer 1: 天青蓝
        ((52, 211, 153), (110, 231, 183)),  # Layer 1+2: 翠绿
    ]

    for idx, (label, sublabel, geoms_utm, pts_utm) in enumerate(panels):
        fill_col, line_col = panel_colors[idx % len(panel_colors)]
        base = bg_rgb.copy()
        overlay = bg_rgb.copy()
        n_clip = 0
        for g in geoms_utm:
            if not g.intersects(win_box):
                continue
            clipped = g.intersection(win_box)
            if clipped.is_empty:
                continue
            sub_polys = [clipped] if isinstance(clipped, Polygon) else (
                [x for x in getattr(clipped, "geoms", []) if isinstance(x, Polygon)]
            )
            for sp in sub_polys:
                if sp.area < 5.0:
                    continue
                n_clip += 1
                _draw_poly_on(overlay, overlay, sp, fill_col, line_col)

        # Blend semi-transparent fill + crisp outlines
        blended = cv2.addWeighted(overlay, 0.38, base, 0.62, 0.0)
        for g in geoms_utm:
            if not g.intersects(win_box):
                continue
            clipped = g.intersection(win_box)
            sub_polys = [clipped] if isinstance(clipped, Polygon) else (
                [x for x in getattr(clipped, "geoms", []) if isinstance(x, Polygon)]
            )
            for sp in sub_polys:
                if sp.area < 5.0:
                    continue
                ext = np.array([_to_px(x, y) for x, y in sp.exterior.coords], dtype=np.int32)
                if len(ext) >= 3:
                    cv2.polylines(blended, [ext], True, line_col, 2, cv2.LINE_AA)
                for ring in sp.interiors:
                    hr = np.array([_to_px(x, y) for x, y in ring.coords], dtype=np.int32)
                    if len(hr) >= 3:
                        cv2.polylines(blended, [hr], True, line_col, 1, cv2.LINE_AA)

        # Draw planting points inside window
        n_pts_win = 0
        for px_u, py_u in pts_utm:
            if minx <= px_u <= maxx and miny <= py_u <= maxy:
                ix, iy = _to_px(px_u, py_u)
                if 0 <= ix < panel_px and 0 <= iy < panel_px:
                    n_pts_win += 1
                    cv2.circle(blended, (ix, iy), 5, (15, 23, 42), -1, cv2.LINE_AA)
                    cv2.circle(blended, (ix, iy), 3, (163, 230, 53), -1, cv2.LINE_AA)

        x0 = pad + idx * (panel_px + pad)
        y0 = header_h
        canvas[y0:y0 + panel_px, x0:x0 + panel_px] = blended
        cv2.rectangle(canvas, (x0, y0), (x0 + panel_px - 1, y0 + panel_px - 1), (68, 72, 82), 1)

    pil = Image.fromarray(canvas)
    draw = ImageDraw.Draw(pil)
    f_title = _find_font(20)
    f_sub = _find_font(15)
    f_small = _find_font(13)
    draw.text((pad, 11), title, fill=(241, 245, 249), font=f_title)

    for idx, (label, sublabel, geoms_utm, pts_utm) in enumerate(panels):
        x0 = pad + idx * (panel_px + pad)
        n_pts_win = sum(1 for px_u, py_u in pts_utm if minx <= px_u <= maxx and miny <= py_u <= maxy)
        draw.text((x0 + 4, header_h + panel_px + 6), label, fill=(248, 250, 252), font=f_sub)
        draw.text((x0 + 4, header_h + panel_px + 28), f"{sublabel} · 窗内绿点 {n_pts_win} 株", fill=(148, 163, 184), font=f_small)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    pil.save(out_path, format="PNG", optimize=True)


def run_wgr17_check(occ_ratio: float, slot_ratio: float, res_m: float = 0.5) -> dict:
    """在 WGR17 冻结基线（成熟闭郁林）验证 Layer 1 & Layer 2 无显著副作用。"""
    b_path = check_baseline.resolve_baseline_gaps(warn=True)
    if b_path is None or not b_path.exists():
        return {"skipped": True, "reason": "未找到 WGR17 冻结基线"}
    data, feats = _load_geojson(b_path)
    grid = _grid_from_dict(data["planting_grid"])
    plant_feats = [
        f for f in feats if (f.get("properties") or {}).get("class") in ("open_patch", "vacant_slot")
    ]
    base_res = _fast_generate_planting_points(plant_feats, grid, clearance_m=0.5, allow_off_row=False)
    base_stats = _feature_stats(plant_feats, base_res, grid.unit_cell_area_sqm)

    tr_to_utm = pyproj.Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True)
    tr_to_wgs = pyproj.Transformer.from_crs("EPSG:32649", "EPSG:4326", always_xy=True)

    # 仅对有内部树冠洞且洞半径 < R_occ 的 open_patch 执行 Layer 1 检查；其余原样保留
    r_occ_m = occ_ratio * grid.plant_pitch_m
    r_slot_m = slot_ratio * grid.plant_pitch_m
    l1_feats: list[dict] = []
    l1_raster_polys: list[Polygon] = []

    kept_direct = 0
    for f in plant_feats:
        g_utm = _fast_proj(tr_to_utm, shape(f["geometry"]))
        has_small_hole = False
        polys = [g_utm] if isinstance(g_utm, Polygon) else list(g_utm.geoms)
        for p in polys:
            for ring in p.interiors:
                area = abs(Polygon(ring).area)
                if 1.5 <= area < math.pi * (r_occ_m ** 2):
                    has_small_hole = True
                    break
            if has_small_hole:
                break
        if not has_small_hole:
            kept_direct += 1
            l1_feats.append(f)
            continue
        mask, aff, _, _, _, _ = _rasterize_polys_utm([g_utm], res_m=res_m, pad_m=6.0)
        l1_mask, _ = _expand_young_holes_mask([g_utm], mask, aff, r_occ_m=r_occ_m, res_m=res_m)
        sub_feats, sub_polys = _vectorize_mask_to_features(
            l1_mask,
            aff,
            tr_to_wgs,
            prefix=f"WGR17L1-{f['properties']['gap_id']}",
            unit_area_sqm=grid.unit_cell_area_sqm,
            template_props=f.get("properties"),
            min_area_sqm=30.0,
        )
        # vacant_slot 没有内部小洞不会进来；若原本就是小块且未切开尽量保持
        if f["properties"]["class"] == "vacant_slot" and not sub_feats:
            l1_feats.append(f)
        else:
            l1_feats.extend(sub_feats)
            l1_raster_polys.extend(sub_polys)

    l1_res = _fast_generate_planting_points(l1_feats, grid, clearance_m=0.5, allow_off_row=False)
    l1_stats = _feature_stats(l1_feats, l1_res, grid.unit_cell_area_sqm)

    # Layer 2（对整体 open_patch 做点锚定裁剪，vacant_slot 本来就是单株锚定不裁剪）
    open_l1 = [f for f in l1_feats if f["properties"]["class"] == "open_patch"]
    slot_l1 = [f for f in l1_feats if f["properties"]["class"] == "vacant_slot"]
    open_geoms = [_fast_proj(tr_to_utm, shape(f["geometry"])) for f in open_l1]
    l2_feats: list[dict] = list(slot_l1)
    if open_geoms:
        m_open, aff_o, _, _, _, _ = _rasterize_polys_utm(open_geoms, res_m=res_m, pad_m=8.0)
        open_pts = [p for p in l1_res["points"] if p["class"] == "open_patch"]
        l2_mask = _anchor_mask_by_points(m_open, aff_o, open_pts, r_slot_m=r_slot_m, res_m=res_m)
        l2_open_feats, _ = _vectorize_mask_to_features(
            l2_mask, aff_o, tr_to_wgs, prefix="WGR17L2", unit_area_sqm=grid.unit_cell_area_sqm, min_area_sqm=30.0
        )
        # 挂载每个原始 open_patch 的局部相位单元，保持与原结果同源相位
        base_cells_pool = []
        for f in open_l1:
            base_cells_pool.extend((f.get("properties") or {}).get("lattice_cells") or [])
        for nf in l2_open_feats:
            b_w = shape(nf["geometry"]).bounds
            cells_here = [
                c for c in base_cells_pool
                if c.get("rect_lonlat") and not (
                    c["rect_lonlat"][2] < b_w[0] or c["rect_lonlat"][0] > b_w[2]
                    or c["rect_lonlat"][3] < b_w[1] or c["rect_lonlat"][1] > b_w[3]
                )
            ]
            if cells_here:
                nf["properties"]["lattice_phase"] = "cells"
                nf["properties"]["lattice_cells"] = cells_here
        l2_feats.extend(l2_open_feats)
    l2_res = _fast_generate_planting_points(l2_feats, grid, clearance_m=0.5, allow_off_row=False)
    l2_stats = _feature_stats(l2_feats, l2_res, grid.unit_cell_area_sqm)
    l2_stats["preserved_point_pct"] = round(l2_stats["planting_points"] / max(base_stats["planting_points"], 1) * 100.0, 1)

    return {
        "baseline_file": b_path.name,
        "plant_pitch_m": round(grid.plant_pitch_m, 2),
        "r_occ_m": round(r_occ_m, 2),
        "r_slot_m": round(r_slot_m, 2),
        "untouched_polygons": kept_direct,
        "baseline": base_stats,
        "layer1": l1_stats,
        "layer1_plus_layer2": l2_stats,
    }


def _extract_seedling_peaks(
    chm_path: Path,
    tif_path: Path,
    mask_gap: np.ndarray,
    minx: float,
    maxy: float,
    w: int,
    h: int,
    res_m: float,
    *,
    chm_thr: float = 0.8,
    exg_thr: float = 15.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Layer 0 原型：从 CHM + RGB 绿度联合提取被 5.2m/1.2m 成熟档位裁掉的新种幼苗树心峰。"""
    if not (chm_path.exists() and tif_path.exists()):
        return np.zeros(0, dtype=np.int32), np.zeros(0, dtype=np.int32)
    maxx = minx + w * res_m
    miny = maxy - h * res_m
    with rasterio.open(chm_path) as chm_ds:
        b_geo = pyproj.Transformer.from_crs(
            "EPSG:32649", chm_ds.crs, always_xy=True
        ).transform_bounds(minx, miny, maxx, maxy)
        chm_crop = chm_ds.read(1, window=from_bounds(*b_geo, transform=chm_ds.transform), out_shape=(h, w))
    with rasterio.open(tif_path) as rgb_ds:
        b_geo = pyproj.Transformer.from_crs(
            "EPSG:32649", rgb_ds.crs, always_xy=True
        ).transform_bounds(minx, miny, maxx, maxy)
        rgb = rgb_ds.read(
            [1, 2, 3], window=from_bounds(*b_geo, transform=rgb_ds.transform), out_shape=(h, w)
        ).astype(np.float32)
    exg = 2.0 * rgb[1] - rgb[0] - rgb[2]
    chm_clean = np.nan_to_num(chm_crop, nan=-1.0)
    win_px = max(5, int(round(5.5 / res_m)) | 1)
    peaks = (
        (chm_clean == maximum_filter(chm_clean, size=win_px))
        & (chm_clean >= chm_thr)
        & (exg >= exg_thr)
        & (mask_gap > 0)
    )
    py_i, px_i = np.where(peaks)
    return py_i.astype(np.int32), px_i.astype(np.int32)


def main() -> int:
    parser = argparse.ArgumentParser(description="WGR15 虚拟郁闭与点锚定裁剪原型对比")
    parser.add_argument("--wgr15-gaps", type=Path, default=DEFAULT_WGR15_GAPS)
    parser.add_argument("--wgr15-chm", type=Path, default=DEFAULT_WGR15_CHM)
    parser.add_argument("--wgr15-tif", type=Path, default=DEFAULT_WGR15_TIF)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--occ-ratios", type=float, nargs="+", default=[0.45, 0.48])
    parser.add_argument("--slot-ratio", type=float, default=0.60)
    parser.add_argument("--res", type=float, default=0.5, help="原型栅格分辨率（m/px）")
    args = parser.parse_args()

    if not args.wgr15_gaps.exists():
        print(f"[错误] 找不到 WGR15 结果：{args.wgr15_gaps}", file=sys.stderr)
        return 1

    data, feats = _load_geojson(args.wgr15_gaps)
    grid = _grid_from_dict(data["planting_grid"])
    pitch = grid.plant_pitch_m
    top = max(feats, key=lambda f: float((f.get("properties") or {}).get("area_sqm", 0.0)))

    tr_to_utm = pyproj.Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True)
    tr_to_wgs = pyproj.Transformer.from_crs("EPSG:32649", "EPSG:4326", always_xy=True)
    top_utm = _fast_proj(tr_to_utm, shape(top["geometry"]))
    hole_info = _hole_stats_summary(top_utm)

    print("=" * 72, flush=True)
    print(f"WGR15 巨型多边形原型拆解：{top['properties']['gap_id']} ({top['properties']['area_sqm']/1e4:.2f} ha, {hole_info['count']} 洞)", flush=True)
    print(f"网格株距 pitch = {pitch:.2f} m · 洞等效半径中位 = {hole_info['median_radius_m']} m (直径 {hole_info['median_radius_m']*2:.2f} m)", flush=True)
    print("=" * 72, flush=True)

    mask_gap, aff, minx, maxy, w, h = _rasterize_polys_utm([top_utm], res_m=args.res, pad_m=12.0)
    print(f"栅格画布：{w} × {h} px @ {args.res} m/px", flush=True)

    t_l0 = time.perf_counter()
    seed_y, seed_x = _extract_seedling_peaks(
        args.wgr15_chm, args.wgr15_tif, mask_gap, minx, maxy, w, h, args.res
    )
    print(
        f"Layer 0 幼苗峰（CHM >= 0.8 m 且 ExG >= 15）：抓回 {len(seed_y)} 棵绿色幼苗 ({time.perf_counter()-t_l0:.1f}s)",
        flush=True,
    )

    sweep: list[dict] = []
    best_bundle: dict | None = None
    target_ratio = 0.48 if 0.48 in args.occ_ratios else args.occ_ratios[-1]

    for ratio in args.occ_ratios:
        t0 = time.perf_counter()
        r_occ_m = ratio * pitch
        r_px = max(1, int(round(r_occ_m / args.res)))
        l1_only_mask, exp_info = _expand_young_holes_mask(
            [top_utm], mask_gap, aff, r_occ_m=r_occ_m, res_m=args.res
        )
        # 仅 Layer 1 的几何拆解统计（未含 Layer 0 时留有大片 CHM<1.2m 幼苗区）
        nc1, _, st1, _ = cv2.connectedComponentsWithStats(l1_only_mask, connectivity=8)
        ahas1 = sorted(
            [float(st1[i, cv2.CC_STAT_AREA]) * (args.res ** 2) / 1e4
             for i in range(1, nc1) if st1[i, cv2.CC_STAT_AREA] * (args.res ** 2) >= 30.0],
            reverse=True,
        )
        l1_only_geom = {
            "patch_count": len(ahas1),
            "total_area_ha": round(sum(ahas1), 2),
            "max_patch_ha": round(ahas1[0], 3) if ahas1 else 0.0,
            "second_patch_ha": round(ahas1[1], 3) if len(ahas1) > 1 else 0.0,
        }

        # 叠加 Layer 0 绿色幼苗峰占领圆盘
        occ_seed = np.zeros((h, w), dtype=np.uint8)
        for py, px in zip(seed_y, seed_x):
            cv2.circle(occ_seed, (int(px), int(py)), r_px, 1, -1)
        l01_mask = np.where((l1_only_mask > 0) & (occ_seed == 0), 1, 0).astype(np.uint8)
        k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        l01_mask = cv2.morphologyEx(l01_mask, cv2.MORPH_OPEN, k3)

        l01_feats, l01_polys = _vectorize_mask_to_features(
            l01_mask,
            aff,
            tr_to_wgs,
            prefix=f"W15-L01-{int(round(ratio*100))}",
            unit_area_sqm=grid.unit_cell_area_sqm,
            template_props=top["properties"],
            min_area_sqm=30.0,
        )
        t1 = time.perf_counter()
        l01_pts_res = _fast_generate_planting_points(l01_feats, grid, clearance_m=0.5, allow_off_row=False)
        t2 = time.perf_counter()
        l01_stats = _feature_stats(l01_feats, l01_pts_res, grid.unit_cell_area_sqm)

        r_slot_m = args.slot_ratio * pitch
        l2_mask = _anchor_mask_by_points(l01_mask, aff, l01_pts_res["points"], r_slot_m=r_slot_m, res_m=args.res)
        l2_feats, l2_polys = _vectorize_mask_to_features(
            l2_mask,
            aff,
            tr_to_wgs,
            prefix=f"W15-L2-{int(round(ratio*100))}",
            unit_area_sqm=grid.unit_cell_area_sqm,
            template_props=top["properties"],
            min_area_sqm=30.0,
        )
        t3 = time.perf_counter()
        l2_pts_res = _fast_generate_planting_points(l2_feats, grid, clearance_m=0.5, allow_off_row=False)
        t4 = time.perf_counter()
        l2_stats = _feature_stats(l2_feats, l2_pts_res, grid.unit_cell_area_sqm)

        row_entry = {
            "occ_ratio": ratio,
            "r_occ_m": round(r_occ_m, 2),
            "r_slot_m": round(r_slot_m, 2),
            "expansion": exp_info,
            "seedling_peaks_rescued": int(len(seed_y)),
            "layer1_only_geom": l1_only_geom,
            "layer0_plus_1": l01_stats,
            "layer0_1_2": l2_stats,
        }
        sweep.append(row_entry)
        print(
            f"[occ={ratio:.2f} | R_occ={r_occ_m:.2f}m | dt={t4-t0:.1f}s ({t1-t0:.1f}/{t2-t1:.1f}/{t3-t2:.1f}/{t4-t3:.1f})] "
            f"L1-only: {l1_only_geom['patch_count']}块 max={l1_only_geom['max_patch_ha']}ha (次大={l1_only_geom['second_patch_ha']}ha) | "
            f"L0+1: {l01_stats['patch_count']}块 sum={l01_stats['total_area_ha']}ha pts={l01_stats['planting_points']} (估/点={l01_stats['area_vs_points_ratio']}x) | "
            f"L0+1+2: {l2_stats['patch_count']}块 sum={l2_stats['total_area_ha']}ha pts={l2_stats['planting_points']} (估/点={l2_stats['area_vs_points_ratio']}x)",
            flush=True,
        )

        if abs(ratio - target_ratio) < 1e-6:
            best_bundle = {
                "entry": row_entry,
                "l01_polys": l01_polys,
                "l01_pts_res": l01_pts_res,
                "l2_polys": l2_polys,
                "l2_pts_res": l2_pts_res,
            }

    assert best_bundle is not None

    from shapely.geometry import box as shp_box

    pts_l01_xy = [(float(p["utm_x"]), float(p["utm_y"])) for p in best_bundle["l01_pts_res"]["points"]]
    pts_l2_xy = [(float(p["utm_x"]), float(p["utm_y"])) for p in best_bundle["l2_pts_res"]["points"]]

    l2_sorted = sorted(best_bundle["l2_polys"], key=lambda p: p.area, reverse=True)
    # 窗口 2：挑第 2 大连片缺口（避开全空白 11.76 ha 清表中心，展现多株缺口簇 + 周边活树被 Layer 2 收紧）
    win2_poly = l2_sorted[1] if len(l2_sorted) > 1 else (l2_sorted[0] if l2_sorted else top_utm)
    win2_center = (win2_poly.centroid.x, win2_poly.centroid.y)
    # 窗口 1：挑一处离 win2 >= 260 m、面积 150~600 m² 的典型幼林网格缺口中心
    mid_candidates = [p for p in l2_sorted if 150.0 <= p.area <= 600.0]
    win1_center = (top_utm.centroid.x, top_utm.centroid.y)
    for cand_p in mid_candidates:
        cx, cy = cand_p.centroid.x, cand_p.centroid.y
        if math.hypot(cx - win2_center[0], cy - win2_center[1]) >= 260.0:
            win1_center = (cx, cy)
            break

    def _window_baseline_pts(center: tuple[float, float], half_m: float) -> list[tuple[float, float]]:
        cx, cy = center
        wbox = shp_box(cx - half_m, cy - half_m, cx + half_m, cy + half_m)
        clipped = top_utm.intersection(wbox)
        if clipped.is_empty:
            return []
        c_wgs = _fast_proj(tr_to_wgs, clipped)
        b_wgs = c_wgs.bounds
        local_cells = [
            c for c in (top["properties"].get("lattice_cells") or [])
            if c.get("rect_lonlat") and not (
                c["rect_lonlat"][2] < b_wgs[0] or c["rect_lonlat"][0] > b_wgs[2]
                or c["rect_lonlat"][3] < b_wgs[1] or c["rect_lonlat"][1] > b_wgs[3]
            )
        ]
        f_clip = {
            "type": "Feature",
            "geometry": mapping(c_wgs),
            "properties": {
                "gap_id": "WIN-BASE",
                "class": "open_patch",
                "area_sqm": float(clipped.area),
                "lattice_phase": "cells" if local_cells else None,
                "lattice_cells": local_cells,
            },
        }
        res = pp.generate_planting_points([f_clip], grid, clearance_m=0.5, allow_off_row=False)
        return [(float(p["utm_x"]), float(p["utm_y"])) for p in res["points"]]

    half_m = 140.0
    tif_in = args.wgr15_tif if args.wgr15_tif.exists() else None

    w1_base_pts = _window_baseline_pts(win1_center, half_m)
    w2_base_pts = _window_baseline_pts(win2_center, half_m)

    print("\n正在渲染实景对比图...", flush=True)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    img1 = args.out_dir / "wgr15-compare-young-grid.png"
    img2 = args.out_dir / "wgr15-compare-patch-cluster.png"

    _render_window_triptych(
        img1,
        "WGR15 实景窗口 A（280×280 m · 幼林网格区）：60.52 ha 瑞士奶酪解体对比",
        win1_center,
        half_m,
        tif_in,
        tr_to_wgs,
        tr_to_utm,
        [
            ("现行算法 Baseline", "5.2m 高阈值 + 无虚拟郁闭 → 60.52 ha 巨网", [top_utm], w1_base_pts),
            (f"Layer 0+1（幼苗补抓 + R_occ={target_ratio*pitch:.1f} m）", "绿度抓回幼苗 + 占领封缝 → 巨网切碎", best_bundle["l01_polys"], pts_l01_xy),
            (f"Layer 0+1+2 点锚定裁剪（R_slot={args.slot_ratio*pitch:.1f} m）", "多边形仅留有有效补种点的作业区", best_bundle["l2_polys"], pts_l2_xy),
        ],
    )
    _render_window_triptych(
        img2,
        "WGR15 实景窗口 B（280×280 m · 连片缺株簇）：点锚定裁剪消除「有界无点」",
        win2_center,
        half_m,
        tif_in,
        tr_to_wgs,
        tr_to_utm,
        [
            ("现行算法 Baseline", "整片并入 60.52 ha（估 8,258 株）", [top_utm], w2_base_pts),
            (f"Layer 0+1（幼苗补抓 + R_occ={target_ratio*pitch:.1f} m）", "拆出独立空地但仍含无点余翼", best_bundle["l01_polys"], pts_l01_xy),
            (f"Layer 0+1+2 点锚定裁剪（R_slot={args.slot_ratio*pitch:.1f} m）", "仅相邻缺株自然合并 · 面积/点数≈1:1", best_bundle["l2_polys"], pts_l2_xy),
        ],
    )

    print("\n运行 WGR17 冻结基线（成熟闭郁林）无回归验证...", flush=True)
    wgr17_report = run_wgr17_check(target_ratio, args.slot_ratio, res_m=args.res)
    if not wgr17_report.get("skipped"):
        b17 = wgr17_report["baseline"]
        l1_17 = wgr17_report["layer1"]
        l2_17 = wgr17_report["layer1_plus_layer2"]
        print(
            f"[WGR17] Baseline: {b17['patch_count']} 块, {b17['total_area_ha']} ha, pts={b17['planting_points']} | "
            f"L1: {l1_17['patch_count']} 块, {l1_17['total_area_ha']} ha, pts={l1_17['planting_points']} | "
            f"L1+L2: {l2_17['patch_count']} 块, {l2_17['total_area_ha']} ha, pts={l2_17['planting_points']} "
            f"(保留 {l2_17['preserved_point_pct']}%)"
        )

    summary = {
        "wgr15_giant_polygon": {
            "gap_id": top["properties"]["gap_id"],
            "area_ha": round(top["properties"]["area_sqm"] / 1e4, 2),
            "area_sqm": round(top["properties"]["area_sqm"], 2),
            "holes": hole_info,
            "est_by_area_trees": int(round(top["properties"]["area_sqm"] / grid.unit_cell_area_sqm)),
            "plant_pitch_m": round(pitch, 2),
            "unit_cell_area_sqm": round(grid.unit_cell_area_sqm, 2),
        },
        "recommended_occ_ratio": target_ratio,
        "slot_ratio": args.slot_ratio,
        "wgr15_sweep": sweep,
        "wgr17_regression": wgr17_report,
        "images": {
            "young_grid": str(img1.relative_to(ROOT)),
            "patch_cluster": str(img2.relative_to(ROOT)),
        },
    }
    summary_path = args.out_dir / "proto-summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[完成] 汇总已写入 {summary_path.relative_to(ROOT)}")
    print(f"[完成] 对比图：\n  - {img1.relative_to(ROOT)}\n  - {img2.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

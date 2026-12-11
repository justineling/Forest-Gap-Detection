# -*- coding: utf-8 -*-
"""YOLO26 视觉检测 + 树心安全区空地推算引擎（阶段 B · Slice B2）。

核心公式（ADR 0002）：
    可补种空地 = 种植区块（有效影像 ∩ ROI）
               - 已占树位安全区（YOLO26 活树中心 ⊕ 半径 R_safe）
               - 不可种植禁区（林区掩膜 / 人工排除区 / 已知道路与水体）

下游完全复用 `process_image.finalize_features()`：
1. 种植格网直接由 YOLO26 检出的真实油棕树心拟合（无需 DSM/CHM 也能定准三角形行距与局部相位）；
2. 空地多边形继续走林区掩膜、第 1–3 片人工分区硬切、局部相位分类与 Layer 2 正六边形棱角规整；
3. 输出 100% 兼容现有 GeoJSON schema v0.3，桌面端、排坑点位与 ArcGIS 交付包无需改动即可读取。
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.features import shapes as rasterio_shapes
from rasterio.windows import Window
from scipy.spatial import cKDTree
from shapely.geometry import Point, Polygon, box, mapping, shape
from shapely.ops import transform as shp_transform, unary_union

import eval_yolo26_palm as Y26
from grid_prior import (
    DIRFIT_WINDOW_M,
    PERIODOGRAM_METHOD,
    GridModel,
    classify_gaps,
    gap_geometry,
    lattice_phase_origin,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_YOLO_ONNX = ROOT / "models" / "yolo26-palm" / "best.onnx"
DEFAULT_YOLO_CLASSES = ROOT / "models" / "yolo26-palm" / "classes.json"


def _polygon_parts(geom) -> list[Polygon]:
    """把 Polygon / MultiPolygon / GeometryCollection 拆成非空 Polygon 列表。"""
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom]
    if hasattr(geom, "geoms"):
        out: list[Polygon] = []
        for g in geom.geoms:
            out.extend(_polygon_parts(g))
        return out
    return []


def auto_safety_radius_m(plant_pitch_m: float) -> float:
    """按等边三角形株距推导树位安全半径：0.52 × a（夹在 4.0~5.2 m）。

    几何依据：
    1. 等边三角形三株健康树围成的小缝外接圆半径 = a / sqrt(3) ≈ 0.5774 a；
       取 0.52 a 时残余针眼内切半径仅 0.057 a（约 0.49~0.53 m），经 `open_m=0.6 m`
       轻开运算 100% 闭合不留碎缝；
    2. 单株缺株位周围空洞半径 = a - 0.52 a = 0.48 a（约 4.1~4.4 m、~50~60 m²），
       既有足够余量通过 `core_18 ≥ 10 m²` 校验不被误杀为林间空隙，又叠加放样
       `clearance_m=0.5 m` 后保证任意补种点距活树 ≥ 0.52 a + 0.5 m（> 半株距）。
    """
    return round(max(4.0, min(5.2, 0.52 * float(plant_pitch_m))), 3)


def extract_unplantable_utm(
    ds: rasterio.DatasetReader,
    work_crs_str: str,
    px_m: float,
    args,
    *,
    target_utm,
    say=None,
) -> tuple[list[tuple[str, Polygon]], object]:
    """低分辨率单遍提取道路 / 水体 / 办公硬化区掩膜（~0.35 m/px，~3~5 s，零瓦片缝）。

    仅在未传 `--no-landcover` 时运行；若用户提供 `--segment`（DJI Terra 语义分割）
    则自动并入水体第三证据。返回 `([(cls, poly_utm), ...], 扣除后的 target_utm)`。
    """
    if bool(getattr(args, "no_landcover", False)):
        return [], target_utm

    from affine import Affine
    from landcover import LandcoverParams, detect_unplantable

    say = say or (lambda *_a, **_kw: None)
    t0 = time.perf_counter()

    # 1. 目标工作分辨率 ~0.35 m/px（与旧引擎 det_scale=10 同级，上限 4500 px 控内存）
    target_px_m = 0.35
    scale = min(1.0, px_m / target_px_m, 4500.0 / float(max(ds.width, ds.height)))
    out_w = max(64, int(round(ds.width * scale)))
    out_h = max(64, int(round(ds.height * scale)))
    work_px_m = px_m * (ds.width / float(out_w))

    rgb_chw = ds.read([1, 2, 3], out_shape=(3, out_h, out_w), resampling=rasterio.enums.Resampling.bilinear)
    rgb = np.ascontiguousarray(np.transpose(rgb_chw, (1, 2, 0)), dtype=np.uint8)
    valid = rgb.max(axis=2) > 0

    # 2. 若提供 segment.tif，按同尺寸重采样（最近邻保类别码）供水体检测复用
    seg_arr = None
    seg_path = str(getattr(args, "segment", "") or "").strip()
    if seg_path and Path(seg_path).is_file():
        try:
            with rasterio.open(seg_path) as sds:
                seg_arr = sds.read(1, out_shape=(out_h, out_w), resampling=rasterio.enums.Resampling.nearest)
        except Exception as e:  # noqa: BLE001
            say(f"语义分割图读取失败，已忽略（{e}）")
            seg_arr = None

    lc_params = LandcoverParams(water_use_segment=not bool(getattr(args, "no_water_segment", False)))
    masks = detect_unplantable(rgb, valid, work_px_m, lc_params, seg=seg_arr, chm=None)

    tr_ov = ds.transform * Affine.scale(ds.width / float(out_w), ds.height / float(out_h))
    to_utm = Transformer.from_crs(ds.crs or "EPSG:4326", work_crs_str, always_xy=True).transform
    min_area = float(getattr(args, "min_area", 30.0))
    simp_m = float(getattr(args, "simplify_m", 0.3))

    unplantable_items: list[tuple[str, Polygon]] = []
    cut_geoms: list[Polygon] = []
    area_by_cls: dict[str, float] = {}
    for cls in ("water", "road", "office"):
        m = masks.get(cls)
        if m is None or not np.any(m):
            continue
        m_u8 = m.astype(np.uint8)
        raw_polys = [
            shp_transform(to_utm, shape(g))
            for g, v in rasterio_shapes(m_u8, mask=(m_u8 == 1), transform=tr_ov)
            if v == 1
        ]
        if not raw_polys:
            continue
        u = unary_union(raw_polys)
        if not u.is_valid:
            u = u.buffer(0)
        if target_utm is not None and not target_utm.is_empty:
            u = u.intersection(target_utm)
        for p in _polygon_parts(u):
            if float(p.area) < min_area:
                continue
            sp = p.simplify(simp_m, preserve_topology=True) if simp_m > 0 else p
            for part in _polygon_parts(sp):
                if float(part.area) >= min_area:
                    unplantable_items.append((cls, part))
                    cut_geoms.append(part)
                    area_by_cls[cls] = area_by_cls.get(cls, 0.0) + float(part.area)

    if cut_geoms and target_utm is not None and not target_utm.is_empty:
        new_target = target_utm.difference(unary_union(cut_geoms))
        if not new_target.is_valid:
            new_target = new_target.buffer(0)
    else:
        new_target = target_utm

    dt = time.perf_counter() - t0
    if unplantable_items:
        parts_txt = " · ".join(f"{k} {v / 1e4:.2f} ha" for k, v in area_by_cls.items())
        say(f"不可种植地物快扫（{work_px_m:.2f} m/px，耗时 {dt:.1f} s）：扣除 {parts_txt}")
    return unplantable_items, new_target


def extract_valid_footprint_utm(
    ds: rasterio.DatasetReader,
    work_crs_str: str,
    *,
    max_side: int = 1400,
    min_hole_sqm: float = 120.0,
) -> Polygon:
    """低分辨率提取正射影像非黑边有效范围多边形（UTM 米制）。"""
    scale = min(1.0, max_side / float(max(ds.width, ds.height)))
    out_w = max(32, int(round(ds.width * scale)))
    out_h = max(32, int(round(ds.height * scale)))
    rgb = ds.read([1, 2, 3], out_shape=(3, out_h, out_w))
    valid = (rgb.max(axis=0) > 0).astype(np.uint8)

    # 轻闭运算补齐外缘 1~2 像素锯齿
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    valid = cv2.morphologyEx(valid, cv2.MORPH_CLOSE, k)

    from affine import Affine
    tr_ov = ds.transform * Affine.scale(ds.width / float(out_w), ds.height / float(out_h))
    polys_src = [shape(g) for g, v in rasterio_shapes(valid, mask=(valid == 1), transform=tr_ov) if v == 1]
    if not polys_src:
        b = ds.bounds
        polys_src = [box(b.left, b.bottom, b.right, b.top)]

    to_utm = Transformer.from_crs(ds.crs or "EPSG:4326", work_crs_str, always_xy=True).transform
    u = unary_union([shp_transform(to_utm, p) for p in polys_src])
    if not u.is_valid:
        u = u.buffer(0)

    # 去掉影像内偶发的小黑洞噪声，保留真外边界并做 1.0 m 轻简化
    cleaned = []
    for p in _polygon_parts(u):
        if float(p.area) < 100.0:
            continue
        holes = [r for r in p.interiors if Polygon(r).area >= min_hole_sqm]
        cleaned.append(Polygon(p.exterior, holes).simplify(1.0, preserve_topology=True))
    return unary_union(cleaned) if cleaned else u


def detect_palms_onnx(
    in_path: Path,
    ds: rasterio.DatasetReader,
    onnx_path: Path,
    classes_path: Path,
    work_crs_str: str,
    *,
    roi_geom_src=None,
    tile_m: float = 100.0,
    overlap_m: float = 20.0,
    imgsz: int = 640,
    conf_thr: float = 0.25,
    dedup_m: float = 3.5,
    workers: int = 1,
    say=None,
) -> tuple[list[dict], list[dict], dict]:
    """对整幅或 ROI 内正射影像运行 YOLO26 ONNX 滑窗推理，返回 (活树列表, 死树列表, 统计)。"""
    say = say or (lambda *_a, **_kw: None)
    if not onnx_path.exists():
        raise FileNotFoundError(
            f"找不到 YOLO26 权重：{onnx_path}（请按 models/README.md 从 Google Drive 拷回或重新导出）"
        )
    classes = Y26.load_classes(classes_path)
    tr = ds.transform
    px_m = abs(tr.a) * (111_000.0 if abs(tr.a) < 0.01 else 1.0)
    tile_px = max(64, int(round(tile_m / px_m)))
    step_px = max(32, int(round((tile_m - overlap_m) / px_m)))
    src_crs = str(ds.crs or "EPSG:4326")

    # 1. 规划覆盖影像（或 ROI）的 100 m 滑窗列表
    c_start, r_start, c_end, r_end = 0, 0, ds.width, ds.height
    if roi_geom_src is not None and not roi_geom_src.is_empty:
        bx0, by0, bx1, by1 = roi_geom_src.bounds
        inv = ~tr
        c0f, r0f = inv * (bx0, by1)
        c1f, r1f = inv * (bx1, by0)
        c_start = max(0, int(math.floor(min(c0f, c1f))))
        c_end = min(ds.width, int(math.ceil(max(c0f, c1f))))
        r_start = max(0, int(math.floor(min(r0f, r1f))))
        r_end = min(ds.height, int(math.ceil(max(r0f, r1f))))

    rows = list(range(r_start, max(r_start + 1, r_end - tile_px + 1), step_px))
    if not rows or rows[-1] + tile_px < r_end:
        rows.append(max(r_start, r_end - tile_px))
    cols = list(range(c_start, max(c_start + 1, c_end - tile_px + 1), step_px))
    if not cols or cols[-1] + tile_px < c_end:
        cols.append(max(c_start, c_end - tile_px))

    windows: list[tuple[int, int, int, int]] = []
    for r in rows:
        for c in cols:
            w = min(tile_px, ds.width - c)
            h = min(tile_px, ds.height - r)
            if w < 64 or h < 64:
                continue
            if roi_geom_src is not None:
                lon0, lat1 = tr * (c, r)
                lon1, lat0 = tr * (c + w, r + h)
                if not roi_geom_src.intersects(box(lon0, lat0, lon1, lat1)):
                    continue
            windows.append((c, r, w, h))

    # 2. 按线程本地句柄并发推理（OpenCV cv2.dnn C++ 层释放 GIL，4 核可提速 ~3×）
    n_workers = max(1, min(6, (os.cpu_count() or 4) if workers == 0 else int(workers)))
    n_workers = min(n_workers, max(1, len(windows)))
    tls = threading.local()
    opened_ds: list[rasterio.DatasetReader] = []
    ds_lock = threading.Lock()

    def get_ctx():
        if not hasattr(tls, "net"):
            tls.net = cv2.dnn.readNetFromONNX(str(onnx_path))
            local_ds = rasterio.open(in_path)
            tls.ds = local_ds
            tls.to_utm = Transformer.from_crs(src_crs, work_crs_str, always_xy=True)
            with ds_lock:
                opened_ds.append(local_ds)
        return tls.net, tls.ds, tls.to_utm

    def run_one(win_rc: tuple[int, int, int, int]) -> tuple[list[dict], bool]:
        c, r, w, h = win_rc
        net, local_ds, to_utm = get_ctx()
        rgb = local_ds.read([1, 2, 3], window=Window(c, r, w, h), out_shape=(3, imgsz, imgsz))
        if float((rgb.max(axis=0) > 0).mean()) < 0.05:
            return [], False
        img = np.ascontiguousarray(np.transpose(rgb, (1, 2, 0)), dtype=np.uint8)
        dets = Y26.infer_patch(net, img, classes, imgsz=imgsz, conf_thr=conf_thr)
        sx = w / float(imgsz)
        sy = h / float(imgsz)
        out: list[dict] = []
        for d in dets:
            if d["cls"] == "Grass":
                continue
            cx_px = c + (d["x1"] + d["x2"]) * 0.5 * sx
            cy_px = r + (d["y1"] + d["y2"]) * 0.5 * sy
            lon, lat = tr * (cx_px, cy_px)
            if roi_geom_src is not None and not roi_geom_src.contains(Point(lon, lat)):
                continue
            ux, uy = to_utm.transform(lon, lat)
            bw_m = (d["x2"] - d["x1"]) * sx * px_m
            bh_m = (d["y2"] - d["y1"]) * sy * px_m
            out.append({
                "cls": d["cls"], "conf": d["conf"],
                "lon": float(lon), "lat": float(lat),
                "utm_x": float(ux), "utm_y": float(uy),
                "crown_m": round(float((bw_m + bh_m) * 0.5), 2),
            })
        return out, True

    t0 = time.perf_counter()
    raw_dets: list[dict] = []
    n_active = 0
    try:
        if n_workers == 1:
            for item in windows:
                res, used = run_one(item)
                if used:
                    n_active += 1
                    raw_dets.extend(res)
        else:
            with ThreadPoolExecutor(max_workers=n_workers) as ex:
                for res, used in ex.map(run_one, windows):
                    if used:
                        n_active += 1
                        raw_dets.extend(res)
    finally:
        for d_h in opened_ds:
            try:
                d_h.close()
            except Exception:
                pass
    elapsed = time.perf_counter() - t0

    # 3. 全局按置信度降序做跨窗去重（cKDTree 加速，数万株 < 50 ms）
    raw_dets.sort(key=lambda x: -x["conf"])
    live_trees: list[dict] = []
    dead_trees: list[dict] = []
    if raw_dets:
        pts_all = np.array([[d["utm_x"], d["utm_y"]] for d in raw_dets], dtype=np.float64)
        kd = cKDTree(pts_all)
        suppressed = np.zeros(len(raw_dets), dtype=bool)
        for i, d in enumerate(raw_dets):
            if suppressed[i]:
                continue
            for j in kd.query_ball_point(pts_all[i], dedup_m):
                if j > i:
                    suppressed[j] = True
            if d["cls"] in Y26.LIVE_PALM_CLASSES:
                live_trees.append(d)
            elif d["cls"] == "Dead":
                dead_trees.append(d)

    by_cls: dict[str, int] = {}
    for d in live_trees + dead_trees:
        by_cls[d["cls"]] = by_cls.get(d["cls"], 0) + 1

    meta = {
        "windows_planned": len(windows),
        "windows_inferred": n_active,
        "workers": n_workers,
        "infer_s": round(elapsed, 2),
        "ms_per_window": round(elapsed / max(1, n_active) * 1000.0, 1),
        "tile_m": tile_m,
        "gsd_cm": round(tile_m / imgsz * 100.0, 1),
        "conf_thr": conf_thr,
        "live_count": len(live_trees),
        "dead_count": len(dead_trees),
        "by_cls": by_cls,
    }
    say(
        f"YOLO26 树冠识别：{n_active} 个 {tile_m:g} m 滑窗（workers={n_workers}，耗时 {elapsed:.1f} s）→ "
        f"活树 {len(live_trees):,} 株（Healthy {by_cls.get('Healthy', 0):,} · "
        f"Small {by_cls.get('Small', 0):,} · Yellow {by_cls.get('Yellow', 0):,}），"
        f"死株 {len(dead_trees):,} 株"
    )
    return live_trees, dead_trees, meta


def compute_safety_zone_gaps(
    target_area_utm,
    tree_points_utm: np.ndarray,
    safety_radius_m: float,
    *,
    min_area_sqm: float = 30.0,
    open_m: float = 0.6,
    simplify_m: float = 0.3,
) -> list[Polygon]:
    """用「目标区 - 树位安全区并集」推算原始可补种空地多边形（纯 UTM 几何，零影像依赖）。

    1. 每棵已识别活树（及后续 Slice B3 导入的小苗 KML 点）按 `safety_radius_m` 生成安全保护圆；
    2. 从目标种植区扣去安全区并集；
    3. 做轻开运算（0.5 m）抹除行间极细毛刺，保留 ≥ min_area_sqm 的真实缺株与连片空地。
    """
    if target_area_utm is None or target_area_utm.is_empty:
        return []
    if tree_points_utm is not None and len(tree_points_utm) > 0:
        circles = [Point(float(x), float(y)).buffer(float(safety_radius_m), quad_segs=10)
                   for x, y in tree_points_utm]
        occupied = unary_union(circles)
        diff = target_area_utm.difference(occupied)
    else:
        diff = target_area_utm

    if diff.is_empty:
        return []
    if open_m > 0:
        diff = diff.buffer(-open_m, quad_segs=6).buffer(open_m, quad_segs=6)
    if diff.is_empty:
        return []

    gaps: list[Polygon] = []
    for p in _polygon_parts(diff):
        if float(p.area) < min_area_sqm:
            continue
        sp = p.simplify(simplify_m, preserve_topology=True) if simplify_m > 0 else p
        for part in _polygon_parts(sp):
            if float(part.area) >= min_area_sqm:
                gaps.append(part)
    gaps.sort(key=lambda p: (-float(p.area), p.centroid.x, p.centroid.y))
    return gaps


def build_grid_from_tree_centers(
    tops_utm: np.ndarray,
    args,
    *,
    say=None,
) -> tuple[GridModel, dict]:
    """直接基于 YOLO26 识别出的油棕树心拟合三角形种植格网，并挂载 `_lattice_tops` 供局部相位复用。"""
    import process_image as PI

    say = say or PI.log
    prior_pitch = PI.lattice_prior_pitch(args)
    if tops_utm is not None and len(tops_utm) >= 200:
        lat, dirfit, why_reject, why_check = PI.fit_chm_lattice(tops_utm, prior_pitch)
        if why_reject is None:
            say(f"格网检验（YOLO26 树心，{dirfit['windows']} 个 {DIRFIT_WINDOW_M:g} m 窗口）：{why_check} → 等边三角种植")
            pitch, row, skew, az = lat["pitch"], lat["row"], lat["skew"], lat["azimuth_deg"]
            ref = np.median(tops_utm, axis=0)
            origin, _coh = lattice_phase_origin(tops_utm, pitch, row, skew, az, ref=ref)
            kd = cKDTree(tops_utm)
            cohs = []
            lo, hi = tops_utm.min(axis=0), tops_utm.max(axis=0)
            for x in np.arange(lo[0], hi[0], 160.0):
                for y in np.arange(lo[1], hi[1], 160.0):
                    idx = kd.query_ball_point((x, y), 40.0)
                    if len(idx) >= PI.LATTICE_MIN_TOPS:
                        cohs.append(lattice_phase_origin(tops_utm[idx], pitch, row, skew, az, ref=(x, y))[1])
            q = float(np.median(cohs)) if cohs else 0.35
            args._lattice_tops = tops_utm
            grid = GridModel(
                plant_pitch_m=pitch, row_pitch_m=row, skew_offset_m=skew,
                origin_x_m=float(origin[0]), origin_y_m=float(origin[1]), row_azimuth_deg=az,
                quality=q, method=PERIODOGRAM_METHOD, density_per_ha=1e4 / (pitch * row),
                node_count=int(len(tops_utm)), regularity=q,
                notes=(f"YOLO26 油棕树心 {len(tops_utm):,} 个二维周期图（对比度 {lat['contrast']:.0f}）；"
                       f"局部相干度中位 {q:.2f}"),
            )
            say(f"格网（YOLO26 树心周期图）：株距 {pitch:.3f} m / 行距 {row:.3f} m / 方位 {az:.3f}° / "
                f"对比度 {lat['contrast']:.0f} / 局部相干度中位 {q:.2f}")
            report = {
                "source": "yolo26_periodogram",
                "tops": int(len(tops_utm)),
                "contrast": round(lat["contrast"], 1),
                "local_coherence_median": round(q, 3),
                "pitch_search_m": [round(v, 3) for v in lat["pitch_range"]],
                "consensus": grid.to_dict(),
                "requested": 0, "probed": 0, "used": int(len(tops_utm)), "samples": [],
            }
            return grid, report
        say(f"YOLO26 树心周期图未采用（{why_reject}），退回设计密度先验格网")

    # 回退：点数不足（如小 ROI）时按目标密度推导标准等边三角形先验格网
    args._lattice_tops = None
    pitch = float(prior_pitch)
    row = pitch * math.sin(math.radians(60.0))
    skew = pitch / 2.0
    ox, oy = (float(np.median(tops_utm[:, 0])), float(np.median(tops_utm[:, 1]))) if (
        tops_utm is not None and len(tops_utm) > 0
    ) else (0.0, 0.0)
    grid = GridModel(
        plant_pitch_m=pitch, row_pitch_m=row, skew_offset_m=skew,
        origin_x_m=ox, origin_y_m=oy, row_azimuth_deg=0.0,
        quality=0.0, method="prior_fallback", density_per_ha=1e4 / (pitch * row),
        node_count=int(len(tops_utm)) if tops_utm is not None else 0,
        notes="YOLO26 有效树心不足以拟合周期图，按设计密度先验回退",
    )
    report = {"source": "prior_fallback", "tops": grid.node_count, "consensus": grid.to_dict(),
              "requested": 0, "probed": 0, "used": grid.node_count, "samples": []}
    return grid, report


def run_yolo26_pipeline(
    ds: rasterio.DatasetReader,
    in_path: Path,
    px_m: float,
    area_ha: float,
    args,
    *,
    out_json: Path,
    say=None,
) -> int:
    """执行 YOLO26 树心安全区完整检测管线并写出标准 GeoJSON（schema v0.3）。"""
    import process_image as PI

    say = say or PI.log
    t_all = time.perf_counter()
    src_crs = str(ds.crs or "EPSG:4326")
    work_crs_str = PI.work_crs()
    to_utm = Transformer.from_crs(src_crs, work_crs_str, always_xy=True).transform
    to_src = Transformer.from_crs(work_crs_str, src_crs, always_xy=True).transform

    # 1. 提取有效影像范围并叠加可选 ROI
    valid_poly_utm = extract_valid_footprint_utm(ds, work_crs_str)
    roi_geom_src = None
    if getattr(args, "roi", ""):
        roi_geom_src = PI.load_roi(args.roi, dst_crs=src_crs)
        roi_utm = shp_transform(to_utm, roi_geom_src)
        target_utm = valid_poly_utm.intersection(roi_utm)
    else:
        target_utm = valid_poly_utm

    # 2. 运行 YOLO26 ONNX 滑窗推理提取油棕树心
    onnx_path = Path(getattr(args, "yolo_onnx", "") or DEFAULT_YOLO_ONNX)
    if not onnx_path.is_absolute():
        onnx_path = (ROOT / onnx_path).resolve()
    classes_path = onnx_path.parent / "classes.json"
    live_trees, dead_trees, det_meta = detect_palms_onnx(
        in_path, ds, onnx_path, classes_path, work_crs_str,
        roi_geom_src=roi_geom_src,
        tile_m=float(getattr(args, "yolo_tile_m", 100.0)),
        overlap_m=20.0,
        conf_thr=float(getattr(args, "yolo_conf", 0.25)),
        dedup_m=3.5,
        workers=int(getattr(args, "workers", 1)),
        say=say,
    )

    tops_utm = np.array([[t["utm_x"], t["utm_y"]] for t in live_trees], dtype=np.float64) if live_trees else np.empty((0, 2))

    # 3. 直接用 YOLO26 树心拟合种植格网（无 CHM 依赖），并确定树位安全半径
    grid, report = build_grid_from_tree_centers(tops_utm, args, say=say)
    user_r = float(getattr(args, "tree_safety_radius_m", 0.0) or 0.0)
    r_safe = user_r if user_r > 0 else auto_safety_radius_m(grid.plant_pitch_m)
    say(f"树位安全区扣除：R_safe = {r_safe:.2f} m（株距 {grid.plant_pitch_m:.2f} m × {r_safe / max(grid.plant_pitch_m, 1e-6):.2f}）")

    # 4. 快扫扣除道路 / 水体 / 办公硬化区（~0.35 m/px，未设 --no-landcover 时启用）
    unplantable_items, plantable_target_utm = extract_unplantable_utm(
        ds, work_crs_str, px_m, args, target_utm=target_utm, say=say,
    )

    # 5. 扣去已占树位安全区 → 原始空地多边形并初分类
    raw_gaps_utm = compute_safety_zone_gaps(
        plantable_target_utm, tops_utm, r_safe,
        min_area_sqm=float(getattr(args, "min_area", 30.0)),
        open_m=0.6,
        simplify_m=float(getattr(args, "simplify_m", 0.3)),
    )
    geoms_cls = [gap_geometry(p, f"Y26-{i:04d}", float(p.area)) for i, p in enumerate(raw_gaps_utm, 1)]
    labs = classify_gaps(geoms_cls, grid, **PI.classify_kwargs(args)) if geoms_cls else []
    features = [
        PI._gap_feature(f"Y26-{i:04d}", p, float(p.area), lab, shp_transform(to_src, p))
        for i, (p, lab) in enumerate(zip(raw_gaps_utm, labs), 1)
    ]
    for j, (cls, p) in enumerate(unplantable_items, 1):
        features.append(
            PI._unplantable_feature(f"Y26-U{j:04d}", p, float(p.area), cls, shp_transform(to_src, p))
        )

    # 6. 无缝复用 finalize_features（林区掩膜 / 人工排除区与道路水体 / 局部相位 / Layer 2 六边形裁剪）
    features, counts, area_total = PI.finalize_features(features, grid, args, src_crs, say=say)

    # 6. 按标准 schema v0.3 落盘输出
    gj = PI.build_full_geojson(
        args, in_path, px_m, area_ha, grid, report,
        features, counts, area_total,
        det_meta["windows_inferred"], det_meta["windows_planned"],
    )
    gj["model"] = {
        "name": "yolo26_palm_safety_zone",
        "type": "vision_detection_safety_zone",
        "onnx_path": str(onnx_path.relative_to(ROOT)) if onnx_path.is_relative_to(ROOT) else str(onnx_path),
        "safety_radius_m": r_safe,
        "live_trees": len(live_trees),
        "dead_trees": len(dead_trees),
        "by_cls": det_meta["by_cls"],
        "infer_s": det_meta["infer_s"],
        "note": "YOLO26 ONNX 单株油棕树心识别 + 安全区求补 + 既有格网排坑与六边形规整",
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(gj, ensure_ascii=False), encoding="utf-8")
    ds.close()

    total_s = time.perf_counter() - t_all
    s_def = gj["summary"]["plantable_area_definite_sqm"]
    n_def = gj["summary"]["by_priority"]["definite_plant"]["count"]
    say(f"YOLO26 引擎完成：总耗时 {total_s:.1f} s · 确定需补种 {n_def} 块 / {s_def:,.0f} m²（{s_def / 1e4:.2f} ha） → {out_json}")
    return 0

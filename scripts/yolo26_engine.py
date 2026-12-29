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
import sys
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
from shapely.strtree import STRtree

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


def resolve_yolo_onnx(explicit: str = "") -> Path:
    """解析 YOLO26 ONNX 模型路径，兼容开发态源码与 PyInstaller 打包运行时。

    1. 显式传入路径优先（相对路径依次按可执行目录、仓库根、FGD_DATA_ROOT 补全）；
    2. 未显式传入时，依次探测冻结运行时目录、仓库 `models/yolo26-palm/best.onnx`
       与 `FGD_DATA_ROOT`。
    """
    rel_default = Path("models") / "yolo26-palm" / "best.onnx"
    search_bases: list[Path] = [ROOT]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        search_bases.insert(0, exe_dir)
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            search_bases.insert(1, Path(meipass))
    data_root = os.environ.get("FGD_DATA_ROOT", "").strip()
    if data_root:
        search_bases.append(Path(data_root))

    raw = str(explicit or "").strip()
    if raw:
        p = Path(raw)
        if p.is_absolute():
            return p
        for base in search_bases:
            cand = (base / p).resolve()
            if cand.is_file():
                return cand
        return (ROOT / p).resolve()

    for base in search_bases:
        cand = base / rel_default
        if cand.is_file():
            return cand.resolve()
    return DEFAULT_YOLO_ONNX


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


# 图斑外形规整的尺寸（米 / 平方米，全部是地面真实尺寸，所有区块共用，不随影像分辨率或区块变）。
# 水体 / 办公区是像素掩膜直接描边，锯齿约 0.35 m 一级，并带大量几平方米的碎洞：
#   (外扩补缝, 内收去刺)。水体内收更小，免得把窄沟磨断；办公区多为大块面，可以磨得更干净。
TIDY_MASK_M = {"water": (1.2, 0.5), "office": (1.5, 1.0)}
TIDY_MASK_HOLE_SQM = 40.0       # 小于此面积的内部碎洞填平（约半个株位，种不下一棵树）
TIDY_MASK_SIMPLIFY_M = 0.6
TIDY_MASK_MIN_COVER = 0.85      # 规整后至少要盖住原范围的比例
TIDY_GAP_HOLE_SQM = 25.0        # 与 Layer 2 连片空地的针眼洞口径一致
TIDY_GAP_SIMPLIFY_M = 0.8
TIDY_SLOT_MAX_SHIFT_M = 0.3     # 单株空缺换外形后，补种点最多允许挪这么远，否则退回原形
FOREST_PINHOLE_SQM = 350.0      # 一两株孤立“油棕”在林中留下的保护圈约 90~250 m²
FOREST_PINHOLE_MAX_TREES = 2


# 水体 / 办公区 / 道路的复查门槛（只用于新引擎；所有区块共用）。
# 低分辨率快扫只看颜色：树影被天光照成偏蓝，会当成水；清场后的枯枝、裸土又亮又灰，会当成硬化地。
# 复查时回到约 0.1 m 分辨率看细纹理：水面和压实场地是平滑的，地上的枯枝在暗处、亮处都是粗糙的。
RECHECK_PX_M = 0.10
WATER_SMOOTH = (0.04, 0.3)      # 平滑点：5×5 亮度标准差 ≤ 0.04 × 亮度 + 0.3（按亮度折算，暗处的影子才不会显得平）
WATER_SMOOTH_MIN_SQM = 0.5      # 有这么大一片连着的平滑面，就认作有水面；沟面常被叶子遮掉大半，不能要求更多
DITCH_MIN_ASPECT = 5.0          # 窄沟里草叶多，几乎看不到平滑面，改按“又窄又长”认
DITCH_MAX_WIDTH_M = 3.5
HARD_BRIGHT_MIN = 200.0         # 屋顶、白色路面、水面反光都比裸土亮；整幅偏暗时按亮度中位数折算，取两者较低的
HARD_BRIGHT_RATIO = 1.95
YARD_SMOOTH_MAX = 8.0           # 不够亮的压实场地：要平滑，而且离油棕至少一个株距（树间的浅色裸土不算）
# 道路连成一张网，路边的空地常和路粘在一起，不能整块判断，要在网里把空地切出来。
# 粗糙度 = 5×5 亮度标准差 ÷ 亮度（%），按亮度折算后，反光的白路不会因为亮而显得粗糙。
ROAD_ROUGH_WIN_M = 2.5
ROAD_ROUGH_MAX = 7.5            # 不超过此值的是压实路面（浑水也很平滑，一并留下）
ROAD_CORE_MIN_SQM = 15.0        # 平滑面至少这么大才算路面，空地里零星的平整处不算
ROAD_SHOULDER_M = 2.5           # 路面两侧这么宽算路肩，跟着路留下
ROAD_BRIDGE_M = 5.0             # 树荫、车辙造成的断口，两头都是路面就接上
ROAD_RUBBLE_ROUGH_MAX = 8.5     # 碎石路、土路粗糙一些，但更亮、或偏黄褐；清场空地是灰的
ROAD_BROWN_MIN = 15.0           # 偏黄褐：红比蓝至少高这么多


def _tidy_outline(poly: Polygon, grow_m: float, shrink_m: float,
                  min_hole_sqm: float, simplify_m: float) -> list[Polygon]:
    """把锯齿或带尖角的轮廓修成简洁多边形：补窄缝 → 去细刺 → 填碎洞 → 拉直边线。"""
    g = (poly.buffer(grow_m, quad_segs=4)
         .buffer(-(grow_m + shrink_m), quad_segs=4)
         .buffer(shrink_m, quad_segs=4))
    out: list[Polygon] = []
    for q in _polygon_parts(g):
        holes = [r for r in q.interiors if Polygon(r).area >= min_hole_sqm]
        out.extend(_polygon_parts(Polygon(q.exterior, holes).simplify(simplify_m, preserve_topology=True)))
    return out


def tidy_mask_polygons(cls: str, polys: list[Polygon], *, target_utm, min_area_sqm: float) -> list[Polygon]:
    """规整一类像素掩膜图斑（水体 / 办公区）的外形，只改边线，不改判别结果。

    每块逐档放轻去刺力度，直到规整后仍盖住原范围的 85%；都不行就保留原形。
    这一步只管好不好看：细沟、或面积刚过门槛的小水沟一旦被磨到门槛以下，就会整块消失，
    原位置随即被当成空地排上补种点（WGR08、WGR24 实测各有 1 处）。
    """
    if cls not in TIDY_MASK_M or not polys:
        return polys
    grow_m, shrink_m = TIDY_MASK_M[cls]
    tidied: list[Polygon] = []
    for p in polys:
        best = [p]
        for shrink in (shrink_m, shrink_m * 0.5, 0.0):
            cand = [q for q in _tidy_outline(p, grow_m, shrink, TIDY_MASK_HOLE_SQM, TIDY_MASK_SIMPLIFY_M)
                    if float(q.area) >= min_area_sqm]
            if cand and unary_union(cand).intersection(p).area >= TIDY_MASK_MIN_COVER * p.area:
                best = cand
                break
        tidied.extend(best)
    merged = unary_union(tidied)
    if target_utm is not None and not target_utm.is_empty:
        merged = merged.intersection(target_utm)
    return [q for q in _polygon_parts(merged) if float(q.area) >= min_area_sqm]


def fill_forest_pinholes(polys: list[Polygon], *, target_utm, tree_points_utm=None,
                         keep_points_utm=None) -> tuple[list[Polygon], int]:
    """填平野生林内部的小洞，返回 (新多边形, 填平个数)。

    洞来自林中零星被认成油棕的树：每株都会留一个保护圈，圈里又被当成空地。
    只填洞、不动外边界 —— 试过“先删孤立油棕再算野生林”，会把稀疏种植区整片吞进野生林。
    洞里识别到 3 株以上油棕时不填（成排的多半是真种的，WGR15 实测有这种）；
    洞里有现场 GPS 小苗（keep_points_utm）时也不填，那是实地确认过的种植位置。
    """
    def count_in(h: Polygon, pts) -> int:
        if pts is None or len(pts) == 0:
            return 0
        a = np.asarray(pts, dtype=np.float64)
        x0, y0, x1, y1 = h.bounds
        near = a[(a[:, 0] >= x0) & (a[:, 0] <= x1) & (a[:, 1] >= y0) & (a[:, 1] <= y1)]
        return sum(h.covers(Point(float(x), float(y))) for x, y in near)

    out: list[Polygon] = []
    n_filled = 0
    for p in polys:
        holes, partial = [], []
        for r in p.interiors:
            h = Polygon(r)
            if (float(h.area) > FOREST_PINHOLE_SQM or count_in(h, tree_points_utm) > FOREST_PINHOLE_MAX_TREES
                    or count_in(h, keep_points_utm) > 0):
                holes.append(r)
                continue
            n_filled += 1
            if target_utm is not None and not target_utm.is_empty:
                inside = h.intersection(target_utm)
                if float(h.area - inside.area) > 0.5:      # 洞里有路 / 水：只填其余部分
                    holes.append(r)
                    partial.append(inside)
        q = Polygon(p.exterior, holes)
        if partial:
            # 外扩 5 cm 再合并，免得填进去的部分与林子之间留下发丝宽的缝。
            # 不能整块再裁回 target_utm：那会把路边的像素锯齿带到林子外边界上
            q = unary_union([q, *(x.buffer(0.05) for x in partial)])
            q = unary_union([Polygon(x.exterior, [r for r in x.interiors if Polygon(r).area >= 1.0])
                             for x in _polygon_parts(q) if float(x.area) >= 30.0])
        out.extend(_polygon_parts(q))
    return out, n_filled


def tidy_small_gap_shapes(features: list[dict], grid: GridModel, src_crs: str, *,
                          allowed_utm=None, min_area_sqm: float = 30.0, say=None) -> list[dict]:
    """规整单株空缺 / 林间空隙 / 不确定三类小块的外形（连片空地已由 Layer 2 规整，不动）。

    这些小块是目标区扣掉一圈圆形树位后的残边，看起来像海星。
    1. 单株空缺：换成以补种点为中心、对齐种植行的六边形，与连片空地同一种画法；
    2. 另外两类没有补种点：去尖角、拉直边线；
    3. 不越进路 / 水 / 办公区 / 野生林，也不越出 allowed_utm（检测范围减去用户排除区）；
       补种点会被挤到边上或换位置、或面积掉到最小门槛以下时，保留原形；
    4. 不丢空地：有的块其实占两个株位，缩成一个六边形会把旁边真缺的那棵从图上抹掉
       （WGR17 实测有这种），这时退一档只去尖角，再不行就保留原形。
    类别、编号与补种点都不变，只更新几何、面积和质心。
    """
    import process_image as PI
    from planting_points import generate_planting_points

    say = say or PI.log
    slots = [f for f in features if f["properties"].get("class") == PI.CLASS_VACANT_SLOT]
    small = slots + [f for f in features
                     if f["properties"].get("class") in (PI.CLASS_ALLEY_GAP, PI.CLASS_UNCERTAIN)]
    if not small:
        return features
    crs = PI.work_crs()
    to_utm = Transformer.from_crs(src_crs, crs, always_xy=True).transform
    to_src = Transformer.from_crs(crs, src_crs, always_xy=True).transform
    pitch = float(grid.plant_pitch_m)

    def slot_points(fs: list[dict]) -> dict[str, Point]:
        if not fs:
            return {}
        res = generate_planting_points(fs, grid, clearance_m=0.5, target_crs=crs)
        return {str(q["gap_id"]): Point(q["utm_x"], q["utm_y"]) for q in res["points"]}

    pts = slot_points(slots)

    az = math.radians(float(getattr(grid, "row_azimuth_deg", 0.0)))
    r_hex = 1.015 * pitch / math.sqrt(3.0)
    hex_xy = [(r_hex * math.cos(az + math.pi / 6.0 + k * math.pi / 3.0),
               r_hex * math.sin(az + math.pi / 6.0 + k * math.pi / 3.0)) for k in range(6)]
    blocked = [shp_transform(to_utm, shape(f["geometry"])).buffer(0) for f in features
               if f["properties"].get("class") not in PI.PLANTABLE_GAP_CLASSES]
    tree = STRtree(blocked) if blocked else None

    def clip(geom):
        """裁到允许范围内并让开路 / 水 / 办公区 / 野生林，取最大的一块。"""
        if allowed_utm is not None and not allowed_utm.is_empty:
            geom = geom.intersection(allowed_utm)
        near = [blocked[int(i)] for i in tree.query(geom)] if tree is not None and not geom.is_empty else []
        if near:
            geom = geom.difference(unary_union(near))
        return max(_polygon_parts(geom), key=lambda z: z.area, default=None)

    def candidates(g, pt):
        """由整齐到保守逐个给出候选外形：先六边形，再去尖角（力度逐档放轻，
        免得把哑铃形的块从细腰处磨成两截、只剩一半）。"""
        if pt is not None:
            yield Polygon([(pt.x + dx, pt.y + dy) for dx, dy in hex_xy]).intersection(g.buffer(1.0))
        for shrink in (1.0, 0.5, 0.0):
            yield unary_union(_tidy_outline(g, 0.6, shrink, TIDY_GAP_HOLE_SQM, TIDY_GAP_SIMPLIFY_M))

    def usable(g, q, pt) -> bool:
        """规整结果能不能用：面积够、补种点仍在里面，且没有丢掉一块够种的空地。"""
        if q is None or float(q.area) < min_area_sqm or (pt is not None and not q.buffer(-0.5).contains(pt)):
            return False
        rest = g.difference(q).buffer(-1.0, quad_segs=4).buffer(1.0, quad_segs=4)
        return all(float(p.area) < min_area_sqm for p in _polygon_parts(rest))

    done: dict[int, dict] = {}
    for f in small:
        pr = f["properties"]
        g = shp_transform(to_utm, shape(f["geometry"])).buffer(0)
        pt = pts.get(str(pr.get("gap_id") or ""))
        if pt is None and pr["class"] == PI.CLASS_VACANT_SLOT:
            continue
        for shaped in candidates(g, pt):
            q = clip(shaped)
            if q is not None:
                q = clip(q.simplify(TIDY_GAP_SIMPLIFY_M, preserve_topology=True))   # 拉直后可能越界，再裁一次
            if usable(g, q, pt):
                break
        else:
            continue
        g_src = shp_transform(to_src, q)
        if not g_src.is_valid:
            continue
        npr = dict(pr)
        npr["area_sqm"] = round(float(q.area), 2)
        npr["centroid_utm"] = [round(q.centroid.x, 2), round(q.centroid.y, 2)]
        done[id(f)] = {**f, "properties": npr, "geometry": mapping(g_src)}

    # 交付时补种点是按最终外形重新算的，这里用同一个函数复算一遍，挪了位置的退回原形
    after = slot_points([done.get(id(f), f) for f in slots])
    for f in slots:
        gid = str(f["properties"].get("gap_id") or "")
        if id(f) in done and (gid not in after or after[gid].distance(pts[gid]) > TIDY_SLOT_MAX_SHIFT_M):
            del done[id(f)]
    n_new = len(done)
    say(f"小块外形规整：单株空缺 / 林间空隙 / 不确定共 {len(small)} 块，规整 {n_new} 块，"
        f"{len(small) - n_new} 块太窄或受路水限制保留原形")
    return [done.get(id(f), f) for f in features]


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


def detect_wild_forest_utm(
    ds: rasterio.DatasetReader,
    in_path: Path,
    tops_utm: np.ndarray,
    work_crs_str: str,
    px_m: float,
    plant_pitch_m: float,
    safety_radius_m: float,
    args,
    *,
    target_utm,
    seedling_utm=None,
    say=None,
) -> tuple[list[Polygon], object, dict]:
    """基于「YOLO26 无油棕 + 连续浓密高植被」生成像素级平滑野生林掩膜（替代 100 m 锯齿方块）。

    1. 当 `--forest-mode include` 时直接跳过，把森林也计入可种植范围；
    2. 在 `~1.5 m/px` 低分辨率上，先以 `max(9.5, 1.15 × 株距)` 半径保护所有已识别油棕及林内缺株；
    3. 结合归一化绿度（NDG ≥ 0.06）与高度/冠层粗糙度（优先 `chm.tif`，其次同目录 `dsm.tif`，无高程时回退纯 RGB 浓绿判据），
       剔除清场裸土、平坦草地与低矮幼苗，仅锁定成片（≥ 0.8 ha）天然野生杂树林；
    4. 经闭/开形态学平滑并避让油棕首行边缘，返回紧贴真实林缘的 UTM 多边形；
    5. 填平林内一两株孤立“油棕”留下的小洞（有 GPS 小苗的洞不填），外边界不变。
    """
    forest_mode = str(getattr(args, "forest_mode", "exclude") or "exclude").lower()
    if forest_mode == "include":
        return [], target_utm, {"mode": "include", "source": "disabled", "polygons": 0, "area_ha": 0.0}

    from affine import Affine
    from scipy import ndimage as ndi

    say = say or (lambda *_a, **_kw: None)
    t0 = time.perf_counter()

    # 1. 在 ~1.5 m/px（最长边 ≤ 1200 px）上读取 RGB，平衡边缘清晰度与秒级速度
    target_px_m = 1.5
    scale = min(1.0, px_m / target_px_m, 1200.0 / float(max(ds.width, ds.height)))
    out_w = max(64, int(round(ds.width * scale)))
    out_h = max(64, int(round(ds.height * scale)))
    work_px_m = px_m * (ds.width / float(out_w))

    rgb_chw = ds.read([1, 2, 3], out_shape=(3, out_h, out_w), resampling=rasterio.enums.Resampling.bilinear)
    rgb = np.transpose(rgb_chw, (1, 2, 0)).astype(np.float32)
    valid = rgb.max(axis=2) > 0
    if not np.any(valid):
        return [], target_utm, {"mode": "exclude", "source": "empty", "polygons": 0, "area_ha": 0.0}

    R, G, B = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    ndg = (2.0 * G - R - B) / (R + G + B + 1.0)
    exg = 2.0 * G - R - B

    tr_ov = ds.transform * Affine.scale(ds.width / float(out_w), ds.height / float(out_h))
    inv_tr_ov = ~tr_ov
    src_crs = str(ds.crs or "EPSG:4326")
    to_src = Transformer.from_crs(work_crs_str, src_crs, always_xy=True).transform
    to_utm = Transformer.from_crs(src_crs, work_crs_str, always_xy=True).transform

    # 2. 构建油棕树位保护区：宽保护（1.15a）防止油棕林内缺株误入野生林，窄保护（R_safe+1m）用于闭运算后防越界
    palm_pts_mask = np.zeros((out_h, out_w), dtype=np.uint8)
    if tops_utm is not None and len(tops_utm) > 0:
        sx, sy = to_src(tops_utm[:, 0], tops_utm[:, 1])
        cols, rows = inv_tr_ov * (sx, sy)
        ci = np.round(cols).astype(np.int32)
        ri = np.round(rows).astype(np.int32)
        ok = (ci >= 0) & (ci < out_w) & (ri >= 0) & (ri < out_h)
        palm_pts_mask[ri[ok], ci[ok]] = 1

    r_guard_px = max(2, int(round(max(9.5, 1.15 * float(plant_pitch_m)) / work_px_m)))
    k_guard = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r_guard_px + 1, 2 * r_guard_px + 1))
    palm_guard = cv2.dilate(palm_pts_mask, k_guard) > 0

    r_tight_px = max(1, int(round((float(safety_radius_m) + 1.0) / work_px_m)))
    k_tight = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r_tight_px + 1, 2 * r_tight_px + 1))
    palm_tight = cv2.dilate(palm_pts_mask, k_tight) > 0

    # 3. 优先融合高程（chm.tif → 同目录 dsm.tif）过滤平坦草地与清场裸土，缺高程时回退纯 RGB 浓绿判据
    elev_source = "rgb_only"
    tall_canopy = None
    chm_arg = str(getattr(args, "chm", "") or "").strip()
    chm_path = Path(chm_arg) if chm_arg and Path(chm_arg).is_file() else None
    dsm_cand = in_path.parent / "dsm.tif"
    dsm_path = dsm_cand if dsm_cand.is_file() else None

    if chm_path is not None:
        try:
            with rasterio.open(chm_path) as cds:
                chm_arr = cds.read(1, out_shape=(out_h, out_w), resampling=rasterio.enums.Resampling.bilinear).astype(np.float32)
            tall_canopy = np.isfinite(chm_arr) & (chm_arr >= 2.5)
            elev_source = "chm"
        except Exception:  # noqa: BLE001
            tall_canopy = None

    if tall_canopy is None and dsm_path is not None:
        try:
            with rasterio.open(dsm_path) as dds:
                dsm = dds.read(1, out_shape=(out_h, out_w), resampling=rasterio.enums.Resampling.bilinear).astype(np.float32)
                nd = dds.nodata
            vd = np.isfinite(dsm) & (dsm > -100.0) & (dsm < 5000.0)
            if nd is not None and np.isfinite(nd):
                vd &= (np.abs(dsm - float(nd)) > 1e-3)
            if np.any(vd):
                idx = ndi.distance_transform_edt(~vd, return_distances=False, return_indices=True)
                dsm_f = dsm[tuple(idx)]
                # 9 m 窗口 DSM 粗糙度（野生乔木树冠高低错落 std 通常 1.4~4.0 m，草地/清场裸土 <0.6 m）
                k_r = max(3, int(round(9.0 / work_px_m)) | 1)
                m1 = cv2.blur(dsm_f, (k_r, k_r))
                m2 = cv2.blur(dsm_f * dsm_f, (k_r, k_r))
                rough = np.sqrt(np.maximum(m2 - m1 * m1, 0.0))
                # 220 m 大尺度形态学开运算估地面趋势，让数十公顷密林腹地也能算出真实树高
                s = 6
                sh, sw = max(8, out_h // s), max(8, out_w // s)
                dsm_s = cv2.resize(dsm_f, (sw, sh), interpolation=cv2.INTER_AREA)
                k_g = max(5, int(round(220.0 / (work_px_m * s))) | 1)
                ker_g = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_g, k_g))
                g_s = cv2.GaussianBlur(cv2.morphologyEx(dsm_s, cv2.MORPH_OPEN, ker_g), (0, 0), sigmaX=max(1.0, k_g * 0.25))
                ground = cv2.resize(g_s, (out_w, out_h), interpolation=cv2.INTER_LINEAR)
                rel_h = np.where(vd, np.maximum(0.0, dsm_f - ground), 0.0)
                tall_canopy = vd & ((rough >= 0.85) | (rel_h >= 2.5))
                elev_source = "dsm"
        except Exception:  # noqa: BLE001
            tall_canopy = None

    if tall_canopy is not None:
        wild = valid & (~palm_guard) & (ndg >= 0.06) & tall_canopy
        min_forest_ha = 0.8
    else:
        wild = valid & (~palm_guard) & (ndg >= 0.10) & (exg >= 28.0)
        min_forest_ha = 1.5

    # 4. 形态学平滑（闭 6 m 填树荫缝 → 填 <0.35 ha 内部碎洞 → 开 5 m 除细毛刺 → 过滤小斑块）
    r_close = max(2, int(round(6.0 / work_px_m)))
    r_open = max(2, int(round(5.0 / work_px_m)))
    k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r_close + 1, 2 * r_close + 1))
    k_open = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r_open + 1, 2 * r_open + 1))
    w_u8 = cv2.morphologyEx(wild.astype(np.uint8), cv2.MORPH_CLOSE, k_close)
    # 填补林内零星小暗洞（≤ 0.35 ha），保留大河谷/主干道穿林通道
    holes = (w_u8 == 0) & valid
    h_lab, h_n = ndi.label(holes)
    if h_n > 0:
        px_ha = (work_px_m * work_px_m) / 1e4
        h_counts = np.bincount(h_lab.ravel())
        small_holes = np.where((np.arange(len(h_counts)) > 0) & (h_counts * px_ha <= 0.35))[0]
        if len(small_holes):
            w_u8[np.isin(h_lab, small_holes)] = 1
    w_u8 = cv2.morphologyEx(w_u8, cv2.MORPH_OPEN, k_open)
    w_u8[palm_tight] = 0
    w_u8[~valid] = 0

    # 保留 ≥ min_forest_ha 的成片野生林连通域
    lab, n_comp = ndi.label(w_u8 > 0)
    keep_mask = np.zeros_like(w_u8, dtype=np.uint8)
    if n_comp > 0:
        px_ha = (work_px_m * work_px_m) / 1e4
        counts = np.bincount(lab.ravel())
        keep_ids = np.where((np.arange(len(counts)) > 0) & (counts * px_ha >= min_forest_ha))[0]
        if len(keep_ids):
            keep_mask[np.isin(lab, keep_ids)] = 1

    forest_polys: list[Polygon] = []
    if np.any(keep_mask):
        raw_polys = [
            shp_transform(to_utm, shape(g))
            for g, v in rasterio_shapes(keep_mask, mask=(keep_mask == 1), transform=tr_ov)
            if v == 1
        ]
        u = unary_union(raw_polys)
        if not u.is_valid:
            u = u.buffer(0)
        if target_utm is not None and not target_utm.is_empty:
            u = u.intersection(target_utm)
        for p in _polygon_parts(u):
            if float(p.area) < min_forest_ha * 1e4 * 0.5:
                continue
            sp = p.simplify(1.5, preserve_topology=True)
            for part in _polygon_parts(sp):
                if float(part.area) >= 1000.0:
                    forest_polys.append(part)

    forest_polys, n_pinholes = fill_forest_pinholes(
        forest_polys, target_utm=target_utm, tree_points_utm=tops_utm, keep_points_utm=seedling_utm)

    if forest_polys and target_utm is not None and not target_utm.is_empty:
        new_target = target_utm.difference(unary_union(forest_polys))
        if not new_target.is_valid:
            new_target = new_target.buffer(0)
    else:
        new_target = target_utm

    tot_ha = sum(float(p.area) for p in forest_polys) / 1e4
    dt = time.perf_counter() - t0
    say(
        f"像素级野生林自动掩膜（{elev_source} · {work_px_m:.2f} m/px · 耗时 {dt:.1f} s）："
        f"剔除 {len(forest_polys)} 块 / {tot_ha:.2f} ha（不计入种植范围），填平林内小洞 {n_pinholes} 个"
    )
    return forest_polys, new_target, {
        "mode": "exclude",
        "source": elev_source,
        "work_px_m": round(work_px_m, 2),
        "polygons": len(forest_polys),
        "pinholes_filled": n_pinholes,
        "area_ha": round(tot_ha, 2),
        "elapsed_s": round(dt, 1),
    }


def _read_fine_patch(ds: rasterio.DatasetReader, part: np.ndarray, x0: int, y0: int, sx: float, sy: float,
                     work_px_m: float, max_side_m: float = 120.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """回原图把一块候选读成约 0.1 m 分辨率，返回 (亮度, 5×5 亮度标准差, 块内掩膜)。

    `part` 是低分辨率掩膜里的一块，(x0, y0) 是它的左上角，(sx, sy) 是低分辨率一格对应原图多少像素。
    特别大的块只看中间一段，免得占内存。
    """
    from landcover import _texture_std

    h, w = part.shape
    n = max(8, int(max_side_m / work_px_m))
    rows, cols = np.nonzero(part)
    k = len(rows) // 2
    ww, hh = min(w, n), min(h, n)
    left = int(np.clip(cols[k] - ww // 2, 0, w - ww))
    top = int(np.clip(rows[k] - hh // 2, 0, h - hh))
    oh = max(8, int(hh * work_px_m / RECHECK_PX_M))
    ow = max(8, int(ww * work_px_m / RECHECK_PX_M))
    img = ds.read([1, 2, 3], window=Window((x0 + left) * sx, (y0 + top) * sy, ww * sx, hh * sy),
                  out_shape=(3, oh, ow), resampling=rasterio.enums.Resampling.average)
    lum = img.astype(np.float32).mean(axis=0)
    inside = cv2.resize(part[top:top + hh, left:left + ww].astype(np.uint8), (ow, oh),
                        interpolation=cv2.INTER_NEAREST) > 0
    return lum, _texture_std(lum, 5), inside


def _smooth_surface_sqm(lum: np.ndarray, tex: np.ndarray, inside: np.ndarray) -> float:
    """块内最大一片连着的平滑面有多少平方米（水面的标志）。"""
    k, b = WATER_SMOOTH
    flat = ((tex <= k * lum + b) & inside).astype(np.uint8)
    flat = cv2.morphologyEx(flat, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n_cc, _, stats, _ = cv2.connectedComponentsWithStats(flat, connectivity=4)
    return float(stats[1:, cv2.CC_STAT_AREA].max()) * RECHECK_PX_M ** 2 if n_cc > 1 else 0.0


def _is_narrow_ditch(part: np.ndarray, work_px_m: float) -> bool:
    """这块是不是又窄又长、像一条沟。"""
    pad = np.pad(part.astype(np.uint8), 1)
    width_m = 2.0 * float(cv2.distanceTransform(pad, cv2.DIST_L2, 5).max()) * work_px_m
    outline = max(cv2.findContours(pad, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0], key=cv2.contourArea)
    a, b = cv2.minAreaRect(outline)[1]
    return width_m <= DITCH_MAX_WIDTH_M and max(a, b) >= DITCH_MIN_ASPECT * max(1.0, min(a, b))


def _road_roughness(ds: rasterio.DatasetReader, road: np.ndarray, lum: np.ndarray,
                    sx: float, sy: float, work_px_m: float) -> np.ndarray:
    """道路掩膜内每一格的粗糙度（%）：回原图按约 0.1 m 分辨率算细纹理，再在 2.5 m 见方内平均。

    只读有道路的小片，平均时只算掩膜内的格子，路边的草和树影不会混进来。
    """
    from landcover import _texture_std

    h, w = road.shape
    step, zoom = 120, work_px_m / RECHECK_PX_M
    tex = np.zeros((h, w), np.float32)
    for y in range(0, h, step):
        for x in range(0, w, step):
            sl = np.s_[y:y + step, x:x + step]
            if not road[sl].any():
                continue
            hh, ww = road[sl].shape
            img = ds.read([1, 2, 3], window=Window(x * sx, y * sy, ww * sx, hh * sy),
                          out_shape=(3, max(1, round(hh * zoom)), max(1, round(ww * zoom))),
                          resampling=rasterio.enums.Resampling.average)
            tex[sl] = cv2.resize(_texture_std(img.astype(np.float32).mean(axis=0), 5), (ww, hh),
                                 interpolation=cv2.INTER_AREA)
    k = max(1, round(ROAD_ROUGH_WIN_M / work_px_m)) | 1
    tex[~road] = 0.0
    light = np.where(road, lum, 0.0).astype(np.float32)
    return 100.0 * cv2.blur(tex, (k, k)) / np.maximum(cv2.blur(light, (k, k)), 1e-3)


def _open_ground_in_road(ds: rasterio.DatasetReader, road: np.ndarray, rgb: np.ndarray, lum: np.ndarray,
                         sx: float, sy: float, work_px_m: float, *,
                         bright_min: float, min_area_sqm: float) -> np.ndarray:
    """从道路掩膜里切出其实是清场空地的部分（返回同尺寸掩膜）。

    1. 找平滑路面，连同两侧路肩和短断口一起留下。
    2. 剩下的部分按块看：四分之一以上和路面一样平滑的，是树荫下的窄路；不太粗糙、又亮或偏黄褐的，
       是碎石路、土路。这两种留下，其余是空地。
    3. 切完后没有连着任何路面的碎条，按同样标准处理。
    """
    from landcover import _disk_dilate, _disk_erode

    def label(mask):
        n, lab, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
        return n, lab, stats

    def cells(metres):
        return max(1, round(metres / work_px_m))

    cell_sqm = work_px_m ** 2
    rough = _road_roughness(ds, road, lum, sx, sy, work_px_m)
    _n, lab, stats = label(road & (rough <= ROAD_ROUGH_MAX))
    is_core = stats[:, cv2.CC_STAT_AREA] * cell_sqm >= ROAD_CORE_MIN_SQM
    is_core[0] = False
    core = is_core[lab]
    keep = _disk_dilate(core, cells(ROAD_SHOULDER_M))
    keep = _disk_erode(_disk_dilate(keep, cells(ROAD_BRIDGE_M)), cells(ROAD_BRIDGE_M))

    ground, rubble = np.zeros_like(road), np.zeros_like(road)

    def sort_out(mask, least_sqm):
        n, lab, stats = label(mask)
        for i in range(1, n):
            x, y, w, h, n_px = (int(v) for v in stats[i])
            if n_px * cell_sqm < least_sqm:
                continue
            sl = np.s_[y:y + h, x:x + w]
            part = lab[sl] == i
            r25 = float(np.percentile(rough[sl][part], 25))
            is_road = r25 <= ROAD_ROUGH_MAX
            if not is_road and r25 <= ROAD_RUBBLE_ROUGH_MAX:
                red, blue = rgb[sl][part][:, 0].astype(np.int16), rgb[sl][part][:, 2].astype(np.int16)
                is_road = (float(np.median(lum[sl][part])) >= bright_min
                           or float(np.median(red - blue)) >= ROAD_BROWN_MIN)
            (rubble if is_road else ground)[sl][part] = True

    sort_out(_disk_dilate(_disk_erode(road & ~keep, cells(1.0)), cells(1.0)) & road & ~keep, min_area_sqm)
    n, lab, _stats = label(road & ~ground)
    has_road = np.zeros(n, dtype=bool)
    has_road[np.unique(lab[core | rubble])] = True
    has_road[0] = True
    sort_out(~has_road[lab], 0.0)
    return ground


def recheck_unplantable_masks(ds: rasterio.DatasetReader, masks: dict, rgb: np.ndarray, work_px_m: float, *,
                              min_area_sqm: float, seg=None, palm_dist_m=None,
                              plant_pitch_m: float = 8.9) -> dict[str, tuple[int, float]]:
    """复查快扫出来的水体、办公区和道路，把认错的空地放回去；直接改写 `masks`，返回各类放回的块数与面积。

    1. 水体：语义分割图也说是水、或又窄又长像条沟、或块里有一片连着的平滑面，三者有一条就留下；
       其余是树影和深色裸土。拿不准时偏向留下：把水当空地，会在水里排上补种点。
    2. 办公区：够亮就留下（屋顶、白路、反光）；不够亮的，平滑且周围没有油棕才算压实场地，
       其余是清场后的枯枝和浅色裸土。
    3. 道路：路连成网，不能整块判断，改为在网里切出粗糙的空地（见 `_open_ground_in_road`）。
    4. 水体、办公区里面积不到门槛的小块，后面本来就会丢掉，这里也不看。

    `palm_dist_m(rows, cols)` 返回这些格子到最近油棕的距离（米）；没有树心时按“周围没有油棕”处理。
    只给新引擎用：旧引擎的冻结基线按原判据生成，不能跟着变。
    """
    released: dict[str, tuple[int, float]] = {}
    lum = rgb.astype(np.float32).mean(axis=2)
    sx, sy = ds.width / float(rgb.shape[1]), ds.height / float(rgb.shape[0])
    shown = lum[rgb.max(axis=2) > 0]
    bright_min = min(HARD_BRIGHT_MIN, HARD_BRIGHT_RATIO * float(np.median(shown))) if shown.size else HARD_BRIGHT_MIN
    for cls in ("water", "office"):
        m = masks.get(cls)
        if m is None or not np.any(m):
            continue
        n_cc, lab, stats, _ = cv2.connectedComponentsWithStats(m.astype(np.uint8), connectivity=8)
        drop = np.zeros(n_cc, dtype=bool)
        for i in range(1, n_cc):
            x, y, w, h, n_px = (int(v) for v in stats[i])
            if n_px * work_px_m ** 2 < min_area_sqm:
                continue
            sl = np.s_[y:y + h, x:x + w]
            part = lab[sl] == i
            if cls == "water":
                if seg is not None and float((seg[sl][part] == 5).mean()) >= 0.5:
                    continue
                keep = (_is_narrow_ditch(part, work_px_m)
                        or _smooth_surface_sqm(*_read_fine_patch(ds, part, x, y, sx, sy, work_px_m))
                        >= WATER_SMOOTH_MIN_SQM)
            else:
                if float(np.median(lum[sl][part])) >= bright_min:
                    continue
                rows, cols = np.nonzero(part)
                step = max(1, len(rows) // 400)
                keep = (palm_dist_m is None
                        or float(np.median(palm_dist_m(rows[::step] + y, cols[::step] + x))) >= plant_pitch_m)
                if keep:
                    _lum, tex, inside = _read_fine_patch(ds, part, x, y, sx, sy, work_px_m)
                    inner = cv2.erode(inside.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
                    keep = float(np.percentile(tex[inner] if int(inner.sum()) > 50 else tex, 25)) <= YARD_SMOOTH_MAX
            drop[i] = not keep
        if drop.any():
            masks[cls] = m & ~drop[lab]
            released[cls] = (int(drop.sum()), float(stats[drop, cv2.CC_STAT_AREA].sum()) * work_px_m ** 2)

    road = masks.get("road")
    if road is not None and np.any(road):
        ground = _open_ground_in_road(ds, road, rgb, lum, sx, sy, work_px_m,
                                      bright_min=bright_min, min_area_sqm=min_area_sqm)
        sizes = cv2.connectedComponentsWithStats(ground.astype(np.uint8), connectivity=8)[2][1:, cv2.CC_STAT_AREA]
        sizes = sizes[sizes * work_px_m ** 2 >= min_area_sqm]     # 零星碎条不计数，免得数字吓人
        if ground.any():
            masks["road"] = road & ~ground
        if len(sizes):
            released["road"] = (len(sizes), float(sizes.sum()) * work_px_m ** 2)
    return released


def extract_unplantable_utm(
    ds: rasterio.DatasetReader,
    work_crs_str: str,
    px_m: float,
    args,
    *,
    target_utm,
    palms_utm=None,
    plant_pitch_m: float = 8.9,
    say=None,
) -> tuple[list[tuple[str, Polygon]], object]:
    """低分辨率单遍提取道路 / 水体 / 办公硬化区掩膜（~0.35 m/px，~3~5 s，零瓦片缝）。

    仅在未传 `--no-landcover` 时运行；若用户提供 `--segment`（DJI Terra 语义分割）
    则自动并入水体第三证据。水体、办公区和道路再回原图复查一遍，把认错的空地放回可种范围
    （见 `recheck_unplantable_masks`）。返回 `([(cls, poly_utm), ...], 扣除后的 target_utm)`。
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

    # 3. 回原图复查水体、办公区和道路，认错的空地放回去
    palm_dist_m = None
    if palms_utm is not None and len(palms_utm) > 0:
        palm_tree = cKDTree(np.asarray(palms_utm, dtype=np.float64))

        def palm_dist_m(rows, cols):
            lon, lat = tr_ov * (np.asarray(cols) + 0.5, np.asarray(rows) + 0.5)
            return palm_tree.query(np.column_stack(to_utm(lon, lat)))[0]

    released = recheck_unplantable_masks(
        ds, masks, rgb, work_px_m, min_area_sqm=min_area, seg=seg_arr if lc_params.water_use_segment else None,
        palm_dist_m=palm_dist_m, plant_pitch_m=plant_pitch_m)
    if released:
        names = {"water": "水体", "office": "办公区", "road": "道路"}
        detail = "，".join(f"{names[k]} {n} 块 / {a / 1e4:.2f} ha" for k, (n, a) in released.items())
        say(f"回原图复查：{detail} 其实是树影、裸土或枯枝地，放回可种范围")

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
        cls_polys: list[Polygon] = []
        for p in _polygon_parts(u):
            if float(p.area) < min_area:
                continue
            sp = p.simplify(simp_m, preserve_topology=True) if simp_m > 0 else p
            cls_polys.extend(q for q in _polygon_parts(sp) if float(q.area) >= min_area)
        for part in tidy_mask_polygons(cls, cls_polys, target_utm=target_utm, min_area_sqm=min_area):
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
    on_progress=None,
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
    n_total = max(1, len(windows))
    done_win = 0
    try:
        if n_workers == 1:
            for item in windows:
                res, used = run_one(item)
                done_win += 1
                if used:
                    n_active += 1
                    raw_dets.extend(res)
                if on_progress is not None and (done_win == n_total or done_win % 4 == 0):
                    on_progress(done_win, n_total)
        else:
            with ThreadPoolExecutor(max_workers=n_workers) as ex:
                for res, used in ex.map(run_one, windows):
                    done_win += 1
                    if used:
                        n_active += 1
                        raw_dets.extend(res)
                    if on_progress is not None and (done_win == n_total or done_win % 4 == 0):
                        on_progress(done_win, n_total)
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
    extra_points_utm: np.ndarray | None = None,
    extra_radius_m: float | None = None,
    min_area_sqm: float = 30.0,
    open_m: float = 0.6,
    simplify_m: float = 0.3,
) -> list[Polygon]:
    """用「目标区 - 树位安全区并集」推算原始可补种空地多边形（纯 UTM 几何，零影像依赖）。

    1. 每棵 YOLO26 已识别活树按 `safety_radius_m` 生成安全保护圆；
    2. 若传入 `extra_points_utm`（Slice B3 导入的 GPS 小苗 KML 点），按 `extra_radius_m`
       （默认同 `safety_radius_m`）生成小苗保护圆并与大树保护圆合并；
    3. 从目标种植区扣去安全区并集，再做轻开运算抹除行间极细毛刺，保留 ≥ min_area_sqm 空地。
    """
    if target_area_utm is None or target_area_utm.is_empty:
        return []
    circles: list[Polygon] = []
    if tree_points_utm is not None and len(tree_points_utm) > 0:
        r_main = float(safety_radius_m)
        circles.extend(Point(float(x), float(y)).buffer(r_main, quad_segs=10) for x, y in tree_points_utm)
    if extra_points_utm is not None and len(extra_points_utm) > 0:
        r_ext = float(extra_radius_m if (extra_radius_m is not None and extra_radius_m > 0) else safety_radius_m)
        circles.extend(Point(float(x), float(y)).buffer(r_ext, quad_segs=10) for x, y in extra_points_utm)
    if circles:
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
    on_progress=None,
    on_stage=None,
) -> int:
    """执行 YOLO26 树心安全区完整检测管线并写出标准 GeoJSON（schema v0.3）。"""
    import process_image as PI

    say = say or PI.log
    report_stage = on_stage or (lambda *_a, **_kw: None)
    t_all = time.perf_counter()
    src_crs = str(ds.crs or "EPSG:4326")
    work_crs_str = PI.work_crs()
    to_utm = Transformer.from_crs(src_crs, work_crs_str, always_xy=True).transform
    to_src = Transformer.from_crs(work_crs_str, src_crs, always_xy=True).transform

    # 1. 提取有效影像范围并叠加可选 ROI
    valid_poly_utm = extract_valid_footprint_utm(ds, work_crs_str)
    roi_geom_src = None
    if getattr(args, "roi", ""):
        loaded_roi = PI.load_roi(args.roi, dst_crs=src_crs)
        roi_geom_src = loaded_roi[0] if isinstance(loaded_roi, tuple) else loaded_roi
        if roi_geom_src is not None and not roi_geom_src.is_empty:
            roi_utm = shp_transform(to_utm, roi_geom_src)
            target_utm = valid_poly_utm.intersection(roi_utm)
        else:
            roi_geom_src = None
            target_utm = valid_poly_utm
    else:
        target_utm = valid_poly_utm

    # 2. 运行 YOLO26 ONNX 滑窗推理提取油棕树心
    onnx_path = resolve_yolo_onnx(getattr(args, "yolo_onnx", "") or "")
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
        on_progress=on_progress,
    )

    tops_utm = np.array([[t["utm_x"], t["utm_y"]] for t in live_trees], dtype=np.float64) if live_trees else np.empty((0, 2))

    # 2b. Slice B3：读取可选 GPS 小苗 KML/KMZ/GeoJSON，自动按当前区块（+12 m 边缘）裁切
    seedling_utm = np.empty((0, 2), dtype=np.float64)
    seedling_meta: dict | None = None
    seedling_kml = str(getattr(args, "seedling_kml", "") or "").strip()
    if seedling_kml:
        report_stage("seedlings", 0.52, "正在裁切与去重 GPS 小苗点位…")
        from seedling_kml import load_seedling_points_utm
        seedling_utm, _spts, s_stats = load_seedling_points_utm(
            seedling_kml, work_crs_str, clip_poly_utm=target_utm, margin_m=12.0, dedup_m=1.5, say=say,
        )
        seedling_meta = {"source": Path(seedling_kml).name, **s_stats}

    # 3. 直接用 YOLO26 树心拟合种植格网（纯新苗区 YOLO26 < 200 株时自动并入小苗点兜底），并确定树位安全半径
    report_stage("grid_survey", 0.56, f"已识别 {len(live_trees):,} 株活树，正在拟合种植格网…")
    grid_input_utm = (
        np.vstack([tops_utm, seedling_utm])
        if (len(tops_utm) < 200 and len(seedling_utm) > 0)
        else tops_utm
    )
    grid, report = build_grid_from_tree_centers(grid_input_utm, args, say=say)
    user_r = float(getattr(args, "tree_safety_radius_m", 0.0) or 0.0)
    r_safe = user_r if user_r > 0 else auto_safety_radius_m(grid.plant_pitch_m)
    user_sr = float(getattr(args, "seedling_radius_m", 0.0) or 0.0)
    r_seedling = user_sr if user_sr > 0 else r_safe
    if seedling_meta is not None:
        seedling_meta["radius_m"] = round(r_seedling, 3)
    say(
        f"树位安全区扣除：R_safe = {r_safe:.2f} m（株距 {grid.plant_pitch_m:.2f} m × {r_safe / max(grid.plant_pitch_m, 1e-6):.2f}）"
        + (f" · 小苗保护半径 = {r_seedling:.2f} m（{len(seedling_utm):,} 株）" if len(seedling_utm) > 0 else "")
    )

    # 4. 快扫扣除道路 / 水体 / 办公硬化区（~0.35 m/px，未设 --no-landcover 时启用）
    report_stage("landcover", 0.68, "正在识别道路 / 水体 / 办公硬化区…")
    unplantable_items, plantable_target_utm = extract_unplantable_utm(
        ds, work_crs_str, px_m, args, target_utm=target_utm,
        palms_utm=np.vstack([tops_utm, seedling_utm]), plant_pitch_m=grid.plant_pitch_m, say=say,
    )

    # 4b. 野生森林处理开关：exclude（默认）自动生成像素级野生林掩膜（同步保护已导小苗区）；include 无视森林掩膜
    report_stage("wild_forest", 0.78, "正在生成像素级野生林掩膜…")
    all_palm_guard_utm = (
        np.vstack([tops_utm, seedling_utm])
        if (len(tops_utm) > 0 and len(seedling_utm) > 0)
        else (tops_utm if len(tops_utm) > 0 else seedling_utm)
    )
    forest_mode = str(getattr(args, "forest_mode", "exclude") or "exclude").lower()
    wild_forest_polys, plantable_target_utm, forest_meta = detect_wild_forest_utm(
        ds, in_path, all_palm_guard_utm, work_crs_str, px_m, grid.plant_pitch_m, r_safe, args,
        target_utm=plantable_target_utm, seedling_utm=seedling_utm, say=say,
    )
    if forest_mode == "include":
        say("森林处理模式 = 计入种植范围（include）：已无视自动野生林掩膜与 --forest-mask，森林区域一并计入可补种范围")
    elif wild_forest_polys:
        # 已由像素级野生林掩膜精准扣除，不再重复叠加旧版 100 m 锯齿方块 --forest-mask
        args._skip_legacy_forest_mask = True

    # 5. 扣去已占树位安全区（YOLO26 活树 + GPS 小苗点） → 原始空地多边形并初分类
    report_stage("safety_zone", 0.84, "正在扣除树位安全区并生成空地…")
    raw_gaps_utm = compute_safety_zone_gaps(
        plantable_target_utm, tops_utm, r_safe,
        extra_points_utm=seedling_utm if len(seedling_utm) > 0 else None,
        extra_radius_m=r_seedling,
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
    for k_f, p in enumerate(wild_forest_polys, 1):
        feat_f = PI._unplantable_feature(f"Y26-F{k_f:04d}", p, float(p.area), "undeveloped", shp_transform(to_src, p))
        feat_f["properties"]["class_method"] = f"yolo26_wild_forest_{forest_meta.get('source', 'auto')}"
        feat_f["properties"]["class_reason"] = (
            "YOLO26 检出无油棕且呈连续高植被覆盖 → 像素级自动判定为未开发野生林，不计入补种范围"
        )
        features.append(feat_f)

    # 6. 无缝复用 finalize_features（林区掩膜 / 人工排除区与道路水体 / 局部相位 / Layer 2 六边形裁剪）
    report_stage("finalize", 0.90, "正在执行分区硬切、局部相位与六边形规整…")
    features, counts, area_total = PI.finalize_features(features, grid, args, src_crs, say=say)

    # 6b. 小块空地的圆弧尖角改成规整外形；允许范围要扣掉用户排除区，免得六边形又伸回去
    allowed_utm = target_utm
    if getattr(args, "zones", None):
        try:
            zones, _notes = PI.load_zones(args.zones, work_crs_str)
            cut = [g for k in ("exclude", "exclude_water", "exclude_road") for g in (zones.get(k) or [])]
            if cut:
                allowed_utm = target_utm.difference(unary_union(cut))
        except Exception as e:  # noqa: BLE001 —— 分区读不了时 finalize 已提示并跳过排除区，这里口径一致
            say(f"小块外形规整未读到分区文件，按检测范围处理（{e}）")
    features = tidy_small_gap_shapes(
        features, grid, src_crs, allowed_utm=allowed_utm,
        min_area_sqm=float(getattr(args, "min_area", 30.0)), say=say)

    # 6c. 快扫太粗，认不出 1~2 m 宽的排水沟：回原图在空地里找，从图斑里扣掉，补种点就会让开
    if not bool(getattr(args, "no_landcover", False)):
        from narrow_ditches import carve_narrow_ditches, find_narrow_ditches

        t_ditch = time.perf_counter()
        report_stage("narrow_ditch", 0.93, "正在查找空地里的细排水沟…")
        gaps_utm = [shp_transform(to_utm, shape(f["geometry"])) for f in features
                    if f["properties"]["class"] in PI.PLANTABLE_GAP_CLASSES]
        ditches = find_narrow_ditches(ds, gaps_utm, grid, work_crs_str, workers=int(getattr(args, "workers", 1)))
        features, ditch_info = carve_narrow_ditches(
            features, ditches, grid, src_crs, allowed_utm=allowed_utm,
            allow_off_row=bool(getattr(args, "allow_off_row", False)), say=say)
        counts = {c: sum(f["properties"]["class"] == c for f in features) for c in counts}
        say(f"细排水沟（耗时 {time.perf_counter() - t_ditch:.1f} s）：{ditch_info['ditches']} 段共 "
            f"{ditch_info['length_m']:,.0f} m，从可补种图斑里扣掉 {ditch_info['cut_sqm'] / 1e4:.2f} ha")
    area_total = float(sum(f["properties"]["area_sqm"] for f in features
                           if f["properties"]["class"] in PI.PLANTABLE_GAP_CLASSES))

    # 7. 按标准 schema v0.3 落盘输出
    report_stage("export", 0.97, "正在写入检测结果文件…")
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
        "wild_forest": forest_meta,
        "seedlings": seedling_meta,
        "note": "YOLO26 ONNX 单株油棕树心识别 + GPS 小苗安全区融合 + 像素级野生林掩膜 + 既有格网排坑与六边形规整",
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(gj, ensure_ascii=False), encoding="utf-8")
    ds.close()

    total_s = time.perf_counter() - t_all
    s_def = gj["summary"]["plantable_area_definite_sqm"]
    n_def = gj["summary"]["by_priority"]["definite_plant"]["count"]
    say(f"YOLO26 引擎完成：总耗时 {total_s:.1f} s · 确定需补种 {n_def} 块 / {s_def:,.0f} m²（{s_def / 1e4:.2f} ha） → {out_json}")
    return 0

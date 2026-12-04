# -*- coding: utf-8 -*-
"""补种点位生成（需求 R-P1-7）。

把「需补种空地多边形」转成**可直接放样的 GPS 点位**：
现场工人 / 农机手拿手持 GPS 或大疆遥控器导入 `planting-points.csv` 就能找点。

与前端 `desktop/src/lib/estimate.ts` 的关系
==========================================
前端那份是**交互预览**（拖动滑块时毫秒级重算，用局部等距近似 + 自算原点）；
本模块是**权威结算**：坐标一律走 `GridModel` 的 UTM 49N 绝对格点
（`origin_x_m / origin_y_m` 是拟合出的真实格点，有物理意义），
并经 `pyproj` 严格换算经纬度。

算法要点（每一处都是踩过坑才定下来的）
=====================================
1. **退让用负向缓冲**：UTM 米制下，"点在内且距边界 ≥ d" 等价于
   "点在 `poly.buffer(-d)` 内"。好处：① 窄条收缩后为空可**直接跳过**（0 次点测试）；
   ② 天然处理带孔多边形（内环会随负缓冲扩大）；③ 比逐点算到所有边的距离快百倍。
2. **行内索引必须逐行反解**：格点沿行方向的投影是 `along_u = ix*pitch + iy*skew`，
   所以 `ix = (du - iy*skew) / pitch`。`iy*skew` 在远离原点的要素上可达 ±50 个格位，
   用全局 `ix_min/ix_max` 一次算死会让远处要素**一个点都取不到**
   （前端实测症状：5,771 m² 的连片空地排坑得 0 株）。
3. **株位空缺按 1 株**：`vacant_slot` 是"一个种植单元里少了 1 棵树"，不走网格。
   点位取质心，但**凹多边形（L 形/月牙形）的质心可能落在多边形外**，
   此时回退 `representative_point()`（保证在内部）。
4. **跨多边形去重**：相邻/重叠的多边形可能覆盖同一个格点，同一坐标只保留一次。
"""

from __future__ import annotations

import math
from typing import Any, Iterable

from pyproj import Transformer
from shapely.geometry import Point, box as shp_box, shape
from shapely.ops import transform as shp_transform
from shapely.prepared import prep
from grid_prior import LATTICE_CELL_M

TARGET_CRS = "EPSG:32649"      # 默认兜底 UTM 49N（马来西亚砂拉越；跨区时按经纬度动态推导）
WGS84 = "EPSG:4326"


def utm_crs_for_lonlat(lon: float, lat: float) -> tuple[str, int, str]:
    """根据 WGS84 经纬度推导对应的 UTM 投影 `(epsg_str, wkid, label)`。

    例：砂拉越 (111.2, 1.18) -> ('EPSG:32649', 32649, 'UTM49N')
        马来半岛 (101.7, 3.14) -> ('EPSG:32647', 32647, 'UTM47N')
        印尼南半球 (107.6, -6.9) -> ('EPSG:32748', 32748, 'UTM48S')
    无效或零坐标时回退默认 UTM 49N。
    """
    try:
        lon_f = float(lon)
        lat_f = float(lat)
    except (TypeError, ValueError):
        return TARGET_CRS, 32649, "UTM49N"
    if (
        not (math.isfinite(lon_f) and math.isfinite(lat_f))
        or (lon_f == 0.0 and lat_f == 0.0)
        or abs(lon_f) > 180.0
        or abs(lat_f) > 90.0
    ):
        return TARGET_CRS, 32649, "UTM49N"
    zone = max(1, min(60, int(math.floor((lon_f + 180.0) / 6.0)) + 1))
    hemi = "N" if lat_f >= 0.0 else "S"
    wkid = (32600 if lat_f >= 0.0 else 32700) + zone
    return f"EPSG:{wkid}", wkid, f"UTM{zone}{hemi}"


def _valid_utm_crs(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip().upper()
    if s.startswith("EPSG:"):
        try:
            code = int(s.split(":", 1)[1])
            if (32601 <= code <= 32660) or (32701 <= code <= 32760):
                return f"EPSG:{code}"
        except ValueError:
            return None
    return None


def grid_crs(grid: Any) -> str | None:
    """检测结果里格网（`planting_grid`）的米制投影 —— 执行单 14.3 的唯一判定。

    - 有合法的 `crs`：用它（第 14 节之后的检测结果都会写）。
    - 没有 `crs` 但有 `origin_x_m`：第 14 节之前的结果，检测一律按 EPSG:32649 算，
      格网原点 / `lattice_origin_utm` 都是 49 带数值，**必须**按 32649 解释；
      不能再按要素位置推导，否则别的带上的旧结果会两套坐标混用、放样相位错乱。
      `GridModel` 本身不带 crs，所以传 `GridModel` 时调用方应显式给 `target_crs`。
    - 都没有：返回 None，由调用方按要素位置推导。
    """
    if grid is None:
        return None
    raw = grid.get("crs") if isinstance(grid, dict) else getattr(grid, "crs", None)
    valid = _valid_utm_crs(raw)
    if valid:
        return valid
    ox = grid.get("origin_x_m") if isinstance(grid, dict) else getattr(grid, "origin_x_m", None)
    return TARGET_CRS if ox is not None else None


def _resolve_target_crs(features: Iterable[dict], grid: Any,
                        target_crs: str | None = None) -> str:
    """按 显式参数 -> grid_crs(grid) -> 要素中心经纬度推导 -> 默认 EPSG:32649 解析 UTM CRS。"""
    for cand in (target_crs, grid_crs(grid)):
        valid = _valid_utm_crs(cand)
        if valid:
            return valid
    lon, lat = features_center_wgs84(features)
    if not (lon == 0.0 and lat == 0.0):
        return utm_crs_for_lonlat(lon, lat)[0]
    return TARGET_CRS

# 参与排坑的类别（与前端 estimate.ts 的 PLANTABLE_CLASSES 保持一致）
PLANTABLE_CLASSES = ("open_patch", "vacant_slot", "manual_add")

# 单个多边形最多枚举多少候选格点（护栏：极端形状下别把主线程拖死）
MAX_CANDIDATES = 200_000


def feature_priority(pr: dict) -> int:
    """R3：重叠空地的放样点保留给谁（数字小者优先）。

    第四轮之前全园只有一个格网原点，重叠处的格点坐标**完全相同**，
    "坐标取整到 cm"就能自然去重。改成每块空地各用各的局部相位后，
    检测空地与手画空地在重叠区会留下两套相距 2~4 m 的点 —— 交付 CSV / KML
    里出现不可能的株位（实测 34 → 50 点）。

    按执行单 R3 的优先级：
      0 有局部相位的检测空地（最可信：相位来自周围真实树冠顶点）
      1 全局相位的检测空地
      2 手画 / 编辑过的空地（`source=manual` / `class=manual_add` / `edited`）
    同级靠稳定排序保持输入顺序。
    """
    if (pr.get("lattice_origin_utm") or pr.get("lattice_origin_lonlat")
            or pr.get("lattice_cells")):
        return 0
    if (pr.get("source") == "manual" or pr.get("class") == "manual_add"
            or pr.get("edited") is True):
        return 2
    return 1


def dedup_radius(pitch: float, row: float, skew: float) -> float:
    """R3a：去重阈值 = 1.05 × 格网**覆盖半径**（按格网算，不写死）。

    覆盖半径 = 格点三角形的外接圆半径：格点 O、A=O+u、B=O+v，其中
    u=(pitch, 0)、v=(skew, row)，三角形三边

        a = pitch
        b = |v|          = hypot(skew, row)
        c = |u − v|      = hypot(pitch − skew, row)

    面积 K = |u × v| / 2 = pitch·row/2，故 R = abc/(4K) = abc/(2·pitch·row)。
    等边三角 → 0.577×株距；正方形 → 0.707×株距。

    R3 原阈值 0.5×株距 小于覆盖半径：另一套相位正好落在三角形中心的点
    离所有格点 0.577×株距，全部漏网（审查探针：56 点 → 112 点）。
    取 1.05R 留一点浮点/投影余量；上限 0.95×min(a,b,c) 保证**同一套格网**
    的相邻格点不会互相吃掉。
    """
    a = max(float(pitch), 1e-6)
    rr = max(float(row), 1e-6)
    s = float(skew)
    b = math.hypot(s, rr)
    c = math.hypot(a - s, rr)
    den = 2.0 * a * rr
    cover = (a * b * c) / den if den > 1e-9 else a / 2.0
    return min(1.05 * cover, 0.95 * min(a, b, c))


def feature_sort_key(pr: dict) -> tuple[int, int]:
    """R3a 排序键（数字小者优先，稳定排序保持同级输入顺序）。

    第一维是 R3 的相位可信度，第二维实现"同一优先级内株位空缺排在连片空地
    之前"——株位点是原来那棵树的位置，不应被旁边空地的排坑点顶掉。
    """
    return feature_priority(pr), (0 if pr.get("class") == "vacant_slot" else 1)


class _PointDedup:
    """按**空间邻近**去重：阈值由 `dedup_radius` 按格网算出（R3 / R3a）。

    用边长 = 阈值的网格哈希，只查 3×3 邻格；比 O(n²) 省得多（全幅 3,425 点）。
    桶边长等于阈值时，3×3 邻格足以覆盖所有可能落在阈值内的点。
    """

    def __init__(self, min_dist: float):
        self.min_dist = max(float(min_dist), 1e-6)
        self.d2 = self.min_dist * self.min_dist
        self.buckets: dict[tuple[int, int], list[tuple[float, float]]] = {}

    def too_close(self, x: float, y: float) -> bool:
        cx = int(math.floor(x / self.min_dist))
        cy = int(math.floor(y / self.min_dist))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for px, py in self.buckets.get((cx + dx, cy + dy), ()):
                    if (x - px) ** 2 + (y - py) ** 2 < self.d2:
                        return True
        return False

    def add(self, x: float, y: float) -> None:
        cell = (int(math.floor(x / self.min_dist)), int(math.floor(y / self.min_dist)))
        self.buckets.setdefault(cell, []).append((x, y))


def _to_utm(geom_wgs):
    tr = Transformer.from_crs(WGS84, TARGET_CRS, always_xy=True)
    return shp_transform(tr.transform, geom_wgs)


def _utm_to_wgs(x: float, y: float) -> tuple[float, float]:
    tr = Transformer.from_crs(TARGET_CRS, WGS84, always_xy=True)
    lon, lat = tr.transform(x, y)
    return float(lon), float(lat)


_A_WGS84 = 6378137.0
_E2_WGS84 = 0.00669437999014


def local_m_per_deg(lat: float) -> tuple[float, float]:
    """与前端 `geometry.ts` 的 `metersPerDeg` 逐行对应：返回 (经度方向 m/°, 纬度方向 m/°)。"""
    phi = math.radians(lat)
    den = 1.0 - _E2_WGS84 * math.sin(phi) ** 2
    m = _A_WGS84 * (1.0 - _E2_WGS84) / den ** 1.5
    n = _A_WGS84 / math.sqrt(den)
    k = math.pi / 180.0
    return n * math.cos(phi) * k, m * k


def preview_frame(inv: Any, e0: float, n0: float, pitch: float, row: float,
                  skew: float, az_deg: float) -> dict[str, float]:
    """把 UTM 下的格网基矢换成前端"局部等距"坐标系里的等效参数。

    为什么需要（执行单 14.6）：前端预览在以格点为原点的局部等距坐标里铺点，
    Python 在 UTM 里铺点。UTM 有比例因子 k（本园 0.9996）和子午线收敛角 γ，
    直接把 UTM 的株距 / 方位角交给前端，偏差随离原点的距离线性增长：
    本园 0.039 cm/m（离锚点 1 km 差约 0.4 m），在 113.9°E 达 0.4 cm/m。
    手画空地没有局部相位、只能用全局锚点，地图上的点与交付 CSV 会对不上。

    做法：在锚点处把 a1 = pitch·u、a2 = skew·u + row·v 两个基矢（各放大 10 倍
    求差分）经 pyproj 严格换回经纬度，再按前端同一公式换成局部米，
    反解出等效的 (株距, 行距, 错行, 方位角)。只给前端预览用，Python 不读。
    """
    a = math.radians(az_deg)
    ux, uy, vx, vy = math.cos(a), math.sin(a), -math.sin(a), math.cos(a)
    lon0, lat0 = inv.transform(e0, n0)
    mx, my = local_m_per_deg(lat0)

    def to_local(de: float, dn: float) -> tuple[float, float]:
        lon, lat = inv.transform(e0 + 10.0 * de, n0 + 10.0 * dn)
        return (lon - lon0) * mx / 10.0, (lat - lat0) * my / 10.0

    l1 = to_local(pitch * ux, pitch * uy)
    l2 = to_local(skew * ux + row * vx, skew * uy + row * vy)
    p_loc = math.hypot(*l1)
    u2 = (l1[0] / p_loc, l1[1] / p_loc)
    v2 = (-u2[1], u2[0])
    return {
        "azimuth_deg": round(math.degrees(math.atan2(u2[1], u2[0])), 9),
        "plant_pitch_m": round(p_loc, 9),
        "row_pitch_m": round(l2[0] * v2[0] + l2[1] * v2[1], 9),
        "skew_offset_m": round(l2[0] * u2[0] + l2[1] * u2[1], 9),
    }


def grid_anchor_wgs84(grid, lon: float, lat: float,
                      target_crs: str | None = None) -> dict[str, Any]:
    """把 `planting_grid` 补成**前端可直接用**的版本（含 WGS84 锚点）。

    做法：给定一个经纬度（通常是结果范围中心），找**最近的那个格点**，
    把它的经纬度作为 `anchor_lon / anchor_lat` 返回。

    为什么需要：`origin_x_m / origin_y_m` 是 UTM 米制下的数学锚点，
    可能离园区几百公里（本园区 451 km），前端在经纬度空间没法直接拿它铺格点。
    有了 anchor，前端用 anchor + 同样的 pitch/row/skew/azimuth 就能重建
    **逐格一致**的格点集合 —— 这是前端 3,912 株与 Python 对得上的唯一前提
    （不用 anchor 而用"首个顶点均值"时，相位任意，实测差 +8.8%）。

    ⚠️ 这个函数是**唯一实现**：`tile_server.py` 的 `/gaps` 与
    `planting_points.py` 的 `--emit-grid` 都调它，避免两处漂移。
    """
    crs = (
        _valid_utm_crs(target_crs)
        or grid_crs(grid)
        or utm_crs_for_lonlat(lon, lat)[0]
    )
    fwd = Transformer.from_crs(WGS84, crs, always_xy=True)
    inv = Transformer.from_crs(crs, WGS84, always_xy=True)

    pitch = float(grid["plant_pitch_m"])
    row = float(grid["row_pitch_m"])
    skew = float(grid.get("skew_offset_m") or pitch / 2.0)
    az = float(grid.get("row_azimuth_deg") or grid.get("azimuth_deg") or 0.0)
    ox = float(grid["origin_x_m"])
    oy = float(grid["origin_y_m"])

    a = math.radians(az)
    ux, uy = math.cos(a), math.sin(a)
    vx, vy = -math.sin(a), math.cos(a)

    e, n = fwd.transform(lon, lat)
    du = (e - ox) * ux + (n - oy) * uy
    dv = (e - ox) * vx + (n - oy) * vy
    iy = round(dv / row)
    ix = round((du - iy * skew) / pitch)
    ge = ox + (ix * pitch + iy * skew) * ux + iy * row * vx
    gn = oy + (ix * pitch + iy * skew) * uy + iy * row * vy
    alon, alat = inv.transform(ge, gn)

    out = dict(grid)
    out["anchor_lon"] = round(float(alon), 9)
    out["anchor_lat"] = round(float(alat), 9)
    out["anchor_ix"] = int(ix)
    out["anchor_iy"] = int(iy)
    out["azimuth_deg"] = az            # 前端 GridSpec 字段名
    out["skew_offset_m"] = skew
    out["crs"] = crs
    out["preview_frame"] = preview_frame(inv, ge, gn, pitch, row, skew, az)
    return out


def features_center_wgs84(features: Iterable[dict]) -> tuple[float, float]:
    """结果要素外接框的中心（经纬度）。"""
    minx = miny = float("inf")
    maxx = maxy = -float("inf")
    for f in features:
        geom = f.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if gtype == "Polygon":
            rings = coords[:1]
        elif gtype == "MultiPolygon":
            rings = [poly[0] for poly in coords if poly]
        else:
            continue
        for ring in rings:
            for pt in ring:
                if len(pt) < 2:
                    continue
                x, y = float(pt[0]), float(pt[1])
                minx = min(minx, x)
                maxx = max(maxx, x)
                miny = min(miny, y)
                maxy = max(maxy, y)
    if minx == float("inf"):
        return 0.0, 0.0
    return (minx + maxx) / 2.0, (miny + maxy) / 2.0


def _slot_point(poly_utm) -> Point:
    """株位空缺的点位：优先质心，落在多边形外则回退 representative_point。

    凹多边形（L 形、月牙形）的质心可能跑到外面 —— 现场按那个点去种就种到树上了。
    """
    c = poly_utm.centroid
    if poly_utm.contains(c):
        return c
    return poly_utm.representative_point()


# 局部开阔度与有限弹性吸附参数（与前端 `desktop/src/lib/estimate.ts` 保持逐点一致）
_OPEN_RADIUS_M = 1.8
_OPEN_DIRS = tuple(
    (math.cos(2.0 * math.pi * k / 12.0), math.sin(2.0 * math.pi * k / 12.0))
    for k in range(12)
)
# N2 两档树行策略：默认严格对行（0 m 偏离，仅保留正格点）；
# 当用户开启 allow_off_row 时启用 ≤2.2 m 弹性吸附（往空腔补点，均标为 `source="snap"`）
_SNAP_RADIUS_FLEX = 2.2
_SNAP_OFFSETS_FLEX = tuple(
    (r, r * math.cos(2.0 * math.pi * k / 8.0), r * math.sin(2.0 * math.pi * k / 8.0))
    for r in (0.8, 1.5, 2.2)
    for k in range(8)
)
_SNAP_RADIUS_MAX = _SNAP_RADIUS_FLEX


def _openness_ratio(prep_outer, x: float, y: float) -> float:
    hits = 0
    for dx, dy in _OPEN_DIRS:
        if prep_outer.contains(Point(x + _OPEN_RADIUS_M * dx, y + _OPEN_RADIUS_M * dy)):
            hits += 1
    return hits / 12.0


def _grid_points_in(poly_utm, grid, clearance_m: float, clip_box=None,
                    point_filter=None, allow_off_row: bool = False,
                    precomputed: tuple | None = None) -> list[tuple[float, float, str]]:
    """在一个多边形内枚举落在「退让后且足够开阔」区域里的格点，并对边缘错位空腔做有限弹性吸附。

    R13：`clip_box` 把**枚举范围**限制到某个 80 m 单元（省掉 N 个单元各扫全图），
    但点包含判断与局部开阔度仍用完整多边形 `inner`/`poly_utm` —— 否则单元交界会凭空多出一条"退让带"，
    每个单元都在边界砍掉一圈点。交界处两套相位的点都生成，交给 R3a 邻近去重。
    """
    if precomputed is not None:
        inner, prepared, prep_outer, boundary = precomputed
    else:
        inner = poly_utm.buffer(-clearance_m) if clearance_m > 0 else poly_utm
        if inner.is_empty or inner.area <= 0:
            return []
        prepared = prep(inner)
        prep_outer = prep(poly_utm)
        boundary = poly_utm.boundary
    sub = inner if clip_box is None else inner.intersection(clip_box)
    if sub.is_empty or sub.area <= 0:
        return []

    snap_radius = _SNAP_RADIUS_FLEX if allow_off_row else 0.0
    snap_offsets = _SNAP_OFFSETS_FLEX if allow_off_row else ()

    # 预取网格基矢（避免每次 node_at 重算三角函数）
    a = math.radians(grid.row_azimuth_deg)
    ux, uy = math.cos(a), math.sin(a)          # 行方向单位向量
    vx, vy = -math.sin(a), math.cos(a)         # 行间方向（垂直于行）
    ox, oy = float(grid.origin_x_m), float(grid.origin_y_m)
    pitch = float(grid.plant_pitch_m)
    row = float(grid.row_pitch_m)
    skew = float(grid.skew_offset_m)

    # 枚举范围外扩 snap_radius，确保边缘附近落在树冠边外的理论格点有机会吸附进宽阔空腔
    minx, miny, maxx, maxy = sub.bounds
    bx0, by0 = minx - snap_radius, miny - snap_radius
    bx1, by1 = maxx + snap_radius, maxy + snap_radius
    dus, dvs = [], []
    for px, py in ((bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)):
        dx, dy = px - ox, py - oy
        dus.append(dx * ux + dy * uy)          # along_u
        dvs.append(dx * vx + dy * vy)          # along_v
    du_min, du_max = min(dus), max(dus)
    dv_min, dv_max = min(dvs), max(dvs)

    iy_lo = math.floor(dv_min / row) - 1
    iy_hi = math.ceil(dv_max / row) + 1

    # 护栏：候选数量按「行数 × 行内跨度」估
    span = math.ceil((du_max - du_min) / pitch) + 4
    if (iy_hi - iy_lo + 1) * span > MAX_CANDIDATES:
        return []

    if precomputed is None:
        prepared = prep(inner)
        prep_outer = prep(poly_utm)
        boundary = poly_utm.boundary
    exact_pts: list[tuple[float, float, str]] = []
    snap_cands: list[tuple[float, float, str]] = []

    def _in_cell(cx: float, cy: float) -> bool:
        if clip_box is not None and not clip_box.covers(Point(cx, cy)):
            return False
        if point_filter is not None and not point_filter(cx, cy):
            return False
        return True

    for iy in range(iy_lo, iy_hi + 1):
        along_v = iy * row
        shift = iy * skew
        # ⚠️ 逐 iy 反解 ix 范围（见模块 docstring 第 2 条）
        ix_lo = math.floor((du_min - shift) / pitch) - 1
        ix_hi = math.ceil((du_max - shift) / pitch) + 1
        for ix in range(ix_lo, ix_hi + 1):
            along_u = ix * pitch + shift
            x = ox + along_u * ux + along_v * vx
            y = oy + along_u * uy + along_v * vy
            if x < bx0 or x > bx1 or y < by0 or y > by1:
                continue
            pt = Point(x, y)
            if _in_cell(x, y) and prepared.contains(pt):
                # 等价捷径：点在面内且到多边形边界距离严格超过 _OPEN_RADIUS_M，12 方向必全在面内
                op_c = 1.0 if boundary.distance(pt) > _OPEN_RADIUS_M + 1e-6 else _openness_ratio(prep_outer, x, y)
                if op_c >= 0.50:
                    exact_pts.append((x, y, "grid"))
                    continue

            if not snap_offsets:
                continue
            # 仅当 snap_radius 搜索盒与安全区相交时才做 24 向吸附，兼顾速度与精度
            if not prepared.intersects(
                shp_box(x - snap_radius, y - snap_radius,
                        x + snap_radius, y + snap_radius)
            ):
                continue

            best_xy: tuple[float, float] | None = None
            best_score = -1e9
            for sh, dx, dy in snap_offsets:
                cx, cy = x + dx, y + dy
                if not _in_cell(cx, cy):
                    continue
                cpt = Point(cx, cy)
                if not prepared.contains(cpt):
                    continue
                ed_raw = float(boundary.distance(cpt))
                op = 1.0 if ed_raw > _OPEN_RADIUS_M + 1e-6 else _openness_ratio(prep_outer, cx, cy)
                if op < 7.0 / 12.0 - 1e-9:
                    continue
                ed = min(ed_raw, 2.5)
                sc = ed + op * 2.0 - 0.35 * sh
                if sc > best_score:
                    best_score = sc
                    best_xy = (cx, cy)
            if best_xy is not None:
                snap_cands.append((best_xy[0], best_xy[1], "snap"))

    # Pass 2：吸附点位必须满足真实三角邻株间距（0.88 × 最近邻边 ≈ 7.44 m），严防在窄带内塞入双排
    tri_edge = min(pitch, math.hypot(skew, row), math.hypot(pitch - skew, row))
    local_dedup = _PointDedup(max(0.88 * tri_edge, 1e-3))
    for px, py, _ in exact_pts:
        local_dedup.add(px, py)
    out = list(exact_pts)
    for cx, cy, src in snap_cands:
        if not local_dedup.too_close(cx, cy):
            local_dedup.add(cx, cy)
            out.append((cx, cy, src))
    return out


def generate_planting_points(
    features: Iterable[dict],
    grid,
    clearance_m: float = 0.5,
    min_area_sqm: float = 0.0,
    target_crs: str | None = None,
    min_trees: int = 0,
    allow_off_row: bool = False,
) -> dict[str, Any]:
    """生成补种点位。

    参数
    ----
    features : 检测结果的 gaps 列表（`blocks[*].gaps`），几何为 EPSG:4326
    grid     : `grid_prior.GridModel`（UTM 米制，含绝对原点）
    clearance_m : 距多边形边界的退让距离（默认 0.5 m，依据见
                  `desktop/src/lib/estimate.ts` 的 DEFAULT_GRID 注释）
    min_area_sqm : 最小起种门槛面积（m²，默认 0.0 不筛小块；U5 新增）。
                   人工新增（manual_add / source=manual）默认豁免，与前端口径一致。
    target_crs : 目标 UTM CRS（如 `EPSG:32649`）。缺省时按 `grid.crs` 或要素中心自动推导。
    allow_off_row : N2 两档树行策略。False（默认）= 严格对行（0 m 偏离，仅正格点）；
                    True = 允许脱离树行，启用 ≤2.2 m 弹性吸附（均标为 `source="snap"`）。

    返回
    ----
    {
      "points": [ {point_id, gap_id, class, source, lon, lat, utm_x, utm_y,
                   clearance_m, edge_dist_m}, ... ],
      "by_class": {class: count},
      "by_source": {"grid": n, "snap": n, "slot": n},
      "total": n,
      "skipped_narrow": [gap_id, ...],   # 负缓冲后为空（窄条排不下点）
      "grid": {...},                     # 本次使用的网格参数（便于复现）
    }
    """
    import dataclasses as _dc

    feat_list = list(features)
    crs = _resolve_target_crs(feat_list, grid, target_crs)
    min_area = max(0.0, float(min_area_sqm or 0.0))
    tr_to_utm = Transformer.from_crs(WGS84, crs, always_xy=True)
    tr_to_wgs = Transformer.from_crs(crs, WGS84, always_xy=True)

    points: list[dict] = []
    by_class: dict[str, int] = {}
    by_source = {"grid": 0, "snap": 0, "slot": 0}
    skipped_narrow: list[str] = []
    skipped_below_trees: list[str] = []
    raw_poly_counts: dict[str, int] = {}
    min_trees_req = max(0, int(min_trees or 0))
    # R3/R3a：去重阈值 = 1.05 × 格网覆盖半径（不再写死 0.5 × 株距）；
    #     要素按 (相位可信度, 株位优先) 排序，重叠区优先保留局部相位 / 株位点。
    dedup = _PointDedup(dedup_radius(
        float(grid.plant_pitch_m), float(grid.row_pitch_m),
        float(getattr(grid, "skew_offset_m", 0.5 * float(grid.plant_pitch_m)))))
    ordered = sorted(
        (f for f in feat_list
         if (f.get("properties") or {}).get("class") in PLANTABLE_CLASSES),
        key=lambda f: feature_sort_key(f.get("properties") or {}),
    )
    seq = 0

    for f in ordered:
        pr = f.get("properties") or {}
        cls = pr.get("class")
        if cls not in PLANTABLE_CLASSES:
            continue
        is_manual = cls == "manual_add" or pr.get("source") == "manual"
        if min_area > 0.0 and not is_manual:
            prop_area = pr.get("area_sqm")
            if prop_area is not None and float(prop_area) < min_area:
                continue
        gap_id = str(pr.get("gap_id") or "")
        try:
            poly_wgs = shape(f["geometry"])
        except Exception:  # noqa: BLE001
            continue
        if poly_wgs.is_empty:
            continue
        poly_utm = shp_transform(tr_to_utm.transform, poly_wgs)
        if min_area > 0.0 and not is_manual and pr.get("area_sqm") is None:
            if float(poly_utm.area) < min_area:
                continue

        # 这块空地自己的格网相位（finalize 时按周围树冠顶点定的，2026-11-04）；没有就用全局原点
        g_here = grid
        lo = pr.get("lattice_origin_utm")
        if lo and hasattr(grid, "origin_x_m"):
            try:
                g_here = _dc.replace(grid, origin_x_m=float(lo[0]), origin_y_m=float(lo[1]))
            except TypeError:
                g_here = grid

        # R13：单圆失败的大空地有 lattice_cells —— 每个 80 m 单元一个相位原点。
        # 单元的 UTM 方框由 cell 索引（80 m 整数倍）直接算出，与 process_image
        # 求相位时用的是同一套世界坐标；前端则用同一单元投影出的 rect_lonlat。
        cell_grids: list[tuple] = []
        for c in (pr.get("lattice_cells") or []):
            o, ci, rect = (c.get("origin_utm"), c.get("cell"), c.get("rect_lonlat"))
            if not o or not ci:
                continue
            try:
                g_cell = _dc.replace(grid, origin_x_m=float(o[0]), origin_y_m=float(o[1]))
            except TypeError:
                continue
            if rect:
                # ⚠️ 单元边界在世界坐标（UTM 80 m 整数倍）上，但属性里给前端的是
                # 四角投影回经纬度的**外接矩形**（会略大于 UTM 方框）。两端必须
                # 用同一份 rect 判点，否则单元交界处 TS 会多收 1 个点（实测）。
                corners = [tr_to_utm.transform(px, py) for px, py in
                           ((rect[0], rect[1]), (rect[2], rect[1]),
                            (rect[2], rect[3]), (rect[0], rect[3]))]
                cb = shp_box(min(p[0] for p in corners), min(p[1] for p in corners),
                             max(p[0] for p in corners), max(p[1] for p in corners))
                def cell_filter(x, y, _r=tuple(rect)):
                    lon, lat = tr_to_wgs.transform(x, y)
                    return _r[0] <= lon <= _r[2] and _r[1] <= lat <= _r[3]
            else:
                cb = shp_box(ci[0] * LATTICE_CELL_M, ci[1] * LATTICE_CELL_M,
                             (ci[0] + 1) * LATTICE_CELL_M, (ci[1] + 1) * LATTICE_CELL_M)
                cell_filter = None
            cell_grids.append((cb, g_cell, cell_filter))

        if cls == "vacant_slot":
            # 一个种植单元缺 1 棵树 → 固定 1 个点。
            # 有局部格网时取"离质心最近、且落在空地里的格点"—— 那正是缺的那棵树原来的位置，
            # 与同一行的邻树对齐；否则退回质心 / 面内点。
            pt = _slot_point(poly_utm)
            snap_grid = g_here
            if cell_grids:
                for cb, g_cell, filt in cell_grids:
                    inside = filt(pt.x, pt.y) if filt else cb.covers(pt)
                    if inside:
                        snap_grid = g_cell
                        break
            if lo or cell_grids:
                # ⚠️ 必须是「真最近格点」，不是 xy_to_grid 后各自 round（执行单 R1）。
                #    三角格网上后者会偏一整个株距，交付点位与前端预览对不上。
                nx, ny = snap_grid.nearest_node(pt.x, pt.y)
                if poly_utm.contains(Point(nx, ny)):
                    pt = Point(nx, ny)
            cand = [(pt.x, pt.y, "slot")]
        elif cell_grids:
            # 逐单元排坑：每个单元用自己的相位、只枚举落在本单元的格点。
            # 单元交界处两套相位的点都会生成，交给下面统一的空间邻近去重（R3a）。
            # 多单元大块先在循环外只做一次 buffer(-clearance_m) 与 prep，避免 N 个单元重复缓冲。
            inner = poly_utm.buffer(-clearance_m) if clearance_m > 0 else poly_utm
            if inner.is_empty or inner.area <= 0:
                cand = []
            else:
                pre = (inner, prep(inner), prep(poly_utm), poly_utm.boundary)
                cand = []
                for cb, g_cell, filt in cell_grids:
                    cand.extend(_grid_points_in(poly_utm, g_cell, clearance_m,
                                                clip_box=cb, point_filter=filt,
                                                allow_off_row=allow_off_row,
                                                precomputed=pre))
        else:
            cand = _grid_points_in(poly_utm, g_here, clearance_m,
                                   allow_off_row=allow_off_row)
        if not cand:
            raw_poly_counts[gap_id] = 0
            # 负缓冲后为空，或枚举后无点 → 记为"窄条排不下"
            if poly_utm.buffer(-clearance_m).is_empty if clearance_m > 0 else False:
                skipped_narrow.append(gap_id)
            continue

        # 先统计不受邻块去重影响的自身有效可排点数（供 N5 判定是否真放不下 1 株，避免被邻块覆盖误降级）
        own_pts: list[tuple[float, float, str]] = []
        for x, y, pt_src in cand:
            if any((x - kx) ** 2 + (y - ky) ** 2 < dedup.d2 for kx, ky, _ in own_pts):
                continue
            own_pts.append((x, y, pt_src))
        raw_poly_counts[gap_id] = len(own_pts)

        # 跨多边形与块内双重去重（与前端 `desktop/src/lib/estimate.ts` `localDedup` 循环对齐）
        kept_pts: list[tuple[float, float, str]] = []
        for x, y, pt_src in own_pts:
            if dedup.too_close(x, y):
                continue
            kept_pts.append((x, y, pt_src))

        if min_trees_req >= 2 and not is_manual and len(kept_pts) < min_trees_req:
            skipped_below_trees.append(gap_id)
            continue

        n_here = 0
        for x, y, pt_src in kept_pts:
            dedup.add(x, y)
            lon, lat = tr_to_wgs.transform(x, y)
            seq += 1
            points.append({
                "point_id": f"P{seq:06d}",
                "gap_id": gap_id,
                "class": cls,
                "source": pt_src,
                "lon": round(float(lon), 8),
                "lat": round(float(lat), 8),
                "utm_x": round(float(x), 2),
                "utm_y": round(float(y), 2),
                "clearance_m": float(clearance_m),
            })
            by_source[pt_src] = by_source.get(pt_src, 0) + 1
            n_here += 1

        if n_here:
            by_class[cls] = by_class.get(cls, 0) + n_here

    return {
        "points": points,
        "total": len(points),
        "by_class": by_class,
        "by_source": by_source,
        "skipped_narrow": skipped_narrow,
        "skipped_below_trees": skipped_below_trees,
        "raw_poly_counts": raw_poly_counts,
        "grid": {
            "plant_pitch_m": round(float(grid.plant_pitch_m), 4),
            "row_pitch_m": round(float(grid.row_pitch_m), 4),
            "skew_offset_m": round(float(grid.skew_offset_m), 4),
            "row_azimuth_deg": round(float(grid.row_azimuth_deg), 4),
            "origin_x_m": round(float(grid.origin_x_m), 3),
            "origin_y_m": round(float(grid.origin_y_m), 3),
            "quality": round(float(getattr(grid, "quality", 0.0)), 4),
            "method": str(getattr(grid, "method", "")),
            "clearance_m": float(clearance_m),
            "crs": crs,
            "allow_off_row": bool(allow_off_row),
            "snap_radius_m": 2.2 if allow_off_row else 0.0,
        },
    }


# 8.4 第 2 项 / 9.3 U0：放样点现场提示统一写在导出报告与 KML 文档说明中（只写一次），
# N2：保留 source 列区分 grid（正格点）/ snap（弹性吸附）/ slot（单株空缺），与界面 CSV 对齐。
FIELD_NOTE_HINT = "附近可能有小树，现场确认"


def points_to_csv_rows(points: list[dict]) -> list[list[str]]:
    """转成 CSV 行（含表头）。字段顺序为现场 GPS 导入常用顺序（含 source 分列）。"""
    rows = [["point_id", "gap_id", "class", "source", "lon", "lat",
             "utm_x", "utm_y", "clearance_m"]]
    for p in points:
        rows.append([
            p["point_id"], p["gap_id"], p["class"], p["source"],
            f"{p['lon']:.8f}", f"{p['lat']:.8f}",
            f"{p['utm_x']:.2f}", f"{p['utm_y']:.2f}",
            f"{p['clearance_m']:g}",
        ])
    return rows


# ---------------------------------------------------------------------------
# 自测（不依赖真实数据）
# ---------------------------------------------------------------------------
def _selftest() -> None:
    from grid_prior import GridModel

    print("=== planting_points 自测 ===")
    ok = 0
    fail = 0

    def chk(cond, msg):
        nonlocal ok, fail
        if cond:
            print(f"  [OK ] {msg}")
            ok += 1
        else:
            print(f"  [FAIL] {msg}")
            fail += 1

    # 构造一个 8.45×7.32、错行半株距、原点在 UTM (500000, 100000) 的网格
    g = GridModel(
        plant_pitch_m=8.45, row_pitch_m=7.32, skew_offset_m=8.45 / 2,
        origin_x_m=500000.0, origin_y_m=100000.0, row_azimuth_deg=0.0,
        quality=0.9, method="selftest", density_per_ha=161.7,
    )

    # 一个 60×60 m 的正方形空地（UTM），转回经纬度喂进函数
    from shapely.geometry import box as _box
    tr_back = Transformer.from_crs(TARGET_CRS, WGS84, always_xy=True)
    sq = _box(500000, 100000, 500060, 100060)
    sq_wgs = shp_transform(tr_back.transform, sq)
    feat = {"type": "Feature",
            "geometry": sq_wgs.__geo_interface__,
            "properties": {"gap_id": "T1", "class": "open_patch"}}

    r = generate_planting_points([feat], g, clearance_m=0.5)
    # 60×60 = 3600 m²，退让 0.5 后 59×59，格点密度 1/61.85 m² → 期望 ~56 个
    chk(40 <= r["total"] <= 70, f"60×60 空地排坑数合理（{r['total']} 个）")

    # 所有点必须在退让后的区域内
    from shapely.geometry import Point as _P
    inner = sq.buffer(-0.5)
    all_in = all(inner.contains(_P(p["utm_x"], p["utm_y"])) for p in r["points"])
    chk(all_in, "所有点位落在退让后的区域内")

    # 退让越大，点数越少
    r2 = generate_planting_points([feat], g, clearance_m=3.0)
    chk(r2["total"] < r["total"], f"退让 3 m 少于 0.5 m（{r2['total']} < {r['total']}）")

    # 窄条：2 m 宽、20 m 长 → 退让 0.5 后有 1 m 宽，可能有点；退让 2 m 后为空
    strip = _box(500200, 100000, 500220, 100002)
    strip_wgs = shp_transform(tr_back.transform, strip)
    fs = {"type": "Feature", "geometry": strip_wgs.__geo_interface__,
          "properties": {"gap_id": "T2", "class": "open_patch"}}
    r3 = generate_planting_points([fs], g, clearance_m=2.0)
    chk(r3["total"] == 0, "2 m 宽窄条 + 2 m 退让 → 0 株")
    chk("T2" in r3["skipped_narrow"], "窄条被记录进 skipped_narrow")

    # 株位空缺：无论大小都记 1 株
    slot = _box(500400, 100000, 500408, 100008)
    slot_wgs = shp_transform(tr_back.transform, slot)
    fslot = {"type": "Feature", "geometry": slot_wgs.__geo_interface__,
             "properties": {"gap_id": "T3", "class": "vacant_slot"}}
    r4 = generate_planting_points([fslot], g, clearance_m=2.0)
    chk(r4["total"] == 1, f"株位空缺固定 1 株（{r4['total']}）")
    chk(r4["by_source"]["slot"] == 1, "source 标记为 slot")

    # 凹多边形（L 形）的株位：点必须落在多边形内部
    from shapely.geometry import Polygon as _Poly
    L = _Poly([(500600, 100000), (500640, 100000), (500640, 100010),
               (500610, 100010), (500610, 100040), (500600, 100040)])
    L_wgs = shp_transform(tr_back.transform, L)
    fL = {"type": "Feature", "geometry": L_wgs.__geo_interface__,
          "properties": {"gap_id": "T4", "class": "vacant_slot"}}
    r5 = generate_planting_points([fL], g, clearance_m=0.5)
    chk(r5["total"] == 1, "L 形株位 1 个点")
    if r5["total"] == 1:
        p = r5["points"][0]
        chk(L.contains(_P(p["utm_x"], p["utm_y"])), "L 形点位落在多边形内部（质心越界保护）")

    # ---- R1（执行单）：株位吸附必须是「真最近格点」----
    # 旧写法 xy_to_grid + 各自 round 在三角格网上会偏一整个株距；
    # 这组坐标是审查探针实测出来的反例，起点离最近格点 3.89 m。
    import random as _random

    def _brute_nearest(gm, px, py):
        bx, by, bd = px, py, float("inf")
        for j in range(-8, 9):
            for i in range(-8, 9):
                nx, ny = gm.node_at(i, j)
                d = math.hypot(nx - px, ny - py)
                if d < bd:
                    bd, bx, by = d, nx, ny
        return bx, by, bd

    _rng = _random.Random(20261105)
    worst = 0.0
    for _ in range(200):
        px = 500000.0 + _rng.uniform(-40, 40)
        py = 100000.0 + _rng.uniform(-40, 40)
        nx, ny = g.nearest_node(px, py)
        bx, by, _bd = _brute_nearest(g, px, py)
        worst = max(worst, math.hypot(nx - bx, ny - by))
    chk(worst < 1e-6,
        f"nearest_node 与枚举法逐位一致（200 个随机点，最大偏差 {worst:.2e} m）")

    p0 = (500005.4175, 100011.0211)
    slot_r1 = _box(p0[0] - 5, p0[1] - 5, p0[0] + 5, p0[1] + 5)
    r1_wgs = shp_transform(tr_back.transform, slot_r1)
    f_r1 = {"type": "Feature", "geometry": r1_wgs.__geo_interface__,
            "properties": {"gap_id": "R1", "class": "vacant_slot",
                           "lattice_origin_utm": [500000.0, 100000.0]}}
    r_r1 = generate_planting_points([f_r1], g, clearance_m=0.5)
    exp_x, exp_y, exp_d = _brute_nearest(g, p0[0], p0[1])
    chk(3.7 < exp_d < 4.9, f"起点离最近格点约 4 m（实测 {exp_d:.3f} m）")
    chk(r_r1["total"] == 1, "R1 株位空缺仍固定 1 个点")
    if r_r1["total"] == 1:
        q = r_r1["points"][0]
        d_new = math.hypot(q["utm_x"] - exp_x, q["utm_y"] - exp_y)
        chk(d_new < 0.02,
            f"吸附到面内真最近格点（旧算法会偏 8.45 m）："
            f"got ({q['utm_x']:.3f},{q['utm_y']:.3f}) want ({exp_x:.3f},{exp_y:.3f})")

    # 跨多边形去重：两个重叠的多边形不应重复计点
    f1 = {"type": "Feature", "geometry": sq_wgs.__geo_interface__,
          "properties": {"gap_id": "D1", "class": "open_patch"}}
    f2 = {"type": "Feature", "geometry": sq_wgs.__geo_interface__,
          "properties": {"gap_id": "D2", "class": "open_patch"}}
    rd = generate_planting_points([f1, f2], g, clearance_m=0.5)
    chk(rd["total"] == r["total"], f"重叠多边形去重（{rd['total']} == {r['total']}）")

    # ---- R3a：阈值按格网覆盖半径；四种相对偏移下内缩区不得有低优先级点 ----
    # 审查探针：阈值 0.5×株距 时，"另一套相位落在三角形中心"会让合并点数翻倍
    # （56 → 112）。R3 自测曾用"与被测实现同一条规则的贪心参考实现"当验收，
    # 测不出规则本身的问题；这里按字面判"并集"。
    thr = dedup_radius(g.plant_pitch_m, g.row_pitch_m, g.skew_offset_m)
    chk(abs(thr / g.plant_pitch_m - 1.05 / (3 ** 0.5)) < 0.02,
        f"等边三角阈值 ≈ 1.05 × 0.577 × 株距（{thr:.3f} m / 株距 {g.plant_pitch_m:.2f} m）")
    inner = sq.buffer(-g.plant_pitch_m)      # 内缩一个株距
    offsets = [
        ("同相位", 0.0, 0.0),
        ("四分之一格", g.plant_pitch_m / 4, 0.0),
        ("半个株距", g.plant_pitch_m / 2, 0.0),
        ("三角形中心", g.plant_pitch_m / 2, g.row_pitch_m / 3),
    ]
    for name, dx, dy in offsets:
        f_hi = {"type": "Feature", "geometry": sq_wgs.__geo_interface__,
                "properties": {"gap_id": "HI", "class": "open_patch",
                               "lattice_origin_utm": [500000.0 + dx, 100000.0 + dy],
                               "lattice_phase": "local"}}
        f_lo = {"type": "Feature", "geometry": sq_wgs.__geo_interface__,
                "properties": {"gap_id": "LO", "class": "manual_add",
                               "source": "manual", "edited": True}}
        r_hi = generate_planting_points([f_hi], g, clearance_m=0.5)
        # 故意把低优先级放前面：验证排序，而不是靠调用方给对顺序
        r_both2 = generate_planting_points([f_lo, f_hi], g, clearance_m=0.5)
        n_hi_in = sum(inner.contains(_P(p["utm_x"], p["utm_y"]))
                      for p in r_hi["points"])
        both_in = [p for p in r_both2["points"]
                   if inner.contains(_P(p["utm_x"], p["utm_y"]))]
        n_lo_in = sum(p["gap_id"] == "LO" for p in both_in)
        chk(n_lo_in == 0, f"{name}：内缩一个株距内没有低优先级点（{n_lo_in} 个）")
        chk(len(both_in) == n_hi_in,
            f"{name}：点数 = 并集点数（内缩区 {len(both_in)} == 高优先级单独 {n_hi_in}）")
        extra = r_both2["total"] - r_hi["total"]
        chk(all(not inner.contains(_P(p["utm_x"], p["utm_y"]))
                for p in r_both2["points"] if p["gap_id"] == "LO"),
            f"{name}：多出的 {extra} 个点只落在边缘环带")
        print(f"       {name:<10} 高优先级 {r_hi['total']:>3} · 合并 {r_both2['total']:>3}"
              f" · 多出 {extra:>3}（仅边缘）")

    # R3a 第 2 条：同优先级内株位空缺优先（株位点 = 原来那棵树的位置）
    gx, gy = g.node_at(4, 4)
    slot_small = _box(gx - 3, gy - 3, gx + 3, gy + 3)
    f_slot = {"type": "Feature",
              "geometry": shp_transform(tr_back.transform, slot_small).__geo_interface__,
              "properties": {"gap_id": "SLOT", "class": "vacant_slot"}}
    f_patch = {"type": "Feature", "geometry": sq_wgs.__geo_interface__,
               "properties": {"gap_id": "PATCH", "class": "open_patch"}}
    # 两个都无局部相位 → 同一优先级；patch 故意放前面
    r_mix = generate_planting_points([f_patch, f_slot], g, clearance_m=0.5)
    chk(any(p["gap_id"] == "SLOT" for p in r_mix["points"]),
        "同优先级内株位空缺排在连片空地前（株位点没被排坑点顶掉）")
    mix_xy = [(p["utm_x"], p["utm_y"]) for p in r_mix["points"]]
    min_d = min((math.hypot(a[0] - b[0], a[1] - b[1])
                 for i, a in enumerate(mix_xy) for b in mix_xy[i + 1:]), default=999.0)
    chk(min_d >= thr - 0.01,
        f"任意两点间距 >= 去重阈值（实测最小 {min_d:.3f} m / 门槛 {thr:.3f} m）")

    # CSV 行（含 source 分列，方便采购与放样按 grid / snap / slot 筛选）
    rows = points_to_csv_rows(r["points"][:2])
    chk(len(rows) == 3 and rows[0][0] == "point_id", "CSV 表头正确")
    chk(len(rows[0]) == 9 and rows[0][3] == "source" and rows[0][-1] == "clearance_m",
        "CSV 含 9 列与 source 分列（无每行重复 field_note）")
    chk(all(len(row) == len(rows[0]) for row in rows), "CSV 每行列数一致")

    # N2 两档树行策略对照：选正格点旁，使安全边界（+clearance 0.5 m）距正格点 1.4 m，
    # 严格对行（0 m）不偏离树行不落点；开启 allow_off_row（≤2.2 m）时吸附入腔且标 source='snap'
    n2_gx, n2_gy = g.nearest_node(522025.0, 131020.0)
    n2_utm = _box(n2_gx + 0.9, n2_gy - 4.0, n2_gx + 6.5, n2_gy + 4.0)
    f_n2 = {
        "type": "Feature",
        "geometry": shp_transform(tr_back.transform, n2_utm).__geo_interface__,
        "properties": {"gap_id": "N2_SNAP", "class": "open_patch"},
    }
    r_strict = generate_planting_points([f_n2], g, clearance_m=0.5, allow_off_row=False)
    r_flex = generate_planting_points([f_n2], g, clearance_m=0.5, allow_off_row=True)
    chk(r_strict["total"] == 0,
        f"N2 严格对行（0 m）拒收偏位空腔（total={r_strict['total']}）")
    chk(r_flex["total"] == 1 and r_flex["by_source"].get("snap") == 1
        and r_flex["points"][0]["source"] == "snap",
        f"N2 允许离行（≤2.2 m）吸附入腔并标 source='snap'（{r_flex['by_source']}）")

    # U5：min_area_sqm 最小起种门槛（过滤小块，保留大块与 manual_add）
    f_u5_small = {
        "type": "Feature",
        "geometry": f_slot["geometry"],
        "properties": {"gap_id": "U5_SMALL", "class": "vacant_slot", "area_sqm": 60.0},
    }
    f_u5_manual = {
        "type": "Feature",
        "geometry": f_patch["geometry"],
        "properties": {"gap_id": "U5_MANUAL", "class": "manual_add", "source": "manual", "area_sqm": 60.0},
    }
    r_u5 = generate_planting_points([f_u5_small, f_u5_manual], g, clearance_m=0.5, min_area_sqm=333.33)
    u5_gids = {p["gap_id"] for p in r_u5["points"]}
    chk("U5_SMALL" not in u5_gids and "U5_MANUAL" in u5_gids,
        "U5：min_area_sqm 跳过低于门槛的普通块，豁免 manual_add")

    # U5b：min_trees 实排株数门槛（面积够大但排不出 K 株时同样剔除）
    slim_utm = _Poly([
        (522000.0, 131000.0), (522012.0, 131000.0), (522012.0, 131012.0),
        (522002.2, 131012.0), (522002.2, 131120.0), (522000.0, 131120.0),
    ])  # ~381 m²（12×12m 主块 + 2.2×108m 窄尾，实排 1~3 株 <5 株）
    f_u5_slim = {
        "type": "Feature",
        "geometry": shp_transform(tr_back.transform, slim_utm).__geo_interface__,
        "properties": {"gap_id": "U5_SLIM", "class": "open_patch", "area_sqm": float(slim_utm.area)},
    }
    r_u5_raw = generate_planting_points([f_u5_slim], g, clearance_m=0.5, min_area_sqm=333.33)
    r_u5_tr = generate_planting_points([f_u5_slim, f_u5_manual], g, clearance_m=0.5, min_area_sqm=333.33, min_trees=5)
    chk(0 < r_u5_raw["total"] < 5 and "U5_SLIM" in (r_u5_tr.get("skipped_below_trees") or []) and all(p["gap_id"] != "U5_SLIM" for p in r_u5_tr["points"]),
        f"U5b：min_trees=5 时面积 ≥333 m² 但实排 {r_u5_raw['total']}<5 株的地块不产出点位并计入 skipped_below_trees")

    # 动态 UTM 分带推导（跨区域支持）
    chk(utm_crs_for_lonlat(111.2, 1.18) == ("EPSG:32649", 32649, "UTM49N"),
        "动态 UTM：砂拉越 (111.2, 1.18) -> EPSG:32649 / UTM49N")
    chk(utm_crs_for_lonlat(101.7, 3.14) == ("EPSG:32647", 32647, "UTM47N"),
        "动态 UTM：马来半岛 (101.7, 3.14) -> EPSG:32647 / UTM47N")
    chk(utm_crs_for_lonlat(107.6, -6.9) == ("EPSG:32748", 32748, "UTM48S"),
        "动态 UTM：印尼南半球 (107.6, -6.9) -> EPSG:32748 / UTM48S")
    chk(utm_crs_for_lonlat(0.0, 0.0) == ("EPSG:32649", 32649, "UTM49N"),
        "动态 UTM：空坐标兜底 EPSG:32649")

    print(f"\n自测结果：{ok} 通过 / {fail} 失败")
    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    ap = argparse.ArgumentParser(
        description="补种点位生成 / 种植网格锚点导出（无参数时跑自测）"
    )
    # 2026-11-30 起交付基线在 output/_baseline/（a022695 的目录规范）；兼容未改名/未迁移的旧路径
    # 延迟导入 check_baseline（仅 CLI 运行时用），避免被冻结运行时静态分析误卷入 check_* 脚本
    try:
        from check_baseline import BASELINE_FILENAME, resolve_baseline_gaps
        _found = resolve_baseline_gaps(warn=True)
        _base_in = str(_found) if _found else f"output/_baseline/{BASELINE_FILENAME}"
    except ImportError:
        _base_in = next(
            (p for p in (
                "output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson",
                "output/_baseline/wgr17-final-gaps.geojson",
                "output/wgr17-final-gaps.geojson",
            ) if Path(p).exists()),
            "output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson",
        )
    _base_grid = str(Path(_base_in).parent / "planting-grid.json")
    ap.add_argument("--input", default=_base_in,
                    help="检测结果 GeoJSON（默认用冻结测试基线 output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson；"
                         "elev 是未应用森林掩膜的中间版，两者 open_patch/vacant_slot 差 18 块，点位会多 221 个）")
    ap.add_argument("--emit-grid", default=_base_grid,
                    help="把含 WGS84 锚点的 planting_grid 写到这个文件（供前端对齐相位；默认与基线同目录）")
    ap.add_argument("--no-emit-grid", action="store_true", help="不写网格锚点文件")
    ap.add_argument("--selftest", action="store_true", help="只跑自测")
    a = ap.parse_args()

    if a.selftest or (not Path(a.input).exists()):
        if not a.selftest:
            print(f"⚠️ 找不到 {a.input}，改跑自测")
        _selftest()
        raise SystemExit(0)

    data = json.loads(Path(a.input).read_text(encoding="utf-8"))
    grid = data.get("planting_grid")
    if not isinstance(grid, dict):
        print(f"❌ {a.input} 里没有 planting_grid，无法导出锚点")
        raise SystemExit(2)

    feats = [f for blk in (data.get("blocks") or []) for f in (blk.get("gaps") or [])]
    if not feats:
        feats = data.get("features") or []
    lon, lat = features_center_wgs84(feats)
    enriched = grid_anchor_wgs84(grid, lon, lat)
    print(f"结果中心: ({lon:.7f}, {lat:.7f})")
    print(f"最近格点: ix={enriched['anchor_ix']} iy={enriched['anchor_iy']} "
          f"→ ({enriched['anchor_lon']:.7f}, {enriched['anchor_lat']:.7f})")

    # 三档参考株数：给前端测试做对账基准（否则前端只能硬编码数字，换数据就废）
    from grid_prior import GridModel

    gm = GridModel(
        plant_pitch_m=grid["plant_pitch_m"], row_pitch_m=grid["row_pitch_m"],
        skew_offset_m=grid["skew_offset_m"],
        origin_x_m=grid["origin_x_m"], origin_y_m=grid["origin_y_m"],
        row_azimuth_deg=grid["row_azimuth_deg"],
        quality=grid.get("quality", 0.0), method=grid.get("method", ""),
        density_per_ha=grid.get("density_per_ha", 0.0),
    )
    refs = {}
    for clr in (0.5, 1.0, 2.0):
        refs[f"{clr:.1f}"] = generate_planting_points(
            feats, gm, clearance_m=clr, target_crs=grid_crs(grid))["total"]
    enriched["reference_totals"] = refs
    print("参考株数（Python 权威）：" + "  ".join(f"{k} m → {v}" for k, v in refs.items()))

    if not a.no_emit_grid:
        out = Path(a.emit_grid)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(enriched, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 {out}（{out.stat().st_size} B）")
    print(f"要素数: {len(feats)}")

"""认出空地里 1~2 米宽的排水沟，并让可补种图斑让开它们。

地物快扫约 0.35 米一格，一条沟只占三四格，又常是发黑、发褐或长了草的干沟，颜色规则认不出来，
补种点就会落进沟里。这里回原图按 0.1~0.2 米一格找：

1. `find_narrow_ditches`：沿种植行的两个方向找两种长条，再排除影子和小路：
   - 两边都比它亮、连续十来米的暗条（干沟、黑水沟）；
   - 两边都比它粗糙、连续十来米的平滑条（灰水沟、泥水沟，不一定更暗）；
2. `carve_narrow_ditches`：把沟从可补种图斑里扣掉，并作为水体画出来。

放样点只看图斑外形，并且离边线至少 0.5 米，所以扣掉沟以后，Python 交付和桌面端预览都会自动避开，
两份放样算法都不用改。
"""
from __future__ import annotations

import math
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import cv2
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.windows import Window
from scipy.ndimage import median_filter
from shapely import STRtree, set_precision
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box, mapping, shape
from shapely.ops import transform as shp_transform
from shapely.ops import unary_union

FINE_PX_M = 0.10           # 看细节用的格子
SCAN_PX_M = 0.20           # 找长条用的格子
LOOK_PX_M = 0.40           # 先粗看一眼沟朝哪个方向用的格子
TILE_CORE_M = 80.0         # 逐片处理，每片负责的边长
TILE_PAD_M = 12.0          # 片与片的重叠，免得沟在接缝处断开

# —— 找长条 ——
DARK_MIN = 0.12            # 暗条：沟底至少比两侧里较暗的一侧再暗 12%
FLAT_MIN = 0.25            # 平滑条：纹理至少比两侧里较平滑的一侧再弱 25%
FLAT_TEX_MAX = 0.065       # 而且纹理（标准差 / 亮度）本身要低
RUN_M = 10.0               # 沿线看 10 米
DARK_RUN_RATIO = 0.75      # 其中至少四分之三要够暗
FLAT_RUN_RATIO = 0.70      # 或至少七成够平滑
TILTS_DEG = (-4.0, 0.0, 4.0)   # 沟和种植行常差几度
AXES_DEG = (0.0, 30.0, 60.0)   # 三角形排列的树位有三个等价行方向，沟与其中之一平行或垂直

# —— 是沟还是影子（四个区块共用，练习样本见 docs/项目评审/空地误判为办公区或水体修复_20261229.md 第 6 节）——
GREEN_MAX = 0.07           # 沟底偏绿的是草沟或篱墙，不算
MIN_LEN_M = 10.0           # 有水面时的最短长度
MIN_LEN_DRY_M = 12.0       # 干沟的最短长度
WATER_TEX = (0.04, 1.2)    # 水面 / 泥面：纹理标准差 ≤ 0.04 × 亮度 + 1.2
WATER_RATIO = 0.10         # 沿线一成以上是平滑面，就当有水
ONE_SIDED_MAX = 0.55       # “一边倒”程度的上限，超过就是影子
DRY_DEPTH_MIN = 0.36       # 干沟要么比两侧暗三成半以上，
DRY_ROUGH_MAX = 0.14       # 要么沟底平滑（纹理 / 亮度）；两样都不沾的只是地面深浅不匀
PATH_BRIGHT_MIN = 1.20     # 平滑条比两侧亮两成以上是小路，不是水
MUD_BRIGHT_MIN = 1.30      # 偏红褐的泥水本来就亮一些，放宽到三成
MUD_GREEN_MAX = -0.03

# —— 画成多宽 ——
DARK_WIDTH_M = (0.8, 2.6)
FLAT_WIDTH_M = (0.8, 4.5)
WIDTH_MARGIN_M = 0.3       # 沟沿松软，两侧合计再让 0.3 米
END_EXTEND_M = 2.5         # 沿线平均会让两头各短 2.5 米，补回来
JOIN_GAP_M = 8.0           # 同一条沟被草或木板遮断不超过 8 米就接上
JOIN_SHIFT_M = 1.5         # 接上时两段横向最多错开 1.5 米
MIN_PIECE_SQM = 30.0       # 切开后没有补种点又小于这个面积的碎条不留


@dataclass
class _Run:
    """一段沟，坐标是转正后的（沿线 along、横向 across，单位米）。"""

    along: np.ndarray
    across: np.ndarray
    width: float
    vertical: bool


def _odd(metres: float, px: float) -> int:
    return max(1, int(round(metres / px))) | 1


def _read_rotated(ds: rasterio.DatasetReader, to_ds: Transformer, deg: float,
                  u: float, v: float, half: float) -> tuple[np.ndarray, np.ndarray]:
    """读一片转正后的影像（竖直方向 = 方位角 deg，边长 2×half 米），返回 (RGB, 5×5 亮度标准差)，0.1 米一格。"""
    from landcover import _texture_std

    t = math.radians(deg)
    e, n = u * math.cos(t) + v * math.sin(t), -u * math.sin(t) + v * math.cos(t)
    reach = half * (abs(math.cos(t)) + abs(math.sin(t))) + 1.0
    lon, lat = to_ds.transform(e, n)
    lon2, lat2 = to_ds.transform(e + 100.0, n + 100.0)
    kx = (lon2 - lon) / 100.0 / ds.transform.a
    ky = (lat - lat2) / 100.0 / ds.transform.e
    x, y = ~ds.transform * (lon, lat)
    m = int(round(2 * reach / FINE_PX_M))
    # 有缩略层就直接取它的原始像素，再自己缩到 0.1 米，比让 GDAL 边读边平均快；
    # 图外补黑也自己来，rasterio 的 boundless 读法慢好几倍
    step = max([lv for lv in ds.overviews(1) if 2 * reach * kx / lv >= m], default=0)
    size_in = int(round(2 * reach * kx / step)) if step else m
    sx, sy = 2 * reach * kx / size_in, 2 * reach * ky / size_in
    left, top = x - reach * kx, y - reach * ky
    c0, r0 = max(0, math.ceil(-left / sx)), max(0, math.ceil(-top / sy))
    c1 = min(size_in, math.floor((ds.width - left) / sx))
    r1 = min(size_in, math.floor((ds.height - top) / sy))
    img = np.zeros((size_in, size_in, 3), np.uint8)
    if c1 > c0 and r1 > r0:
        raw = ds.read([1, 2, 3], window=Window(left + c0 * sx, top + r0 * sy, (c1 - c0) * sx, (r1 - r0) * sy),
                      out_shape=(3, r1 - r0, c1 - c0),
                      resampling=getattr(rasterio.enums.Resampling, "nearest" if step else "average"))
        img[r0:r1, c0:c1] = np.transpose(raw, (1, 2, 0))
    if size_in != m:
        img = cv2.resize(img, (m, m), interpolation=cv2.INTER_AREA)
    tex = _texture_std(cv2.transform(img, np.full((1, 3), 1 / 3, np.float32)), 5)
    size = int(round(2 * half / FINE_PX_M))
    c, s = math.cos(t), math.sin(t)
    mat = np.array([[c, -s, m / 2 - (c - s) * size / 2], [s, c, m / 2 - (s + c) * size / 2]])
    flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
    return (cv2.warpAffine(img, mat, (size, size), flags=flags),
            cv2.warpAffine(tex.astype(np.float32), mat, (size, size), flags=flags))


def _line_response(val: np.ndarray, ok: np.ndarray, tilt: float, flat: bool, px: float) -> np.ndarray:
    """竖直方向（可偏 tilt 度）的长条强度：比两侧都低、且沿线连续够长的地方大于 0。

    `val` 是亮度（找暗条）或纹理（`flat`，找平滑条）。
    """
    h, w = val.shape
    mat = cv2.getRotationMatrix2D((w / 2, h / 2), tilt, 1.0)
    if tilt:
        val = cv2.warpAffine(val, mat, (w, h), flags=cv2.INTER_LINEAR)
        ok = cv2.warpAffine(ok, mat, (w, h), flags=cv2.INTER_LINEAR)
    core = cv2.blur(val, (_odd(1.0, px), _odd(1.0, px)))
    side = cv2.blur(val, (_odd(0.8, px), _odd(1.0, px)))
    d = int(round((2.3 if flat else 1.9) / px))
    near = np.minimum(np.roll(side, d, 1), np.roll(side, -d, 1))
    contrast = (near - core) / np.maximum(near, 0.02 if flat else 1.0)
    low = (contrast >= FLAT_MIN) & (core <= FLAT_TEX_MAX) if flat else contrast >= DARK_MIN
    run = (1, _odd(RUN_M, px))
    steady = cv2.blur(low.astype(np.float32), run) >= (FLAT_RUN_RATIO if flat else DARK_RUN_RATIO)
    full = cv2.blur(ok, (_odd(6.0 if flat else 5.0, px), _odd(RUN_M, px))) > 0.99
    out = np.where(steady & full, cv2.blur(contrast, run), 0.0).astype(np.float32)
    return cv2.warpAffine(out, cv2.invertAffineTransform(mat), (w, h), flags=cv2.INTER_LINEAR) if tilt else out


def _lines(img: np.ndarray, tex: np.ndarray, flat: bool, px: float = SCAN_PX_M,
           turn: float = 0.0, tilts: tuple = TILTS_DEG) -> tuple[np.ndarray, np.ndarray]:
    """两个互相垂直的方向各算一遍，返回 (竖直强度, 水平强度)，每格只归较强的那个方向。

    `flat` 找平滑条，否则找暗条；`turn` 让两个方向整体再转几度。
    """
    m = int(round(img.shape[0] * FINE_PX_M / px))
    small = cv2.resize(img, (m, m), interpolation=cv2.INTER_AREA).astype(np.float32)
    val, ok = small.mean(axis=2), (small.max(axis=2) > 0).astype(np.float32)
    if flat:
        val = cv2.resize(tex, (m, m), interpolation=cv2.INTER_AREA) / np.maximum(val, 8.0)
        smooth = cv2.blur(val, (_odd(1.0, px), _odd(1.0, px))) <= FLAT_TEX_MAX
        if (smooth & (ok > 0)).sum() * px * px < RUN_M * FLAT_RUN_RATIO * 0.5:    # 没几格平滑的，不用找
            return np.zeros((m, m), np.float32), np.zeros((m, m), np.float32)
    vert = np.maximum.reduce([_line_response(val, ok, turn + t, flat, px) for t in tilts])
    val_t, ok_t = np.ascontiguousarray(val.T), np.ascontiguousarray(ok.T)
    horz = np.maximum.reduce([_line_response(val_t, ok_t, t - turn, flat, px) for t in tilts]).T
    return np.where(vert >= horz, vert, 0.0), np.where(horz > vert, horz, 0.0)


def _axis_strength(img: np.ndarray, tex: np.ndarray) -> np.ndarray:
    """粗看一眼：AXES_DEG 每个方向上长条有多少。"""
    return np.array([sum(float(q.sum()) for flat in (False, True)
                         for q in _lines(img, tex, flat, LOOK_PX_M, turn, (0.0,))) for turn in AXES_DEG])


def _straighten(img: np.ndarray, tex: np.ndarray, rows: np.ndarray, cols: np.ndarray, half_w: int) -> tuple:
    """沿拟合直线把暗条拉直：每行是沿线一格，列是横向 ±half_w 格。"""
    k, b = np.polyfit(rows, cols, 1) if np.ptp(rows) > 0 else (0.0, float(cols.mean()))
    yy = np.arange(int(rows.min()), int(rows.max()) + 1, dtype=np.float32)
    off = np.arange(-half_w, half_w, dtype=np.float32)
    n = math.hypot(1.0, k)
    mx = ((k * yy + b)[:, None] + off[None, :] / n).astype(np.float32)
    my = (yy[:, None] - off[None, :] * k / n).astype(np.float32)
    return cv2.remap(img, mx, my, cv2.INTER_LINEAR), cv2.remap(tex, mx, my, cv2.INTER_LINEAR), yy, k, b


def _around(a: np.ndarray, ys: np.ndarray, c: np.ndarray, lo: int, hi: int, tall: int = 0) -> np.ndarray:
    """每个量测行取以 c 为基准、横向 [lo, hi) 格的一段（上下各多取 tall 行），返回各行的中位数。"""
    h, w = a.shape
    rows = np.clip(ys[:, None, None] + np.arange(-tall, tall + 1)[None, :, None], 0, h - 1)
    cols = np.clip(c[:, None, None] + np.arange(lo, hi)[None, None, :], 0, w - 1)
    return np.median(a[rows, cols].reshape(len(ys), -1), axis=1)


def _edges(profile: np.ndarray, c: np.ndarray, left_level: np.ndarray, right_level: np.ndarray) -> tuple:
    """从中心往两边走，第一次升到给定水平的位置（格）。"""
    at = np.arange(profile.shape[1])[None, :]
    left = np.where((profile >= left_level[:, None]) & (at <= c[:, None]), at, 0).max(axis=1)
    right = np.where((profile >= right_level[:, None]) & (at >= c[:, None]), at, profile.shape[1] - 1).min(axis=1)
    return left, right


def _measure_dark(strip: np.ndarray, tex: np.ndarray) -> dict | None:
    """沿暗条每半米量一次沟底和两侧，返回判断用的几个数；量不满 4 处返回 None。

    `depth` 是沟底比较暗的一侧还暗多少，`rough` 是沟底有多粗糙。
    `one_sided` 是“一边倒”的程度：沟两侧是同一种地面，边线也齐；影子一侧是亮地、
    另一侧是投下影子的枯枝堆或篱墙，两侧的亮度、纹理都差得多，边线也毛糙。
    """
    s = strip.astype(np.float32)
    lum = s.mean(axis=2)
    green = (2 * s[..., 1] - s[..., 0] - s[..., 2]) / np.maximum(s.sum(axis=2), 30.0)
    h, w = lum.shape
    ys, mid = np.arange(5, h - 5, 5), w // 2
    if len(ys) < 4:
        return None
    soft = cv2.blur(lum, (5, 11))[ys]
    c = mid - 12 + np.argmin(soft[:, mid - 12:mid + 13], axis=1)
    here, floor = np.arange(len(ys)), soft[np.arange(len(ys)), c]
    lum_l, lum_r = _around(soft, here, c, -28, -10), _around(soft, here, c, 10, 28)
    left, right = _edges(soft, c, (floor + lum_l) / 2, (floor + lum_r) / 2)
    edge = np.asarray([left, right], dtype=float) * FINE_PX_M
    ragged = np.abs(edge - median_filter(edge, (1, min(len(ys) // 2 * 2 - 1, 13)))).max(axis=0) > 0.35
    tex_mid, green_mid = _around(tex, ys, c, -2, 3, 2), _around(green, ys, c, -2, 3, 2)

    def typical(a, lo, hi):
        return max(float(np.median(_around(a, ys, c, lo, hi, 4))), 1.0)

    dim, lit = np.maximum(np.median([np.minimum(lum_l, lum_r), np.maximum(lum_l, lum_r)], axis=1), 1e-3)
    return {
        "green": float(np.median(green_mid)),
        "water": float((tex_mid <= WATER_TEX[0] * floor + WATER_TEX[1]).mean()),
        "depth": float(1.0 - np.median(floor / np.maximum(np.minimum(lum_l, lum_r), 1.0))),
        "rough": float(np.median(tex_mid / np.maximum(floor, 1.0))),
        "width": float(np.clip(np.median(edge[1] - edge[0]), *DARK_WIDTH_M)),
        "one_sided": float((1.0 - dim / lit)
                           + 0.5 * abs(math.log(typical(tex, -26, -10) / typical(tex, 10, 26)))
                           + 0.5 * max(abs(math.log(typical(lum, -26, -10) / typical(lum, -48, -30))),
                                       abs(math.log(typical(lum, 10, 26) / typical(lum, 30, 48))))
                           + 0.4 * ragged.mean()),
    }


def _measure_flat(strip: np.ndarray, tex: np.ndarray) -> dict | None:
    """沿平滑条每半米量一次：比两侧亮多少、绿不绿、平滑的部分有多宽。"""
    s = strip.astype(np.float32)
    lum = s.mean(axis=2)
    h, w = lum.shape
    ys, mid = np.arange(5, h - 5, 5), w // 2
    if len(ys) < 4:
        return None
    here = np.arange(len(ys))
    green = cv2.blur((2 * s[..., 1] - s[..., 0] - s[..., 2]) / np.maximum(s.sum(axis=2), 30.0), (9, 9))[ys]
    light = cv2.blur(lum, (9, 9))[ys]
    rough = cv2.blur(tex / np.maximum(lum, 8.0), (5, 11))[ys]
    c = mid - 8 + np.argmin(rough[:, mid - 8:mid + 9], axis=1)
    level = [(rough[here, c] + _around(rough, here, c, lo, hi)) / 2 for lo, hi in ((-37, -19), (20, 38))]
    left, right = _edges(rough, c, *level)
    bank = np.maximum(np.minimum(light[here, c - 22], light[here, c + 22]), 1.0)
    return {"bright": float(np.median(light[here, c] / bank)), "green": float(np.median(green[here, c])),
            "width": float(np.clip(np.median(right - left) * FINE_PX_M, *FLAT_WIDTH_M))}


def is_ditch(m: dict, length_m: float) -> bool:
    """量出来的这一段是不是排水沟（否则是影子、草带、小路或路边）。"""
    if m["green"] > GREEN_MAX or length_m < MIN_LEN_M:
        return False
    if "bright" in m:
        return m["bright"] <= (MUD_BRIGHT_MIN if m["green"] <= MUD_GREEN_MAX else PATH_BRIGHT_MIN)
    if m["water"] >= WATER_RATIO:
        return True
    return (length_m >= MIN_LEN_DRY_M and m["one_sided"] <= ONE_SIDED_MAX
            and (m["depth"] >= DRY_DEPTH_MIN or m["rough"] <= DRY_ROUGH_MAX))


def _runs_in_tile(img: np.ndarray, tex: np.ndarray, u: float, v: float, half: float, inside,
                  collect: list | None = None) -> list[_Run]:
    """一片影像里的沟段。`inside(u, v)` 判断中心归不归这一片管；`collect` 给调试脚本收集候选的测量值。"""
    zoom = SCAN_PX_M / FINE_PX_M
    out: list[_Run] = []
    found = [(measure, vertical, resp) for measure, flat in ((_measure_dark, False), (_measure_flat, True))
             for vertical, resp in zip((True, False), _lines(img, tex, flat))]
    for measure, vertical, resp in found:
        # 水平方向的把行列对调，后面就都当成竖直的来量
        on = (resp > 0).astype(np.uint8)
        n_cc, lab, stats, cen = cv2.connectedComponentsWithStats(on if vertical else np.ascontiguousarray(on.T),
                                                                 connectivity=8)
        a_img = a_tex = None
        for i in range(1, n_cc):
            x, y, w, h, _ = stats[i]
            length = h * SCAN_PX_M
            cu, cv = cen[i] * SCAN_PX_M - half if vertical else cen[i][::-1] * SCAN_PX_M - half
            if length < MIN_LEN_M or not inside(u + cu, v - cv):
                continue
            if a_img is None:
                a_img = img if vertical else np.ascontiguousarray(img.transpose(1, 0, 2))
                a_tex = tex if vertical else np.ascontiguousarray(tex.T)
            rr, cc = np.nonzero(lab[y:y + h, x:x + w] == i)
            strip, s_tex, yy, k, b = _straighten(
                a_img, a_tex, (rr + y + 0.5) * zoom, (cc + x + 0.5) * zoom, int(5.0 / FINE_PX_M))
            m = measure(strip, s_tex)
            if m is None:
                continue
            good = is_ditch(m, length)
            # 像素 → 转正坐标：横轴向右 = u，纵轴向下 = -v
            pa, pb = yy * FINE_PX_M - half, (k * yy + b) * FINE_PX_M - half
            along, across = (v - pa, u + pb) if vertical else (u + pa, v - pb)
            if collect is not None:
                collect.append({**m, "len": length, "vertical": vertical, "ok": good,
                                "a": float(along.mean()), "b": float(across.mean())})
            if good:
                keep = np.unique(np.r_[np.arange(0, len(yy), 10), len(yy) - 1])
                out.append(_Run(along[keep], across[keep], m["width"], vertical))
    return out


def _bands(runs: list[_Run]) -> list[Polygon]:
    """把同一条沟的各段接起来，画成边线平直、宽度一致的长条（转正坐标）。"""
    out: list[Polygon] = []
    for vertical in (True, False):
        todo = sorted((r for r in runs if r.vertical == vertical), key=lambda r: float(r.along.min()))
        chains: list[list[_Run]] = []
        for r in todo:
            lo, order = float(r.along.min()), np.argsort(r.along)
            at_lo = float(r.across[order[0]])
            best, best_d = None, JOIN_SHIFT_M
            for ch in chains:
                a = np.concatenate([q.along for q in ch])
                b = np.concatenate([q.across for q in ch])
                if lo - a.max() > JOIN_GAP_M:
                    continue
                o = np.argsort(a)
                d = abs(at_lo - float(np.interp(lo, a[o], b[o])))
                if d <= best_d:
                    best, best_d = ch, d
            if best is None:
                chains.append([r])
            else:
                best.append(r)
        for ch in chains:
            a = np.concatenate([q.along for q in ch])
            b = np.concatenate([q.across for q in ch])
            cell = np.floor(a / 4.0).astype(int)
            keys = np.unique(cell)
            pa = np.array([a[cell == c].mean() for c in keys])
            pb = np.array([np.median(b[cell == c]) for c in keys])
            if len(pa) < 2:
                pa, pb = np.array([a.min(), a.max()]), np.array([b[a.argmin()], b[a.argmax()]])
            pa[0], pa[-1] = a.min(), a.max()
            line = LineString(np.column_stack([pb, pa] if vertical else [pa, pb])).simplify(0.4)
            xy = np.asarray(line.coords)
            for end, nxt in ((0, 1), (-1, -2)):
                step = xy[end] - xy[nxt]
                xy[end] = xy[end] + step / max(float(np.hypot(*step)), 1e-6) * END_EXTEND_M
            weight = [float(np.ptp(q.along)) for q in ch]
            width = float(np.average([q.width for q in ch], weights=weight))
            band = LineString(xy).buffer((width + WIDTH_MARGIN_M) / 2, cap_style="flat", join_style="mitre")
            out.extend(p for p in (band.geoms if hasattr(band, "geoms") else [band]) if p.area > 0)
    return out


def find_narrow_ditches(ds: rasterio.DatasetReader, gaps_utm: list, grid, work_crs_str: str, *,
                        workers: int = 4, collect: list | None = None) -> list[Polygon]:
    """在可补种图斑范围内找细排水沟，返回沟的长条多边形（工作坐标系，米）。

    沟是沿着种植行挖的，但格网是三角形排列，同一套树位有三个等价的行方向；
    先挑 8 片空地粗看，定出全块的主方向，再逐片找；个别片方向不同的单独转过去找。
    """
    gaps = [g for g in gaps_utm if g is not None and not g.is_empty]
    if not gaps or grid is None:
        return []
    to_ds = Transformer.from_crs(work_crs_str, ds.crs or "EPSG:4326", always_xy=True)
    tree, path = STRtree(gaps), ds.name
    # 格网的行方向从正东逆时针量，这里的方向从正北顺时针量（同指北针）
    az = 90.0 - float(getattr(grid, "row_azimuth_deg", 0.0))

    def rotated(deg):
        t = math.radians(deg)
        c, s = math.cos(t), math.sin(t)
        return (lambda x, y: (np.asarray(x) * c - np.asarray(y) * s, np.asarray(x) * s + np.asarray(y) * c),
                lambda x, y: (np.asarray(x) * c + np.asarray(y) * s, -np.asarray(x) * s + np.asarray(y) * c))

    def tiles_for(deg):
        fwd, inv = rotated(deg)
        b = np.array([shp_transform(fwd, box(*g.bounds)).bounds for g in gaps])
        half = TILE_CORE_M / 2
        for u in np.arange(b[:, 0].min() + half, b[:, 2].max() + half, TILE_CORE_M):
            for v in np.arange(b[:, 1].min() + half, b[:, 3].max() + half, TILE_CORE_M):
                core = shp_transform(inv, box(u - half, v - half, u + half, v + half))
                hit = tree.query(core, predicate="intersects")
                if len(hit) and sum(gaps[i].intersection(core).area for i in hit) >= MIN_PIECE_SQM:
                    yield float(u), float(v)

    def in_threads(fn, jobs):
        """相邻的片交给同一个线程（少重复解压），每个线程各开一个影像句柄；结果顺序与任务一致。"""
        n = max(1, min(int(workers) or os.cpu_count() or 4, 4, len(jobs)))     # 0 = 自动
        size = max(1, min(12, math.ceil(len(jobs) / n)))
        local = threading.local()
        opened = []

        def work(i):
            if not hasattr(local, "src"):
                local.src = rasterio.open(path)
                opened.append(local.src)
            return [fn(local.src, *job) for job in jobs[i:i + size]]

        try:
            with ThreadPoolExecutor(n) as ex:
                return [r for part in ex.map(work, range(0, len(jobs), size)) for r in part]
        finally:
            for src in opened:
                src.close()

    near, half = TILE_CORE_M / 2, TILE_CORE_M / 2 + TILE_PAD_M
    big = [g.representative_point() for g in sorted(gaps, key=lambda g: -g.area)[:8]]

    def look(src, p):
        u, v = rotated(az)[0](p.x, p.y)
        return _axis_strength(*_read_rotated(src, to_ds, az, float(u), float(v), half))

    main = az + AXES_DEG[int(np.argmax(sum(in_threads(look, [(p,) for p in big]))))]

    def scan(src, u, v):
        """先按全块的主方向读一片，粗看沟朝哪边；朝别的方向就转过去再读一次。"""
        e, n = rotated(main)[1](u, v)
        img, tex = _read_rotated(src, to_ds, main, u, v, half)
        power, runs, found = _axis_strength(img, tex), [], []
        for turn, strength in zip(AXES_DEG, power):
            if turn and strength <= power[0]:     # 主方向总要找，别的方向更强时才多找一遍
                continue
            deg, reach = main + turn, half
            if turn:
                reach = half * 1.25            # 斜着放，要大一圈才盖得住这一片
                img, tex = _read_rotated(src, to_ds, deg, *map(float, rotated(deg)[0](e, n)), reach)
            uu, vv = map(float, rotated(deg)[0](e, n))

            def inside(a, b, back=rotated(deg)[1]):
                x, y = rotated(main)[0](*back(a, b))
                return max(abs(float(x) - u), abs(float(y) - v)) <= near

            mine: list = []
            runs.append((turn, _runs_in_tile(img, tex, uu, vv, reach, inside, mine)))
            found += [{**c, "deg": deg} for c in mine]
        return runs, found

    done = in_threads(scan, list(tiles_for(main)))
    if collect is not None:
        for c in (c for _runs, found in done for c in found):
            e, n = rotated(c["deg"])[1](*((c["b"], c["a"]) if c["vertical"] else (c["a"], c["b"])))
            collect.append({**c, "e": float(e), "n": float(n)})
    bands: list[Polygon] = []
    for turn in AXES_DEG:
        same = [r for runs, _found in done for t, rs in runs if t == turn for r in rs]
        bands += [shp_transform(rotated(main + turn)[1], b) for b in _bands(same)]
    return [b for b in bands if len(tree.query(b, predicate="intersects"))]


def carve_narrow_ditches(features: list[dict], ditches_utm: list, grid, src_crs: str, *,
                         allowed_utm=None, allow_off_row: bool = False, say=None) -> tuple[list[dict], dict]:
    """把细沟从可补种图斑里扣掉，并把沟作为水体要素画出来。

    1. 图斑被沟切开后仍是同一块（同一编号），几何变成多块；没有补种点的小碎条不留；
    2. 沟不压到已有的路、水体、办公区、野生林和用户排除区上；
    3. 切完一株都种不下的连片空地降为林间空隙，和主流程的规则一致。
    返回 (要素, {"ditches": 条数, "length_m": 总长, "cut_sqm": 扣掉的可补种面积})。
    """
    import process_image as PI
    from planting_points import generate_planting_points

    say = say or PI.log
    info = {"ditches": 0, "length_m": 0.0, "cut_sqm": 0.0}
    if not ditches_utm:
        return features, info
    crs = PI.work_crs()
    to_utm = Transformer.from_crs(src_crs, crs, always_xy=True).transform
    to_src = Transformer.from_crs(crs, src_crs, always_xy=True).transform

    def parts_of(g):
        return [p for p in PI._polygon_parts(g if g.is_valid else g.buffer(0)) if p.area > 0]

    # 1. 沟让开已有的不可种区；交叉的沟并成一片，不重复计面积
    fixed = [shp_transform(to_utm, shape(f["geometry"])).buffer(0) for f in features
             if f["properties"].get("class") not in PI.PLANTABLE_GAP_CLASSES]
    water = unary_union(ditches_utm)
    if allowed_utm is not None and not allowed_utm.is_empty:
        water = water.intersection(allowed_utm)
    if fixed:
        water = water.difference(unary_union(fixed))
    strips = [p for p in parts_of(water) if p.area >= 3.0]
    if not strips:
        return features, info
    tree = STRtree(strips)

    # 2. 逐块扣掉
    cut: dict[int, list] = {}
    for f in features:
        if f["properties"].get("class") not in PI.PLANTABLE_GAP_CLASSES:
            continue
        g = shp_transform(to_utm, shape(f["geometry"])).buffer(0)
        hit = tree.query(g, predicate="intersects")
        if len(hit):
            rest = g.difference(unary_union([strips[i] for i in hit]))
            # 沟边和图斑边几乎重合时会留下发丝一样的尖刺，缩一下再放回来就没了，直角不受影响
            rest = rest.buffer(-0.2, join_style="mitre").buffer(0.2, join_style="mitre").intersection(rest)
            rest = [p for p in parts_of(set_precision(rest, 0.01)) if not p.buffer(-0.5).is_empty]
            info["cut_sqm"] += float(g.area) - sum(float(p.area) for p in rest)
            cut[id(f)] = rest

    def rebuilt(f, rest):
        whole = rest[0] if len(rest) == 1 else MultiPolygon(rest)
        pr = dict(f["properties"])
        pr["area_sqm"] = round(float(whole.area), 2)
        pr["centroid_utm"] = [round(whole.centroid.x, 2), round(whole.centroid.y, 2)]
        g_src = shp_transform(to_src, whole)
        if not g_src.is_valid:
            fixed_parts = parts_of(g_src)
            g_src = fixed_parts[0] if len(fixed_parts) == 1 else MultiPolygon(fixed_parts)
        return {**f, "properties": pr, "geometry": mapping(g_src)}

    def points_by_gap(fs):
        got: dict[str, list] = {}
        for q in generate_planting_points(fs, grid, clearance_m=0.5, target_crs=crs,
                                          allow_off_row=allow_off_row)["points"]:
            got.setdefault(str(q["gap_id"]), []).append((q["utm_x"], q["utm_y"]))
        return got

    # 3. 没有补种点的小碎条不留（单株空缺只留能种的那半边）
    trial = [rebuilt(f, cut[id(f)]) if cut.get(id(f)) else f for f in features if cut.get(id(f), True)]
    pts = points_by_gap(trial)
    out: list[dict] = []
    for f in features:
        if id(f) not in cut:
            out.append(f)
            continue
        here = [Point(x, y) for x, y in pts.get(str(f["properties"].get("gap_id") or ""), [])]
        rest = [p for p in cut[id(f)] if p.area >= MIN_PIECE_SQM or any(p.covers(q) for q in here)]
        if f["properties"]["class"] == PI.CLASS_VACANT_SLOT and rest:
            rest = [max(rest, key=lambda p: (any(p.covers(q) for q in here), p.area))]
        if not rest:
            continue
        nf = rebuilt(f, rest)
        if "gap_point_count" in nf["properties"]:
            nf["properties"]["gap_point_count"] = len(here)
        out.append(nf)
    out = PI.demote_zero_point_patches(out, grid, say=say, allow_off_row=allow_off_row)

    # 4. 沟画成水体
    for k, p in enumerate(sorted(strips, key=lambda p: (-p.area, p.centroid.x)), 1):
        w = PI._unplantable_feature(f"Y26-D{k:04d}", p, float(p.area), "water", shp_transform(to_src, p))
        w["properties"]["class_method"] = "narrow_ditch_scan"
        w["properties"]["class_reason"] = "空地里 1~2 米宽的排水沟，沟底比两边暗或平滑、连续十米以上 → 不可种植，补种点已避开"
        out.append(w)
    info["ditches"] = len(strips)
    info["length_m"] = float(sum(max(LineString(p.minimum_rotated_rectangle.exterior.coords[:2]).length,
                                     LineString(p.minimum_rotated_rectangle.exterior.coords[1:3]).length)
                                 for p in strips))
    return out, info

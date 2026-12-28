"""
整幅影像分块处理器（含断点续跑）  v0.3
================================================================================
把 3.5 GB / 21 亿像素的正射影像切成瓦片逐块处理，全程常量内存，支持中断后
续跑，最后把各瓦片结果去重合并为一份整幅 GeoJSON。

为什么必须分块
--------------------------------------------------------------------------------
WGR17.tif 实测 47,130 × 44,686 像素、4 波段 8 位 = 3.5 GiB。若整幅读进内存：
    47130 × 44686 × 3 ÷ 1024³ ≈ 5.9 GiB（仅 RGB，还没算中间浮点数组）
中间还要算 ExG（float32）、高斯平滑、形态学、连通域标记，峰值内存会到
20 GiB 以上。普通办公机扛不住。

分块后每块只需 2048² × 3 ≈ 12 MiB，峰值常驻内存稳定在 300 MiB 以内。
影像本身是 256×256 分块存储的（Deflate 压缩），按 2048 对齐读取还能顺带
占到连续 I/O 的便宜。

--------------------------------------------------------------------------------
★ 三个必须处理好的工程细节（都是实测踩出来的）
--------------------------------------------------------------------------------

1｜瓦片重叠（overlap）
   不重叠的话，恰好跨越瓦片边界的空地会被切碎成两块，各自面积都不到阈值，
   于是两边都丢掉——最终整幅结果里凭空少一块空地。
   做法：每块向外多读 overlap 像素（默认 128 px ≈ 4.2 m，大于半株距），
   处理完后按"归属区"裁剪，只保留落在本瓦片核心区内的多边形。
   核心区 = 瓦片去掉 overlap 之后的中间部分。

2｜跨瓦片网格对齐（grid alignment）
   株行距网格的**相位必须全局一致**。如果每块各自估计网格、各自定原点，
   相邻瓦片的网格会互相错开半个格，同一块空地在两块里会被判成不同类别。
   做法：先跑一遍"网格勘察"——在若干采样瓦片上估计网格，取中位数得到
   全局网格；然后所有瓦片共用这一个网格。
   （这比"每块各自估计再投票"更稳，因为单块可能树心不足而估计失败。）

3｜断点续跑（resume）
   整幅 229 公顷、约 550 个瓦片，跑一遍要几分钟到几十分钟。中途断电/关窗口
   不该从头再来。
   做法：每个瓦片处理完立即落盘一个 .json（原子写：先写 .tmp 再 rename），
   主流程启动时扫描已完成的瓦片、跳过它们。
   瓦片文件的内容包含"输入影像 mtime + 参数指纹"，只要影像或参数变了，
   旧瓦片自动失效重算——避免"改了参数却拿到旧结果"这种最坑的情况。

--------------------------------------------------------------------------------
用法
--------------------------------------------------------------------------------
    # 完整跑一遍（默认 2048 瓦片、128 重叠、含株行距分类）
    python scripts/process_image.py --input D:/WGR/WGR17.tif

    # 先试跑 8 个瓦片看看效果
    python scripts/process_image.py --input D:/WGR/WGR17.tif --limit 8

    # 只看网格勘察结果，不处理空地
    python scripts/process_image.py --input D:/WGR/WGR17.tif --grid-only

    # 强制重算（忽略已有瓦片缓存）
    python scripts/process_image.py --input D:/WGR/WGR17.tif --force

    # 中断后续跑（直接重跑同一命令即可，会自动跳过已完成的瓦片）
    python scripts/process_image.py --input D:/WGR/WGR17.tif

    # 只合并已有瓦片，不重新处理
    python scripts/process_image.py --input D:/WGR/WGR17.tif --merge-only
================================================================================
"""
from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing as mp
import os
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

# ---------------------------------------------------------------------------
# 缓存目录与 HF 环境（与 detect.py 保持一致）
# ---------------------------------------------------------------------------
_PROJ = Path(__file__).resolve().parent.parent
os.environ.setdefault("HF_HOME", str(_PROJ / ".cache" / "huggingface"))
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
os.environ.setdefault("TORCH_HOME", str(_PROJ / ".cache" / "torch"))

import numpy as np
import rasterio
from scipy import ndimage as ndi
from rasterio.features import shapes as rio_shapes
from rasterio.enums import Resampling
from rasterio.windows import Window, transform as win_transform, bounds as win_bounds
from shapely.geometry import shape, mapping, box as shp_box
from shapely import transform as _shp_transform_new
from pyproj import Transformer

# 引入同目录模块
sys.path.insert(0, str(Path(__file__).resolve().parent))
from detect import (  # noqa: E402
    canopy_structural, complement, separate_gap_units, TARGET_CRS, log,
    work_crs, set_work_crs_from_raster,
    expand_young_canopy_occupancy, strip_young_zone_windrows, DEFAULT_OCC_RATIO,
    OCC_RADIUS_MIN_M, OCC_RADIUS_MAX_M,
    DEFAULT_EXG_THRESHOLD, DEFAULT_USE_SATURATION, DEFAULT_SAT_LEVEL,
    DEFAULT_EXG_PCT, DEFAULT_EXG_LO, DEFAULT_EXG_HI,
)
from grid_prior import (  # noqa: E402
    chm_tree_tops, lattice_from_tops, lattice_phase_origin, PERIODOGRAM_METHOD,
    lattice_direction_fit, check_equilateral, PITCH_SEARCH_FRAC, DIRFIT_WINDOW_M,
    estimate_grid, gap_geometry, classify_gaps, GridModel,
    CLASS_VACANT_SLOT, CLASS_ALLEY_GAP, CLASS_OPEN_PATCH, CLASS_UNCERTAIN,
    CLASS_LABEL_CN, METHOD_PRIOR_FALLBACK, summarize_classes,
    check_density_consistency, DEFAULT_TARGET_DENSITY_PER_HA,
    summarize_unplantable, UNPLANTABLE_CLASSES, CLASS_SEMANTICS,
    CLASS_UNDEVELOPED,
    DEFAULT_PRIOR_PITCH_M, LATTICE_CELL_M,
    summarize_priority, PRIORITY_LABEL_CN, PRIORITY_GROUPS,
)
from landcover import (detect_unplantable, detect_grass,  # noqa: E402
                       LandcoverParams)
from elevation import (ElevationEvidence, ElevationParams, ChmThresholdField,  # noqa: E402
                       fuse_canopy)


def shp_transform(func, geom):
    """用 (x, y) 回调变换几何 —— 兼容 shapely 2.2 的新 API。

    shapely 2.2 弃用了 shapely.ops.transform（回调式 x,y,z），改用
    shapely.transform（交错坐标数组式）。二者语义不同，但对我们这种
    "逐点二维投影"的用法完全等价。这里统一包一层，避免在几十处调用点
    上重复适配，也顺带消掉满屏 DeprecationWarning。

    func 仍是传统签名 func(x, y) -> (x', y')，即 pyproj Transformer.transform。
    """
    @wraps(func)
    def _apply(coords):
        # coords: (N, 2) 或 (N, 3) 的 numpy 数组
        x, y = func(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return _shp_transform_new(geom, _apply, include_z=False)

# ⚠️ 0.3 → 0.4（2026-10-29）：`GridModel.to_dict()` 精度 4 dp → 8 dp。
#    旧文件里的 `planting_grid` 带 0.306 m 的格点偏差（见 to_dict 注释）。
#    这个版本号**必须同时进指纹**（见 fingerprint），否则改完精度后旧瓦片缓存
#    照命中 → 老 grid_cell（旧格号语义）与新 planting_grid 混在一个文件里，
#    而且不报错 —— 正是坑清单第 49 条那个形状（"产物存在 ≠ 产物新鲜"）。
SCHEMA_VERSION = "0.4"
DEFAULT_JOB_NAME = "wgr17-full"

# 瓦片拼接算法的版本（2026-11-04 起：core 裁剪 + 全局缝合，见 stitch_seams）。
#
# ⚠️ 必须进指纹：瓦片缓存里存的是**每块瓦片自己输出的几何**。旧版按质心判归属、
#    几何原样保留（含 4.2 m 外扩带）；新版只保留 core 内那部分、跨缝的打 `_seam` 标记。
#    不换指纹，新代码会把旧缓存的"整块几何"当成"core 内碎块"去缝合 —— 重复计数照旧，
#    而且不报错。
#
# v3（2026-11-04）：反投影后自交的多边形先修复再裁剪、修复出的 MultiPolygon 不再整块丢弃
#    （旧缓存里这些块已经丢了，必须失效重算）。
STITCH_VERSION = "core-clip-union-v3"

# 像素类参数（--min-canopy-blob / --min-gap-blob / --overlap）的**参考分辨率**（2026-11-04）。
#
# 这些阈值是在 WGR17（3.3 cm/px）上标定的，写死成像素数意味着换一张 5 cm 的影像，
# "最小树冠斑块 2000 px"就从 2.2 m² 变成 5.0 m² —— 判据随分辨率漂移且不报错
# （评审文档 10-29 缺陷 G）。现在它们一律按"在 3.3 cm 参考分辨率下的像素数"解释，
# 运行时按实际分辨率换算成本影像的像素数。参考影像上换算前后一致（±1 px）。
REF_PX_M = 0.033


def px_area_at(px_ref: float, px_m: float) -> int:
    """参考分辨率下的"面积像素数" → 本影像的像素数（按面积换算）。"""
    return max(1, int(round(px_ref * (REF_PX_M / px_m) ** 2)))


def px_len_at(px_ref: float, px_m: float) -> int:
    """参考分辨率下的"长度像素数" → 本影像的像素数（按长度换算）。"""
    return max(0, int(round(px_ref * (REF_PX_M / px_m))))


class ExgThresholdField:
    """纯 RGB 回退模式的 ExG 阈值场：定义在**世界坐标**上，与瓦片无关（2026-11-04）。

    为什么需要
    ----------
    结构法的阈值是 ``clip(ExG 的 pct 分位, lo, hi)`` —— 分位自适应各航带曝光（跨航带 ExG 中位
    37~116，差 3 倍，见 detect.canopy_structural）。但分位原来是**在每块瓦片的读取窗口上**统计的：
    同一个像素落在不同瓦片里，阈值就不同。实测没有分割图时，两种瓦片切法的空地对称差高达
    29.8%。另外，窗口里影像外的黑色无数据像素（ExG=0）也被算进了分位，边缘瓦片阈值偏低。

    做法
    ----
    以影像左上角为原点，每 ``node_px``（全分辨率像素，默认 512 ≈ 17 m）设一个节点；节点阈值 =
    节点周围 ``window_px``（默认 2304 ≈ 76 m，与原瓦片读取区相当，保留原标定的"局部"尺度）
    窗口内**有效像素**平滑 ExG 的 pct 分位，再 clip 到 [lo, hi]。每个像素按位置双线性插值。

    统计在 1/``factor`` 降采样（默认 8 → 0.26 m）的金字塔上做：8×8 平均约等于 σ≈2.3 px 的平滑，
    再补一个高斯把尺度对齐到原来全分辨率上的 σ=sigma px，无需另行标定。
    """

    def __init__(self, ds, pct: float, lo: float, hi: float, sigma: float,
                 node_px: int = 512, window_px: int = 2304, factor: int = 8):
        from scipy import ndimage as _ndi

        self.node_px = int(node_px)
        h, w = ds.height // factor, ds.width // factor
        data = ds.read(indexes=[1, 2, 3], out_shape=(3, h, w),
                       resampling=Resampling.average).astype(np.float32)
        valid = ~np.all(data == 0, axis=0)
        exg = 2 * data[1] - data[0] - data[2]
        box_sd = factor / np.sqrt(12.0)
        extra = float(np.sqrt(max(sigma ** 2 - box_sd ** 2, 0.0))) / factor
        if extra > 0:
            exg = _ndi.gaussian_filter(exg, sigma=extra)
        ny = int(np.ceil(ds.height / self.node_px)) + 1
        nx = int(np.ceil(ds.width / self.node_px)) + 1
        half = window_px / 2 / factor
        field = np.full((ny, nx), np.nan, dtype=np.float32)
        for j in range(ny):
            r0, r1 = int(max(0, j * self.node_px / factor - half)), int(min(h, j * self.node_px / factor + half))
            for i in range(nx):
                c0, c1 = int(max(0, i * self.node_px / factor - half)), int(min(w, i * self.node_px / factor + half))
                if r1 <= r0 or c1 <= c0:
                    continue
                v = valid[r0:r1, c0:c1]
                if v.mean() < 0.05:
                    continue
                field[j, i] = np.clip(np.percentile(exg[r0:r1, c0:c1][v], pct), lo, hi)
        # 有效像素太少的节点（影像外缘）用最近的有效节点补
        if np.isnan(field).all():
            field[:] = (lo + hi) / 2
        elif np.isnan(field).any():
            idx = _ndi.distance_transform_edt(np.isnan(field), return_distances=False,
                                              return_indices=True)
            field = field[tuple(idx)]
        self.field = field

    def window(self, win) -> np.ndarray:
        """返回覆盖正射窗口 ``win`` 的逐像素阈值（双线性插值）。"""
        from scipy import ndimage as _ndi

        rows = (np.arange(int(win.height), dtype=np.float32) + win.row_off) / self.node_px
        cols = (np.arange(int(win.width), dtype=np.float32) + win.col_off) / self.node_px
        rr, cc = np.meshgrid(rows, cols, indexing="ij")
        return _ndi.map_coordinates(self.field, [rr, cc], order=1, mode="nearest").astype(np.float32)


def build_exg_field(ds, args, use_elevation_seg: bool):
    """只有"纯 RGB 判据真的会生效"时才建阈值场：有分割图时光学证据由分割替代，阈值不参与结果。"""
    if use_elevation_seg or getattr(args, "exg_threshold", None) is not None:
        return None
    return ExgThresholdField(ds, args.pct, args.exg_lo, args.exg_hi, args.sigma)


# 共享边界简化（coverage_simplify，Visvalingam–Whyatt）的容差 = simplify_m × 本系数。
# 实测三块真实瓦片：VW 0.25 与旧 DP 0.3 m 的顶点数相当（多 15%~80%），面积偏差从
# −4.5% / −0.12% / −0.64% 降到 −1.35% / −0.05% / −0.40%（DP 拉直锯齿时会系统性削掉凹形小空地）。
VW_PER_DP = 0.25 / 0.3


def evidence_file_sig(path: str | Path | None) -> dict | None:
    """R15/R7：证据图或外置金字塔文件的内容签名（size + mtime_ns）；不存在记 None。"""
    if not path:
        return None
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return None
    return {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}


def evidence_fingerprint_fields(chm_path: str | None, segment_path: str | None,
                                enabled: bool = True) -> dict:
    """R15：CLI 与 sidecar 共用的 CHM / 分割图指纹字段，覆盖重建或删除同一路径。"""
    if not enabled:
        return {"chm_sig": None, "segment_sig": None}
    return {
        "chm_sig": evidence_file_sig(chm_path),
        "segment_sig": evidence_file_sig(segment_path),
    }


def overview_sig(ds, in_path: str | Path) -> dict:
    """R7：记录正射影像内部与外部 `.ovr` 金字塔签名，供纯 RGB 阈值场缓存校验。"""
    internal = list(ds.overviews(1)) if getattr(ds, "count", 0) >= 1 else []
    return {
        "internal": internal,
        "ovr_sig": evidence_file_sig(f"{in_path}.ovr"),
    }


def exg_overview_fingerprint_fields(ds, in_path: str | Path, args) -> dict:
    """R7：仅在纯 RGB 阈值场真正生效时把金字塔签名写入指纹；有可用分割图时保持不变。"""
    seg = getattr(args, "segment", None)
    use_elevation_seg = (
        not getattr(args, "no_elevation", False)
        and bool(seg)
        and Path(seg).exists()
    )
    if use_elevation_seg or getattr(args, "exg_threshold", None) is not None:
        return {}
    return {"exg_overview_sig": overview_sig(ds, in_path)}


def grid_fingerprint_summary(grid: GridModel) -> dict:
    """O1：`--grid-from` 钉网格时纳入瓦片指纹的全局网格摘要。"""
    return {
        "plant_pitch_m": round(float(grid.plant_pitch_m), 6),
        "row_pitch_m": round(float(grid.row_pitch_m), 6),
        "skew_offset_m": round(float(grid.skew_offset_m), 6),
        "origin_x_m": round(float(grid.origin_x_m), 4),
        "origin_y_m": round(float(grid.origin_y_m), 4),
        "row_azimuth_deg": round(float(grid.row_azimuth_deg), 6),
        "quality": round(float(grid.quality), 6),
        "method": str(grid.method),
    }


def load_grid_from_file(path: str | Path) -> GridModel:
    """R5：从 `--grid-only` 产出的 grid-survey.json 或结果 GeoJSON 读取 GridModel。"""
    import dataclasses as _dc

    _raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(_raw, dict):
        raise ValueError(f"网格文件 {path} 必须是 JSON 对象，实际为 {type(_raw).__name__}")
    _gd = _raw.get("consensus") or _raw.get("planting_grid") or _raw
    if not isinstance(_gd, dict):
        raise ValueError(f"网格文件 {path} 无法提取有效网格字典")
    _fields = _dc.fields(GridModel)
    _all_names = {f.name for f in _fields}
    _required = {
        f.name for f in _fields
        if f.default is _dc.MISSING and f.default_factory is _dc.MISSING
    }
    _missing = sorted(k for k in _required if k not in _gd)
    if _missing:
        raise ValueError(
            f"网格文件 {path} 缺少必要网格字段：{_missing}"
            "（需要 grid-survey.json 的 consensus 或结果文件的 planting_grid）"
        )
    return GridModel(**{k: v for k, v in _gd.items() if k in _all_names})


# ============================================================================
# 参数指纹：影像或参数一变，旧瓦片缓存自动失效
# ============================================================================
def fingerprint(input_path: str, params: dict) -> str:
    """算出「影像 + 参数」的指纹，用于判断已有瓦片缓存是否还能用。

    ⚠️ 这个机制不能省。踩过的坑：改了 --pct 之后重跑，因为瓦片缓存还在，
       结果输出还是旧参数算出来的，还以为是新参数无效。
       指纹包含影像的（路径、大小、mtime）与全部影响结果的参数。
    """
    p = Path(input_path)
    st = p.stat() if p.exists() else None
    payload = {
        # ⚠️ 序列化格式的版本必须进指纹：`to_dict()` 的精度变了（4 dp → 8 dp），
        #    旧瓦片里存的 `grid_cell` 是按旧格点算的，与新 `planting_grid` 不自洽。
        #    不把版本算进指纹，改完精度后旧缓存会照命中，新旧格号混用一个文件且不报错。
        "schema_version": SCHEMA_VERSION,
        "stitch_version": STITCH_VERSION,
        "image": {
            "name": p.name,
            "size": st.st_size if st else 0,
            "mtime": int(st.st_mtime) if st else 0,
        },
        "params": {k: v for k, v in sorted(params.items())},
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _inputs_snapshot(args) -> dict:
    """记录本次结果依赖的输入文件指纹（mtime + size）。

    用于事后判断「结果是否已经过期」—— 见结果 JSON 里 `inputs_snapshot` 的注释。
    文件不存在时记 null，不抛错（某些判据本来就是可选的）。
    """
    out: dict = {}
    for key, path in (
        ("image", args.input),
        ("chm", getattr(args, "chm", None)),
        ("segment", getattr(args, "segment", None)),
        ("forest_mask", getattr(args, "forest_mask", None)),
    ):
        if not path:
            out[key] = None
            continue
        p = Path(path)
        try:
            st = p.stat()
            out[key] = {"path": str(p), "mtime": int(st.st_mtime),
                        "size": int(st.st_size)}
        except OSError:
            out[key] = None
    return out


# ============================================================================
# 瓦片规划
# ============================================================================
@dataclass
class Tile:
    """一个处理瓦片。

    术语
    ----
    core   ：瓦片的核心区（本瓦片负责输出的范围）
    buffer ：向外扩张 overlap 之后的读取区（用于避免边界切断空地）
    """
    tile_id: str
    row_core: int
    col_core: int
    h_core: int
    w_core: int
    overlap: int

    @property
    def row_buf(self) -> int:
        return max(0, self.row_core - self.overlap)

    @property
    def col_buf(self) -> int:
        return max(0, self.col_core - self.overlap)

    def core_window(self) -> Window:
        return Window(self.col_core, self.row_core, self.w_core, self.h_core)

    def buf_window(self, ds) -> Window:
        """带外扩的读取窗口（自动夹到影像范围内）。"""
        r0 = max(0, self.row_core - self.overlap)
        c0 = max(0, self.col_core - self.overlap)
        r1 = min(ds.height, self.row_core + self.h_core + self.overlap)
        c1 = min(ds.width, self.col_core + self.w_core + self.overlap)
        return Window(c0, r0, c1 - c0, r1 - r0)


def plan_tiles(width: int, height: int, tile_size: int, overlap: int,
               max_tiles: int | None = None) -> list[Tile]:
    """把整幅影像规划成若干瓦片。行优先顺序，便于进度显示与断点续跑。"""
    tiles: list[Tile] = []
    rows = list(range(0, height, tile_size))
    cols = list(range(0, width, tile_size))
    for r in rows:
        for c in cols:
            h = min(tile_size, height - r)
            w = min(tile_size, width - c)
            tid = f"r{r:06d}_c{c:06d}"
            tiles.append(Tile(tid, r, c, h, w, overlap))
    return tiles


def order_tiles_by_validity(ds, tiles: list[Tile], thresh: float = 0.02,
                            cache_path: Path | None = None
                            ) -> tuple[list[Tile], list[Tile]]:
    """把瓦片分成 (有数据的, 空白的) 两组，各自保持原有行优先顺序。

    为什么需要这一步
    ----------------
    园区是不规则多边形（本幅影像仅占外接矩形的 57%），行优先遍历时开头会连续
    撞上大片 NoData。这带来两个问题：
      1. --limit N 试跑时前 N 块全是空区，什么也测不到；
      2. 每块都要真读一次 2048² 才能发现它是空的，浪费 IO。

    解决：先用金字塔（overview）做一次极廉价的整体可读性判断，把明显的空白瓦片
    排到后面。有效性用低分辨率概览判定即可 —— 这是排序启发式，不是精确过滤，
    真正的阈值判断仍在 process_tile 里做（故不会有"误判丢失数据"的风险）。
    """
    if not tiles:
        return [], []

    # 缓存（2026-10-13 新增）：有效性排序只取决于「影像 + 瓦片网格」，与算法参数
    # 无关，可安全复用。命中缓存能省掉一次全图降采样读取 —— 实测这一步要
    # 55~117 秒，是整幅流程里最大的单点固定开销。
    key = None
    if cache_path is not None:
        key = (f"{Path(ds.name).name}|{ds.width}x{ds.height}|{ds.count}"
               f"|{len(tiles)}|{thresh}")
        try:
            obj = json.loads(Path(cache_path).read_text(encoding="utf-8"))
            if obj.get("key") == key:
                ids = set(obj.get("good", []))
                good = [t for t in tiles if t.tile_id in ids]
                blank = [t for t in tiles if t.tile_id not in ids]
                if len(good) + len(blank) == len(tiles):
                    log(f"瓦片有效性排序命中缓存（{len(good)} 有效 / "
                        f"{len(blank)} 空白），跳过全图概览读取")
                    return good, blank
        except (OSError, json.JSONDecodeError, AttributeError, TypeError):
            pass

    H, W = 128, 136          # 概览分辨率（与瓦片网格对齐，约 8×9 格/瓦片）
    try:
        ov = ds.read([1, 2, 3], out_shape=(3, H, W),
                     resampling=Resampling.nearest)
        valid_ov = ~np.all(ov == 0, axis=0)
    except Exception:  # noqa: BLE001
        return list(tiles), []

    scored: list[tuple[float, int, Tile]] = []
    for i, t in enumerate(tiles):
        # 该瓦片 core 区在概览图上的行列范围
        r0 = int(t.row_core / ds.height * H)
        r1 = max(r0 + 1, int((t.row_core + t.h_core) / ds.height * H))
        c0 = int(t.col_core / ds.width * W)
        c1 = max(c0 + 1, int((t.col_core + t.w_core) / ds.width * W))
        frac = float(valid_ov[r0:r1, c0:c1].mean()) if r1 > r0 and c1 > c0 else 0.0
        scored.append((frac, i, t))

    good = [t for frac, _, t in scored if frac >= thresh]
    blank = [t for frac, _, t in scored if frac < thresh]
    # 组内按原始行优先序号排序，保证可复现
    good.sort(key=lambda t: (t.row_core, t.col_core))
    blank.sort(key=lambda t: (t.row_core, t.col_core))

    # 写缓存，供下次启动直接复用（失效条件见上方 key 的构成）
    if cache_path is not None and key is not None:
        try:
            cp = Path(cache_path)
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(
                {"key": key, "good": [t.tile_id for t in good],
                 "blank": [t.tile_id for t in blank]},
                ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return good, blank


# ============================================================================
# 网格勘察：用采样瓦片定一个全局网格
# ============================================================================
def survey_grid(ds, tiles: list[Tile], px_m: float, sample_n: int = 7,
                prior_pitch_m: float = DEFAULT_PRIOR_PITCH_M,
                pct: float = DEFAULT_EXG_PCT, sigma: float = 5.0,
                exg_threshold: float | None = DEFAULT_EXG_THRESHOLD,
                use_saturation: bool = DEFAULT_USE_SATURATION,
                exg_lo: float = DEFAULT_EXG_LO,
                exg_hi: float = DEFAULT_EXG_HI,
                min_canopy_blob: int = 2000,
                n_valid_hint: int | None = None,
                target_density_per_ha: float | None = None,
                verbose: bool = True) -> tuple[GridModel, dict]:
    """在若干均匀分布的采样瓦片上估计网格，取中位数得全局网格。

    ⚠️ 为什么不用"每块各自估计"
       单块可能树心不足（空地多）、或估计失败。而且三角形点阵的三个方向
       在几何上等价，不同块可能各选一个，导致相位不兼容。
       全局网格保证所有瓦片共用一套格点，这是跨瓦片结果一致的前提。

    返回 (全局网格, 勘察报告)
    """
    if not tiles:
        raise ValueError("没有瓦片可勘察")

    # --- 采样候选顺序 ---
    # 坑：园区是不规则多边形，影像外接矩形里有大片 NoData。若只按"均匀取 7 个"
    # 恰好全落在 NoData 上（例如 --limit 8 时前 8 块全在左上角空区），勘察就废了。
    # 所以：先按均匀取样给出首选位置，再在其邻域内交替补位，直到采够 sample_n 个。
    n_tiles = len(tiles)
    n_want = min(sample_n, n_tiles)
    # 只在「已知有数据」的那一段里铺采样点。tiles 已经按有效性排序过，
    # 前 n_valid_hint 个是有效瓦片；不限制的话采样点会均匀落进空白尾部。
    n_span = min(n_tiles, n_valid_hint) if n_valid_hint else n_tiles

    base = [int(round(i * (n_span - 1) / max(1, n_want - 1))) for i in range(n_want)] \
        if n_want > 1 else [0]
    # 邻域补位：在每个首选位置附近 ±1、±2… 瓦片处生成备选（去重，保序）
    cand: list[int] = []
    seen: set[int] = set()

    def push(idx: int) -> None:
        idx = max(0, min(n_tiles - 1, idx))
        if idx not in seen:
            seen.add(idx)
            cand.append(idx)

    for radius in range(0, max(2, n_tiles)):
        for b in base:
            for d in (0,) if radius == 0 else (-radius, radius):
                push(b + d)
        if len(cand) >= min(n_tiles, n_want * 8):
            break
    for i in range(n_tiles):      # 兜底：实在不够就顺序扫
        push(i)

    if verbose:
        log(f"网格勘察：在瓦片上估计株行距（目标 {n_want} 个有效样本）…")

    results: list[tuple[GridModel, float, float]] = []   # (网格, 拟合误差代理, px_m)
    reports: list[dict] = []
    n_tried = 0
    max_tried = min(n_tiles, max(n_want * 12, 40))   # 最多试探这么多块，避免全图扫描

    for i in cand:
        if len(results) >= n_want or n_tried >= max_tried:
            break
        n_tried += 1
        k = n_tried
        t = tiles[i]
        try:
            with rasterio.open(ds.name) as d2:
                win = t.buf_window(d2)
                data = d2.read(window=win, out_dtype="uint8")
        except Exception as e:  # noqa: BLE001
            if verbose:
                log(f"  [{k}] {t.tile_id} 读取失败：{type(e).__name__}")
            continue

        rgb = np.transpose(data[:3], (1, 2, 0))
        valid = ~np.all(data[:3] == 0, axis=0)
        if valid.mean() < 0.25:
            if verbose:
                log(f"  [{k}] {t.tile_id} 有效数据仅 {valid.mean()*100:.0f}%，跳过")
            continue

        canopy = canopy_structural(rgb, sigma=sigma, pct=pct, quiet=True,
                                   min_blob_px=px_area_at(min_canopy_blob, px_m),
                                   px_m=px_m,
                                   exg_threshold=exg_threshold,
                                   use_saturation=use_saturation,
                                   exg_lo=exg_lo, exg_hi=exg_hi) & valid
        if canopy.mean() < 0.15:
            if verbose:
                log(f"  [{k}] {t.tile_id} 冠层仅 {canopy.mean()*100:.0f}%，跳过")
            continue

        aff = win_transform(win, ds.transform)
        g = estimate_grid(canopy, aff, px_m, rgb=rgb, valid=valid,
                          prior_pitch_m=prior_pitch_m)

        # 该采样块的局部拟合误差（诊断字典里有）
        err = float(getattr(g, "diagnostics", {}).get("basis", {})
                    .get("fit_error_m", float("nan")))

        if verbose:
            log(f"  [{k}] {t.tile_id}  冠层 {canopy.mean()*100:4.0f}%  "
                f"株距 {g.plant_pitch_m:6.2f} m  行距 {g.row_pitch_m:6.2f} m  "
                f"错行角 {g.skew_angle_deg:5.1f}°  方位 {g.row_azimuth_deg:5.1f}°  "
                f"质量 {g.quality:.3f}")

        if g.quality >= 0.15:
            results.append((g, err, px_m))
        reports.append({
            "tile_id": t.tile_id,
            "plant_pitch_m": round(g.plant_pitch_m, 3),
            "row_pitch_m": round(g.row_pitch_m, 3),
            "skew_angle_deg": round(g.skew_angle_deg, 2),
            "row_azimuth_deg": round(g.row_azimuth_deg, 2),
            "quality": round(g.quality, 3),
            "density_per_ha": round(g.density_per_ha, 1),
            "method": g.method,
            "node_count": g.node_count,
            "nn_cv": round(g.nn_cv, 4) if np.isfinite(g.nn_cv) else None,
            "canopy_cover_pct": round(float(canopy.mean() * 100), 2),
        })

    if not results:
        # 全部采样失败 → 回落先验，全局网格不可信
        if verbose:
            log("网格勘察：所有采样瓦片均估计失败，回落实测先验值（全部空地标 uncertain）")
        t0 = tiles[0]
        with rasterio.open(ds.name) as d2:
            win = t0.core_window()
            aff = win_transform(win, d2.transform)
        # 借 estimate_grid 的回落路径构造一个 quality=0 的网格
        dummy = np.zeros((64, 64), dtype=bool)
        g = estimate_grid(dummy, aff, px_m, rgb=None, valid=None,
                          prior_pitch_m=prior_pitch_m, allow_fallback=True)
        return g, {"samples": reports, "used": 0, "fallback": True}

    # --- 取中位数（中位数比均值抗离群：某一块估到 10.45 m 不该拉动全局）---
    def med(vals: list[float]) -> float:
        return float(np.median([v for v in vals if np.isfinite(v)]))

    plants = med([g.plant_pitch_m for g, _, _ in results])
    rows = med([g.row_pitch_m for g, _, _ in results])
    azimuths = [g.row_azimuth_deg for g, _, _ in results]

    # 错行偏移：三角形 → plant/2；正方形 → 0。用采样块的多数决定
    tri_votes = sum(1 for g, _, _ in results if g.is_triangular)
    is_tri = tri_votes * 2 >= len(results)
    skew_off = plants / 2.0 if is_tri else 0.0

    # --- 方位角合成（2026-10-17 修正：60° 角度别名 bug）---------------------
    # 等边三角形种植（8.45 m 株距 / 60° 错行）的格点具有 **60° 旋转对称**，
    # 因此 0.7° / 59° / 61° / 179° 描述的是**同一个格子**，而 90° 是它的对偶轴。
    # 旧代码按"模 180°（2θ）"折叠求圆均值 —— 实测 7 个采样块
    # [3, 61, 1, 61, 90, 179, 179] 被合成成 **21.2°**，而用 tree_info 树心
    # 在 300 m 窗口局部细扫定出的真值是 **59.0°（≡ −1.0°）**，**偏了 20°**，
    # 直接导致 vacant_slot / alley_gap / uncertain 的归属在两次全量之间抖动
    # （实测林间空隙 +19 块 / +9.5%，而要素数与总面积逐位一致）。
    # 修法：三角形按 **6θ（模 60°）** 折叠求圆均值；非三角形只有 180° 对称，仍用 2θ。
    # ⚠️ 禁止"先 angle % 60 再取算术中位数"：真值恰好卡在 0/60 边界时
    #    （−1° → 59°，+1° → 1°）中位数会算出 30° 这种离谱值 —— 必须用圆统计量。
    def _circ_mean(degs: list[float], fold_n: float) -> float:
        th = np.radians(np.asarray(degs, dtype=float) * fold_n)
        c, s = float(np.cos(th).mean()), float(np.sin(th).mean())
        if abs(c) < 1e-12 and abs(s) < 1e-12:
            return 0.0
        return float(np.degrees(np.arctan2(s, c)) / fold_n)

    fold = 6.0 if is_tri else 2.0
    azimuth = _circ_mean(azimuths, fold) % (60.0 if is_tri else 180.0)

    # 剔除对偶轴离群块（90° ≡ 30° mod 60°，偏离主方向 30°）后重新合成。
    # 实测本机 7 个采样块里有 1 块是 90°：剔除后 0.67°、不剔除 0.80°——
    # 两者都远好于旧值 21.2°，剔除更稳。
    az_kept = list(azimuths)
    az_before = azimuth          # 剔除前的合成值（要记进 notes，见下面的说明）
    if is_tri and len(azimuths) >= 4:
        dev = np.abs(((np.asarray(azimuths, dtype=float) - azimuth + 30.0)
                      % 60.0) - 30.0)
        keep = dev <= 15.0
        if int(keep.sum()) >= max(3, int(round(len(azimuths) * 0.5))) \
                and not bool(keep.all()):
            az_kept = [float(v) for v in np.asarray(azimuths, dtype=float)[keep]]
            azimuth = _circ_mean(az_kept, 6.0) % 60.0
            log(f"  方位角合成：按 6θ（模 60°）圆统计；剔除 "
                f"{len(azimuths) - len(az_kept)} 个对偶轴离群块"
                f"（偏离主方向 >15°）→ 用 {len(az_kept)}/{len(azimuths)} 块"
                f"合成 {azimuth:.2f}°（剔除前 {az_before:.2f}°）")


    # --- 全局原点：把各采样块的绝对原点投到全局网格上，取相位中位数 ---
    # 做法：把每块的 origin 当"一个格点候选"，取其相对全局网格的相位，
    # 再对所有候选求圆均值 —— 这与单块内的相位对齐是同一套逻辑。
    a = np.radians(azimuth)
    ux, uy = np.cos(a), np.sin(a)
    vx, vy = -np.sin(a), np.cos(a)

    ph_xs, ph_ys = [], []
    for g, _, _ in results:
        dx = g.origin_x_m - results[0][0].origin_x_m
        dy = g.origin_y_m - results[0][0].origin_y_m
        gy = (dx * vx + dy * vy) / max(rows, 1e-6)
        gx = (dx * ux + dy * uy - gy * skew_off) / max(plants, 1e-6)
        ph_xs.append(gx - np.round(gx))
        ph_ys.append(gy - np.round(gy))

    def circ(fracs: list[float]) -> float:
        th = 2.0 * np.pi * np.array(fracs)
        c, s = float(np.cos(th).mean()), float(np.sin(th).mean())
        if abs(c) < 1e-12 and abs(s) < 1e-12:
            return 0.0
        v = float(np.arctan2(s, c) / (2.0 * np.pi))
        return float(v - np.round(v))

    ph_x, ph_y = circ(ph_xs), circ(ph_ys)

    ref = results[0][0]
    origin_x = (ref.origin_x_m + ph_x * plants * ux + ph_y * rows * vx)
    origin_y = (ref.origin_y_m + ph_x * plants * uy + ph_y * rows * vy)

    quality = med([g.quality for g, _, _ in results])
    global_grid = GridModel(
        plant_pitch_m=plants,
        row_pitch_m=rows,
        skew_offset_m=skew_off,
        origin_x_m=float(origin_x),
        origin_y_m=float(origin_y),
        row_azimuth_deg=azimuth,
        quality=quality,
        method="global_consensus",
        density_per_ha=float(1e4 / max(plants * rows, 1e-6)),
        node_count=int(med([float(g.node_count) for g, _, _ in results])),
        nn_cv=med([g.nn_cv for g, _, _ in results]),
        regularity=med([g.regularity for g, _, _ in results]),
        angle_conc=med([g.angle_conc for g, _, _ in results]),
        notes=f"由 {len(results)}/{n_want} 个采样瓦片合成"
              + ("（三角形/错行种植，方位角按 6θ 模 60° 圆统计"
                 # ⚠️ 剔除前后两个值都要记（2026-10-29）：
                 #    只记"剔除 N 个"的话，事后无法判断文件里的方位角是哪个阶段的值。
                 #    实测同一采样集 剔除前 1.00° / 剔除后 0.83°；
                 #    而 10-16 结果文件记的是 0.6664°（既不是前者也不是后者）→ 追不回去。
                 + (f"，剔除 {len(azimuths) - len(az_kept)} 个对偶轴离群块"
                    f"（{az_before:.4f}° → {azimuth:.4f}°）"
                    if len(az_kept) < len(azimuths) else "")
                 + "）"
                 if is_tri else "（正方形/对齐种植，方位角按 2θ 模 180° 圆统计）"),
    )

    # 与用户给定的设计密度交叉校验（独立于影像的强先验）
    dens_ok, dens_ratio, dens_msg = check_density_consistency(
        global_grid, target_density_per_ha)

    if verbose:
        log(f"全局网格：株距 {plants:.2f} m  行距 {rows:.2f} m  "
            f"错行角 {global_grid.skew_angle_deg:.1f}°  方位 {azimuth:.1f}°  "
            f"密度 {global_grid.density_per_ha:.0f} 株/ha  质量 {quality:.3f}")
        log(f"  （探测 {n_tried} 块，成功采样 {len(results)}/{n_want}"
            f"{'，已回落先验' if quality < 0.15 else ''}）")
        log(f"  密度校验：{dens_msg}")

    return global_grid, {
        "density_check": {
            "target_density_per_ha": target_density_per_ha,
            "estimated_density_per_ha": round(global_grid.density_per_ha, 1),
            "ratio": round(dens_ratio, 4),
            "ok": bool(dens_ok),
            "message": dens_msg,
        },
        "samples": reports,
        "used": len(results),
        "requested": n_want,
        "probed": n_tried,
        "consensus": global_grid.to_dict(),
        "fallback": False,
    }


# ============================================================================
# 单瓦片处理
# ============================================================================
# 判定"贴着 core 边"的容差（源坐标系单位；经纬度下 1e-8° ≈ 1.1 mm）
_SEAM_EPS = 1e-8

def _clean_simplified(g, original, simplify_m: float):
    """清洗 coverage_simplify 的单个结果：丢掉被压扁的洞；外环退化或出任何异常时，
    这一个多边形退回旧的单独 Douglas-Peucker 简化（宁可局部退回旧行为，也不能丢整块瓦片）。

    ⚠️ 为什么必须有（2026-11-04 全幅实测）：Visvalingam–Whyatt 偶尔把很小的洞压成只剩
       3 个坐标的退化环，下游重建多边形时 GEOS 抛 "Invalid number of points in LinearRing" ——
       整块瓦片处理失败、结果直接缺一块（1536 配置下丢了约 3,300 m² 连片空地）。
    """
    import shapely as _shp
    from shapely.geometry import Polygon as _Poly

    try:
        if g is None or g.is_empty or g.geom_type != "Polygon":
            raise ValueError("非多边形")
        ext = list(g.exterior.coords)
        if len(ext) < 4:
            raise ValueError("外环退化")
        holes = [list(r.coords) for r in g.interiors if len(r.coords) >= 4]
        out = _Poly(ext, holes)
        if not out.is_valid:
            out = _shp.make_valid(out)
            if out.geom_type != "Polygon" or out.is_empty:
                raise ValueError("清洗后不是单个多边形")
        return out
    except Exception:  # noqa: BLE001
        return original.simplify(simplify_m, preserve_topology=True)


def _coverage_simplify_safe(raw_polys: list[tuple[int, object]], simplify_m: float
                            ) -> list[tuple[int, object]]:
    """共享边界一起简化；整次调用失败时退回逐个 DP 简化（旧行为）。"""
    import shapely as _shp

    geoms = [g for _, g in raw_polys]
    try:
        simp = _shp.coverage_simplify(np.array(geoms, dtype=object),
                                      tolerance=simplify_m * VW_PER_DP)
    except Exception:  # noqa: BLE001
        return [(v, g.simplify(simplify_m, preserve_topology=True)) for v, g in raw_polys]
    return [(v, _clean_simplified(s, g, simplify_m)) for (v, g), s in zip(raw_polys, simp)]


# 唯一标签栅格的编码（空地 / 三类不可种植地物；三类掩膜互斥，空地已按像素扣除）
_LAB_GAP = 1
_LAB_CODES = {"water": 2, "road": 3, "office": 4}
_LAB_CLASS = {v: k for k, v in _LAB_CODES.items()}


def _own_core(g_utm, core_box, fwd, bwd) -> list[tuple]:
    """唯一所有权：只保留落在本瓦片 core 内的几何（2026-11-04）。

    返回 ``[(源坐标系几何, UTM 几何, 是否跨缝碎块)]``。

    - 完整落在 core 内、且不贴 core 边 → 原样返回（与旧行为逐位一致，ID 与分类都不变）；
    - 越过或贴着 core 边 → 裁到 core 内，标记为碎块，交给 ``stitch_seams`` 全局缝合。
      "贴边也算碎块"是故意的：两块瓦片对缝两侧的判断不一致时（纯 RGB 回退路径的
      阈值按瓦片分位统计），可能一边恰好止于缝、另一边从缝开始 —— 不当碎块就会留下
      两块贴在一起却没合并的多边形。

    ⚠️ 必须在**源坐标系**里裁剪：core 框在源坐标系里是轴对齐矩形，``clip_by_rect`` 产出的
       缝上顶点坐标**恰好等于**框的边界值，相邻瓦片两侧完全相等，缝合时能精确合上。
       在 UTM 里裁的话框是斜的，两侧交点各自计算、差几个 ulp，union 会留 1 mm 的缝。
    """
    import shapely

    g_src = shp_transform(bwd, g_utm)
    if g_src.is_valid and g_src.within(core_box) and g_src.distance(core_box.exterior) > _SEAM_EPS:
        return [(g_src, g_utm, False)]
    # ⚠️ 反投影可能让 UTM 里有效的多边形自交（两个近乎相切的顶点在经纬度里交叉）。
    #    **必须先修复再裁剪**：clip_by_rect 对无效输入的结果没有定义 —— 实测一个 738 m² 的
    #    自交多边形被裁出 8,116 m²。修复后可能是多块，统一走碎块路径，由 stitch_seams 合并、
    #    重新分类（输出仍保证每个要素是单个 Polygon）。
    if not g_src.is_valid:
        g_src = shapely.MultiPolygon(_polygon_parts(shapely.make_valid(g_src)))
        if g_src.is_empty:
            return []
    xmin, ymin, xmax, ymax = core_box.bounds
    # ⚠️ GEOS 的矩形裁剪对个别几何（简化后自相接触的环等）会在内部生成退化环并抛
    #    "Invalid number of points in LinearRing" —— 不兜住的话整块瓦片处理失败、结果缺一块
    #    （2026-11-04 全幅 1536 配置实测踩到）。先修复再裁，仍失败退回通用求交。
    try:
        clipped = shapely.clip_by_rect(g_src, xmin, ymin, xmax, ymax)
    except Exception:  # noqa: BLE001
        try:
            clipped = shapely.clip_by_rect(shapely.make_valid(g_src), xmin, ymin, xmax, ymax)
        except Exception:  # noqa: BLE001
            clipped = shapely.make_valid(g_src).intersection(core_box)
    out: list[tuple] = []
    for part in _polygon_parts(clipped):
        piece = shp_transform(fwd, part)
        if piece.area <= 0:
            continue
        out.append((part, piece, True))
    return out


def _polygon_parts(g) -> list:
    """把任意几何拆成**有效的**单多边形列表；无效的先 make_valid 再拆，一块面积都不丢。

    ⚠️ 为什么不能"修复后不是 Polygon 就跳过"（2026-11-04 全幅实测）：
       UTM 里有效的多边形，反投影回经纬度后两个近乎相切的顶点可能交叉（Self-intersection）。
       旧代码 ``part.buffer(0)`` 把它正确修成了 **两块的 MultiPolygon**（面积 1,838 m² 一分不少），
       紧接着却因为 ``geom_type != "Polygon"`` 整块丢掉 —— 两种瓦片配置下丢的块不同，
       是 2048 / 1536 两次结果总面积差 0.83% 的主因（最大两块 1,841 m²、576 m²）。
    """
    import shapely

    out = []
    for part in getattr(g, "geoms", [g]):
        if part.is_empty:
            continue
        if part.geom_type in ("MultiPolygon", "GeometryCollection"):
            out.extend(_polygon_parts(part))
            continue
        if part.geom_type != "Polygon":
            continue                       # 裁剪留下的线 / 点：零面积，不是空地
        if part.is_valid:
            out.append(part)
        else:
            out.extend(p for p in _polygon_parts(shapely.make_valid(part)) if p.is_valid)
    return out


# R17（执行单 15.9 ③，2026-12-02）：点接触"多瓣"的焊接半径。1 mm 只在接触点放一个小圆，
# 每处面积变化约 3×10⁻⁶ m²（远小于执行单要求的 0.01 m²/块）；不对整块外扩 ——
# 整块外扩 1 mm 时周长 300 m 的空地会多出约 0.15 m²。
WELD_RADIUS_M = 0.001


def _weld_point_contacts(parts: list, eps: float, blockers: list | None = None) -> tuple[list, int]:
    """把只在**点上**相接的多边形（"瓣"）焊成一块单个 Polygon。

    为什么需要（R17）：反投影后自交的多边形被修复成几瓣，瓣与瓣只在一个点上相接；
    ``unary_union`` 不会把点接触的部分并成一块，于是每瓣**单独**过面积门槛、单独分类：
    小瓣被丢、一块空地变两块要素、两瓣各 < 30 m² 而合计 ≥ 30 m² 时整块消失，且结果随瓦片切法而变。

    做法：按"相交"把瓣分组（``unary_union`` 之后仍相交的只可能是点 / 线接触），每组在接触点各放一个
    半径 ``eps`` 的小圆再求并，得到单个 Polygon。``blockers``（不可种植地物）压在接触点上时扣掉；
    扣掉后又断开，说明两瓣本来就被道路 / 水体隔开 —— 保持原样不焊。

    返回 ``(新的多边形列表, 焊接成功的组数)``；没有接触的多边形原样返回，顺序不保证与输入一致。
    """
    import shapely
    from shapely.geometry import Point
    from shapely.strtree import STRtree

    n = len(parts)
    if n < 2:
        return list(parts), 0
    tree = STRtree(parts)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    contacts: dict[tuple[int, int], object] = {}
    for i, p in enumerate(parts):
        for j in tree.query(p, predicate="intersects"):
            j = int(j)
            if j <= i:
                continue
            inter = p.intersection(parts[j])
            if inter.is_empty:
                continue
            contacts[(i, j)] = inter
            parent[find(i)] = find(j)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)

    blocker_tree = STRtree(blockers) if blockers else None
    out: list = []
    welded = 0
    for idxs in groups.values():
        if len(idxs) == 1:
            out.append(parts[idxs[0]])
            continue
        members = set(idxs)
        pts: list = []
        for (i, j), inter in contacts.items():
            if i in members:
                for g in getattr(inter, "geoms", [inter]):
                    pts.append(g if g.geom_type == "Point" else g.representative_point())
        disks = [Point(pt.x, pt.y).buffer(eps, quad_segs=4) for pt in pts]
        joined = shapely.unary_union([parts[k] for k in idxs] + disks)
        if blocker_tree is not None:
            near = [blockers[int(b)] for d in disks for b in blocker_tree.query(d, predicate="intersects")]
            if near:
                joined = joined.difference(shapely.unary_union(near))
        polys = _polygon_parts(joined)
        if len(polys) == 1:
            out.append(polys[0])
            welded += 1
        else:
            out.extend(parts[k] for k in idxs)   # 焊不上（被不可种植地物隔开）→ 保持原样
    return out, welded


# R12：用了局部原点的相位值。这些空地的格号不是文件声明的"全局整数格号"。
# R13 新增的 "cells" 每单元一个原点，口径与 "local" 一样，故一并处理。
LOCAL_PHASE_VALUES = ("local", "cells")


def grid_cell_for_phase(lab: dict, lattice_phase: str | None) -> list | None:
    """R12：局部相位空地的 ``grid_cell`` 写 ``null``。

    ``planting_grid.grid_frame`` 声明 ``local-origin+absolute-index``（格点 =
    全局原点 + 绝对整数格号）。但 ``relabel_with_local_lattice`` 会把原点换成
    每块空地自己的局部格点，R13 的 ``cells`` 相位更换成每个 80 m 单元的原点；
    此后 ``classify_gaps`` 算出的 ``[ix, iy]`` 是**相对那个原点**的，写进文件
    就成了伪绝对格号（本园实测 994 块 ``local`` 全是 ``[0, 0]``）。

    仓库内没有消费者（导出不含 ``grid_cell``），置 null 最诚实：局部相位空地
    的格点直接看 ``lattice_origin_utm`` / ``lattice_cells[].origin_utm``。
    """
    if lattice_phase in LOCAL_PHASE_VALUES:
        return None
    return lab.get("grid", {}).get("cell")


def _gap_feature(gid: str, p_utm, area: float, lab: dict, g_src,
                 seam: bool = False, lattice_phase: str | None = None) -> dict:
    """空地要素（瓦片阶段与缝合阶段共用同一套属性，避免两边字段漂移）。"""
    c_utm = p_utm.centroid
    props = {
        "gap_id": gid,
        "class": lab.get("class", CLASS_UNCERTAIN),
        "class_label": lab.get("class_label", CLASS_LABEL_CN[CLASS_UNCERTAIN]),
        "class_confidence": lab.get("class_confidence", 0.0),
        "class_method": lab.get("class_method", "planting_grid_prior"),
        "class_reason": lab.get("class_reason", ""),
        "class_semantics": lab.get("class_semantics", ""),
        "area_sqm": round(area, 2),
        "centroid_utm": [round(c_utm.x, 2), round(c_utm.y, 2)],
        "grid_cell": grid_cell_for_phase(lab, lattice_phase),
        "node_distance_m": lab.get("grid", {}).get("node_distance_m"),
        "coverage_ratio": lab.get("grid", {}).get("coverage_ratio"),
        "elongation": lab.get("shape", {}).get("elongation"),
        "slot_score": lab.get("evidence", {}).get("slot_score"),
        "patch_score": lab.get("evidence", {}).get("patch_score"),
        "alley_score": lab.get("evidence", {}).get("alley_score"),
        "confidence": None,
    }
    if seam:
        props["_seam"] = True
    return {"type": "Feature", "properties": props, "geometry": mapping(g_src)}


def _unplantable_feature(gid: str, p_utm, area: float, cls: str, g_src,
                         seam: bool = False) -> dict:
    """不可种植要素（道路 / 水体 / 办公区）。"""
    c_utm = p_utm.centroid
    props = {
        "gap_id": gid,
        "class": cls,
        "class_label": CLASS_LABEL_CN[cls],
        "class_confidence": None,
        "class_method": "landcover_mask",
        "class_reason": (f"该区域命中{CLASS_LABEL_CN[cls]}掩膜 → "
                         f"不可种植，已从需补种面积中按像素扣除"),
        "class_semantics": CLASS_SEMANTICS[cls],
        "area_sqm": round(area, 2),
        "centroid_utm": [round(c_utm.x, 2), round(c_utm.y, 2)],
        "grid_cell": None,
        "node_distance_m": None,
        "coverage_ratio": None,
        "elongation": None,
        "slot_score": None,
        "patch_score": None,
        "alley_score": None,
        "confidence": None,
    }
    if seam:
        props["_seam"] = True
    return {"type": "Feature", "properties": props, "geometry": mapping(g_src)}


def process_tile(ds, tile: Tile, px_m: float, grid: GridModel,
                 args, out_dir: Path, elevation=None,
                 elev_params=None, roi_geom=None) -> dict:
    """处理一个瓦片，返回该瓦片的结果字典（也写盘）。

    流程与 detect.py 一致，差别在于：
      - 读取时向外扩 overlap，输出时按 core 区裁剪（避免边界切断空地）
      - 分类用全局网格（保证跨瓦片一致）
      - 结果立即落盘（支持断点续跑）
    """
    win_buf = tile.buf_window(ds)
    data = ds.read(window=win_buf, out_dtype="uint8")
    rgb = np.transpose(data[:3], (1, 2, 0))
    valid = ~np.all(data[:3] == 0, axis=0) if data.shape[0] >= 3 else np.ones(
        data.shape[1:], dtype=bool)
    # ROI 圈选裁剪：圈外像素直接置为无效（与 --forest-mask 同构，方向相反）。
    # 用 all_touched=True 栅格化，让压在边界上的瓦片多保留一点像素，
    # 避免 ROI 边界把空地切出锯齿（1.6 m 开运算 + 0.3 m 简化会再平滑一次）。
    if roi_geom is not None:
        valid &= _roi_mask_for(roi_geom, win_buf, ds, valid.shape)

    # 有效数据太少直接跳过（影像外接矩形里有大片 NoData）
    if valid.mean() < args.min_valid_ratio:
        return {
            "tile_id": tile.tile_id,
            "status": "skipped",
            "reason": f"有效数据仅 {valid.mean()*100:.1f}% < {args.min_valid_ratio*100:.0f}%",
            "core": {"row": tile.row_core, "col": tile.col_core,
                     "height": tile.h_core, "width": tile.w_core},
            "gaps": [],
            "stats": {},
        }

    # --- 树冠掩膜 + 海拔证据融合（2026-10-15；2026-11-28 跳过冗余 RGB 计算）---
    # 为什么需要海拔融合：草地与油棕在**纯 RGB** 上被实测证明不可分（见 elevation.py）。
    # 性能优化：当 DJI 语义分割（segment.tif）可用且启用时，fuse_canopy 会直接用
    # `seg == tree_class` 替代 base_canopy；旧写法先花 ~0.92 s/瓦片跑 canopy_structural
    # 再丢弃结果。现先读海拔证据，确认 seg_w 存在时直接跳过 canopy_structural（零精度差）。
    use_elev = (elevation is not None and elevation.available
                and elev_params is not None and elev_params.enabled)
    elev_stats: dict = {}
    seg_w = None                     # ← 供不可种植检测复用（水体第三条证据，见下）
    chm_w = None
    core_map = None
    veto_map = None
    if use_elev:
        chm_w, seg_w = elevation.read(win_buf, valid.shape)

    need_rgb_canopy = not (use_elev and seg_w is not None and elev_params.use_segment)
    if need_rgb_canopy:
        canopy = canopy_structural(rgb, sigma=args.sigma, pct=args.pct,
                                   min_blob_px=px_area_at(args.min_canopy_blob, px_m), quiet=True,
                                   exg_threshold=args.exg_threshold,
                                   use_saturation=args.use_saturation,
                                   exg_lo=args.exg_lo, exg_hi=args.exg_hi,
                                   thr_map=(args.exg_field.window(win_buf)
                                            if getattr(args, "exg_field", None) is not None
                                            else None),
                                   px_m=px_m) & valid
    else:
        canopy = None

    if use_elev:
        if elev_params.auto_chm and getattr(args, "chm_field", None) is not None and chm_w is not None:
            core_map, veto_map = args.chm_field.window(win_buf, valid.shape)
        canopy, elev_stats = fuse_canopy(
            canopy, chm_w, seg_w, elev_params,
            core_map=core_map, veto_map=veto_map, rgb=rgb, px_m=px_m,
        )
        canopy = canopy & valid
        elev_stats["chm_used"] = chm_w is not None
        elev_stats["seg_used"] = seg_w is not None

    # --- 草地回检（2026-10-13）---------------------------------------------
    # ⚠️ 这是**没有高度信息时**的兜底判据（颜色 + 开运算 + 株行距格点回检）。
    #    启用海拔证据后默认跳过 —— 实测那套判据远不如高度可靠：
    #    · 方案 B 的「尺寸闸门」bug 曾把真值点1 的 305 m² 草地 100% 剔除；
    #    · 它无法处理紧邻油棕的草地（被 DSM 平滑"渗高"之处）。
    #    仅当没有 CHM/语义分割时才回退到它。
    if not use_elev and not args.no_grass_recheck:
        # LandcoverParams 统一承载草地判据开关：grid=False 时只跑
        # 颜色 + 开运算（2026-10-14 前的行为），便于 A/B 对比与回退。
        grass_params = LandcoverParams(grass_grid=not args.no_grass_grid)
        grass = detect_grass(rgb, valid, px_m, grass_params)
        canopy = canopy & ~grass

    # --- Layer 0.5：清场/幼林区残枝杂草带（windrow）与贴地低草剔除（2026-12-04）---
    # 成熟林区（core_map >= 4.6 m，如 WGR17 全园）0 像素改动；仅在幼龄/清场区剔除细长残枝堆带
    # 与相对平地高度 < 0.65 m 的贴地杂草，避免 Layer 1 把杂草带吹成 9 m 宽“假树墙”吞掉整片空地。
    if core_map is not None and chm_w is not None:
        canopy, _wr_stats = strip_young_zone_windrows(
            canopy, valid, px_m, chm=chm_w, core_map=core_map,
        )

    # --- Layer 1：幼龄/混龄树位占领半径封缝（2026-12-04 Phase 2）------------
    occ_stats: dict = {"iso_trees": 0, "chain_spine_px": 0, "added_px": 0, "r_occ_m": 0.0}
    r_occ_m = resolve_occupancy_radius(grid, args)
    if r_occ_m > 0:
        rep_borders = (
            win_buf.row_off > 0,
            (win_buf.row_off + win_buf.height) < ds.height,
            win_buf.col_off > 0,
            (win_buf.col_off + win_buf.width) < ds.width,
        )
        canopy, occ_stats = expand_young_canopy_occupancy(
            canopy, valid, px_m, r_occ_m,
            chm=chm_w, core_map=core_map, replicate_borders=rep_borders,
        )

    gap = complement(canopy, valid)

    # --- 空地分离 ---
    if args.no_separate:
        gap_units = gap
    else:
        gap_units = separate_gap_units(gap, args.min_gap_width_m, px_m,
                                       min_blob_px=px_area_at(args.min_gap_blob, px_m),
                                       quiet=True)

    # --- 矢量化（在投影系下算面积 + 简化）---
    aff_buf = win_transform(win_buf, ds.transform)
    to_utm = Transformer.from_crs(ds.crs, work_crs(), always_xy=True)
    from_utm = Transformer.from_crs(work_crs(), ds.crs, always_xy=True)

    def fwd(x, y, z=None):
        return to_utm.transform(x, y)

    def bwd(x, y, z=None):
        return from_utm.transform(x, y)

    core_box = shp_box(tile.col_core * ds.transform.a + ds.transform.c
                       - abs(ds.transform.a) * 0.5,
                       tile.row_core * ds.transform.e + ds.transform.f
                       - abs(ds.transform.e) * 0.5,
                       (tile.col_core + tile.w_core) * ds.transform.a + ds.transform.c
                       - abs(ds.transform.a) * 0.5,
                       (tile.row_core + tile.h_core) * ds.transform.e + ds.transform.f
                       - abs(ds.transform.e) * 0.5)
    # core_box 在影像原坐标系里是轴对齐矩形 —— 裁剪就在这里做（见 _own_core 的说明）

    # --- 不可种植地物：按像素从空地中扣除，并单独成层 ---------------------
    # 设计变更（2026-10-13）：
    #   旧做法是「整块改判」—— 把与掩膜重叠 ≥ unplantable_overlap 的空地多边形
    #   整块换成 road/water/office。实测有两个硬伤：
    #     ① 道路天然与周边裸土连成一片：1048 块空地里**没有一块是"纯道路"**
    #        （road 覆盖率最大仅 58.2%、中位 0%），0.5 门槛下只扣掉实际路网的 2%；
    #     ② 放宽阈值后改判面积会**超过掩膜本身**（thr=0.3 → 43,606 m² >
    #        掩膜 34,725 m²），把大量本该补种的裸土误标成道路。
    #   改为**几何差集**：先把不可种植掩膜按像素从空地栅格中扣除，再矢量化。
    #   补种面积因此是精确的（不依赖任何阈值），掩膜另存为独立图层供 ArcGIS 查看。
    unplantable_polys: list[tuple[str, object, float, str]] = []
    unplantable_stats: dict[str, float] = {}
    if not args.no_landcover:
        # seg_w 传入水体检测作为第三条证据（2026-10-17 修正 92% 漏检）：
        # 油棕园的蓄水塘含藻类时呈灰绿/亮绿，`B≥G>R` 天然不成立，
        # 而 build_chm 又把水面置成 NaN → fuse_canopy 里"无高度处不判树冠"
        # 让水面必然落进空地候选。实测 5,691 m² 真水塘因此被算成需补种。
        lc_params = LandcoverParams(
            water_use_segment=not bool(getattr(args, "no_water_segment", False)))
        masks = detect_unplantable(rgb, valid, px_m, lc_params, seg=seg_w, chm=chm_w)
        union = masks["road"] | masks["water"] | masks["office"]
        gap_units = gap_units & ~union        # ← 关键：按像素扣除，不整块改判
    else:
        masks = {}

    # --- 唯一标签栅格 → 一次矢量化 → 共享边界一起简化（2026-11-04）---------
    # 以前空地与道路/水体/办公区各自矢量化、各自 simplify(0.3)：相邻两类在同一条边界上
    # 各拉各的直线，互相压出亚米级细丝（全幅跨类重叠 288 m²，评审文档 10.9 节 P1）。
    # 现在把四类写进一张标签栅格（三类掩膜互斥、空地已按像素扣除，天然不重叠），
    # 只矢量化一次 —— 相邻地物的边界来自同一次描边；再用 coverage_simplify 让共享边
    # 只简化一次、两侧一起动。附带好处：Visvalingam–Whyatt 比 Douglas-Peucker 更保面积。
    label = np.zeros(gap_units.shape, dtype=np.uint8)
    label[gap_units] = _LAB_GAP
    for cls, code in _LAB_CODES.items():
        if cls in masks:
            label[masks[cls]] = code
    raw_polys: list[tuple[int, object]] = []
    for geom, val in rio_shapes(label, mask=label > 0, transform=aff_buf):
        g = shape(geom)
        if not g.is_empty:
            raw_polys.append((int(val), shp_transform(fwd, g)))
    if raw_polys and args.simplify_m > 0:
        raw_polys = _coverage_simplify_safe(raw_polys, args.simplify_m)

    for code, g_utm in raw_polys:
        if code == _LAB_GAP or g_utm.is_empty:
            continue
        cls = _LAB_CLASS[code]
        # 唯一所有权：只输出 core 内那部分（理由见 _own_core / stitch_seams）
        for g_src, piece, seam in _own_core(g_utm, core_box, fwd, bwd):
            a = float(piece.area)
            if not seam and a < args.min_area:
                continue
            gid = f"{tile.tile_id}-U{len(unplantable_polys)+1:04d}"
            unplantable_polys.append((gid, piece, a, cls, g_src, seam))
            unplantable_stats[cls] = unplantable_stats.get(cls, 0.0) + a

    polys_utm: list[tuple[str, object, float]] = []
    for code, g_utm in raw_polys:
        if code != _LAB_GAP or g_utm.is_empty:
            continue
        # --- 归属判定：唯一所有权（2026-11-04 改）---
        # 旧做法"质心落在本瓦片 core 才输出、几何原样保留"会把 4.2 m 外扩带一起带出去：
        # 比外扩带宽的空地，两块瓦片各输出一次（质心各在各的 core 里），
        # 中间 8.45 m 的重叠带算两遍 —— 实测全园面积虚高 12.6%、连片空地块数虚高一倍
        # （docs/03-算法教学/评审文档_20261029001.md 缺陷 A/A′）。
        # 现在：只保留 core 内那部分；被切开的碎块打 _seam 标记，由 stitch_seams 全局缝合后
        # 再按完整几何重新分类。碎块不过 min_area（两半各 20 m² 的 40 m² 空地不能丢）。
        for g_src, piece, seam in _own_core(g_utm, core_box, fwd, bwd):
            area = float(piece.area)
            if not seam and area < args.min_area:
                continue
            polys_utm.append((f"{tile.tile_id}-G{len(polys_utm)+1:04d}", piece, area,
                              g_src, seam))

    # --- 株行距分类 ---
    geoms = [gap_geometry(p, gid, a) for gid, p, a, _src, _seam in polys_utm]
    labels = classify_gaps(geoms, grid,
                           node_tol_ratio=args.node_tol_ratio,
                           elongate_ratio=args.elongate_ratio,
                           min_coverage_for_slot=args.min_coverage_for_slot)
    lab_by_id = {l["gap_id"]: l for l in labels}

    # （原「整块改判」逻辑已废弃 —— 改为上方「按像素几何差集」，理由见那里的说明。）

    features = []
    total_area = 0.0
    for gid, p, area, g_src, seam in sorted(polys_utm, key=lambda t: -t[2]):
        total_area += area
        features.append(_gap_feature(gid, p, area, lab_by_id.get(gid, {}), g_src, seam))

    # 不可种植地物单独成层（class = road/water/office），供 ArcGIS 分层查看。
    # 它们不在 polys_utm 里（已被按像素扣除），因此不计入需补种面积。
    for gid, p, area, cls, g_src, seam in unplantable_polys:
        features.append(_unplantable_feature(gid, p, area, cls, g_src, seam))

    counts = summarize_classes(labels)
    if len(labels) != len(features):
        # features 里额外含「不可种植地物」多边形，与 labels 数量对不上，
        # 直接按最终 feature 统计。
        counts = summarize_classes(features and
                                   [{"class": f["properties"]["class"]}
                                    for f in features])

    unplantable = summarize_unplantable(
        [{"class": f["properties"]["class"],
          "area_sqm": f["properties"]["area_sqm"]} for f in features])

    # ⚠️ polys_utm 已在前面按像素扣除不可种植区域，因此 total_area 本身就是
    #    「需补种面积」，**不能**再减一次 unplantable（否则重复扣减）。
    plantable_area = round(total_area, 2)

    return {
        "tile_id": tile.tile_id,
        "status": "done",
        "core": {"row": tile.row_core, "col": tile.col_core,
                 "height": tile.h_core, "width": tile.w_core},
        "gaps": features,
        "stats": {
            "n_gaps": len(features),
            "area_sqm": round(total_area, 2),
            "plantable_area_sqm": plantable_area,
            "unplantable_area_sqm": unplantable["area_sqm"],
            "canopy_cover_pct": round(float(canopy.mean() * 100), 2),
            "valid_ratio": round(float(valid.mean()), 4),
            "by_class": counts,
            "unplantable": unplantable,
            "elevation": elev_stats,
            "canopy_occupancy": occ_stats,
        },
    }


# ============================================================================
# 原子写盘
# ============================================================================
def atomic_write_json(path: Path, obj: dict) -> None:
    """先写 .tmp 再 rename —— 保证中途断电不会留下半个损坏的 JSON。

    断点续跑依赖"文件完整才有效"这个前提，所以原子写是必需的。
    如果直接 open(path,'w') 然后 dump，进程在 dump 中途被杀就会留下
    截断的 JSON，下次续跑读到它会 JSONDecodeError。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def write_cache_owner(job_dir: Path, image_path: Path) -> None:
    """写缓存目录归属元数据（`cache-owner.json`），让中断续跑时能认出缓存属于本影像。"""
    try:
        atomic_write_json(
            job_dir / "cache-owner.json",
            {
                "schema": "fgd-cache/1",
                "source_image": image_path.name,
                "image_path": os.path.abspath(str(image_path)),
            },
        )
    except OSError:
        pass


def load_tile_result(path: Path, expect_fp: str) -> dict | None:
    """读取瓦片结果；文件损坏或指纹不匹配则返回 None（视为未完成）。"""
    if not path.exists():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if obj.get("fingerprint") != expect_fp:
        return None
    return obj


# 能当"缓存命中"复用的瓦片状态。R11：failed 必须排除 —— 上一轮失败的瓦片
# 也带着有效指纹躺在磁盘上，只按指纹命中会把它永远跳过。
CACHE_HIT_STATUSES = ("done", "skipped")


def load_cache_hit(
    path: Path, expect_fp: str, *, force: bool = False,
) -> tuple[bool, dict | None]:
    """读瓦片缓存并判定是否可复用 —— **CLI 与 sidecar 唯一共用入口**（R11）。

    为什么要有这个函数：坑 70「两条路径各写一份」已经第三次复发了。
    CLI 早就只认 ``status == "done"``（注释里记着曾因此丢过 6 块边缘瓦片），
    sidecar 却写成"指纹对得上就算命中"，``failed`` 瓦片也 ``skipped += 1``
    后 continue —— 桌面端任务名固定、从不传 ``--force``，于是第一次失败的那块
    此后每次都静默缺失，``failed`` 不增加、不发 W3002，没有任何警告。

    返回 ``(是否命中, 缓存对象)``：缓存对象只要文件存在且指纹匹配就返回，
    便于调用方在 ``merge_only`` 下识别 ``failed`` 状态并如实告警。

    - 命中：``status in CACHE_HIT_STATUSES``（执行单 R11 明确要求含 skipped）
    - 未命中：文件不存在 / 损坏 / 指纹不符 / ``--force`` / 其它状态（含 failed）
      调用方必须**重算**；``merge_only`` 下不能重算时计入 failed 并发 W3002。
    """
    if force:
        return False, None
    cached = load_tile_result(path, expect_fp)
    if cached is None:
        return False, None
    hit = cached.get("status") in CACHE_HIT_STATUSES
    return hit, cached


# ============================================================================
# 多进程跑批（2026-10-17，--workers）
# ============================================================================
#
# 为什么能加速：单瓦片 ~2 秒，绝大部分时间在 numpy / scipy / GDAL 的 C 层，
# 不持有 GIL，天然适合多进程。
#
# ★ 四条护栏（缺一条就会"提速了但数字变了"或"反而更慢"）
#
# 1｜**按 tile_idx 排序后再累加**。并发完成顺序是随机的，而串行版是按
#    tiles 顺序累加 all_features / class_totals / area_total。若不排序，
#    浮点加法顺序变化 → 末位抖动 → 破坏"逐位可复现"红线。
#    做法：worker 返回 (idx, ...)，主进程 results.sort(key=idx) 后再累加。
#
# 2｜**子进程只开一次大文件句柄**。Windows 用 spawn，DatasetReader 不可
#    pickle。若每个瓦片都 rasterio.open 一次正射影像 + CHM + segment，
#    528 个瓦片就是 1,500+ 次 4.6 GB 文件的头部解析，提速全被吃掉。
#    做法：ProcessPoolExecutor(initializer=_worker_init) 在子进程启动时开一次。
#
# 3｜**锁死底层线程数**。numpy/scipy/GDAL 默认各自多线程；6 个 worker ×
#    每个 8~16 线程 = 上百线程抢 CPU 与磁盘锁，实测会比单进程还慢。
#    做法：_worker_init 里设 OMP/MKL/OPENBLAS/NUMEXPR/GDAL_NUM_THREADS=1。
#
# 4｜**子进程绝不写 stdout**。sidecar 的 stdout 是 NDJSON 数据通道。
#    进度事件全部由主进程在 as_completed 循环里按原有节奏输出。
#
# ⚠️ `workers` **不进参数指纹**：进程数不影响单瓦片结果，改它不该让
#    528 个瓦片的缓存全部失效（重跑一次 1,048 秒）。
_WORKER: dict = {}


def resolve_workers(n: int) -> int:
    """把 --workers 归一成实际进程数。0 = 自动（min(6, cpu//2)）。"""
    if n and n > 0:
        return max(1, min(int(n), 32))
    cpu = os.cpu_count() or 4
    return max(1, min(6, cpu // 2))


def _worker_init(in_path: str, chm_path, seg_path, px_m: float, grid,
                 args, out_dir: str, elev_params, roi_geom, fp: str) -> None:
    """子进程启动钩子：锁线程 + 设低于正常优先级 + 开一次句柄。**不要在这里写 stdout。**"""
    if sys.platform == "win32":
        try:
            import ctypes
            # BELOW_NORMAL_PRIORITY_CLASS (0x00004000)：系统空闲时满速跑批，
            # 与地图瓦片渲染/UI 抢核时自动让路，减少低配机看图糊块
            ctypes.windll.kernel32.SetPriorityClass(
                ctypes.windll.kernel32.GetCurrentProcess(), 0x00004000
            )
        except Exception:
            pass
    # 护栏 3：进程内单线程，把并行度完全交给外层进程池
    for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
              "NUMEXPR_NUM_THREADS", "GDAL_NUM_THREADS"):
        os.environ[k] = "1"

    import rasterio as _rio
    ds = _rio.open(in_path)
    set_work_crs_from_raster(ds)
    _WORKER.update({
        "ds": ds, "px_m": px_m, "grid": grid, "args": args,
        "out_dir": Path(out_dir), "elev_params": elev_params,
        "roi_geom": roi_geom, "fp": fp, "elevation": None,
    })
    # 护栏 2：海拔证据（CHM / segment）也只开一次
    if elev_params is not None and getattr(elev_params, "enabled", False) and (chm_path or seg_path):
        try:
            ev = ElevationEvidence(chm_path, seg_path, ortho_transform=ds.transform)
            _WORKER["elevation"] = ev if ev.available else None
        except Exception:  # noqa: BLE001
            _WORKER["elevation"] = None


def _worker_run(task: tuple[int, Tile]) -> tuple:
    """处理一个瓦片。返回 (idx, tile_id, status, gaps, stats, error)。

    异常在这里就地吞掉并写成 failed 瓦片文件（与串行版行为一致）——
    让主进程能继续跑完其余瓦片，而不是整个池子崩掉。
    """
    idx, tile = task
    tf = _WORKER["out_dir"] / f"{tile.tile_id}.json"
    try:
        res = process_tile(_WORKER["ds"], tile, _WORKER["px_m"], _WORKER["grid"],
                           _WORKER["args"], _WORKER["out_dir"],
                           elevation=_WORKER["elevation"],
                           elev_params=_WORKER["elev_params"],
                           roi_geom=_WORKER["roi_geom"])
        res["fingerprint"] = _WORKER["fp"]
        res["generated_at"] = datetime.now(timezone.utc).isoformat()
        atomic_write_json(tf, res)
        return (idx, tile.tile_id, res.get("status", "done"),
                res.get("gaps", []), res.get("stats", {}), None)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {str(e)[:300]}"
        atomic_write_json(tf, {
            "tile_id": tile.tile_id, "status": "failed", "error": err,
            "fingerprint": _WORKER["fp"],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "core": {"row": tile.row_core, "col": tile.col_core,
                     "height": tile.h_core, "width": tile.w_core},
            "gaps": [], "stats": {},
        })
        return (idx, tile.tile_id, "failed", [], {}, err)


# ============================================================================
# 主流程
# ============================================================================
def build_argparser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="整幅影像分块处理器（含断点续跑） v0.3",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True, help="正射影像 tif 路径")
    ap.add_argument("--job", default=DEFAULT_JOB_NAME,
                    help=f"任务名，决定中间态目录名（默认 {DEFAULT_JOB_NAME}）")
    ap.add_argument("--work-dir", default="output/caches",
                    help="中间态根目录（默认 output/<job>/caches；显式传入时按 <work_dir>/<job>）")
    ap.add_argument("--cache-dir", default=None,
                    help="指定该任务的缓存目录（优先级高于 --work-dir）")
    ap.add_argument("--out-json", default=None,
                    help="合并后的整幅 GeoJSON 路径（默认 output/<job>/<job>-gaps.geojson）")

    # --- 分块参数 ---
    ap.add_argument("--tile-size", type=int, default=2048, help="瓦片边长（像素），默认 2048")
    ap.add_argument("--overlap", type=int, default=128,
                    help="瓦片外扩（按 3.3 cm 参考分辨率计的像素，运行时按实际分辨率换算），"
                         "避免边界切断空地。默认 128 px ≈ 4.2 m")
    ap.add_argument("--limit", type=int, default=None, help="只处理前 N 个瓦片（试跑用）")
    ap.add_argument("--force", action="store_true", help="忽略已有瓦片缓存，全部重算")
    ap.add_argument("--merge-only", action="store_true", help="只合并已有瓦片，不处理")
    ap.add_argument("--grid-only", action="store_true", help="只做网格勘察，不处理空地")
    ap.add_argument("--workers", type=int, default=1,
                    help="并行进程数。1=串行（默认，与历史行为完全一致）；"
                         "0=自动 min(6, cpu//2)；建议 4~6。"
                         "⚠️ 进程数不进参数指纹，改它不会让瓦片缓存失效")
    ap.add_argument("--min-valid-ratio", type=float, default=0.05,
                    help="瓦片有效数据低于该比例则跳过。默认 0.05")

    # --- 分割参数（与 detect.py 对齐；2026-12-10 新增 yolo26 树心安全区视觉引擎）---
    ap.add_argument("--method", choices=["yolo26", "structural", "deepforest"], default="yolo26",
                    help="检测引擎：yolo26（默认，YOLO26 视觉树心安全区 + GPS 小苗融合）；"
                         "structural（legacy 旧结构法，已弃用、仅用于历史基线对照）")
    ap.add_argument("--yolo-onnx", default="",
                    help="YOLO26 ONNX 权重路径（method=yolo26 时生效，默认 models/yolo26-palm/best.onnx）")
    ap.add_argument("--yolo-conf", type=float, default=0.25,
                    help="YOLO26 检出置信度门槛（默认 0.25）")
    ap.add_argument("--yolo-tile-m", type=float, default=100.0,
                    help="YOLO26 地面滑窗边长（米，默认 100 m ≈ 15.6 cm/px）")
    ap.add_argument("--tree-safety-radius-m", type=float, default=0.0,
                    help="树位安全保护半径（米；0 = 自动按 0.52 × 株距推导，夹在 4.0~5.2 m）")
    ap.add_argument("--seedling-kml", default="",
                    help="现场 GPS 采集的小苗点位文件（.kml / .kmz / .geojson，WGS84）。"
                         "支持整园多区块混合 KML，程序会自动按当前影像范围裁切出本区块点位并与 YOLO26 活树合并生成安全保护区")
    ap.add_argument("--seedling-radius-m", type=float, default=0.0,
                    help="GPS 小苗安全保护半径（米；0 = 自动与油棕树共用 0.52 × 株距）")
    ap.add_argument("--sigma", type=float, default=5.0)
    ap.add_argument("--pct", type=float, default=DEFAULT_EXG_PCT,
                    help=f"分位基准（默认 {DEFAULT_EXG_PCT:.0f}%%），与 --exg-lo/--exg-hi "
                         "组成混合判据 clip(分位, lo, hi)")
    ap.add_argument("--exg-lo", type=float, default=DEFAULT_EXG_LO,
                    help=f"分位结果的下限（默认 {DEFAULT_EXG_LO:.0f}）。"
                         "曝光偏暗的航带上兜底，防止把整片林地判成空地")
    ap.add_argument("--exg-hi", type=float, default=DEFAULT_EXG_HI,
                    help=f"分位结果的上限（默认 {DEFAULT_EXG_HI:.0f}）。"
                         "曝光偏亮的区域收敛，防止漏掉空地")
    ap.add_argument("--exg-threshold", type=float, default=None,
                    help="改用固定绝对阈值（覆盖混合判据）。"
                         "默认 None = 用混合判据。⚠️ 对跨航带曝光差异极敏感")
    ap.add_argument("--no-saturation", action="store_true",
                    help="关闭饱和度辅助（默认开启）")
    ap.add_argument("--min-canopy-blob", type=int, default=2000,
                    help="树冠掩膜最小连通块（按 3.3 cm 参考分辨率计的像素，自动换算；默认 ≈2.2 m²）")
    ap.add_argument("--min-gap-blob", type=int, default=200,
                    help="空地分离后最小连通块（按 3.3 cm 参考分辨率计的像素，自动换算；默认 ≈0.22 m²）")
    ap.add_argument("--min-gap-width-m", type=float, default=1.6)
    ap.add_argument("--no-separate", action="store_true", help="关闭空地分离")

    # --- 矢量化参数 ---
    ap.add_argument("--min-area", type=float, default=30.0, help="最小空地面积 m²")
    ap.add_argument("--simplify-m", type=float, default=0.3, help="多边形简化容差 m")

    # --- 分类参数 ---
    ap.add_argument("--prior-pitch-m", type=float, default=DEFAULT_PRIOR_PITCH_M,
                    help=f"种植间距先验（米），默认 {DEFAULT_PRIOR_PITCH_M}")
    ap.add_argument("--node-tol-ratio", type=float, default=0.35)
    ap.add_argument("--elongate-ratio", type=float, default=2.2)
    ap.add_argument("--min-coverage-for-slot", type=float, default=0.15)
    ap.add_argument("--grid-from", type=str, default=None,
                    help="从 JSON 直接读网格，跳过勘察。支持两种来源："
                         "① --grid-only 产出的 <work-dir>/<job>/grid-survey.json（读 consensus）；"
                         "② 任一结果文件的 planting_grid。"
                         "用途：A/B 对比时把网格变量钉死 —— 否则采样集会随金字塔层数变化，"
                         "方位角实测有 0.4~0.83° 的极差（500 m 上 3.8 m，比 node_tol 2.5 m 还大）")
    ap.add_argument("--survey-samples", type=int, default=7,
                    help="网格勘察的采样瓦片数，默认 7")
    ap.add_argument("--target-density", type=float,
                    default=DEFAULT_TARGET_DENSITY_PER_HA,
                    help="园区**设计**密度（株/公顷），用于交叉校验网格估计。\n油棕园常规设计至多 150 株/ha。传 0 表示不校验。默认 "
                         f"{DEFAULT_TARGET_DENSITY_PER_HA:g}")

    # --- 不可种植地物参数（2026-10-13 用户要求）---
    ap.add_argument("--no-landcover", action="store_true",
                    help="关闭道路/水体/办公区检测（退化为旧行为）")
    ap.add_argument("--no-water-segment", action="store_true",
                    help="水体检测不使用 DJI 语义分割证据（退化为纯 RGB 蓝度/暗水规则）。"
                         # ⚠️ argparse 会对 help 做 %-格式化，裸 %% 会崩：
                         #    `ValueError: unsupported format character`。
                         #    所有百分号必须写成 %%。
                         "默认使用：RGB 蓝度规则只能覆盖语义分割水体的 7.9%%"
                         "（含藻类的灰绿色水塘不满足 B≥G>R，实测漏检 5,691 m²）")
    ap.add_argument("--unplantable-overlap", type=float, default=0.5,
                    help="[已失效，仅为向后兼容] 旧的「整块改判」阈值。"
                         "现改为按像素几何差集扣除不可种植区域，不再使用该阈值")
    ap.add_argument("--no-grass-recheck", action="store_true",
                    help="关闭草地回检。默认开启：把「过于鲜绿且连片」的区域从树冠中"
                         "剔除，修正草地被误判成油棕导致的漏检")
    ap.add_argument("--no-grass-grid", action="store_true",
                    help="关闭草地回检的第二道判据（株行距网格周期性回检）。"
                         "默认开启：树心按 8.45 m 规则排列的候选区判为油棕林并剔除，"
                         "只保留无空间周期的真草地（见 docs/03-算法教学/草地与油棕区分方案.html 方案 B）")

    # --- 海拔证据参数（2026-10-15）---
    ap.add_argument("--chm", default="output/chm.tif",
                    help="冠层高度模型（scripts/build_chm.py 产出）。文件不存在则自动退化为纯 RGB 判据。默认 output/chm.tif")
    ap.add_argument("--segment", default="",
                    help="DJI Terra 语义分割栅格（segment.tif）。留空则不使用语义证据")
    ap.add_argument("--no-elevation", action="store_true",
                    help="关闭海拔证据融合，退化为纯 RGB + 草地回检")
    ap.add_argument("--no-auto-chm", action="store_true",
                    help="关闭 Layer 0 混龄自动 CHM 适配与幼树护叶（退回固定 core/veto 阈值）")
    ap.add_argument("--no-canopy-occupancy", action="store_true",
                    help="关闭 Layer 1 幼龄活树占领半径封缝（退回仅按实测小树冠取补集）")
    ap.add_argument("--occupancy-ratio", type=float, default=DEFAULT_OCC_RATIO,
                    help="Layer 1 成年树位占领半径系数（乘以种植株距并夹紧在 3.2~5.2 m，默认 %(default)s）")
    ap.add_argument("--no-point-anchor", action="store_true",
                    help="关闭 Layer 2 连片空地点锚定矢量裁剪（保留完整无点边缘余翼）")
    ap.add_argument("--anchor-slot-ratio", type=float, default=DEFAULT_ANCHOR_SLOT_RATIO,
                    help="Layer 2 单株占领圆裁剪半径系数（乘以种植株距并夹紧在 3.8~6.5 m，默认 %(default)s）")
    ap.add_argument("--core-chm", type=float, default=5.2,
                    help="高度救援阈值（米）：CHM ≥ 此值无条件判为树冠。本项目实测标定值 5.2，默认 %(default)s")
    ap.add_argument("--veto-chm", type=float, default=1.2,
                    help="高度否决阈值（米）：CHM < 此值无条件非树冠。本项目实测标定值 1.2，默认 %(default)s")
    ap.add_argument("--forest-mask", default="",
                    help="非种植区掩膜（GeoJSON 多边形，EPSG:4326）。落在其中的"
                    "需补种空地会改判为 undeveloped 且不计入需补种。"
                    "可用 scripts/build_forest_mask.py 自动生成后在 ArcGIS 里复核。"
                    "留空则不启用")
    ap.add_argument("--forest-mode", default="exclude", choices=["exclude", "include"],
                    help="野生森林处理开关：exclude（默认）= 森林不计入种植范围（YOLO26 模式下自动生成像素级野生林掩膜，旧引擎应用 --forest-mask）；"
                    "include = 将森林也计入种植范围（无视自动森林掩膜与 --forest-mask）")
    ap.add_argument("--roi", default="",
                    help="只检测该多边形内的区域（.geojson / .kml，EPSG:4326）。"
                    "圈外瓦片**直接跳过不读盘**（提速主来源），圈外不产出任何要素。"
                    "与 --forest-mask 方向相反：ROI 是「只算这里」，掩膜是「这里不算」，"
                    "两者可同时使用。留空则不启用")
    ap.add_argument("--zones", default="",
                    help="用户在第 2 步画的分区（GeoJSON FeatureCollection，EPSG:4326，"
                    "每个要素 properties.kind 标明类型）。目前只认 kind=exclude（排除区）："
                    "落在其中的需补种空地按区域边界切开、改判为「非种植区」。"
                    "只作用于合并后处理，不进瓦片缓存指纹（改分区不用重算瓦片）。"
                    "检测范围请用 --roi。留空则不启用")
    ap.add_argument("--quiet", action="store_true", help="精简日志")
    ap.add_argument("--allow-off-row", action="store_true",
                    help="放样树行策略 2 选 1：默认 False（严格对行，仅落正格点，0 m 偏离）；"
                         "开启后允许脱离树行（≤2.2 m 弹性吸附），提高总株数但会偏离原有种植行")
    return ap


def main() -> int:
    # Windows / PyInstaller 打包后必须调用，否则多进程会无限递归启动自己
    mp.freeze_support()
    ap = build_argparser()
    args = ap.parse_args()

    # --- 参数归一 ---
    # --no-saturation / --no-separate 这类否定式开关统一成布尔属性，
    # 让下游代码只认 args.use_saturation / args.no_separate 两个名字。
    args.use_saturation = not args.no_saturation
    args.no_separate = bool(args.no_separate)
    args.auto_chm = not bool(getattr(args, "no_auto_chm", False))
    args.point_anchor = not bool(getattr(args, "no_point_anchor", False))
    # --exg-threshold 传负数 = 显式回退到混合判据（保留给对比实验用）
    if args.exg_threshold is not None and args.exg_threshold < 0:
        args.exg_threshold = None

    t_start = time.time()

    log("=" * 78)
    log("整幅影像分块处理 v0.3")
    log("=" * 78)

    in_path = Path(args.input)
    if not in_path.exists():
        log(f"错误：找不到影像 {in_path}")
        return 1

    out_json = Path(args.out_json) if args.out_json else \
        Path("output") / args.job / f"{args.job}-gaps.geojson"
    if getattr(args, "cache_dir", None):
        job_dir = Path(args.cache_dir)
    elif args.work_dir == "output/caches":
        job_dir = Path("output") / args.job / "caches"
    else:
        job_dir = Path(args.work_dir) / args.job
    tiles_dir = job_dir / "tiles"
    job_dir.mkdir(parents=True, exist_ok=True)
    write_cache_owner(job_dir, in_path)

    # --- 指纹 ---
    fp_params = {
        "tile_size": args.tile_size, "overlap": args.overlap,
        "sigma": args.sigma, "pct": args.pct,
        "exg_threshold": args.exg_threshold,
        "exg_lo": args.exg_lo, "exg_hi": args.exg_hi,
        "use_saturation": args.use_saturation,
        "min_canopy_blob": args.min_canopy_blob, "min_gap_blob": args.min_gap_blob,
        "min_gap_width_m": args.min_gap_width_m, "no_separate": args.no_separate,
        "min_area": args.min_area, "simplify_m": args.simplify_m,
        "prior_pitch_m": args.prior_pitch_m,
        "node_tol_ratio": args.node_tol_ratio,
        "elongate_ratio": args.elongate_ratio,
        "min_coverage_for_slot": args.min_coverage_for_slot,
        "min_valid_ratio": args.min_valid_ratio,
        "no_landcover": args.no_landcover,
        "no_water_segment": args.no_water_segment,
        "unplantable_overlap": args.unplantable_overlap,
        "target_density_per_ha": args.target_density,
        "chm": args.chm or "",
        "segment": args.segment or "",
        **evidence_fingerprint_fields(
            args.chm, args.segment, enabled=not args.no_elevation,
        ),
        "elevation_enabled": not args.no_elevation,
        "elevation_auto_chm": bool(getattr(args, "auto_chm", True)),
        "auto_chm_ctx_v2": True,
        "elevation_core_chm": args.core_chm,
        "elevation_veto_chm": args.veto_chm,
        "canopy_occupancy": not bool(getattr(args, "no_canopy_occupancy", False)),
        "occ_mature_gate_v2": True,
        "occupancy_ratio": float(getattr(args, "occupancy_ratio", DEFAULT_OCC_RATIO)),
        "water_muddy_chm": True,
        "water_banked_canal": True,
        # v3（12-04 晚 MSI）：道路规整改为距离变换、两个后端逐像素一致；CHM 门槛只管细长直路放行
        "road_regularize_v3": True,
        "windrow_filter_v1": True,
        "forest_mask": args.forest_mask or "",
        "no_grass_recheck": args.no_grass_recheck,
        "no_grass_grid": args.no_grass_grid,
        "method": args.method,
    }
    # ⚠️ ROI 只在**启用时**加入指纹：
    #    不加 → 会错误复用"无 ROI"的瓦片缓存（圈外结果被带进来）；
    #    无条件加 → 无 ROI 的既有缓存全部失效（重跑一次全量 1,048 秒）。
    if getattr(args, "roi", ""):
        fp_params["roi_path"] = args.roi

    ds = rasterio.open(in_path)
    fp_params.update(exg_overview_fingerprint_fields(ds, in_path, args))

    # 人工分区第 2 片（2026-12-07）：只有含「树龄分区（kind=age）」时才纳入瓦片缓存指纹；
    # 没画树龄分区（或只画了红框排除区）时不加该键，保证旧缓存 100% 命中、改排除区不重算瓦片。
    age_zones: list[tuple[str, object]] = []
    if getattr(args, "zones", "") and Path(args.zones).exists():
        try:
            _z_map, _z_notes = load_zones(args.zones, dst_crs=str(ds.crs or "EPSG:4326"))
            age_zones = list(_z_map.get("age") or [])
            if age_zones:
                fp_params["age_zones_sig"] = _age_zones_fingerprint(age_zones)
        except Exception:  # noqa: BLE001 —— 读取失败由后续合并阶段统一提示，这里不中断
            age_zones = []
    fp = fingerprint(str(in_path), fp_params)
    log(f"任务 {args.job}  参数指纹 {fp}")
    log(f"中间态目录 {job_dir}")
    set_work_crs_from_raster(ds)
    log(f"影像 {in_path.name}：{ds.width} × {ds.height} 像素，"
        f"{ds.count} 波段，CRS={ds.crs}")
    # R14 第 2 条：证据图与影像的坐标系 / 覆盖约定，启动时查一次（只警告）
    for _w in check_evidence_inputs(ds, args):
        log(f"⚠️ 输入约定：{_w}")

    # --- 地面分辨率 ---
    b = ds.bounds
    t = Transformer.from_crs(ds.crs, work_crs(), always_xy=True)
    xs, ys = t.transform([b.left, b.right], [b.bottom, b.top])
    px_m = (abs(xs[1] - xs[0]) / ds.width + abs(ys[1] - ys[0]) / ds.height) / 2.0
    area_ha = (abs(xs[1] - xs[0]) * abs(ys[1] - ys[0])) / 1e4
    log(f"地面分辨率 {px_m*100:.2f} cm/像素   覆盖 {area_ha:.1f} 公顷")

    # 阶段 B Slice B2（2026-12-10）：YOLO26 树心安全区视觉引擎独立分支，下游复用 finalize_features
    if args.method == "yolo26":
        from yolo26_engine import run_yolo26_pipeline
        return run_yolo26_pipeline(ds, in_path, px_m, area_ha, args, out_json=out_json, say=log)

    # --- 瓦片规划 ---
    # overlap 按参考分辨率换算（见 REF_PX_M）
    all_tiles = plan_tiles(ds.width, ds.height, args.tile_size, px_len_at(args.overlap, px_m))
    total_all = len(all_tiles)

    # 有数据的瓦片排前面（园区是不规则多边形，先剔除大片 NoData）
    good, blank = order_tiles_by_validity(
        ds, all_tiles, cache_path=job_dir / "tile-order.json")
    tiles = good + blank
    # 提示：本幅影像有效瓦片远少于外接矩形瓦片数
    log(f"瓦片规划：全图外接矩形 {total_all} 块，其中含有效数据 {len(good)} 块、"
        f"纯 NoData {len(blank)} 块")

    if args.limit:
        tiles = tiles[:args.limit]
        log(f"（--limit {args.limit}）本次处理 {len(tiles)} 块")
    log(f"瓦片 {args.tile_size}px、外扩 {args.overlap}px"
        f"（外扩 ≈ {args.overlap * px_m:.1f} m）")

    # --- ROI 圈选（2026-10-17 新增，R-P0-11）---
    # 两层裁剪：① 瓦片级：与 ROI 不相交的瓦片**不读盘**（提速主来源）；
    #           ② 像素级：在 process_tile 里把圈外像素置为无效（保证输出只含圈内）。
    roi_geom = None
    roi_source = None
    if getattr(args, "roi", ""):
        try:
            roi_geom, roi_info = load_roi(args.roi, ds.crs)
            if roi_geom is None:
                log(f"⚠️ ROI 无有效多边形，按全图处理：{roi_info.get('reason')}")
            else:
                roi_source = str(args.roi)
                log(f"ROI 圈选：{roi_info['n_parts']} 个多边形，"
                    f"面积 {roi_info['area_m2'] / 1e4:.2f} 公顷"
                    f"（{roi_info['src_crs']} → {ds.crs}）")
                before = len(tiles)
                tiles = tiles_in_roi(ds, tiles, roi_geom)
                log(f"ROI 裁剪瓦片：{before} → {len(tiles)} 块"
                    f"（跳过圈外 {before - len(tiles)} 块，"
                    f"省下 {(before - len(tiles)) / max(before, 1) * 100:.0f}% 的读盘与计算）")
                if not tiles:
                    log("❌ ROI 与影像无交集，请检查圈选范围是否落在影像内")
                    ds.close()
                    return 2
        except Exception as e:  # noqa: BLE001
            log(f"⚠️ ROI 加载失败，已按全图处理：{e}")
            roi_geom = None
            roi_source = None

    # --- 网格勘察 ---
    # ⚠️ ROI 保护（外部顾问提醒的暗坑）：若用户只圈了一小块、里面几乎没树，
    # 严格按 ROI 采样会让 7 块网格勘察样本不足 → 株距/方位角拟合失败。
    # 因此：采样优先 ROI 内，瓦片太少时**回退全图**；但空地检测仍严格限制在 ROI 内。
    survey_tiles = tiles
    if (roi_geom is not None and len(tiles) < max(4, args.survey_samples * 2)
            and len(good) > len(tiles)):
        survey_tiles = good
        log(f"ROI 内仅 {len(tiles)} 块瓦片，网格勘察回退到全图 {len(good)} 块采样"
            f"（保证网格拟合稳定；空地检测仍限制在 ROI 内）")

    if args.grid_from:
        # ---- 从文件读网格，跳过勘察（A/B 对比用）----
        try:
            grid = load_grid_from_file(args.grid_from)
        except Exception:
            ds.close()
            raise
        # O1：钉网格切换不同文件或参数时，更新指纹以避免复用旧网格的瓦片缓存
        fp_params["grid_from_model"] = grid_fingerprint_summary(grid)
        fp = fingerprint(str(in_path), fp_params)
        log(f"（--grid-from）含网格指纹 {fp}")
        # R6：把"取 CHM 树冠顶点"与"定全局网格"拆开，钉网格时仍加载顶点做局部相位重分类
        load_chm_tops(args, say=log, image_bounds_utm=image_bounds_utm(ds))
        log(f"网格来自 {args.grid_from}（跳过勘察）："
            f"株距 {grid.plant_pitch_m} / 行距 {grid.row_pitch_m} / "
            f"方位 {grid.row_azimuth_deg:.4f}° / 质量 {grid.quality:.3f}")
        report = {"source": "grid-from", "path": str(args.grid_from),
                  "consensus": grid.to_dict(),
                  "requested": 0, "probed": 0, "used": 0, "samples": []}
    elif (_chm_grid := grid_from_chm(args, image_bounds_utm=image_bounds_utm(ds))) is not None:
        grid, report = _chm_grid
    else:
        grid, report = survey_grid(ds, survey_tiles, px_m, sample_n=args.survey_samples,
                                   prior_pitch_m=args.prior_pitch_m,
                                   pct=args.pct, sigma=args.sigma,
                                   exg_threshold=args.exg_threshold,
                                   use_saturation=args.use_saturation,
                                   exg_lo=args.exg_lo, exg_hi=args.exg_hi,
                                   min_canopy_blob=args.min_canopy_blob,
                                   n_valid_hint=len(good),
                               target_density_per_ha=args.target_density,
                               verbose=not args.quiet)
    atomic_write_json(job_dir / "grid-survey.json", {
        "fingerprint": fp, "generated_at": datetime.now(timezone.utc).isoformat(),
        **report,
    })

    if args.grid_only:
        log("（--grid-only）网格勘察完成，跳过空地处理")
        ds.close()
        return 0

    if grid.quality < 0.15:
        log(f"⚠ 全局网格质量 {grid.quality:.3f} < 0.15，本次所有空地都会被标为"
            f"「不确定」并交人工复核。建议检查影像是否确为规整种植园。")

    r_occ_m = resolve_occupancy_radius(grid, args)
    if r_occ_m > 0:
        ov_used = ensure_occupancy_overlap(tiles, px_m, r_occ_m, args.tile_size)
        log(f"Layer 1 树位占领半径 R_occ={r_occ_m:.2f} m"
            f"（ratio={getattr(args, 'occupancy_ratio', DEFAULT_OCC_RATIO):g}），"
            f"瓦片外扩 ≥ {ov_used} px（约 {ov_used * px_m:.1f} m）")

    # --- 海拔证据（CHM + 语义分割，2026-10-15；2026-12-04 升级 Layer 0 混龄自动场）---
    elev_params = ElevationParams(
        enabled=not args.no_elevation,
        auto_chm=bool(getattr(args, "auto_chm", True)),
        core_chm=args.core_chm,
        veto_chm=args.veto_chm,
    )
    args.chm_field = None
    elevation = None
    if elev_params.enabled:
        chm_p = args.chm if args.chm else None
        seg_p = args.segment if args.segment else None
        if chm_p or seg_p:
            elevation = ElevationEvidence(chm_p, seg_p,
                                          ortho_transform=ds.transform)
            if not elevation.available:
                elevation = None
            else:
                if elev_params.auto_chm and elevation.has_chm() and chm_p:
                    args.chm_field = ChmThresholdField(chm_p, ds)
                    cs = args.chm_field.summary()
                    log(f"海拔证据：CHM=有  语义分割={'有' if elevation.has_segment() else '无'}  "
                        f"Layer 0 自动混龄适配（幼林 {cs['young_share_pct']}% · "
                        f"中龄 {cs['mid_share_pct']}% · 成熟 {cs['mature_share_pct']}%，"
                        f"救援 {cs['core_range_m'][0]}~{cs['core_range_m'][1]} m）")
                else:
                    log(f"海拔证据：CHM={'有' if elevation.has_chm() else '无'}  "
                        f"语义分割={'有' if elevation.has_segment() else '无'}  "
                        f"固定阈值 救援 {elev_params.core_chm:g} m / "
                        f"否决 {elev_params.veto_chm:g} m")
                if age_zones:
                    if elevation.has_chm() and chm_p:
                        if args.chm_field is None:
                            args.chm_field = ChmThresholdField.from_constant(
                                chm_p, ds, elev_params.core_chm, elev_params.veto_chm,
                            )
                            elev_params.auto_chm = True
                        az_st = args.chm_field.apply_age_zones(age_zones, src_crs=str(ds.crs or "EPSG:4326"))
                        ba = az_st["by_age"]
                        log(
                            f"人工树龄分区：{az_st['zones']} 块"
                            f"（大树/空地 {ba.get('mature', 0)} · 中等树 {ba.get('mid', 0)} · 小苗 {ba.get('young', 0)}），"
                            f"区内按指定树龄覆盖自动判断（覆盖 {az_st['cells']} 个 2 m 栅格）"
                        )
                    else:
                        log(f"⚠️ 已画 {len(age_zones)} 个树龄分区，但当前缺少高度图（CHM），树龄分区未生效")
                if elevation.available and not args.no_grass_recheck:
                    log("  （已启用海拔证据 → 自动跳过草地回检）")

    # --- 纯 RGB 回退时的 ExG 阈值场（世界坐标，与瓦片无关）---
    args.exg_field = build_exg_field(
        ds, args, use_elevation_seg=bool(elevation is not None and elevation.has_segment()))
    if args.exg_field is not None:
        log("无语义分割 → 结构法阈值改用世界坐标阈值场（与瓦片怎么切无关）")

    # --- 逐瓦片处理 ---
    done = skipped = failed = 0
    all_features: list[dict] = []
    # 覆盖全部类别（含本轮新增的 road/water/office）。
    # ⚠️ 若只初始化旧 4 类，下面 `if k in class_totals` 会把新增三类静默过滤掉，
    #    导致日志与 summary.by_class 漏报 road/water/office（本轮踩过）。
    class_totals = {c: 0 for c in CLASS_LABEL_CN}
    area_total = 0.0
    t_proc = time.time()

    # ---- 第 1 步：按**原始顺序**吃掉命中缓存的瓦片（与串行版完全一致）----
    # 缓存判定必须留在主进程：它要按 tiles 顺序累加，顺序变了浮点末位就会抖。
    pending: list[tuple[int, Tile]] = []
    for i, tile in enumerate(tiles, 1):
        tf = tiles_dir / f"{tile.tile_id}.json"

        # R11：命中判定走共用函数（CLI 与 sidecar 同一份，坑 70 第三次复发）。
        # 以前这里自己写 "指纹对 + status == done"，sidecar 那份漏了 status，
        # 两边各写一份的结果就是失败瓦片在桌面端永久静默缺失。
        if not args.merge_only:
            hit, cached = load_cache_hit(tf, fp, force=args.force)
            if hit:
                skipped += 1
                all_features.extend(cached.get("gaps", []))
                area_total += cached.get("stats", {}).get("area_sqm", 0.0)
                for k, v in cached.get("stats", {}).get("by_class", {}).items():
                    if k in class_totals:
                        class_totals[k] += v
                continue

        if args.merge_only:
            continue
        pending.append((i, tile))

    _raw_w = getattr(args, "workers", 1)
    workers = resolve_workers(1 if _raw_w is None else _raw_w)
    # 瓦片太少时 spawn 开销不划算（Windows 每个子进程约 1 秒），直接串行
    use_pool = workers > 1 and len(pending) >= max(4, workers * 2)

    if use_pool:
        log(f"多进程跑批：{workers} 个 worker · 待处理 {len(pending)} 个瓦片"
            f"（已命中缓存 {skipped} 个）")
        results: list[tuple] = []
        with ProcessPoolExecutor(
            max_workers=workers,
            initializer=_worker_init,
            initargs=(str(in_path), args.chm or None, args.segment or None,
                      px_m, grid, args, str(tiles_dir), elev_params, roi_geom, fp),
        ) as ex:
            futures = [ex.submit(_worker_run, t) for t in pending]
            for n, fut in enumerate(as_completed(futures), 1):
                results.append(fut.result())
                step = max(1, len(pending) // 20)
                if n % step == 0 or n == len(pending):
                    el = time.time() - t_proc
                    rate = n / el if el > 0 else 0
                    eta = (len(pending) - n) / rate if rate > 0 else 0
                    log(f"  进度 {n}/{len(pending)}（{(n/len(pending))*100:5.1f}%）"
                        f"  用时 {el:5.0f}s  预计剩余 {eta:5.0f}s")

        # 护栏 1：**严格按 tile_idx 升序**累加，保证与串行版逐位一致
        results.sort(key=lambda r: r[0])
        for _idx, tid, status, gaps, stats, err in results:
            done += 1
            if err:
                failed += 1
                log(f"  ✗ {tid} 处理失败：{err[:150]}")
                continue
            if status == "done":
                all_features.extend(gaps)
                area_total += stats.get("area_sqm", 0.0)
                for k, v in stats.get("by_class", {}).items():
                    if k in class_totals:
                        class_totals[k] += v
    else:
        # ---- 串行分支（workers=1，或瓦片太少不值得起进程池）----
        for n, (i, tile) in enumerate(pending, 1):
            tf = tiles_dir / f"{tile.tile_id}.json"
            try:
                res = process_tile(ds, tile, px_m, grid, args, tiles_dir,
                                   elevation=elevation,
                                   elev_params=elev_params,
                                   roi_geom=roi_geom)
                res["fingerprint"] = fp
                res["generated_at"] = datetime.now(timezone.utc).isoformat()
                atomic_write_json(tf, res)
                done += 1
                if res["status"] == "done":
                    all_features.extend(res["gaps"])
                    area_total += res["stats"]["area_sqm"]
                    for k, v in res["stats"]["by_class"].items():
                        if k in class_totals:
                            class_totals[k] += v
            except Exception as e:  # noqa: BLE001
                failed += 1
                log(f"  ✗ {tile.tile_id} 处理失败：{type(e).__name__}: {str(e)[:150]}")
                atomic_write_json(tf, {
                    "tile_id": tile.tile_id, "status": "failed",
                    "error": f"{type(e).__name__}: {str(e)[:300]}",
                    "fingerprint": fp,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "core": {"row": tile.row_core, "col": tile.col_core,
                             "height": tile.h_core, "width": tile.w_core},
                    "gaps": [], "stats": {},
                })
                continue

            # --- 进度输出（主进程，按原始顺序）---
            step = max(1, len(pending) // 20)
            if n % step == 0 or n == len(pending):
                el = time.time() - t_proc
                rate = n / el if el > 0 else 0
                eta = (len(pending) - n) / rate if rate > 0 else 0
                log(f"  进度 {n}/{len(pending)}（{(n/len(pending))*100:5.1f}%）"
                    f"  用时 {el:5.0f}s  预计剩余 {eta:5.0f}s"
                    f"  空地累计 {len(all_features)} 块 / {area_total:,.0f} m²")

    log(f"瓦片处理完成：新算 {done} · 命中缓存 {skipped} · 失败 {failed}"
        f"（{time.time() - t_proc:.1f} s，workers={workers if use_pool else 1}）")

    # --- 若 --merge-only 或本轮全部命中缓存，则从磁盘把结果读全 ---
    if args.merge_only or (done == 0 and skipped == len(tiles)):
        all_features, class_totals, area_total = _reload_from_disk(tiles_dir, tiles, fp)
        log(f"已从磁盘载入 {len(tiles)} 个瓦片结果，共 {len(all_features)} 块空地")

    src_crs = ds.crs
    ds.close()

    # --- 跨瓦片缝合 + 非种植区掩膜（唯一后处理入口，与桌面端 sidecar 共用）---
    # 掩膜背景：用户核实园区南部为未开发天然林/次生林，不属油棕种植区（2026-10-16）。
    all_features, class_totals, area_total = finalize_features(
        all_features, grid, args, src_crs)

    # --- 合并输出 ---
    log("-" * 78)
    log("合并整幅结果…")
    result = build_full_geojson(args, in_path, px_m, area_ha, grid, report,
                                all_features, class_totals, area_total,
                                len(tiles), total_all)
    atomic_write_json(out_json, result)
    log(f"整幅 GeoJSON 已导出：{out_json}")

    # --- 汇总 ---
    log("=" * 78)
    log(f"总耗时 {time.time()-t_start:.1f} 秒")
    log(f"瓦片：新处理 {done}，命中缓存 {skipped}，失败 {failed}（共 {len(tiles)}）")
    # 需补种 / 不可种植分开报 —— 二者语义完全不同，混在一起会误导
    # （area_total 已经是「按像素扣除不可种植后」的需补种面积）
    n_plant = sum(class_totals[k] for k in
                  (CLASS_VACANT_SLOT, CLASS_ALLEY_GAP,
                   CLASS_OPEN_PATCH, CLASS_UNCERTAIN))
    n_unp = sum(class_totals[k] for k in UNPLANTABLE_CLASSES)
    unp_area = sum(f["properties"]["area_sqm"] for f in all_features
                   if f["properties"]["class"] in UNPLANTABLE_CLASSES)
    # --- 需补种口径拆分（2026-10-17）---------------------------------------
    # 原来把所有 4 类空地加总当"需补种面积"，但 alley_gap 的语义是
    # 「正常行间缝隙、无需补种」、uncertain 是「证据不足、需人工核实」——
    # 实测这两类合计 52,534 m²，占 headline 的 14.0%。现显式拆三档。
    prio = summarize_priority([{"class": f["properties"]["class"],
                                "area_sqm": f["properties"]["area_sqm"]}
                               for f in all_features])
    def_area = prio["definite_plant"]["area_sqm"]
    def_n = prio["definite_plant"]["count"]
    log(f"需补种（确定）{def_n} 块 / {def_area:,.0f} m² "
        f"（占影像覆盖的 {def_area/(area_ha*1e4)*100:.2f}%）"
        f" ← 连片空地 + 株位空缺")
    log(f"  待复核（不确定，需人工核实）{prio['review']['count']} 块 / "
        f"{prio['review']['area_sqm']:,.0f} m²")
    log(f"  不计入（林间空隙＝正常行间缝隙）{prio['not_needed']['count']} 块 / "
        f"{prio['not_needed']['area_sqm']:,.0f} m²")
    log(f"  合计空地 {n_plant} 块 / {area_total:,.0f} m²"
        f"（旧口径：上三档之和，其中 "
        f"{(prio['review']['area_sqm'] + prio['not_needed']['area_sqm'])/max(area_total,1e-9)*100:.1f}%"
        f" 算法自述无需补种/待核实）")
    log(f"不可种植地物 {n_unp} 块 / {unp_area:,.0f} m²（已从补种面积中按像素扣除）")
    # 动态列出所有非零类别（含新增 road/water/office），不再硬编码旧 4 类
    log("按类别：" + "，".join(
        f"{CLASS_LABEL_CN[k]} {v} 块" for k, v in class_totals.items() if v))
    plant_areas = np.array([f["properties"]["area_sqm"] for f in all_features
                            if f["properties"]["class"] not in UNPLANTABLE_CLASSES])
    if plant_areas.size:
        log(f"需补种空地面积：最大 {plant_areas.max():.1f} m²，"
            f"中位 {np.median(plant_areas):.1f} m²，最小 {plant_areas.min():.1f} m²，"
            f"合计 {plant_areas.sum():.1f} m²")
    log(f"网格：株距 {grid.plant_pitch_m:.2f} m  行距 {grid.row_pitch_m:.2f} m  "
        f"错行角 {grid.skew_angle_deg:.1f}°  质量 {grid.quality:.3f}  方法 {grid.method}")
    log("=" * 78)
    return 0


def _reload_from_disk(tiles_dir: Path, tiles: list[Tile], fp: str
                      ) -> tuple[list[dict], dict, float]:
    """把磁盘上所有有效瓦片结果载入内存（用于 --merge-only 与全命中缓存的场景）。"""
    feats: list[dict] = []
    counts = {c: 0 for c in CLASS_LABEL_CN}   # 含新增三类，避免被 `if k in counts` 过滤
    area = 0.0
    for t in tiles:
        hit, obj = load_cache_hit(tiles_dir / f"{t.tile_id}.json", fp)
        if not hit:
            continue
        feats.extend(obj.get("gaps", []))
        area += obj.get("stats", {}).get("area_sqm", 0.0)
        for k, v in obj.get("stats", {}).get("by_class", {}).items():
            if k in counts:
                counts[k] += v
    return feats, counts, area


# ---------------------------------------------------------------------------
# ROI 圈选裁剪（2026-10-17 新增，需求 R-P0-11）
#
# 与 `--forest-mask` 的区别（很容易混淆，务必分清）：
#   · `--forest-mask` ：「这里**不算**」—— 把已判出的空地改判为非种植区；
#   · `--roi`          ：「**只算**这里」—— 圈外瓦片直接跳过，圈外不产出要素。
# 两者可同时使用：先按 ROI 限制范围，再在范围内扣掉非种植区。
# ---------------------------------------------------------------------------
def _read_kml_polygons(p: Path) -> list:
    """从 KML 里抠出所有多边形环。

    ⚠️ 简化处理：`<innerBoundaryIs>`（洞）也会被当成独立多边形。
    对 ROI 用途（取并集当"只算这里"的范围）影响可忽略，不做严格拓扑。
    """
    import xml.etree.ElementTree as ET
    from shapely.geometry import Polygon

    polys = []
    try:
        root = ET.parse(p).getroot()
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"KML 解析失败：{e}") from e

    for node in root.iter():
        if not node.tag.endswith("coordinates"):
            continue
        txt = (node.text or "").strip()
        if not txt:
            continue
        ring = []
        for tok in txt.split():
            parts = tok.split(",")
            if len(parts) >= 2:
                try:
                    ring.append((float(parts[0]), float(parts[1])))
                except ValueError:
                    continue
        if len(ring) >= 4:
            polys.append(Polygon(ring))
    return polys


def load_roi(path: str, dst_crs) -> tuple[object | None, dict]:
    """读取 ROI 多边形（`.geojson` / `.kml`），并转换到影像 CRS。

    返回 `(shapely 几何 或 None, 元信息字典)`。
    """
    from shapely.geometry import shape as _shape
    from shapely.ops import transform as _shp_transform, unary_union
    from pyproj import Transformer as _Tr

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"ROI 文件不存在：{p}")

    suffix = p.suffix.lower()
    src_crs = "EPSG:4326"
    if suffix == ".kml":
        polys = _read_kml_polygons(p)
    else:
        gj = json.loads(p.read_text(encoding="utf-8"))
        if gj.get("type") == "FeatureCollection":
            feats = gj.get("features", [])
        elif gj.get("type") == "Feature":
            feats = [gj]
        else:
            feats = [{"geometry": gj}]
        polys = []
        for f in feats:
            geom = f.get("geometry") or f
            try:
                g = _shape(geom)
            except Exception:  # noqa: BLE001
                continue
            if not g.is_empty:
                polys.append(g)
        # GeoJSON 可能带投影 crs 成员（旧规范）；认不出就按 4326。
        # ⚠️ 原来只认 3857 / 32649 / 32650 / 4326 四个写死的代码：别的 UTM 带
        #    （如马来半岛 32647）的 ROI 会被静默当成经纬度，裁出空区域（执行单 14.5）。
        src_crs = _geojson_src_crs(gj)

    if not polys:
        return None, {"ok": False, "reason": "文件中没有有效多边形"}

    geom = unary_union(polys)
    if str(dst_crs) != src_crs:
        geom = _shp_transform(
            _Tr.from_crs(src_crs, dst_crs, always_xy=True).transform, geom)
    if not geom.is_valid:
        geom = geom.buffer(0)

    # 面积按工作投影（米）算：影像是经纬度时 geom.area 是"平方度"，日志会显示 0.00 公顷。
    # 块数数的是多边形块，不是要素数 —— 桌面端多块检测范围存成一个 MultiPolygon 要素。
    area_m2 = float(geom.area)
    try:
        from pyproj import CRS as _CRS
        if _CRS.from_user_input(dst_crs).is_geographic:
            area_m2 = float(_shp_transform(
                _Tr.from_crs(dst_crs, work_crs(), always_xy=True).transform, geom).area)
    except Exception:  # noqa: BLE001 —— 只影响日志里的面积，不影响裁剪
        pass
    return geom, {
        "ok": True,
        "source": str(p),
        "src_crs": src_crs,
        "n_parts": sum(len(getattr(g, "geoms", [g])) for g in polys),
        "area_m2": area_m2,
    }


def _tile_hits_roi(ds, tile: Tile, roi_geom) -> bool:
    """瓦片 core 区是否与 ROI 相交。

    **必须在读取栅格之前调用** —— 不相交就不读磁盘，这是 ROI 提速的主要来源。
    """
    from shapely.geometry import box as _box

    win = rasterio.windows.Window(
        tile.col_core, tile.row_core, tile.w_core, tile.h_core)
    left, bottom, right, top = rasterio.windows.bounds(win, ds.transform)
    return _box(left, bottom, right, top).intersects(roi_geom)


def tiles_in_roi(ds, tiles: list[Tile], roi_geom) -> list[Tile]:
    """过滤出与 ROI 相交的瓦片。

    **必须在读取栅格之前调用** —— 不相交的瓦片连磁盘 IO 都不发生，
    这是 ROI 提速的主要来源（全量 528 块 → 圈选后通常只剩几十块）。
    """
    return [t for t in tiles if _tile_hits_roi(ds, t, roi_geom)]


def _roi_mask_for(roi_geom, win_buf, ds, shape) -> np.ndarray:
    """把 ROI 栅格化到当前瓦片窗口（含外扩），返回 bool 掩膜。"""
    from rasterio.features import rasterize as _rasterize
    from rasterio.windows import transform as _win_transform

    tr = _win_transform(win_buf, ds.transform)
    m = _rasterize([(roi_geom, 1)], out_shape=shape, transform=tr,
                   fill=0, all_touched=True, dtype="uint8")
    return m.astype(bool)


# ============================================================================
# 跨瓦片缝合 + 统一后处理（2026-11-04）
# ============================================================================
PLANTABLE_GAP_CLASSES = (CLASS_VACANT_SLOT, CLASS_ALLEY_GAP,
                         CLASS_OPEN_PATCH, CLASS_UNCERTAIN)


def stitch_seams(features: list[dict], grid: GridModel, args, src_crs
                 ) -> tuple[list[dict], dict]:
    """把各瓦片的跨缝碎块（``_seam``）全局缝合，并在完整几何上重新分类。

    为什么必须有（评审文档 2026-10-29 缺陷 A / A′）
    ------------------------------------------
    瓦片向外扩 overlap 读取（防止形态学运算在边缘失真），旧做法又按质心判归属、几何
    原样保留 —— 比外扩带宽的空地会被相邻两块瓦片**各输出一次**，重叠带算两遍；
    同一片地被切成两块后还**各自分类**，出现"一片地两个结论"。

    做法
    ----
    1. 瓦片阶段只保留 core 内几何（``_own_core``），被切开的打 ``_seam``；
    2. 这里把碎块按组 union：空地四类**不分类别**一起合（否则修不掉跨缝矛盾标签），
       道路 / 水体 / 办公区各自合；
    3. 合并结果过 ``min_area``（瓦片阶段碎块不过门槛，两半各 20 m² 的 40 m² 空地不能丢）；
    4. 空地在合并后的完整几何上**重新分类**（``classify_gaps`` 只依赖几何与全局网格）。

    单块碎块（没和任何邻居合并，例如贴着影像外边缘）原样保留，ID 与分类不变。
    合并产生的新要素 ID = 面积最大那块碎块的瓦片号 + ``-S`` 序号，并记 ``seam_pieces``。
    """
    from shapely.ops import unary_union
    from shapely.strtree import STRtree

    to_utm = Transformer.from_crs(src_crs, work_crs(), always_xy=True)

    def fwd(x, y, z=None):
        return to_utm.transform(x, y)

    kept: list[dict] = []
    groups: dict[str, list[dict]] = {}
    for f in features:
        pr = f["properties"]
        if not pr.get("_seam"):
            kept.append(f)
            continue
        key = "gap" if pr["class"] in PLANTABLE_GAP_CLASSES else pr["class"]
        groups.setdefault(key, []).append(f)

    stitched: list[dict] = []
    info = {"seam_pieces": 0, "merged": 0, "merged_from": 0, "dropped_small": 0, "welded": 0}
    seq: dict[str, int] = {}
    # R17：焊接半径换算到源坐标系（经纬度时 1 mm ≈ 9e-9°）；空地焊接点不能压到不可种植地物上
    from pyproj import CRS as _CRS
    try:
        _geo = _CRS.from_user_input(src_crs).is_geographic
    except Exception:  # noqa: BLE001
        _geo = True
    weld_eps = WELD_RADIUS_M / 111_320.0 if _geo else WELD_RADIUS_M
    unplantable_geoms = [shape(f["geometry"]) for f in features
                         if f["properties"].get("class") in UNPLANTABLE_CLASSES]
    for key in sorted(groups):
        fs = groups[key]
        info["seam_pieces"] += len(fs)
        pieces = [shape(f["geometry"]) for f in fs]
        tree = STRtree(pieces)
        merged = unary_union(pieces)
        parts = _polygon_parts(merged)     # 同 _own_core：修复后不丢 MultiPolygon 里的任何一块
        # R17：点接触的"瓣"焊成一块，面积门槛与分类都按合并后的整体判
        parts, n_weld = _weld_point_contacts(
            parts, weld_eps, unplantable_geoms if key == "gap" else None)
        info["welded"] += n_weld
        new_items: list[tuple[str, object, object, float, int]] = []
        for m in parts:
            m_utm = shp_transform(fwd, m)
            area = float(m_utm.area)
            if area < args.min_area:
                info["dropped_small"] += 1
                continue
            idx = sorted(int(i) for i in tree.query(m)
                         if m.covers(pieces[int(i)].representative_point()))
            if len(idx) == 1:
                f0 = fs[idx[0]]
                props = {k: v for k, v in f0["properties"].items() if k != "_seam"}
                stitched.append({**f0, "properties": props})
                continue
            info["merged"] += 1
            info["merged_from"] += len(idx)
            owner = max(idx, key=lambda i: (fs[i]["properties"]["area_sqm"],
                                            fs[i]["properties"]["gap_id"]))
            tid = fs[owner]["properties"]["gap_id"].rsplit("-", 1)[0]
            seq[tid] = seq.get(tid, 0) + 1
            new_items.append((f"{tid}-S{seq[tid]:04d}", m, m_utm, area, len(idx)))

        if key == "gap" and new_items:
            labels = classify_gaps(
                [gap_geometry(mu, gid, a) for gid, _m, mu, a, _k in new_items], grid,
                **classify_kwargs(args))
            lab_by = {lab["gap_id"]: lab for lab in labels}
            for gid, m, mu, a, k in new_items:
                feat = _gap_feature(gid, mu, a, lab_by[gid], m)
                feat["properties"]["seam_pieces"] = k
                stitched.append(feat)
        else:
            for gid, m, mu, a, k in new_items:
                feat = _unplantable_feature(gid, mu, a, key, m)
                feat["properties"]["seam_pieces"] = k
                stitched.append(feat)

    # 确定性顺序：完整要素保持瓦片顺序；缝合要素按面积降序（同面积按 ID）
    stitched.sort(key=lambda f: (-f["properties"]["area_sqm"], f["properties"]["gap_id"]))
    return kept + stitched, info


# 周期图对比度下限：随机点约 8，真实三角形种植园实测 ~1,000；低于此值说明不是规整种植，退回旧勘察
LATTICE_MIN_CONTRAST = 50.0
# 局部相位：空地周围多大范围内的树冠顶点参与定相位、至少要多少个、相干度下限
LATTICE_RADIUS_M = 40.0
LATTICE_MIN_TOPS = 12
LATTICE_MIN_COHERENCE = 0.2
# R14：落在影像范围内的树冠顶点少于这个数，就认为 CHM 属于别的地块
CHM_GRID_MIN_TOPS = 200

# ---- R13：单圆失败的大空地改用「世界坐标锚定的 80 m 单元」分别定相位 ----
# 尺寸的唯一真值在 grid_prior（见该处注释），这里只算邻域半径。
LATTICE_CELL_RADIUS_M = 40.0 * np.sqrt(2.0) + 40.0
LATTICE_COHERENCE_ALPHA = 0.01


def lattice_coherence_threshold(n: int) -> float:
    """局部门槛随支撑点数缩放（R2 第 3 条 / R13 第 1 条指定复用）。

    纯随机点通过固定 0.2 门槛的概率：N=12 时 40%、N=20 时 20%。
    用 Rayleigh 分布的分位数 ``sqrt(ln(1/α)/(2N))``（α=1%）把假阳性压到 1%：
    N=12 → 0.438、N=31 → 0.273、N=65 → 0.188（此时取下限 0.2）。
    """
    return max(LATTICE_MIN_COHERENCE,
               float(np.sqrt(np.log(1.0 / LATTICE_COHERENCE_ALPHA)
                             / (2.0 * max(int(n), 1)))))


def downgrade_borrowed_slot(lab: dict, slot_trusted: bool) -> dict:
    """R18：借来的相位不足以支撑「株位空缺」判定 → 改判「不确定」。

    执行单 8.3 第 1 项：`vacant_slot` 意味着"这个格点上缺了一棵树"，只有在
    本块周围能求出**规整的局部格网**时才成立。单圆相位成功（``local``）、
    或分类所用单元自己求出相位且相干度过门槛（``cells`` / ``own``）才算可信；
    腹地单元的相位是从邻近可信单元**借**来的（``nearest``），或干脆退回
    全局原点（``global``），此时"质心贴近格点"只是外推出来的巧合。

    只改类别相关字段：面积、几何、证据分、格号一律不动（决策要求面积不变）。
    """
    if slot_trusted or lab.get("class") != CLASS_VACANT_SLOT:
        return lab
    out = dict(lab)
    out["class"] = CLASS_UNCERTAIN
    out["class_label"] = CLASS_LABEL_CN[CLASS_UNCERTAIN]
    out["class_semantics"] = CLASS_SEMANTICS[CLASS_UNCERTAIN]
    out["class_confidence"] = 0.0
    out["class_reason"] = "周围种植不规整，无法确认缺株位置（本块只有借来的格网相位）"
    return out


def _lattice_cells_for_gap(g_utm, kd, tops, pitch: float, row: float,
                           skew: float, az: float, to_ll) -> list[dict]:
    """R13：把一块空地按 UTM 80 m 整数倍网格切单元，逐单元求相位。

    单元边界取**世界坐标**（不是瓦片、也不是多边形形状），所以同一块地
    无论瓦片怎么切，单元划分与相位都完全一致（验收 3）。
    返回每单元的 dict，含 ``cell`` / ``ctr`` / ``rect_utm`` / ``rect_lonlat`` /
    ``origin_utm`` / ``origin_lonlat`` / ``coherence`` / ``support`` / ``source``。
    ``rect_lonlat`` 是单元四角严格投影回经纬度后的外接矩形，供前端
    （只有局部等距近似、没有 UTM 变换）按单元裁剪排坑。
    """
    minx, miny, maxx, maxy = g_utm.bounds
    cells: list[dict] = []
    i0, i1 = int(np.floor(minx / LATTICE_CELL_M)), int(np.floor(maxx / LATTICE_CELL_M))
    j0, j1 = int(np.floor(miny / LATTICE_CELL_M)), int(np.floor(maxy / LATTICE_CELL_M))
    for i in range(i0, i1 + 1):
        for j in range(j0, j1 + 1):
            x0, y0 = i * LATTICE_CELL_M, j * LATTICE_CELL_M
            x1, y1 = x0 + LATTICE_CELL_M, y0 + LATTICE_CELL_M
            rect_utm = shp_box(x0, y0, x1, y1)
            if not g_utm.intersects(rect_utm):
                continue
            ctr = np.array([x0 + LATTICE_CELL_M / 2, y0 + LATTICE_CELL_M / 2])
            idx = kd.query_ball_point(ctr, LATTICE_CELL_RADIUS_M)
            n = len(idx)
            res = (lattice_phase_origin(tops[idx], pitch, row, skew, az, ref=ctr)
                   if n >= LATTICE_MIN_TOPS else None)
            coh = float(res[1]) if res else 0.0
            ok = res is not None and coh >= lattice_coherence_threshold(n)
            origin = np.asarray(res[0]) if ok else None
            corners = [to_ll.transform(px, py) for px, py in
                       ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
            cells.append({
                "cell": [i, j],
                "ctr": ctr,
                "rect_utm": rect_utm,
                "rect_lonlat": [min(float(c[0]) for c in corners),
                                min(float(c[1]) for c in corners),
                                max(float(c[0]) for c in corners),
                                max(float(c[1]) for c in corners)],
                "origin_utm": origin,
                "origin_lonlat": (to_ll.transform(float(origin[0]), float(origin[1]))
                                  if origin is not None else None),
                "coherence": coh,
                "support": n,
                "source": "own" if ok else None,
            })
    return cells


def image_bounds_utm(ds) -> tuple[float, float, float, float] | None:
    """影像四角 → UTM 49N 外接矩形（R14，CLI 与 sidecar 共用）。

    用 ``rasterio.warp.transform_bounds`` 而不是只转左下 / 右上两个点：
    带旋转 / 跨带时四角变换后的外接矩形才是真正的覆盖范围。
    """
    from rasterio.warp import transform_bounds

    if ds.crs is None:
        return None
    try:
        vals = transform_bounds(ds.crs, work_crs(), *ds.bounds)
        return (float(vals[0]), float(vals[1]), float(vals[2]), float(vals[3]))
    except Exception:  # noqa: BLE001 —— 约定检查只警告，不能让主流程挂掉
        return None


def check_evidence_inputs(ds, args) -> list[str]:
    """启动时的输入约定检查（R14 第 2 条），返回警告文本（**只警告、不中断**）。

    `ElevationEvidence` 写明的约定：正射影像 / CHM / 分割图**同坐标系、范围覆盖**，
    只是分辨率不同。约定外的输入以前完全静默：
      · CHM 是别的地块的 → 逐瓦片融合读不到（无害），但全园格网却用它定出来
        （R14 的主症状：所有空地按别人家的株距 / 方位分类、放样）；
      · 分割图覆盖不全 → 同一块地在"窗口部分落在图外"与"完全在图外"两种
        瓦片切法下结果不同；
      · 坐标系不同 → 证据配准失效。
    本函数只负责**发现**，输出方式由调用方决定：CLI 打日志，sidecar 发 W1005。
    容差 = 1 个证据图像素（CRS 不同时退化为 1 个影像像素）。
    """
    import rasterio
    from pyproj import CRS
    from rasterio.warp import transform_bounds

    out: list[str] = []
    if ds.crs is None:
        return out
    for label, path in (("CHM", getattr(args, "chm", "")),
                        ("分割图", getattr(args, "segment", ""))):
        if not path or not Path(path).exists():
            continue
        try:
            with rasterio.open(path) as ev:
                ev_crs = ev.crs
                if ev_crs is None and label == "分割图":
                    # `elevation.ElevationEvidence` 的既有约定（:157）：分割图
                    # 没有内嵌 CRS 时按 `segment_crs` 补齐（默认 EPSG:4326，
                    # 与正射影像同）。本园 segment.tif 正是这个形态（靠 .tfw
                    # 定位 + 默认 CRS），不能每次跑都误报一条警告。
                    ev_crs = getattr(args, "segment_crs", None) or ds.crs
                if ev_crs is None:
                    out.append(f"{label} 没有坐标系信息，无法与正射影像对齐：{path}")
                    continue
                try:
                    same_crs = CRS.from_user_input(ev_crs).equals(
                        CRS.from_user_input(ds.crs), ignore_axis_order=True)
                except Exception:  # noqa: BLE001
                    same_crs = str(ev_crs) == str(ds.crs)
                if not same_crs:
                    out.append(f"{label} 与正射影像坐标系不同"
                               f"（{ev_crs} vs {ds.crs}）：{path}")
                try:
                    eb = transform_bounds(ev_crs, ds.crs, *ev.bounds)
                except Exception:  # noqa: BLE001
                    eb = ev.bounds
                src = ev if same_crs else ds
                tol_x = abs(src.transform.a) if src.transform else 0.0
                tol_y = abs(src.transform.e) if src.transform else 0.0
                ob = ds.bounds
                if (eb[0] > ob.left + tol_x or eb[1] > ob.bottom + tol_y
                        or eb[2] < ob.right - tol_x or eb[3] < ob.top - tol_y):
                    out.append(
                        f"{label} 没有覆盖整幅影像（证据图 "
                        f"{tuple(round(float(v), 6) for v in eb)} vs 影像 "
                        f"{tuple(round(float(v), 6) for v in ob)}）：{path}")
        except Exception as e:  # noqa: BLE001
            out.append(f"{label} 读取失败，约定检查跳过：{type(e).__name__}: {e}")
    return out


def load_chm_tops(args, say=None, image_bounds_utm=None) -> np.ndarray | None:
    """R6：只要 CHM 可用就提取并裁剪树冠顶点，供全局周期图与局部相位共用。"""
    say = say or log
    chm = getattr(args, "chm", None)
    if getattr(args, "no_elevation", False) or not chm or not Path(chm).exists():
        args._lattice_tops = None
        return None
    tops = chm_tree_tops(chm, work_crs())
    if image_bounds_utm is not None:
        x0, y0, x1, y1 = image_bounds_utm
        before = len(tops)
        if before:
            keep = ((tops[:, 0] >= x0) & (tops[:, 0] <= x1)
                    & (tops[:, 1] >= y0) & (tops[:, 1] <= y1))
            tops = tops[keep]
        if len(tops) < CHM_GRID_MIN_TOPS:
            say(f"CHM 与影像不重叠：落在影像范围内的树冠顶点 {len(tops):,}/{before:,} "
                f"< {CHM_GRID_MIN_TOPS}，退回 RGB 网格勘察"
                f"（请检查 --chm / chm_path 是否指向本园区的高度图：{chm}）")
            args._lattice_tops = None
            return None
        if len(tops) < before:
            say(f"CHM 树冠顶点按影像范围裁剪：{before:,} → {len(tops):,} 个"
                "（影像外的顶点属于别的地块，不参与本次格网估计）")
    args._lattice_tops = tops
    return tops


# R10（执行单 15.9 ④）：全局株距 / 方位取哪个估计。
#   "coherent" = 全园相干周期图（lattice_from_tops，现状）；
#   "windowed" = 逐方向拟合（窗口内相干、窗口间非相干，lattice_direction_fit）。
# 合成多块随机相位上 windowed 误差小一个量级，但真实园区要以全幅 A/B + 大疆树心为准，
# 结论与数字见执行单 15.9。两种估计都会写进 grid-survey.json，便于日后在别的园区复核。
LATTICE_ESTIMATOR = "coherent"


def resolve_occupancy_radius(grid: GridModel | None, args) -> float:
    """Layer 1 树位占领半径（m），CLI 与 sidecar 共用。"""
    if getattr(args, "no_canopy_occupancy", False):
        return 0.0
    ratio = float(getattr(args, "occupancy_ratio", DEFAULT_OCC_RATIO) or 0.0)
    if ratio <= 0.0:
        return 0.0
    pitch = float(getattr(grid, "plant_pitch_m", 0.0) or 0.0) if grid is not None else 0.0
    if not (5.0 <= pitch <= 13.0):
        pitch = lattice_prior_pitch(args)
    return float(np.clip(ratio * pitch, OCC_RADIUS_MIN_M, OCC_RADIUS_MAX_M))


def ensure_occupancy_overlap(tiles: list[Tile], px_m: float, r_occ_m: float,
                             tile_size: int) -> int:
    """保证每个瓦片读取外扩 ≥ R_occ + 3.0 m（防止瓦片边界裁断幼树导致占领圆盘缺失）。"""
    if r_occ_m <= 0.0 or px_m <= 0.0:
        return max((t.overlap for t in tiles), default=0)
    need_px = min(max(1, tile_size // 4), int(np.ceil((r_occ_m + 3.0) / px_m)))
    for t in tiles:
        if t.overlap < need_px:
            t.overlap = need_px
    return max((t.overlap for t in tiles), default=need_px)


def lattice_prior_pitch(args) -> float:
    """R9：周期图株距搜索范围的中心。

    用户改了 ``--prior-pitch-m`` 就用它；否则改了 ``--target-density``（设计密度）就按等边三角形
    换算（密度 = 1e4 / (株距² · sin60°)）；都是默认值时用默认先验 8.45 m。
    """
    prior = float(getattr(args, "prior_pitch_m", None) or DEFAULT_PRIOR_PITCH_M)
    dens = getattr(args, "target_density", None)
    if (prior == DEFAULT_PRIOR_PITCH_M and dens and dens > 0
            and dens != DEFAULT_TARGET_DENSITY_PER_HA):
        prior = float(np.sqrt(1e4 / (dens * np.sin(np.radians(60.0)))))
    return prior


def fit_chm_lattice(tops: np.ndarray, prior_pitch_m: float
                    ) -> tuple[dict | None, dict | None, str | None, str | None]:
    """周期图估格网 + 模型检验（R9 / R2 第 1 条）。``grid_from_chm`` 与测试共用。

    返回 ``(周期图结果, 逐方向拟合, 拒绝原因, 检验明细)``；拒绝原因为 None 表示采用。依次检查：
    点数 → 峰是否卡在先验 ±15% 的搜索边缘（R9）→ 周期性对比度 → 三个方向是否等距、互成 60°（R2）。
    任何一步不过都退回旧勘察 —— 宁可退回，也不要把正方形 / 等腰园区当成等边三角形整园错位。
    """
    lat = lattice_from_tops(tops, prior_pitch_m=prior_pitch_m)
    if lat is None:
        return None, None, "CHM 树冠顶点不足 200 个，无法估周期图", None
    if lat["at_edge"]:
        lo, hi = lat["pitch_range"]
        return lat, None, (f"株距超出先验范围（以 {prior_pitch_m:.2f} m 为中心 ±{PITCH_SEARCH_FRAC:.0%}"
                           f" 搜索 {lo:.2f}~{hi:.2f} m，周期图峰卡在边缘 {lat['pitch']:.2f} m）"), None
    if lat["contrast"] < LATTICE_MIN_CONTRAST:
        return lat, None, (f"CHM 周期图对比度不足（{lat['contrast']:.0f} < "
                           f"{LATTICE_MIN_CONTRAST:g}）"), None
    fit = lattice_direction_fit(tops, lat["row"], lat["azimuth_deg"])
    ok, why = check_equilateral(fit)
    if not ok:
        return lat, fit, f"逐方向拟合不支持等边三角种植：{why}", why
    return lat, fit, None, why


def grid_from_chm(args, say=None, image_bounds_utm=None) -> tuple[GridModel, dict] | None:
    """用 CHM 树冠顶点的二维周期图估全局格网参数（2026-11-04；CLI 与 sidecar 共用）。

    旧勘察（RGB 抽 7 块瓦片拟合树心）与真实树位完全不相关（见 grid_prior 里
    "CHM 树冠顶点 → 周期图格网" 一节的实测）。有 CHM 时用本函数；没有 CHM、或周期性不够强
    （不是规整种植园）时返回 None，调用方退回旧勘察。

    全局原点只作兜底与前端锚点：园区分块种植、各块相位不同，真正用于分类与放样的是
    ``finalize_features`` 里每块空地自己的局部相位。顶点数组挂在 ``args._lattice_tops`` 上复用。

    R14：``image_bounds_utm`` 是**本次输入影像**的 UTM 外接矩形（由共用函数
    `image_bounds_utm(ds)` 算）。只保留落在其中的树冠顶点；剩得太少就说明这张
    CHM 属于别的地块，退回旧勘察。有 ROI 时仍然传整幅影像范围（样本越多越稳）。
    """
    say = say or log
    tops = load_chm_tops(args, say=say, image_bounds_utm=image_bounds_utm)
    if tops is None:
        return None
    lat, dirfit, why_reject, why_check = fit_chm_lattice(tops, lattice_prior_pitch(args))
    if why_reject is not None:
        # R2 × R6：CHM 被模型检验 / 卡边 / 低对比度拒绝后，清空 _lattice_tops，
        # 防止后续 relabel_with_local_lattice() 对退回先验/RGB 的整园继续启用局部相位并抬高局部质量。
        args._lattice_tops = None
        say(f"{why_reject}，退回 RGB 网格勘察")
        return None
    say(f"模型检验（逐方向拟合，{dirfit['windows']} 个 {DIRFIT_WINDOW_M:g} m 窗口）：{why_check} → 等边三角种植")
    if LATTICE_ESTIMATOR == "windowed":
        pitch, row, az = dirfit["pitch"], dirfit["row"], dirfit["azimuth_deg"]
        skew = pitch / 2.0
    else:
        pitch, row, skew, az = lat["pitch"], lat["row"], lat["skew"], lat["azimuth_deg"]
    ref = np.median(tops, axis=0)
    origin, _coh = lattice_phase_origin(tops, pitch, row, skew, az, ref=ref)
    # 质量 = 局部相干度的中位数（每 160 m 抽一个 80 m 窗口）：全局相干度会被分块相位拉低，不代表格网本身好坏
    from scipy.spatial import cKDTree
    kd = cKDTree(tops)
    cohs = []
    lo, hi = tops.min(axis=0), tops.max(axis=0)
    for x in np.arange(lo[0], hi[0], 160.0):
        for y in np.arange(lo[1], hi[1], 160.0):
            idx = kd.query_ball_point((x, y), 40.0)
            if len(idx) >= LATTICE_MIN_TOPS:
                cohs.append(lattice_phase_origin(tops[idx], pitch, row, skew, az, ref=(x, y))[1])
    q = float(np.median(cohs)) if cohs else 0.3
    grid = GridModel(
        plant_pitch_m=pitch, row_pitch_m=row, skew_offset_m=skew,
        origin_x_m=float(origin[0]), origin_y_m=float(origin[1]), row_azimuth_deg=az,
        quality=q, method=PERIODOGRAM_METHOD, density_per_ha=1e4 / (pitch * row),
        node_count=int(len(tops)), regularity=q,
        notes=(f"CHM 树冠顶点 {len(tops)} 个的二维周期图（对比度 {lat['contrast']:.0f}）；"
               f"相位按每块空地周围 {LATTICE_RADIUS_M:g} m 内的顶点单独求（局部相干度中位 {q:.2f}）"),
    )
    say(f"格网（CHM 周期图）：株距 {pitch:.3f} m / 行距 {row:.3f} m / 方位 {az:.3f}° / "
        f"对比度 {lat['contrast']:.0f} / 局部相干度中位 {q:.2f}（{len(tops):,} 个树冠顶点）")
    # R5：补全 consensus，与 survey_grid 同构，确保 --grid-only → --grid-from 可往返读取
    report = {"source": PERIODOGRAM_METHOD, "tops": int(len(tops)),
              "contrast": round(lat["contrast"], 1), "local_coherence_median": round(q, 3),
              "pitch_search_m": [round(v, 3) for v in lat["pitch_range"]],
              "direction_fit": {"spacings_m": [round(v, 4) for v in dirfit["spacings"]],
                                "angles_deg": [round(v, 3) for v in dirfit["angles_deg"]],
                                "pitch_m": round(dirfit["pitch"], 4),
                                "azimuth_deg": round(dirfit["azimuth_deg"], 3),
                                "windows": int(dirfit["windows"])},
              "consensus": grid.to_dict(),
              "requested": 0, "probed": 0, "used": int(len(tops)), "samples": []}
    return grid, report


def fill_cell_nearests(cells: list[dict], pool: list[tuple], to_ll) -> list[dict]:
    """R13 第 2 条：没有可信相位的单元**沿用最近的可信单元原点**。

    先在同一块空地内找（``cells`` 里 source="own" 的），再向外找
    （``pool`` = 其它空地算出的可信单元）。株距 / 方位全园一致，相位可以
    外推（参数误差 0.2% × 100 m = 0.2 m，可接受）。
    ``pool`` 由调用方在**所有**空地算完 own 之后汇总，避免要素顺序依赖
    —— 否则两种瓦片切法（要素顺序不同）会给出不同结果。

    ``pool`` 的元素是 ``(单元中心, 原点)`` 或 ``(单元中心, 原点, 相干度)``。R2 第 2 条：
    每个单元记下 ``origin_coherence`` = 给出这个原点的单元的相干度，作为该相位的局部质量。
    """
    trusted = [cc for cc in cells if cc["origin_utm"] is not None]
    for cc in cells:
        if cc["origin_utm"] is not None:
            cc["source"] = "own"
            cc["origin_coherence"] = float(cc["coherence"])
            continue
        near = (min(trusted, key=lambda t: np.linalg.norm(t["ctr"] - cc["ctr"]))
                if trusted else None)
        if near is not None:
            cc["origin_utm"] = np.asarray(near["origin_utm"])
            cc["origin_lonlat"] = near["origin_lonlat"]
            cc["origin_coherence"] = float(near["coherence"])
        elif pool:
            best = min(pool, key=lambda t: np.linalg.norm(t[0] - cc["ctr"]))
            po = best[1]
            cc["origin_utm"] = np.asarray(po)
            cc["origin_lonlat"] = to_ll.transform(float(po[0]), float(po[1]))
            if len(best) > 2 and best[2] is not None:
                cc["origin_coherence"] = float(best[2])
        cc["source"] = "nearest" if cc["origin_utm"] is not None else None
    return [cc for cc in cells if cc["origin_utm"] is not None]


def relabel_with_local_lattice(features: list[dict], grid: GridModel, args, src_crs,
                               say=None) -> list[dict]:
    """每块空地用**它周围**的树冠顶点单独定格网相位，再按这张局部格网重新分类。

    2026-11-04：单圆（质心为心、半径 = 最远顶点 + 40 m）成功 → ``lattice_phase="local"``。
    2026-11-10 R13：单圆失败的大块 / 狭长空地（半径 200~520 m，圆里混了几个相位不同的
    种植块 → 相干度被拉低）改用**世界坐标锚定的 80 m 单元**分别定相位，
    ``lattice_phase="cells"`` + ``lattice_cells``；腹地无可信相位的单元沿用最近
    可信单元的原点。已是 local 的空地行为**完全不变**（执行单 R13 第 4 条）。
    分类判据不变（``classify_gaps``），变的只是"格点在哪"。
    """
    import dataclasses as _dc

    import shapely as _shp
    from scipy.spatial import cKDTree

    say = say or log
    tops = getattr(args, "_lattice_tops", None)
    if getattr(grid, "method", None) == METHOD_PRIOR_FALLBACK:
        say("局部格网相位：全局网格已回落先验，沿用全局格网相位")
        return features
    if tops is None or len(tops) == 0:
        say("局部格网相位：无可用 CHM 树冠顶点，沿用全局格网相位")
        return features
    kd = cKDTree(tops)
    to_utm = Transformer.from_crs(src_crs, work_crs(), always_xy=True)
    to_ll = Transformer.from_crs(work_crs(), src_crs, always_xy=True)
    pitch, row, skew, az = (grid.plant_pitch_m, grid.row_pitch_m,
                            grid.skew_offset_m, grid.row_azimuth_deg)
    n_local = n_cells = n_global = n_few = n_demoted = 0
    out: list = [None] * len(features)
    pending: list[tuple] = []

    def _emit(k, f, pr, g_utm, area, g_loc, extra, slot_trusted: bool = True):
        nonlocal n_demoted
        lab0 = classify_gaps([gap_geometry(g_utm, pr["gap_id"], area)], g_loc,
                             **classify_kwargs(args))[0]
        # R18：只有 local 或「自己所在单元 own 且过门槛」的相位，才允许判株位空缺
        lab = downgrade_borrowed_slot(lab0, slot_trusted)
        if lab is not lab0:
            n_demoted += 1
        keep = {kk: pr[kk] for kk in ("seam_pieces", "mask_split", "road_split") if kk in pr}
        feat = _gap_feature(pr["gap_id"], g_utm, area, lab,
                            _shp.geometry.shape(f["geometry"]),
                            lattice_phase=extra.get("lattice_phase"))
        feat["properties"].update(keep)
        feat["properties"].update(extra)
        out[k] = feat

    # ---- 阶段 1：单圆；成功的直接出 local，失败的记录下来走分单元 ----
    for k, f in enumerate(features):
        pr = f["properties"]
        if pr["class"] not in PLANTABLE_GAP_CLASSES:
            out[k] = f
            continue
        g_utm = shp_transform(lambda x, y, z=None: to_utm.transform(x, y), shape(f["geometry"]))
        c = np.array(g_utm.centroid.coords[0])
        ring = np.asarray(g_utm.exterior.coords) if g_utm.geom_type == "Polygon" else c[None]
        rad = float(np.max(np.hypot(*(ring - c).T)))
        idx = kd.query_ball_point(c, rad + LATTICE_RADIUS_M)
        res = (lattice_phase_origin(tops[idx], pitch, row, skew, az, ref=c)
               if len(idx) >= LATTICE_MIN_TOPS else None)
        area = float(pr.get("area_sqm") or g_utm.area)
        # R2 第 3 条：门槛随支撑点数缩放（与分单元路径同一个函数）；固定 0.2 时 N=12 的随机点有 40% 能过
        if res is not None and res[1] >= lattice_coherence_threshold(len(idx)):
            o, coh = res
            # R2 第 2 条：局部质量 = 本块空地的局部相干度，不继承全局中位数 ——
            # 否则全局 q < 0.15（如种植区只占一部分的影像）时，相位对得很准的空地也被整体判"不确定"。
            # regularity 仍沿用全局：它决定 classify_gaps 的格点容差，改它等于改分类规则，需另行取证。
            g_loc = _dc.replace(grid, origin_x_m=float(o[0]), origin_y_m=float(o[1]),
                                quality=float(coh))
            lon, lat = to_ll.transform(float(o[0]), float(o[1]))
            _emit(k, f, pr, g_utm, area, g_loc, {
                "lattice_phase": "local",
                "lattice_origin_utm": [round(float(o[0]), 3), round(float(o[1]), 3)],
                "lattice_origin_lonlat": [round(float(lon), 9), round(float(lat), 9)],
                "lattice_coherence": round(float(coh), 3),
                "lattice_support": int(len(idx)),
            })
            n_local += 1
        else:
            cells = _lattice_cells_for_gap(g_utm, kd, tops, pitch, row, skew, az, to_ll)
            pending.append((k, f, pr, g_utm, area, c, cells, int(len(idx))))

    # ---- 阶段 2：全局可信池（跨空地），再统一补 nearest ----
    # 两阶段是为了**消除要素顺序依赖**：若一边算一边补，前面的空地看不到后面
    # 空地的可信单元，两种瓦片切法（要素顺序不同）就会给出不同结果。
    pool = [(cc["ctr"], cc["origin_utm"], cc["coherence"])
            for _k, _f, _pr, _g, _a, _c, cells, _n in pending
            for cc in cells if cc["origin_utm"] is not None]

    for k, f, pr, g_utm, area, c, cells, n_support in pending:
        usable = fill_cell_nearests(cells, pool, to_ll)
        if not usable:
            _emit(k, f, pr, g_utm, area, grid,
                  {"lattice_phase": "global", "lattice_support": n_support},
                  slot_trusted=False)
            if n_support < LATTICE_MIN_TOPS:
                n_few += 1
            else:
                n_global += 1
            continue
        # 分类仍用**一个**网格：离质心最近的可信单元原点。
        # 分类判据不变，只是相位比全局原点准；放样点则由 planting_points /
        # estimate 按点所在单元分别选原点（R13 第 3 条）。
        ref = min(usable, key=lambda cc: np.linalg.norm(cc["ctr"] - c))
        o = ref["origin_utm"]
        # R2 第 2 条：质量 = 给出这个原点的那个单元的相干度（own 是自己的，nearest 是被借单元的）
        g_loc = _dc.replace(grid, origin_x_m=float(o[0]), origin_y_m=float(o[1]),
                            quality=float(ref.get("origin_coherence", grid.quality)))
        cell_props = [{
            "cell": cc["cell"],
            "origin_utm": [round(float(cc["origin_utm"][0]), 3),
                           round(float(cc["origin_utm"][1]), 3)],
            "origin_lonlat": [round(float(cc["origin_lonlat"][0]), 9),
                              round(float(cc["origin_lonlat"][1]), 9)],
            "rect_lonlat": [round(float(v), 9) for v in cc["rect_lonlat"]],
            "coherence": round(float(cc["coherence"]), 3),
            "support": int(cc["support"]),
            "source": cc["source"],
        } for cc in usable]
        # R18：分类用的是 ref 这一个原点，就得由**它所在单元**的局部证据负责；
        #      从邻近单元借来的原点（nearest）不足以证明"这个格点缺了一棵树"。
        slot_trusted = (ref["source"] == "own" and
                        ref["coherence"] >= lattice_coherence_threshold(ref["support"]))
        _emit(k, f, pr, g_utm, area, g_loc,
              {"lattice_phase": "cells", "lattice_cells": cell_props,
               "lattice_support": n_support},
              slot_trusted=slot_trusted)
        n_cells += 1

    say(f"局部格网相位：{n_local} 块单圆定相位；{n_cells} 块跨多个种植块、"
        f"改用 {LATTICE_CELL_M:g} m 分单元相位；"
        f"{n_global} 块退回全局相位；{n_few} 块周围树太少")
    say(f"R18：{n_demoted} 块株位空缺因只借到邻近单元相位，改判为不确定（面积不变）")
    return out


DEFAULT_ANCHOR_SLOT_RATIO = 0.60
ANCHOR_SLOT_MIN_M = 3.8
ANCHOR_SLOT_MAX_M = 6.5


def resolve_anchor_radius(grid: GridModel | None, args) -> float:
    """Layer 2 点锚定单株占领半径（m），CLI 与 sidecar 共用。"""
    if not bool(getattr(args, "point_anchor", False)):
        return 0.0
    ratio = float(getattr(args, "anchor_slot_ratio", DEFAULT_ANCHOR_SLOT_RATIO) or 0.0)
    if ratio <= 0.0:
        return 0.0
    pitch = float(getattr(grid, "plant_pitch_m", 0.0) or 0.0) if grid is not None else 0.0
    if not (5.0 <= pitch <= 13.0):
        pitch = lattice_prior_pitch(args)
    return float(np.clip(ratio * pitch, ANCHOR_SLOT_MIN_M, ANCHOR_SLOT_MAX_M))


def _can_use_grid_for_points(features: list[dict], grid: GridModel | None) -> bool:
    """全局格网可用，或者（非先验回退且部分连片空地具备可信局部/分单元相位）时返回 True。"""
    if grid is None:
        return False
    if getattr(grid, "is_usable", False):
        return True
    if getattr(grid, "method", "") == METHOD_PRIOR_FALLBACK:
        return False
    return any(
        (f.get("properties") or {}).get("class") == CLASS_OPEN_PATCH
        and (f.get("properties") or {}).get("lattice_phase") in LOCAL_PHASE_VALUES
        for f in features
    )


def demote_zero_point_patches(features: list[dict], grid: GridModel,
                              say=None, allow_off_row: bool = False,
                              pts_res: dict | None = None) -> list[dict]:
    """对分类仍为 `open_patch` 的地块做排坑校验：若 0 株可种则降级为 `alley_gap`。"""
    if not features or not _can_use_grid_for_points(features, grid):
        return features
    open_Feats = [f for f in features if (f.get("properties") or {}).get("class") == CLASS_OPEN_PATCH]
    if not open_Feats:
        return features
    if pts_res is None:
        try:
            from planting_points import generate_planting_points
            pts_res = generate_planting_points(
                features, grid, clearance_m=0.5, target_crs=work_crs(),
                allow_off_row=allow_off_row,
            )
        except Exception:
            return features
    raw_counts = pts_res.get("raw_poly_counts")
    if isinstance(raw_counts, dict):
        counts = raw_counts
    else:
        counts = {}
        for pt in pts_res.get("points") or []:
            gid = str(pt.get("gap_id") or "")
            if gid:
                counts[gid] = counts.get(gid, 0) + 1

    say = say or log
    demoted = 0
    out: list[dict] = []
    for f in features:
        pr = f.get("properties") or {}
        if pr.get("class") == CLASS_OPEN_PATCH and counts.get(str(pr.get("gap_id") or ""), 0) == 0:
            nf = dict(f)
            npr = dict(pr)
            npr["class"] = CLASS_ALLEY_GAP
            npr["class_label"] = CLASS_LABEL_CN[CLASS_ALLEY_GAP]
            npr["class_semantics"] = CLASS_SEMANTICS[CLASS_ALLEY_GAP]
            npr["class_confidence"] = round(min(float(npr.get("class_confidence") or 0.5), 0.5), 3)
            npr["class_reason"] = "经净空与弹性排坑校验本块可补种 0 株，改判为林间空隙"
            nf["properties"] = npr
            out.append(nf)
            demoted += 1
        else:
            out.append(f)
    if demoted:
        say(f"排坑兜底：将 {demoted} 块 0 株可种的连片空地降级为「林间空隙」（不计入补种）")
    return out


def _angularize_clipped_part(
    part,
    part_pts: list,
    unplant_geoms: list,
    unplant_tree,
    *,
    min_pinhole_sqm: float = 25.0,
    clearance_m: float = 0.505,
):
    """把六边形交集后的连片空地整理成有棱有角的简洁多边形（去针眼碎洞 + 直线化 + 点位/禁区双护栏）。"""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    from shapely.prepared import prep

    def _keep_all_pts(poly) -> bool:
        if poly is None or poly.is_empty or poly.geom_type != "Polygon" or not poly.is_valid:
            return False
        inner = poly.buffer(-clearance_m)
        if inner.is_empty:
            return False
        pp_in = prep(inner)
        return all(pp_in.contains(p) for p in part_pts)

    local_unplant = None
    if unplant_tree is not None:
        hits = unplant_tree.query(part.buffer(1.2))
        if len(hits) > 0:
            local_unplant = unary_union([unplant_geoms[int(i)] for i in hits])

    # 1) 去除 < min_pinhole_sqm 的内部细碎针眼洞（真实树冠/路/水均 ≥ 30 m²，不会误吞）
    cleaned = part
    if part.interiors:
        kept_holes = [r for r in part.interiors if Polygon(r).area >= min_pinhole_sqm]
        if len(kept_holes) < len(part.interiors):
            cand_h = Polygon(part.exterior, kept_holes)
            if local_unplant is not None and cand_h.intersects(local_unplant):
                cand_h = cand_h.difference(local_unplant)
                h_parts = [p for p in _polygon_parts(cand_h) if _keep_all_pts(p)]
                cand_h = h_parts[0] if len(h_parts) == 1 else None
            if cand_h is not None and _keep_all_pts(cand_h):
                cleaned = cand_h

    # 2) 渐进直线简化（0.9 → 0.5 → 0.25 m），严格保证所有补种点距边界 ≥ clearance_m 且不越入路/水
    for tol in (0.9, 0.5, 0.25):
        cand = cleaned.simplify(tol, preserve_topology=True)
        if local_unplant is not None and not cand.is_empty and cand.intersects(local_unplant):
            cand = cand.difference(local_unplant)
            c_parts = [p for p in _polygon_parts(cand) if _keep_all_pts(p)]
            cand = c_parts[0] if len(c_parts) == 1 else None
        if cand is not None and _keep_all_pts(cand):
            return cand
    return cleaned


def point_anchored_clip_features(
    features: list[dict],
    grid: GridModel | None,
    args,
    src_crs,
    say=None,
    pts_res: dict | None = None,
) -> list[dict]:
    """Layer 2（点锚定六边形矢量裁剪）：用对齐种植行的正六边形 Voronoi 单元拼装并做棱角直线化。

    仅在 ``getattr(args, "point_anchor", False)`` 为 True 且格网可用时触发；
    非 ``open_patch`` 要素（``vacant_slot`` / ``uncertain`` / ``alley_gap`` / 不可种植地物）几何原样保留，
    并对可种要素写入实排点数 ``gap_point_count`` 供桌面端与后续统计使用。
    """
    if not features or not _can_use_grid_for_points(features, grid):
        return features
    r_slot_m = resolve_anchor_radius(grid, args)
    if r_slot_m <= 0.0:
        return features

    say = say or log
    if pts_res is None:
        try:
            from planting_points import generate_planting_points
            pts_res = generate_planting_points(
                features, grid, clearance_m=0.5, target_crs=work_crs(),
                allow_off_row=bool(getattr(args, "allow_off_row", False)),
            )
        except Exception:
            return features

    import math
    from shapely.geometry import Point, Polygon
    from shapely.ops import unary_union
    from shapely.prepared import prep
    from shapely.strtree import STRtree

    pts_by_gid: dict[str, list[Point]] = {}
    for pt in pts_res.get("points") or []:
        gid = str(pt.get("gap_id") or "")
        if gid:
            pts_by_gid.setdefault(gid, []).append(Point(float(pt["utm_x"]), float(pt["utm_y"])))
    raw_counts = pts_res.get("raw_poly_counts") or {}

    to_utm = Transformer.from_crs(src_crs, work_crs(), always_xy=True)
    from_utm = Transformer.from_crs(work_crs(), src_crs, always_xy=True)

    def _fwd(x, y, z=None):
        return to_utm.transform(x, y)

    def _bwd(x, y, z=None):
        return from_utm.transform(x, y)

    # 等边三角种植格网的 Voronoi 单元为正六边形：6 条平直边垂直于 3 条种植行轴（az, az+60°, az+120°），
    # 顶点位于 az + 30° + k·60°，外接半径 R_hex = 1.015 × (pitch/√3)（随 anchor_slot_ratio 等比缩放），
    # 相邻放样点严丝合缝拼接，彻底消除圆形云朵花边。
    az_rad = math.radians(float(getattr(grid, "row_azimuth_deg", 0.0)))
    r_hex = r_slot_m * (1.015 / (DEFAULT_ANCHOR_SLOT_RATIO * math.sqrt(3.0)))
    hex_offsets = tuple(
        (r_hex * math.cos(az_rad + math.pi / 6.0 + k * math.pi / 3.0),
         r_hex * math.sin(az_rad + math.pi / 6.0 + k * math.pi / 3.0))
        for k in range(6)
    )

    # 收集道路/水体/办公区/非种植区作为直线简化护栏，确保绝不越界
    unplant_geoms = []
    for f in features:
        cls0 = (f.get("properties") or {}).get("class")
        if cls0 not in PLANTABLE_GAP_CLASSES:
            try:
                ug = shp_transform(_fwd, shape(f["geometry"]))
                if not ug.is_empty:
                    unplant_geoms.append(ug)
            except Exception:
                pass
    unplant_tree = STRtree(unplant_geoms) if unplant_geoms else None

    out: list[dict] = []
    n_in = n_out = 0
    area_in = area_out = 0.0

    for f in features:
        pr = f.get("properties") or {}
        gid = str(pr.get("gap_id") or "")
        cls = pr.get("class")
        if cls != CLASS_OPEN_PATCH:
            if cls in (CLASS_VACANT_SLOT, CLASS_UNCERTAIN):
                nf = dict(f)
                npr = dict(pr)
                npr["gap_point_count"] = int(len(pts_by_gid.get(gid, [])) or raw_counts.get(gid, 0))
                nf["properties"] = npr
                out.append(nf)
            else:
                out.append(f)
            continue

        n_in += 1
        orig_area = float(pr.get("area_sqm") or 0.0)
        area_in += orig_area
        pts = pts_by_gid.get(gid, [])
        if not pts:
            nf = dict(f)
            npr = dict(pr)
            npr["gap_point_count"] = int(raw_counts.get(gid, 0))
            nf["properties"] = npr
            out.append(nf)
            n_out += 1
            area_out += orig_area
            continue

        try:
            g_utm = shp_transform(_fwd, shape(f["geometry"]))
        except Exception:
            out.append(f)
            n_out += 1
            area_out += orig_area
            continue

        anchor_u = unary_union([
            Polygon([(p.x + dx, p.y + dy) for dx, dy in hex_offsets])
            for p in pts
        ])
        inter = g_utm.intersection(anchor_u)
        parts = _polygon_parts(inter)
        kept_parts: list[tuple] = []
        for part in parts:
            if part.is_empty or float(part.area) <= 0.0:
                continue
            pp_part = prep(part)
            part_pts = [p for p in pts if pp_part.contains(p)]
            if part_pts:
                part_clean = _angularize_clipped_part(
                    part, part_pts, unplant_geoms, unplant_tree,
                )
                kept_parts.append((part_clean, len(part_pts)))

        if not kept_parts:
            nf = dict(f)
            npr = dict(pr)
            npr["gap_point_count"] = len(pts)
            nf["properties"] = npr
            out.append(nf)
            n_out += 1
            area_out += orig_area
            continue

        kept_parts.sort(key=lambda t: (-float(t[0].area), t[0].centroid.x, t[0].centroid.y))
        parent_cells = pr.get("lattice_cells")
        for idx, (part, cnt) in enumerate(kept_parts, 1):
            p_area = float(part.area)
            c_utm = part.centroid
            npr = dict(pr)
            if len(kept_parts) > 1:
                npr["gap_id"] = f"{gid}-P{idx}"
                npr["orig_gap_id"] = gid
            npr["area_sqm"] = round(p_area, 2)
            npr["centroid_utm"] = [round(c_utm.x, 2), round(c_utm.y, 2)]
            npr["gap_point_count"] = int(cnt)
            npr["point_anchored"] = True
            npr["orig_area_sqm"] = round(orig_area, 2)
            if parent_cells and len(kept_parts) > 1:
                bx0, by0, bx1, by1 = part.bounds
                sub_cells = [
                    cc for cc in parent_cells
                    if (cc["cell"][0] * LATTICE_CELL_M <= bx1 + 2.5
                        and (cc["cell"][0] + 1) * LATTICE_CELL_M >= bx0 - 2.5
                        and cc["cell"][1] * LATTICE_CELL_M <= by1 + 2.5
                        and (cc["cell"][1] + 1) * LATTICE_CELL_M >= by0 - 2.5)
                ]
                npr["lattice_cells"] = sub_cells if sub_cells else parent_cells
            g_wgs = shp_transform(_bwd, part)
            out.append({"type": "Feature", "properties": npr, "geometry": mapping(g_wgs)})
            n_out += 1
            area_out += p_area

    if n_in:
        trim_m2 = max(0.0, area_in - area_out)
        say(f"Layer 2 点锚定六边形裁剪（R_hex={r_hex:.2f} m，棱角直线规整）：连片空地 {n_in} → {n_out} 块，"
            f"面积 {area_in / 1e4:.2f} → {area_out / 1e4:.2f} ha（剪除无点余翼 {trim_m2 / 1e4:.2f} ha）")
    return out


def _local_road_tangent(poly, pt_xy: tuple[float, float], radius_m: float = 25.0) -> tuple[np.ndarray | None, float]:
    """估算道路多边形在某端点附近的局部切向单位向量及局部伸长率（用于共线断口桥接）。"""
    coords = np.asarray(poly.exterior.coords, dtype=np.float64)
    if coords.shape[0] < 3:
        return None, 0.0
    d = np.hypot(coords[:, 0] - pt_xy[0], coords[:, 1] - pt_xy[1])
    sub = coords[d <= radius_m]
    if sub.shape[0] < 3:
        sub = coords
    if sub.shape[0] < 3:
        return None, 0.0
    sub_c = sub - sub.mean(axis=0)
    cov = np.cov(sub_c.T)
    if cov.shape != (2, 2):
        return None, 0.0
    evals, evecs = np.linalg.eigh(cov)
    elong = float(np.sqrt(max(evals[1], 1e-6) / max(evals[0], 1e-6)))
    vec = evecs[:, 1]
    nrm = float(np.hypot(vec[0], vec[1]))
    if nrm < 1e-9:
        return None, 0.0
    return vec / nrm, elong


def _parallel_overlap_bridge(pi, pj, pa, pb, ti, tj, cos_lim: float,
                             chunk_r: float = 15.0, min_piece_sqm: float = 400.0,
                             min_chunk_aspect: float = 2.5, max_chunk_width_m: float = 11.0,
                             bridge_max_m: float = 25.0):
    """同一条路被断成两截、且两截**横向错开**时的桥接（2026-12-04 晚 MSI，WGR15 实测）。

    原判据要求"两段最近点连线"与路向对齐（≤ 23°）。但 WGR15 主干道中段 / 东段之间只断 6.1 m，
    两截却横向错开 5.5 m，最近点连线与路向成约 65°，于是没桥上，北侧 6 ha 清场大块从断口漏到路南。

    这里改看"两截是不是同一条带子"：两端局部切向平行（夹角 ≤ 23°），两端局部段都是细长带子，
    且两截在**横向**（垂直路向）上的范围相互重叠 —— 并排的两条平行路横向不重叠，不会被误连。
    桥是沿路向的矩形：纵向只覆盖两截之间的断口（各外延 1 m），横向取两截横向范围的并集。

    ⚠️ 第一版用两端局部段的凸包作桥、也没有下面的闸，结果把成片误判成道路的亮沙斑
    （每块 100~300 m²、形状不规则）连成 400~3,800 m² 的大三角，压住整排油棕（WGR15 实测）。所以：
      - 两截都得是大块道路（≥ ``min_piece_sqm``，同 T 字路口判据的 400 m²）；
      - 两端局部段（最近点 ``chunk_r`` 米内）最小外接矩形长宽比 ≥ ``min_chunk_aspect``、宽 ≤ ``max_chunk_width_m``；
      - 桥只按断口长度 × 路宽画矩形，横向宽度不超过 1.5 × ``max_chunk_width_m``。
    满足时返回桥多边形；否则返回 None。
    """
    from shapely.geometry import Polygon as _Poly
    from shapely.ops import unary_union as _uu

    if ti is None or tj is None or float(abs(np.dot(ti, tj))) < cos_lim:
        return None
    if float(pi.area) < min_piece_sqm or float(pj.area) < min_piece_sqm:
        return None
    ci = pi.intersection(pa.buffer(chunk_r))
    cj = pj.intersection(pb.buffer(chunk_r))
    if ci.is_empty or cj.is_empty:
        return None

    def ribbon_dims(g):
        rr = np.asarray(g.minimum_rotated_rectangle.exterior.coords, dtype=np.float64)
        if rr.shape[0] < 4:
            return None
        a, b = float(np.hypot(*(rr[1] - rr[0]))), float(np.hypot(*(rr[2] - rr[1])))
        return max(a, b), max(min(a, b), 1e-6)

    dims = [ribbon_dims(ci), ribbon_dims(cj)]
    if any(dd is None or dd[0] / dd[1] < min_chunk_aspect or dd[1] > max_chunk_width_m for dd in dims):
        return None

    # 路向取两端局部段并集的最小外接矩形长边：_local_road_tangent 按顶点做 PCA，
    # 端头附近顶点被路端形状带偏（WGR15 实测偏了约 17°），拿它算横向范围会把错开 5.5 m 的两截误判成不重叠
    rc = np.asarray(_uu([ci, cj]).minimum_rotated_rectangle.exterior.coords, dtype=np.float64)
    if rc.shape[0] < 4:
        return None
    e1, e2 = rc[1] - rc[0], rc[2] - rc[1]
    t = e1 if float(np.hypot(*e1)) >= float(np.hypot(*e2)) else e2
    t = t / max(float(np.hypot(*t)), 1e-9)
    ci_c, cj_c = np.asarray(ci.centroid.coords[0]), np.asarray(cj.centroid.coords[0])
    if float(np.dot(t, cj_c - ci_c)) < 0:
        t = -t
    n = np.array([-t[1], t[0]], dtype=np.float64)

    def coords(g):
        pts = []
        for part in getattr(g, "geoms", [g]):
            if hasattr(part, "exterior"):
                pts.extend(part.exterior.coords)
        return np.asarray(pts, dtype=np.float64)

    pi_xy, pj_xy = coords(ci), coords(cj)
    if pi_xy.size == 0 or pj_xy.size == 0:
        return None
    lat_i, lat_j = pi_xy @ n, pj_xy @ n
    overlap = min(lat_i.max(), lat_j.max()) - max(lat_i.min(), lat_j.min())
    if overlap <= 0.5:
        return None
    a_end, a_start = float((pi_xy @ t).max()), float((pj_xy @ t).min())
    if a_start - a_end > bridge_max_m:
        return None
    a0, a1 = min(a_end, a_start) - 1.0, max(a_end, a_start) + 1.0
    l0, l1 = float(min(lat_i.min(), lat_j.min())), float(max(lat_i.max(), lat_j.max()))
    if l1 - l0 > 1.5 * max_chunk_width_m:
        return None
    corners = [a * t + b * n for a, b in ((a0, l0), (a1, l0), (a1, l1), (a0, l1))]
    return _Poly([(float(c[0]), float(c[1])) for c in corners])


def regularize_roads_and_enforce_priority(
    features: list[dict],
    grid: GridModel,
    args,
    src_crs,
    say=None,
    *,
    close_m: float = 1.5,
    bridge_max_m: float = 25.0,
    bridge_half_w_m: float = 2.2,
    road_simplify_m: float = 0.8,
    min_hole_sqm: float = 60.0,
    barrier_margin_m: float = 0.25,
) -> list[dict]:
    """道路几何优美平滑 + 共线断口桥接 + 道路最高优先级强制切分空地（2026-12-04）。"""
    if not features or bool(getattr(args, "no_landcover", False)):
        return features
    road_feats = [f for f in features if (f.get("properties") or {}).get("class") == "road"]
    if not road_feats:
        return features

    from shapely.geometry import LineString, Polygon
    from shapely.ops import nearest_points, unary_union
    from shapely.strtree import STRtree

    say = say or log
    to_utm = Transformer.from_crs(src_crs, work_crs(), always_xy=True)
    from_utm = Transformer.from_crs(work_crs(), src_crs, always_xy=True)

    def fwd(x, y, z=None):
        return to_utm.transform(x, y)

    def bwd(x, y, z=None):
        return from_utm.transform(x, y)

    raw_utm = []
    for f in road_feats:
        g = shp_transform(fwd, shape(f["geometry"]))
        if not g.is_empty:
            raw_utm.append(g.simplify(0.25, preserve_topology=True))
    if not raw_utm:
        return features

    # 1) 全局轻闭运算合并相近碎段（桥接 ≤ 3 m 断口）
    merged = unary_union(raw_utm)
    if close_m > 0:
        merged = merged.buffer(close_m, quad_segs=6).buffer(-close_m, quad_segs=6)
    parts = [p for p in _polygon_parts(merged) if float(p.area) >= 15.0]

    # 2) 共线直路断口桥接（≤ bridge_max_m 且夹角 ≤ 23° 的同轴路端或 T 字路口）
    #    跑两遍（12-04 晚 MSI）：WGR15 主干道是"西段 —16.5 m— 中段 39 m² —5.7 m— 东段"，
    #    第一遍中段太小、只能先和西段接上；接上后成了 5,390 m² 的大段，第二遍才能和东段按
    #    "横向错开的同一条路"接上（_parallel_overlap_bridge 要求两截都 ≥ 400 m²）。
    bridges = []
    cos_lim = float(np.cos(np.radians(23.0)))
    for _pass in range(2):
        pass_bridges = []
        if len(parts) >= 2 and bridge_max_m > 0:
            tree = STRtree(parts)
            seen_pairs: set[tuple[int, int]] = set()
            for i, pi in enumerate(parts):
                cand_idx = tree.query(pi.buffer(bridge_max_m))
                for j in cand_idx:
                    j = int(j)
                    if j <= i or (i, j) in seen_pairs:
                        continue
                    seen_pairs.add((i, j))
                    pj = parts[j]
                    d = float(pi.distance(pj))
                    if d <= 0.1 or d > bridge_max_m:
                        continue
                    pa, pb = nearest_points(pi, pj)
                    ux = pb.x - pa.x
                    uy = pb.y - pa.y
                    u_len = float(np.hypot(ux, uy))
                    if u_len < 1e-6:
                        continue
                    u = np.array([ux / u_len, uy / u_len], dtype=np.float64)
                    ti, ei = _local_road_tangent(pi, (pa.x, pa.y))
                    tj, ej = _local_road_tangent(pj, (pb.x, pb.y))
                    ai = float(abs(np.dot(ti, u))) if (ti is not None and ei >= 2.0) else 0.0
                    aj = float(abs(np.dot(tj, u))) if (tj is not None and ej >= 2.0) else 0.0
                    both_aligned = (ai >= cos_lim and aj >= cos_lim)
                    t_junction = (
                        (ai >= cos_lim and float(pj.area) >= 400.0)
                        or (aj >= cos_lim and float(pi.area) >= 400.0)
                    )
                    if both_aligned or t_junction:
                        pass_bridges.append(LineString([(pa.x, pa.y), (pb.x, pb.y)]).buffer(
                            bridge_half_w_m, cap_style=2, quad_segs=4))
                    elif ei >= 2.0 and ej >= 2.0:
                        rect = _parallel_overlap_bridge(pi, pj, pa, pb, ti, tj, cos_lim,
                                                        bridge_max_m=bridge_max_m)
                        if rect is not None:
                            pass_bridges.append(rect)
        if not pass_bridges:
            break
        bridges.extend(pass_bridges)
        merged = unary_union(parts + pass_bridges).buffer(0.6, quad_segs=6).buffer(-0.6, quad_segs=6)
        parts = _polygon_parts(merged)

    # 3) 清理内部小洞 + 优美简化（0.8 m）
    min_a = float(getattr(args, "min_area", 30.0))
    smooth_roads: list[Polygon] = []
    for p in parts:
        if float(p.area) < min_a:
            continue
        kept_holes = [r for r in p.interiors if Polygon(r).area >= min_hole_sqm]
        p2 = Polygon(p.exterior, kept_holes).simplify(road_simplify_m, preserve_topology=True)
        for sp in _polygon_parts(p2):
            if float(sp.area) >= min_a:
                smooth_roads.append(sp)
    if not smooth_roads:
        return features

    smooth_roads.sort(key=lambda p: (-float(p.area), p.centroid.x, p.centroid.y))
    road_union = unary_union(smooth_roads)
    road_barrier = road_union.buffer(barrier_margin_m, quad_segs=6)
    road_tree = STRtree(smooth_roads)

    # 4) 道路最高优先级硬切分：所有空地绝不能越过道路，且水体/办公区不与平滑道路重叠
    out: list[dict] = []
    n_cut_gaps = 0
    n_split_created = 0
    reclass_items: list[tuple[int, dict, object, float]] = []

    for f in features:
        pr = f.get("properties") or {}
        cls = pr.get("class")
        if cls == "road":
            continue
        g_utm = shp_transform(fwd, shape(f["geometry"]))
        if g_utm.is_empty:
            continue
        if not len(road_tree.query(g_utm.buffer(barrier_margin_m + 0.1))):
            out.append(f)
            continue

        if cls in PLANTABLE_GAP_CLASSES:
            if not g_utm.intersects(road_barrier):
                out.append(f)
                continue
            rem = g_utm.difference(road_barrier)
            rem_parts = [p for p in _polygon_parts(rem) if float(p.area) >= min_a]
            if not rem_parts:
                n_cut_gaps += 1
                continue
            rem_parts.sort(key=lambda p: (-float(p.area), p.centroid.x, p.centroid.y))
            n_cut_gaps += 1
            if len(rem_parts) > 1:
                n_split_created += len(rem_parts) - 1
            for idx, rp in enumerate(rem_parts, 1):
                npr = dict(pr)
                if len(rem_parts) > 1:
                    npr["gap_id"] = f"{pr['gap_id']}-R{idx}"
                npr["road_split"] = True
                pos = len(out)
                out.append(None)
                reclass_items.append((pos, npr, rp, float(rp.area)))
        else:
            if not g_utm.intersects(road_union):
                out.append(f)
                continue
            rem = g_utm.difference(road_union)
            rem_parts = [p for p in _polygon_parts(rem) if float(p.area) >= min_a]
            for idx, rp in enumerate(rem_parts, 1):
                gid = pr["gap_id"] if len(rem_parts) == 1 else f"{pr['gap_id']}-R{idx}"
                out.append(_unplantable_feature(gid, rp, float(rp.area), cls, shp_transform(bwd, rp)))

    if reclass_items:
        labels = classify_gaps(
            [gap_geometry(rp, npr["gap_id"], area) for _pos, npr, rp, area in reclass_items],
            grid, **classify_kwargs(args),
        )
        lab_by = {lab["gap_id"]: lab for lab in labels}
        for pos, npr, rp, area in reclass_items:
            feat = _gap_feature(npr["gap_id"], rp, area, lab_by[npr["gap_id"]], shp_transform(bwd, rp))
            for k in ("seam_pieces", "mask_split", "road_split"):
                if k in npr:
                    feat["properties"][k] = npr[k]
            out[pos] = feat

    for idx, sp in enumerate(smooth_roads, 1):
        out.append(_unplantable_feature(
            f"ROAD-{idx:04d}", sp, float(sp.area), "road", shp_transform(bwd, sp),
        ))

    say(
        f"道路规整与最高优先级切分：原始 {len(road_feats)} 块 → 优美路带 {len(smooth_roads)} 块"
        f"（桥接 {len(bridges)} 处共线断口），切分/修正跨路空地 {n_cut_gaps} 块（新增独立块 +{n_split_created}）"
    )
    return out


def finalize_features(features: list[dict], grid: GridModel, args, src_crs,
                      say=None) -> tuple[list[dict], dict, float]:
    """瓦片结果 → 交付要素的**唯一**后处理入口（CLI 与桌面端 sidecar 共用）。

    ⚠️ 为什么必须只有一个入口（2026-11-04）：以前 CLI 的 main() 与 sidecar 各写一遍
       "收集瓦片 → 掩膜 → 输出"，sidecar 那份**漏了林地掩膜** —— 预检界面写着
       「已自动启用（剔除未开发林）」，桌面端结果却把南部天然林算成需补种。
       两条路径从结构上走同一个函数，才不会再"改一边忘一边"。

    返回 ``(features, class_totals, area_total)``；``area_total`` = 空地四类面积之和
    （不可种植与未开发林不计），与旧口径一致。
    """
    say = say or log
    features, info = stitch_seams(features, grid, args, src_crs)
    say(f"跨瓦片缝合：{info['seam_pieces']} 块跨缝碎块 → 合并出 {info['merged']} 块"
        f"（来自 {info['merged_from']} 块碎块），{info['dropped_small']} 块合并后仍"
        f" < {args.min_area:g} m² 已丢弃；{info.get('welded', 0)} 处点接触的多瓣焊成一块（R17）")
    features = regularize_roads_and_enforce_priority(features, grid, args, src_crs, say=say)
    forest_mode = str(getattr(args, "forest_mode", "exclude") or "exclude").lower()
    if forest_mode == "include":
        if getattr(args, "forest_mask", None):
            say("森林处理模式 = 计入种植范围（include）：已无视 forest-mask，森林区域一并计入可补种范围")
    elif getattr(args, "forest_mask", None) and not bool(getattr(args, "_skip_legacy_forest_mask", False)):
        features, _a, n_msk, a_msk = _apply_forest_mask(
            features, args.forest_mask, 0.0, say=say, grid=grid, args=args,
            src_crs=src_crs)
    # 用户排除区（人工分区第 1 片）：放在林区掩膜之后 —— 两者都是"这里不种"，
    # 掩膜先切掉自动认出的未开发林，排除区再按用户画的边界切一次；放样与相位重算在两者之后。
    if getattr(args, "zones", None):
        features, _n_ex, _a_ex = _apply_exclusion_zones(
            features, args.zones, say=say, grid=grid, args=args, src_crs=src_crs)
    # 最后一步：每块空地按自己周围的树定格网相位并重新分类（没有 CHM 格网时原样返回）
    features = relabel_with_local_lattice(features, grid, args, src_crs, say=say)
    allow_off = bool(getattr(args, "allow_off_row", False))
    pts_res = None
    if _can_use_grid_for_points(features, grid) and any(
        (f.get("properties") or {}).get("class") == CLASS_OPEN_PATCH for f in features
    ):
        try:
            from planting_points import generate_planting_points
            pts_res = generate_planting_points(
                features, grid, clearance_m=0.5, target_crs=work_crs(),
                allow_off_row=allow_off,
            )
        except Exception:
            pts_res = None
    features = demote_zero_point_patches(
        features, grid, say=say, allow_off_row=allow_off, pts_res=pts_res,
    )
    features = point_anchored_clip_features(
        features, grid, args, src_crs, say=say, pts_res=pts_res,
    )
    class_totals = {c: 0 for c in CLASS_LABEL_CN}
    for f in features:
        k = f["properties"]["class"]
        if k in class_totals:
            class_totals[k] += 1
    area_total = float(sum(f["properties"]["area_sqm"] for f in features
                           if f["properties"]["class"] in PLANTABLE_GAP_CLASSES))
    return features, class_totals, area_total


def classify_kwargs(args) -> dict:
    """classify_gaps 的可调参数（瓦片、缝合、掩膜切分三处共用，避免各写一份漂移）。"""
    return {
        "node_tol_ratio": getattr(args, "node_tol_ratio", 0.35),
        "elongate_ratio": getattr(args, "elongate_ratio", 2.2),
        "min_coverage_for_slot": getattr(args, "min_coverage_for_slot", 0.15),
    }


# ---------------------------------------------------------------------------
# 人工分区（ADR 0001 / 人工分区圈选 MVP 第 1~3 片，2026-12-05 ~ 2026-12-09）
#
# 分区文件是一个 GeoJSON FeatureCollection，每个要素 properties.kind 标明类型：
#   · exclude —— 普通排除区：区内的需补种空地改判为「非种植区」（第 1 片）
#   · age + age=young|mid|mature —— 树龄分区（标树大小）：覆盖 2 m 阈值场（第 2 片）
#   · exclude + as=road|water —— 已知道路 / 已知水体：最高优先级写入对应类别并硬切空地（第 3 片）
# 检测范围不走这里，沿用 --roi（瓦片级跳过、进指纹那一套）。
# ---------------------------------------------------------------------------
ZONE_KINDS_SUPPORTED = ("exclude", "age")
ZONE_AGE_VALUES = ("young", "mid", "mature")
ZONE_EXCLUDE_AS_VALUES = ("road", "water")


def _age_zones_fingerprint(age_zones: list[tuple[str, object]]) -> str:
    """把树龄分区列表编码成稳定短指纹（仅用于瓦片缓存失效判定）。"""
    if not age_zones:
        return ""
    from shapely.wkt import dumps as _wkt_dumps
    h = hashlib.sha256()
    for age, geom in age_zones:
        h.update(str(age).encode("utf-8"))
        h.update(b":")
        h.update(_wkt_dumps(geom, rounding_precision=6).encode("utf-8"))
        h.update(b"|")
    return h.hexdigest()[:16]


def _geojson_src_crs(gj: dict) -> str:
    """GeoJSON 的 crs 成员（旧规范）→ ``EPSG:xxxx``；没有或认不出按 4326。"""
    name = ((gj.get("crs") or {}).get("properties") or {}).get("name", "")
    if name:
        try:
            from pyproj import CRS as _CRS
            code = _CRS.from_user_input(str(name)).to_epsg()
            if code:
                return f"EPSG:{code}"
        except Exception:  # noqa: BLE001 —— 认不出的名字保持 4326
            pass
    return "EPSG:4326"


def load_zones(path: str, dst_crs="EPSG:4326") -> tuple[dict[str, list], list[str]]:
    """读分区文件，按 kind 分组返回 ``({kind: [shapely 多边形, ...]}, [提示, ...])``。

    - 只收 Polygon / MultiPolygon；无效几何用 ``buffer(0)`` 修一次，修完仍为空的跳过；
    - 没有 kind、或 kind 不在 :data:`ZONE_KINDS_SUPPORTED` 里的要素跳过并给出提示
      （第 2、3 片的分区被老版本读到时不会被当成排除区误用）。
    """
    from shapely.geometry import shape as _shape
    from shapely.ops import transform as _shp_transform

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"分区文件不存在：{p}")
    gj = json.loads(p.read_text(encoding="utf-8"))
    if gj.get("type") == "FeatureCollection":
        feats = gj.get("features") or []
    elif gj.get("type") == "Feature":
        feats = [gj]
    else:
        raise ValueError("分区文件必须是 GeoJSON Feature 或 FeatureCollection（要带 properties.kind）")
    src_crs = _geojson_src_crs(gj)
    tr = None
    if str(dst_crs) != src_crs:
        tr = Transformer.from_crs(src_crs, dst_crs, always_xy=True).transform

    zones: dict[str, list] = {}
    notes: list[str] = []
    for i, f in enumerate(feats, 1):
        props = f.get("properties") or {}
        kind = str(props.get("kind") or "").strip()
        label = props.get("zone_id") or f"第 {i} 个"
        if kind not in ZONE_KINDS_SUPPORTED:
            notes.append(f"分区 {label}：类型「{kind or '未标注'}」本版本还不支持，已跳过")
            continue
        try:
            g = _shape(f.get("geometry"))
        except Exception:  # noqa: BLE001
            notes.append(f"分区 {label}：几何读不出来，已跳过")
            continue
        if g.geom_type not in ("Polygon", "MultiPolygon"):
            notes.append(f"分区 {label}：只支持多边形（收到 {g.geom_type}），已跳过")
            continue
        if not g.is_valid:
            g = g.buffer(0)
        if g.is_empty:
            notes.append(f"分区 {label}：多边形为空（可能自相交），已跳过")
            continue
        if tr is not None:
            g = _shp_transform(tr, g)
        if kind == "age":
            age = str(props.get("age") or "").strip().lower()
            if age not in ZONE_AGE_VALUES:
                notes.append(f"分区 {label}：树龄「{age or '未标注'}」不支持（需为 young / mid / mature），已跳过")
                continue
            zones.setdefault("age", []).append((age, g))
        elif kind == "exclude":
            raw_as = str(props.get("as") or "").strip().lower()
            if raw_as in ZONE_EXCLUDE_AS_VALUES:
                zones.setdefault(f"exclude_{raw_as}", []).append(g)
            else:
                if raw_as:
                    notes.append(
                        f"分区 {label}：排除区用途「{raw_as}」不支持（需为空、road 或 water），已按普通排除区处理"
                    )
                zones.setdefault("exclude", []).append(g)
        else:
            zones.setdefault(kind, []).append(g)
    return zones, notes


def _exclusion_decision(a_in: float, a_out: float, min_area: float) -> str:
    """用户排除区与一块需补种空地相交时怎么处理。

    参数（面积单位 m²，按工作投影算）：
      a_in      —— 这块空地落在排除区**内**的面积
      a_out     —— 落在排除区**外**的面积
      min_area  —— 全管线的最小空地面积门槛（默认 30 m²，参数窗「底层去噪」）

    返回三选一：
      "keep"  —— 整块原样保留，仍是需补种空地（排除区内那部分也留着）
      "all"   —— 整块改判为「非种植区」
      "split" —— 沿排除区边界切开：区内部分改判为非种植区，区外部分保留并重新分类；
                 切下来不到 min_area 的碎片直接丢弃（与全管线的面积门槛一致）

    对照：自动林区掩膜用的是 :func:`_forest_mask_decision`
    （区内 < min_area 当擦边保留，区外 < min_area 整块改判）。
    """
    # 2026-12-05 用户决定：先与自动林区掩膜同一口径。
    # 手画的红框边缘同样有一两米误差，擦边不到门槛的不切，免得把框外空地削掉一条；
    # 框外剩不到门槛的整块改判，与「切开后丢弃小碎片」相比面积仍留在非种植区统计里。
    # 以后若要让人工排除区更严（如按区内占比整块改判），只改这一处。
    return _forest_mask_decision(a_in, a_out, min_area)


def _apply_typed_exclusion_zones(
    features: list[dict],
    geoms_src: list,
    target_cls: str,
    *,
    id_prefix: str,
    split_tag: str,
    reason_text: str,
    grid: GridModel | None = None,
    args=None,
    src_crs="EPSG:4326",
) -> tuple[list[dict], int, float, int]:
    """把用户圈定的已知道路 / 已知水体按最高优先级写入结果，并硬切所有相交要素（第 3 片）。

    设计要点：
    1. **不进瓦片缓存指纹**：在合并后处理执行，画或改水体/道路不重算 528 块瓦片；
    2. **硬切零重叠**：跨过的需补种空地沿边界切开（残片 ≥ min_area 保留并重分类，小于门槛丢弃），
       原有重叠的 road / water / office / undeveloped 也扣去重叠部分避免双计；
    3. **保留窄沟/小塘**：用户显式画出的多边形只要 ≥ 1 m² 即写入对应 ``road`` / ``water`` 要素
       （``class_method="user_zone"``），后续 Layer 2 裁剪与放样点自然将其视为硬禁区（0 点位）。
    """
    import copy as _copy
    import dataclasses as _dc
    from shapely.geometry import shape as _shape
    from shapely.ops import unary_union as _union

    to_utm = Transformer.from_crs(src_crs, work_crs(), always_xy=True)
    from_utm = Transformer.from_crs(work_crs(), src_crs, always_xy=True)

    def fwd(x, y, z=None):
        return to_utm.transform(x, y)

    def bwd(x, y, z=None):
        return from_utm.transform(x, y)

    geoms_utm = []
    for g in geoms_src:
        gu = shp_transform(fwd, g)
        if not gu.is_valid:
            gu = gu.buffer(0)
        if not gu.is_empty:
            geoms_utm.append(gu)
    if not geoms_utm:
        return features, 0, 0.0, 0

    zone_union = _union(geoms_utm)
    zone_parts = [p for p in _polygon_parts(zone_union) if float(p.area) >= 1.0]
    if not zone_parts:
        return features, 0, 0.0, 0
    zone_parts.sort(key=lambda p: (-float(p.area), p.centroid.x, p.centroid.y))

    min_a = float(getattr(args, "min_area", 30.0)) if args is not None else 30.0
    used_ids: set[str] = {str((f.get("properties") or {}).get("gap_id") or "") for f in features}

    def alloc_id(base: str) -> str:
        cand = base
        k = 2
        while cand in used_ids:
            cand = f"{base}_{k}"
            k += 1
        used_ids.add(cand)
        return cand

    out: list = []
    pending: list[tuple[str, object, object, float, dict]] = []
    n_cut = 0

    for f in features:
        pr = f.get("properties") or {}
        cls = pr.get("class")
        g_utm = shp_transform(fwd, _shape(f["geometry"]))
        if g_utm.is_empty:
            continue
        if not g_utm.intersects(zone_union):
            out.append(f)
            continue

        rem = g_utm.difference(zone_union)
        keep_min = 1.0 if (cls not in PLANTABLE_GAP_CLASSES and pr.get("class_method") == "user_zone") else min_a
        rem_parts = [p for p in _polygon_parts(rem) if float(p.area) >= keep_min]
        if cls in PLANTABLE_GAP_CLASSES:
            n_cut += 1
            if not rem_parts:
                continue
            rem_parts.sort(key=lambda p: (-float(p.area), p.centroid.x, p.centroid.y))
            gid0 = str(pr.get("gap_id") or "GAP")
            for idx, rp in enumerate(rem_parts, 1):
                gk = gid0 if len(rem_parts) == 1 else alloc_id(f"{gid0}-{split_tag}{idx}")
                pending.append((gk, shp_transform(bwd, rp), rp, float(rp.area), _copy.deepcopy(pr)))
                out.append(gk)
        else:
            if not rem_parts:
                continue
            rem_parts.sort(key=lambda p: (-float(p.area), p.centroid.x, p.centroid.y))
            gid0 = str(pr.get("gap_id") or "OBJ")
            for idx, rp in enumerate(rem_parts, 1):
                nf = _copy.deepcopy(f)
                nf["geometry"] = mapping(shp_transform(bwd, rp))
                npr = nf["properties"]
                if len(rem_parts) > 1:
                    npr["gap_id"] = alloc_id(f"{gid0}-{split_tag}{idx}")
                npr["area_sqm"] = round(float(rp.area), 2)
                npr["centroid_utm"] = [round(rp.centroid.x, 2), round(rp.centroid.y, 2)]
                out.append(nf)

    if pending:
        labs: dict[str, dict] = {}
        if grid is not None:
            kw = classify_kwargs(args)
            for gk, _ps, pu, a, base in pending:
                g_here = grid
                lp = base.get("lattice_phase")
                lo = base.get("lattice_origin_utm")
                cells = base.get("lattice_cells") or []
                slot_trusted = True
                if lo and len(lo) >= 2:
                    g_here = _dc.replace(grid, origin_x_m=float(lo[0]), origin_y_m=float(lo[1]))
                elif cells:
                    cx, cy = float(pu.centroid.x), float(pu.centroid.y)
                    best_c = None
                    best_d2 = float("inf")
                    for cc in cells:
                        co = cc.get("origin_utm")
                        if not co or len(co) < 2:
                            continue
                        ci = cc.get("cell")
                        if ci and len(ci) >= 2:
                            mx = (float(ci[0]) + 0.5) * LATTICE_CELL_M
                            my = (float(ci[1]) + 0.5) * LATTICE_CELL_M
                        else:
                            mx, my = float(co[0]), float(co[1])
                        d2 = (mx - cx) ** 2 + (my - cy) ** 2
                        if d2 < best_d2:
                            best_d2 = d2
                            best_c = cc
                    if best_c is not None:
                        co = best_c["origin_utm"]
                        g_here = _dc.replace(grid, origin_x_m=float(co[0]), origin_y_m=float(co[1]))
                        if lp == "cells":
                            slot_trusted = (
                                best_c.get("source") == "own"
                                and float(best_c.get("coherence") or 0.0)
                                >= lattice_coherence_threshold(int(best_c.get("support") or 0))
                            )
                elif lp == "global":
                    slot_trusted = False
                lab0 = classify_gaps([gap_geometry(pu, gk, a)], g_here, **kw)[0]
                if lp is not None and not slot_trusted:
                    lab0 = downgrade_borrowed_slot(lab0, False)
                labs[gk] = lab0

        made: dict[str, dict] = {}
        for gk, ps, pu, a, base in pending:
            lp = base.get("lattice_phase")
            if gk in labs:
                feat = _gap_feature(gk, pu, a, labs[gk], ps, lattice_phase=lp)
            else:
                feat = {
                    "type": "Feature",
                    "geometry": mapping(ps),
                    "properties": {
                        **base,
                        "gap_id": gk,
                        "area_sqm": round(a, 2),
                        "centroid_utm": [round(pu.centroid.x, 2), round(pu.centroid.y, 2)],
                    },
                }
            for key in ("seam_pieces", "mask_split", "road_split", "lattice_phase",
                        "lattice_origin_utm", "lattice_origin_lonlat",
                        "lattice_coherence", "lattice_support", "lattice_cells"):
                if key in base:
                    feat["properties"][key] = base[key]
            feat["properties"]["zone_split"] = True
            made[gk] = feat
        out = [made[x] if isinstance(x, str) else x for x in out]

    total_area = 0.0
    for idx, zp in enumerate(zone_parts, 1):
        a = float(zp.area)
        total_area += a
        zf = _unplantable_feature(
            alloc_id(f"{id_prefix}-{idx:04d}"), zp, a, target_cls, shp_transform(bwd, zp),
        )
        zf["properties"]["class_method"] = "user_zone"
        zf["properties"]["class_confidence"] = 1.0
        zf["properties"]["class_reason"] = reason_text
        out.append(zf)

    return out, len(zone_parts), total_area, n_cut


def _apply_exclusion_zones(features: list[dict], zones_path: str, say=None,
                           grid: GridModel | None = None, args=None,
                           src_crs="EPSG:4326") -> tuple[list[dict], int, float]:
    """把用户圈定的排除区（普通不种 / 已知道路 / 已知水体）应用到合并后的要素上。

    优先级（从高到低）：已知道路（``as=road``）> 已知水体（``as=water``）> 普通排除区（``undeveloped``）。
    三者均只在合并后处理执行，不进瓦片缓存指纹。
    返回 ``(要素, 写入或改判块数, 涉及面积 m²)``。分区文件读不了时原样返回并提示（不中断检测）。
    """
    say = say or log
    try:
        zones, notes = load_zones(zones_path, src_crs)
    except Exception as e:  # noqa: BLE001
        say(f"⚠️ 分区文件读取失败，已跳过排除区：{e}")
        return features, 0, 0.0
    for n in notes:
        say(f"⚠️ {n}")
    excl = zones.get("exclude") or []
    excl_water = zones.get("exclude_water") or []
    excl_road = zones.get("exclude_road") or []
    if not excl and not excl_water and not excl_road:
        say("分区文件里没有排除区，跳过")
        return features, 0, 0.0

    out = features
    total_n = 0
    total_a = 0.0

    # 先写水体，再写道路（道路压过水体时道路占优且零重叠），最后跑普通排除区（只切剩余需补种空地）
    if excl_water:
        out, n_w, a_w, n_cut_w = _apply_typed_exclusion_zones(
            out, excl_water, "water",
            id_prefix="ZONE-WATER", split_tag="ZW",
            reason_text="用户圈定的已知水体/沟渠（最高优先级，不计入补种）",
            grid=grid, args=args, src_crs=src_crs,
        )
        total_n += n_w
        total_a += a_w
        say(f"用户已知水体：{len(excl_water)} 个多边形 → 写入 {n_w} 块 / {a_w:,.0f} m²「{CLASS_LABEL_CN['water']}」，"
            f"硬切相交空地 {n_cut_w} 块（0 放样点）")

    if excl_road:
        out, n_r, a_r, n_cut_r = _apply_typed_exclusion_zones(
            out, excl_road, "road",
            id_prefix="ZONE-ROAD", split_tag="ZR",
            reason_text="用户圈定的已知道路（最高优先级，不计入补种）",
            grid=grid, args=args, src_crs=src_crs,
        )
        total_n += n_r
        total_a += a_r
        say(f"用户已知道路：{len(excl_road)} 个多边形 → 写入 {n_r} 块 / {a_r:,.0f} m²「{CLASS_LABEL_CN['road']}」，"
            f"硬切相交空地 {n_cut_r} 块（0 放样点）")

    if excl:
        out, n_ex, a_ex, n_split = _cut_plantable_by_geoms(
            out, excl, decide=_exclusion_decision,
            method_tag="+zone", in_suffix="X", split_flag="zone_split",
            reason=lambda frac: f"{frac*100:.0f}% 面积落在用户圈定的排除区内，不计入补种范围",
            grid=grid, args=args, src_crs=src_crs)
        total_n += n_ex
        total_a += a_ex
        say(f"用户排除区：{len(excl)} 个多边形；切开 {n_split} 块跨边界空地，"
            f"划出 {n_ex} 块 / {a_ex:,.0f} m² 为「{CLASS_LABEL_CN[CLASS_UNDEVELOPED]}」（不计入需补种）")

    return out, total_n, total_a


def _apply_forest_mask(features: list[dict], mask_path: str, area_total: float,
                       say=None, grid: GridModel | None = None, args=None,
                       src_crs="EPSG:4326") -> tuple[list[dict], float, int, float]:
    """把落在「非种植区掩膜」内的需补种空地划为 `undeveloped` —— **按掩膜切开**。

    背景（2026-10-16 用户核实）
    --------------------------
    园区南部是**尚未开发的天然林 / 次生林**，不属于油棕种植区。林间自然林窗会被算法
    当作「油棕园里的空地」框出来，虚增需补种面积。

    做法（2026-11-04 改）
    ---------------------
    旧做法用"外环顶点的算术均值"一个点决定整块改不改判：凹形块这个点可能不在多边形里、
    忽略洞，跨掩膜边界的大空地要么整块改判、要么整块漏判。跨瓦片缝合把碎块连成大块后
    这个问题被放大 —— 实测改判面积随瓦片配置在 5,804 ~ 16,637 m² 之间跳。

    现在与"不可种植地物按像素扣除"同一思路：**把多边形沿掩膜切开**。

    - 掩膜内部分 < min_area（只是擦到边）→ 原样保留；
    - 掩膜外部分 < min_area（几乎全在林里）→ 整块改判；
    - 否则切开：掩膜内的各部分成为 `undeveloped` 要素（ID 加 ``F`` 序号），
      掩膜外的各部分保留为空地，并在**新几何上重新分类**（ID 不变或加 ``P`` 序号）；
      切下来不到 min_area 的碎片丢弃（与全管线的面积门槛一致）。

    结果与阈值无关，也与瓦片怎么切无关（掩膜内的面积就是几何交集的面积）。
    只处理需补种的 4 类；道路 / 水体 / 办公区不受影响。
    """
    import json as _json

    from shapely.geometry import shape as _shape

    say = say or log
    p = Path(mask_path)
    if not p.exists():
        say(f"⚠️ 非种植区掩膜不存在，已跳过：{p}")
        return features, area_total, 0, 0.0

    gj = _json.loads(p.read_text(encoding="utf-8"))
    geoms = []
    for f in gj.get("features", []):
        try:
            g = _shape(f["geometry"])
            if not g.is_empty:
                geoms.append(g)
        except Exception:  # noqa: BLE001
            continue
    if not geoms:
        say(f"⚠️ 非种植区掩膜无有效多边形，已跳过：{p}")
        return features, area_total, 0, 0.0

    out, n_masked, a_masked, n_split = _cut_plantable_by_geoms(
        features, geoms, decide=_forest_mask_decision,
        method_tag="+mask", in_suffix="F", split_flag="mask_split",
        reason=lambda frac: (f"{frac*100:.0f}% 面积落在非种植区掩膜内（未开发林等），"
                             "不计入补种范围"),
        grid=grid, args=args, src_crs=src_crs)

    say(f"非种植区掩膜：{len(geoms)} 个多边形 ← {p.name}；"
        f"切开 {n_split} 块跨边界空地，划出 {n_masked} 块 / {a_masked:,.0f} m² "
        f"为「{CLASS_LABEL_CN[CLASS_UNDEVELOPED]}」（不计入需补种）")
    return out, area_total - a_masked, n_masked, a_masked


def _forest_mask_decision(a_in: float, a_out: float, min_area: float) -> str:
    """林区掩膜（自动生成、边界粗）与一块可种空地相交时怎么处理。

    - 掩膜内部分 < min_area（只是擦到边）→ ``"keep"`` 原样保留；
    - 掩膜外部分 < min_area（几乎全在林里）→ ``"all"`` 整块改判；
    - 否则 → ``"split"`` 沿掩膜切开。
    """
    if a_in < min_area:
        return "keep"
    if a_out < min_area:
        return "all"
    return "split"


def _cut_plantable_by_geoms(features: list[dict], geoms: list, *, decide,
                            method_tag: str, in_suffix: str, split_flag: str,
                            reason, grid: GridModel | None = None, args=None,
                            src_crs="EPSG:4326") -> tuple[list[dict], int, float, int]:
    """把需补种的 4 类空地沿 ``geoms`` 切开，区内部分改判为 `undeveloped`。

    林区掩膜（``_apply_forest_mask``）和用户排除区（``_apply_exclusion_zones``）共用这一份切法，
    区别只在参数：

    - ``decide(a_in, a_out, min_area) -> "keep" | "all" | "split"``：一块空地压到区域时整块留、
      整块改判还是切开（面积单位 m²，按工作投影算）；
    - ``method_tag`` / ``reason(frac)``：改判后 ``class_method`` 的后缀与 ``class_reason`` 文案；
    - ``in_suffix``：区内切下的部分 ID 加的后缀（掩膜 ``F``、排除区 ``X``），区外多块时加 ``P`` 序号；
    - ``split_flag``：切开后区外部分打的布尔标记（``mask_split`` / ``zone_split``）。

    返回 ``(要素, 改判块数, 改判面积 m², 切开块数)``。道路 / 水体 / 办公区 / 已是非种植区的不处理。
    """
    import copy as _copy

    from shapely.geometry import shape as _shape
    from shapely.ops import unary_union as _union
    from shapely.strtree import STRtree

    to_utm = Transformer.from_crs(src_crs, work_crs(), always_xy=True)

    def fwd(x, y, z=None):
        return to_utm.transform(x, y)

    min_area = float(getattr(args, "min_area", 30.0)) if args is not None else 30.0
    tree = STRtree(geoms)
    plant_cls = (CLASS_VACANT_SLOT, CLASS_ALLEY_GAP,
                 CLASS_OPEN_PATCH, CLASS_UNCERTAIN)

    def polys(g):
        return [x for x in getattr(g, "geoms", [g])
                if x.geom_type == "Polygon" and not x.is_empty]

    def as_undeveloped(f: dict, frac: float) -> dict:
        pr = f["properties"]
        pr["class"] = CLASS_UNDEVELOPED
        pr["class_label"] = CLASS_LABEL_CN[CLASS_UNDEVELOPED]
        pr["class_semantics"] = CLASS_SEMANTICS[CLASS_UNDEVELOPED]
        # 后缀保持短（dbf 的 class_method 字段宽 24 字节，
        # "planting_grid_prior+forest_mask" 会被静默截断）
        pr["class_method"] = (pr.get("class_method", "") + method_tag).lstrip("+")
        pr["class_reason"] = reason(frac)
        return f

    out: list = []
    pending: list[tuple[str, object, object, float, dict]] = []   # 掩膜外部分，待重新分类
    n_masked = n_split = 0
    a_masked = 0.0
    for f in features:
        pr = f["properties"]
        if pr["class"] not in plant_cls:
            out.append(f)
            continue
        poly = _shape(f["geometry"])
        cand = [geoms[g] if isinstance(g, (int, np.integer)) else g
                for g in tree.query(poly)]
        if poly.is_empty or not cand:
            out.append(f)
            continue
        m = _union(cand)
        if not poly.intersects(m):
            out.append(f)
            continue
        inside, outside = poly.intersection(m), poly.difference(m)
        a_in = float(shp_transform(fwd, inside).area) if not inside.is_empty else 0.0
        a_out = float(shp_transform(fwd, outside).area) if not outside.is_empty else 0.0
        frac = a_in / max(a_in + a_out, 1e-9)
        action = decide(a_in, a_out, min_area)
        if action not in ("keep", "all", "split"):
            raise ValueError(f"decide() 只能返回 keep / all / split，收到 {action!r}")
        if action == "keep":
            out.append(f)
            continue
        if action == "all":
            out.append(as_undeveloped(f, frac))
            n_masked += 1
            a_masked += float(pr.get("area_sqm", 0.0))
            continue
        # —— 跨掩膜边界：切开 ——
        n_split += 1
        gid = pr["gap_id"]
        for k, part in enumerate(polys(inside), 1):
            pu = shp_transform(fwd, part)
            if pu.area < min_area:
                continue
            g2 = _copy.deepcopy(f)
            g2["geometry"] = mapping(part)
            q = g2["properties"]
            q["gap_id"] = f"{gid}{in_suffix}{k}"
            q["area_sqm"] = round(float(pu.area), 2)
            q["centroid_utm"] = [round(pu.centroid.x, 2), round(pu.centroid.y, 2)]
            for key in ("grid_cell", "node_distance_m", "coverage_ratio", "elongation",
                        "slot_score", "patch_score", "alley_score"):
                q[key] = None            # 这些是按切开前的几何算的，留着会误导
            out.append(as_undeveloped(g2, 1.0))
            n_masked += 1
            a_masked += float(pu.area)
        outs = [(part, shp_transform(fwd, part)) for part in polys(outside)]
        outs = [(ps, pu) for ps, pu in outs if pu.area >= min_area]
        for k, (ps, pu) in enumerate(outs, 1):
            gid_k = gid if len(outs) == 1 else f"{gid}P{k}"
            out.append(gid_k)            # 占位：重新分类后回填，保持输出顺序
            pending.append((gid_k, ps, pu, float(pu.area), pr))

    if pending:
        import dataclasses as _dc

        labs: dict[str, dict] = {}
        if grid is not None:
            kw = classify_kwargs(args)
            for gk, _ps, pu, a, base in pending:
                g_here = grid
                lp = base.get("lattice_phase")
                lo = base.get("lattice_origin_utm")
                cells = base.get("lattice_cells") or []
                slot_trusted = True
                # R8：已有局部相位的碎块（如独立 apply_forest_mask.py 后处理）沿用母块局部原点
                if lo and len(lo) >= 2:
                    g_here = _dc.replace(grid, origin_x_m=float(lo[0]), origin_y_m=float(lo[1]))
                elif cells:
                    cx, cy = float(pu.centroid.x), float(pu.centroid.y)
                    best_c = None
                    best_d2 = float("inf")
                    for cc in cells:
                        co = cc.get("origin_utm")
                        if not co or len(co) < 2:
                            continue
                        ci = cc.get("cell")
                        if ci and len(ci) >= 2:
                            mx = (float(ci[0]) + 0.5) * LATTICE_CELL_M
                            my = (float(ci[1]) + 0.5) * LATTICE_CELL_M
                        else:
                            mx, my = float(co[0]), float(co[1])
                        d2 = (mx - cx) ** 2 + (my - cy) ** 2
                        if d2 < best_d2:
                            best_d2 = d2
                            best_c = cc
                    if best_c is not None:
                        co = best_c["origin_utm"]
                        g_here = _dc.replace(grid, origin_x_m=float(co[0]), origin_y_m=float(co[1]))
                        if lp == "cells":
                            slot_trusted = (
                                best_c.get("source") == "own"
                                and float(best_c.get("coherence") or 0.0)
                                >= lattice_coherence_threshold(int(best_c.get("support") or 0))
                            )
                elif lp == "global":
                    slot_trusted = False
                lab0 = classify_gaps([gap_geometry(pu, gk, a)], g_here, **kw)[0]
                if lp is not None and not slot_trusted:
                    lab0 = downgrade_borrowed_slot(lab0, False)
                labs[gk] = lab0
        made: dict[str, dict] = {}
        for gk, ps, pu, a, base in pending:
            lp = base.get("lattice_phase")
            if gk in labs:
                feat = _gap_feature(gk, pu, a, labs[gk], ps, lattice_phase=lp)
            else:                        # 没有网格（只给了结果文件）：沿用原类别，只更新几何
                feat = {"type": "Feature", "geometry": mapping(ps),
                        "properties": {**base, "gap_id": gk, "area_sqm": round(a, 2),
                                       "centroid_utm": [round(pu.centroid.x, 2),
                                                        round(pu.centroid.y, 2)]}}
            for key in ("seam_pieces", "lattice_phase", "lattice_origin_utm",
                        "lattice_origin_lonlat", "lattice_coherence",
                        "lattice_support", "lattice_cells"):
                if key in base:
                    feat["properties"][key] = base[key]
            feat["properties"][split_flag] = True
            made[gk] = feat
        out = [made[x] if isinstance(x, str) else x for x in out]

    return out, n_masked, a_masked, n_split


def _density_check_payload(grid, args) -> dict:
    """把「网格估计密度 vs 用户设计密度」的校验结果整理成可导出的结构。

    单独抽成函数是因为 summary 与 survey_grid 在两个不同的调用栈里，
    而这是一个无副作用的纯计算，直接重算比透传参数更清晰。
    """
    target = getattr(args, "target_density", None)
    ok, ratio, msg = check_density_consistency(grid, target)
    return {
        "target_density_per_ha": target,
        "estimated_density_per_ha": round(float(grid.density_per_ha), 1),
        "ratio_est_over_target": round(float(ratio), 4),
        "ok": bool(ok),
        "message": msg,
    }


def build_full_geojson(args, in_path: Path, px_m: float, area_ha: float,
                       grid: GridModel, report: dict,
                       features: list[dict], counts: dict, area_total: float,
                       n_tiles_done: int, n_tiles_total: int) -> dict:
    """组装整幅 GeoJSON（schema v0.3，KML 可选，本版本无 KML 时为单 block）。"""
    areas = np.array([f["properties"]["area_sqm"] for f in features]) \
        if features else np.array([0.0])
    return {
        "type": "FeatureCollection",
        "schema_version": SCHEMA_VERSION,
        "crs": "EPSG:4326",
        "area_crs": work_crs(),
        "source_image": in_path.name,
        "kml_source": None,          # 旧字段保留兼容（KML 裁剪已由 --roi 取代）
        "used_kml": False,
        "roi_source": (getattr(args, "roi", "") or None),
        "used_roi": bool(getattr(args, "roi", "")),
        "zones_source": (getattr(args, "zones", "") or None),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "processing": {
            "mode": "tiled_resumable",
            "tile_size_px": args.tile_size,
            "overlap_px": args.overlap,
            "tiles_processed": n_tiles_done,
            "tiles_total": n_tiles_total,
            "px_m": round(px_m, 5),
            "image_area_ha": round(area_ha, 3),
            "mem_note": "分块处理，常驻内存常量（单块 ~12 MiB RGB）",
        },
        "planting_grid": {
            **grid.to_dict(),
            "crs": work_crs(),
            "allow_off_row": bool(getattr(args, "allow_off_row", False)),
        },
        "grid_survey": {
            "method": "median_of_samples",
            "samples_used": report.get("used", 0),
            "samples_requested": report.get("requested", 0),
            "density_check": report.get("density_check"),
            "fallback": report.get("fallback", False),
            "per_tile": report.get("samples", []),
        },
        "params": {
            "method": args.method,
            "sigma": args.sigma,
            "pct": args.pct,
            "exg_threshold": args.exg_threshold,
            "exg_lo": args.exg_lo,
            "exg_hi": args.exg_hi,
            "use_saturation": args.use_saturation,
            "segmentation_judgement": ("mixed_clip_percentile"
                                       if args.exg_threshold is None
                                       else "fixed_absolute"),
            "min_area_sqm": args.min_area,
            "min_gap_width_m": args.min_gap_width_m,
            "simplify_m": args.simplify_m,
            "separate_gaps": not args.no_separate,
            "landcover_unplantable": not args.no_landcover,
            "water_use_segment": not args.no_water_segment,
            "unplantable_overlap": args.unplantable_overlap,
            "target_density_per_ha": args.target_density,
            "chm_path": args.chm or None,
            "segment_path": args.segment or None,
            "elevation_auto_chm": bool(getattr(args, "auto_chm", True)),
            "elevation_auto_summary": (
                args.chm_field.summary()
                if getattr(args, "chm_field", None) is not None
                else None
            ),
            "elevation_core_chm": args.core_chm,
            "elevation_veto_chm": args.veto_chm,
            "canopy_occupancy": not bool(getattr(args, "no_canopy_occupancy", False)),
            "occupancy_ratio": float(getattr(args, "occupancy_ratio", DEFAULT_OCC_RATIO)),
            "occupancy_radius_m": round(resolve_occupancy_radius(grid, args), 3),
            "point_anchor": bool(getattr(args, "point_anchor", False)),
            "anchor_slot_ratio": float(getattr(args, "anchor_slot_ratio", DEFAULT_ANCHOR_SLOT_RATIO)),
            "anchor_slot_radius_m": round(resolve_anchor_radius(grid, args), 3),
            "forest_mask_path": args.forest_mask or None,
            "forest_mode": str(getattr(args, "forest_mode", "exclude") or "exclude").lower(),
            "seedling_kml_path": getattr(args, "seedling_kml", "") or None,
            "seedling_radius_m": float(getattr(args, "seedling_radius_m", 0.0) or 0.0),
            "tree_safety_radius_m": float(getattr(args, "tree_safety_radius_m", 0.0) or 0.0),
            "node_tol_ratio": args.node_tol_ratio,
            "elongate_ratio": args.elongate_ratio,
            "allow_off_row": bool(getattr(args, "allow_off_row", False)),
        },
        # 「本次结果是用哪些输入文件算的」—— 每个文件的 mtime 与大小。
        #
        # ⚠️ 为什么必须记：用户换园区时先「生成高度图」（40 秒），
        #    然后**忘了重跑检测**就直接导出。这时报告里的株数是按旧 CHM 算的，
        #    而界面上完全看不出异常 —— 数字自洽、报告完整，只有到现场才发现不对。
        #    有了这份快照，`/gaps` 就能比对"当前 chm.tif 是否比结果新"并给出提示。
        #
        # 只记 mtime + size 而不是哈希：CHM 有 60 MB，每次检测都算 sha256
        # 要多花 1~2 秒，而 mtime 已经足够判断"有没有被换过"。
        "inputs_snapshot": _inputs_snapshot(args),
        "model": {
            "name": "canopy_structural",
            "type": "rule_based_segmentation",
            "note": "冠层结构法（ExG + 形态学）；DeepForest 预训练权重实测不适配"
                    "北美温带林训练的模型在油棕影像上漏检严重",
        },
        "blocks": [{
            "block_id": "FULL-0001",
            "block_name": "整幅影像（未提供 KML）",
            "gaps": features,
        }],
        "summary": {
            "total_gap_count": len(features),
            "total_area_sqm": round(area_total, 2),
            "total_area_ha": round(area_total / 1e4, 4),
            "gap_area_share_pct": round(area_total / (area_ha * 1e4) * 100, 3),
            "by_class": dict(counts),
            "by_class_label": {CLASS_LABEL_CN[k]: v for k, v in counts.items()},
            # --- 需补种口径三档拆分（2026-10-17 新增）-------------------------
            # 旧字段（total_area_sqm / plantable_area_sqm）是"4 类空地之和"，
            # 其中含「林间空隙＝正常缝隙、无需补种」与「不确定＝需人工核实」，
            # 实测占 14.0%。新字段把口径显式拆开，桌面端/报表应以 definite 为准。
            "by_priority": summarize_priority(
                [{"class": f["properties"]["class"],
                  "area_sqm": f["properties"]["area_sqm"]} for f in features]),
            "by_priority_label": PRIORITY_LABEL_CN,
            "plantable_area_definite_sqm": summarize_priority(
                [{"class": f["properties"]["class"],
                  "area_sqm": f["properties"]["area_sqm"]} for f in features]
            )["definite_plant"]["area_sqm"],
            "plantable_area_legacy_sqm": round(area_total, 2),
            "gap_area_stats_sqm": {
                "max": round(float(areas.max()), 2),
                "median": round(float(np.median(areas)), 2),
                "min": round(float(areas.min()), 2),
            },
            "planting_density_per_ha": round(grid.density_per_ha, 1),
            # 设计密度交叉校验（独立于影像的强先验，由桌面端配置）
            "density_check": _density_check_payload(grid, args),
        },
    }


if __name__ == "__main__":
    sys.exit(main())

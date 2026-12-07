# -*- coding: utf-8 -*-
"""海拔证据：CHM（冠层高度）+ DJI Terra 语义分割。

为什么需要这个模块
------------------
草地与油棕在**纯 RGB** 上被实测证明不可分：
  · ExG 区间完全重叠（草地 83~95 vs 油棕 1~112，跨航带曝光差 3 倍）
  · 纹理 / 梯度 / 局部动态范围 / 排列周期性 全部重叠
  · DINOv2 深度特征留一验证 5 个区域只对 1 个

引入 **高度**（物理量，不受曝光影响）与 **DJI 语义分割**（端到端学习，
能看整株树冠形状）后，分离度从「不可分」提升到 **+85.3 个百分点**。

融合规则（实测标定，非照搬文献）
--------------------------------
    canopy = (seg == tree) 或 (CHM >= CORE_CHM)
    canopy = canopy 且 非 (CHM < VETO_CHM)

标定依据（5 个真值点，10 m 窗口）：
    真值点        CHM中位   seg=tree   融合后判树%
    草地-点1        3.05       6.9%        17.2%
    草地-点2        1.03       0.0%         0.0%
    油棕-内部       8.34      84.4%        87.5%
    油棕-西北       7.59      77.5%        98.0%
    空地(gap)       2.32       0.0%         5.2%     ← 原误标为"油棕-南部"
  → 树冠点均值 92.8% vs 非树冠点 7.5%，**分离度 +85.3 个百分点**

大样本一致性（1060 万 + 710 万像素）：
  · tree 保留 97.3%
  · other 否决 80.8%
两者互补的证据（实测）：
  · seg 判 other 但 CHM >= 5.2 → 占 other 的 **19.2%**（CHM 救回 seg 漏检的树）
  · seg 判 tree 但 CHM <  1.2 → 占 tree 的 **2.7%**（CHM 否决 seg 的误判）

⚠️ 已知偏差与不提
------------------
1. **DJI 的 DSM 被平滑过**（5×5 粗糙度仅 0.09 m），冠层高度被系统性低估
   约 40%（油棕真实 7~15 m，CHM 只读到 4~10 m）→ **不可套用文献绝对阈值**。
2. **DJI 果树模型支持列表里没有油棕**（只有 orange/litchi/banana/plum/
   persimmon/wogan），属域外推断。实测在 5 个真值点上判定全部正确，
   但仍会漏检约 20% 的树（树心计数 114.8 株/ha vs 期望约 145）。
   因此**必须叠加 CHM 作为互补证据**，不能只用 seg。
3. **紧邻油棕的草地会被"渗高"**（平滑导致周围树冠高度扩散过来），
   如草地-点1 的 CHM 达 3.05 m。融合规则下该点仍有 17.2% 被判为树冠，
   属已知残留，需人工复核。
4. 实测比较过：加入「局部凹陷度 ΔH = CHM − 30m窗口P80」作为第三证据
   **无益反损**（分离度降到 72~83，树冠保留从 97.3% 掉到 68~88%），
   故**不采用**。
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path

from affine import Affine
import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.windows import Window, from_bounds, bounds as win_bounds, transform as win_transform

# 可选 OpenCV 加速（仅用于同 CRS 仿射对齐，存在 NaN/异常时自动回退 GDAL reproject）
try:
    import cv2 as _cv2
except ImportError:
    _cv2 = None

# DJI Terra segmentAPI.json 的类别定义
SEG_OTHER = 0
SEG_TREE = 1
SEG_BUILDING = 2
SEG_POLE = 3
SEG_GROUND = 4
SEG_WATER = 5
SEG_NODATA = 255

# 融合阈值（本项目实测标定，见模块 docstring）
CORE_CHM = 5.2      # CHM >= 此值 → 无条件判为树冠（成熟林基准）
VETO_CHM = 1.2      # CHM <  此值 → 无条件否决（成熟林基准）
AUTO_YOUNG_CORE_CHM = 2.0
AUTO_YOUNG_VETO_CHM = 0.45
FROND_MIN_CHM = 0.35

# 人工树龄分区固定档位（与桌面端手动三档一致，2026-12-07 人工分区第 2 片）：
#   mature（大树 / 刚清完的空地）：5.2 / 1.2 m —— >= 4.6 m 自动关闭护叶、绿苗补抓、残枝剥离与 Layer 1 扩张
#   mid（中等树）：3.5 / 0.8 m
#   young（新种小苗）：2.0 / 0.45 m —— 开启幼树护叶、绿苗补抓与 Layer 1 占领封缝
AGE_ZONE_PRESETS: dict[str, tuple[float, float]] = {
    "mature": (CORE_CHM, VETO_CHM),
    "mid": (3.5, 0.8),
    "young": (AUTO_YOUNG_CORE_CHM, AUTO_YOUNG_VETO_CHM),
}


@dataclass
class ElevationParams:
    """融合参数。桌面端（Tauri）可全部暴露给用户。"""

    enabled: bool = True
    auto_chm: bool = True           # Layer 0：按局部冠层高度自动适配（幼林/混龄/成熟）
    core_chm: float = CORE_CHM      # 高度救援阈值（米，auto_chm=False 时固定使用）
    veto_chm: float = VETO_CHM      # 高度否决阈值（米，auto_chm=False 时固定使用）
    use_segment: bool = True        # 是否使用 DJI 语义分割
    tree_class: int = SEG_TREE      # 语义分割中"树"的类别值


class ChmThresholdField:
    """混龄/幼林自适应 CHM 阈值场（Layer 0，定义在世界坐标上，零瓦片接缝）。

    思路
    ----
    不同区块（甚至同一区块内并存的成熟区 vs 新种植区）树高差异极大：
      · WGR17 成熟林局部 62 m P85 ≥ 6.0 m 占 94.6% → 维持基准 5.2 m / 1.2 m；
      · WGR15 新种区局部 62 m P85 < 3.5 m 占 33.7% → 需自动下探到 2.0 m / 0.45 m，
        避免整棵幼苗或树冠外缘低垂枝叶被固定 1.2 m 否决线砍掉。

    实现：构造时读取一次 CHM 降采样到 ~2 m/px，算局部 ~62 m 窗口 85 分位并用高斯平滑，
    再按 [3.0 m, 6.0 m] 线性平滑过渡到 [幼林阈值, 成熟林阈值]。只存轻量化 float32 网格，
    可安全序列化传给多进程 worker；每个瓦片按世界坐标双向映射对齐采样。
    """

    def __init__(self, chm_path: str | Path, ortho_ds=None,
                 *, target_res_m: float = 2.0, window_m: float = 62.0):
        from scipy import ndimage as _ndi

        self.ortho_transform = getattr(ortho_ds, "transform", None)
        self.ortho_crs = str(getattr(ortho_ds, "crs", None) or "EPSG:4326")
        with rasterio.open(chm_path) as cds:
            self.chm_crs = str(cds.crs or self.ortho_crs)
            src_tr = cds.transform
            # 估算 CHM 像素地面尺寸（若为地理经纬度则按赤道近似 1° ≈ 111 km）
            deg_unit = abs(src_tr.a) < 0.01
            px_approx_m = abs(src_tr.a) * (111_000.0 if deg_unit else 1.0)
            factor = max(1, int(round(target_res_m / max(px_approx_m, 1e-6))))
            h = max(16, min(750, int(math.ceil(cds.height / factor))))
            w = max(16, min(750, int(math.ceil(cds.width / factor))))
            arr = cds.read(1, out_shape=(h, w), resampling=Resampling.nearest).astype(np.float32)
            self.grid_transform = src_tr * Affine.scale(cds.width / w, cds.height / h)
            step_m = max(0.5, px_approx_m * (cds.width / w))

        valid = np.isfinite(arr) & (arr > -9000.0)
        if valid.mean() < 0.01:
            stand_h = np.full((h, w), 6.0, dtype=np.float32)
        else:
            pos = np.where(valid, np.maximum(arr, 0.0), 0.0)
            # 先把影像外 NoData 填为最近有效值再做百分位滤波，避免倾斜正射影像外缘的 0 像素
            # 把边缘成熟林的局部高分位拖低成“幼林区”（2026-12-07 通用修复）。
            if not valid.all():
                idx = _ndi.distance_transform_edt(~valid, return_distances=False, return_indices=True)
                pos_fill = pos[tuple(idx)]
            else:
                pos_fill = pos
            win_px = max(7, min(45, int(round(window_m / step_m)) | 1))
            loc_p85 = _ndi.percentile_filter(pos_fill, percentile=85, size=win_px).astype(np.float32)
            loc_p85 = _ndi.gaussian_filter(loc_p85, sigma=2.0).astype(np.float32)

            # 斑块/林班尺度上下文（2.5 × window_m，默认 ~155 m 的 80 分位）：
            # 成熟林里 1~4 ha 的大片开阔草地/空地本身缺少高树，单看 62 m 窗 P85 会掉到 < 3 m
            # 被误判为“幼林区”（否决线骤降、误救矮草并触发占领扩张）；叠加林班尺度上下文后，
            # 被成熟林包围的开阔空地仍保持成熟林基准，而整片真实幼林分区（周围数百米无成熟高树）
            # 依然下探到幼林阈值。
            pf2 = pos_fill[::2, ::2]
            ctx_m = max(window_m * 2.5, window_m)
            ctx_px = max(7, min(61, int(round(ctx_m / (step_m * 2.0))) | 1))
            ctx_p80_s = _ndi.percentile_filter(pf2, percentile=80, size=ctx_px).astype(np.float32)
            ctx_p80 = _ndi.zoom(
                ctx_p80_s, (h / ctx_p80_s.shape[0], w / ctx_p80_s.shape[1]), order=1
            ).astype(np.float32)
            ctx_p80 = _ndi.gaussian_filter(ctx_p80, sigma=2.0).astype(np.float32)
            stand_h = np.maximum(loc_p85, ctx_p80)

        t = np.clip((stand_h - 3.0) / 3.0, 0.0, 1.0).astype(np.float32)
        self.core_grid = (AUTO_YOUNG_CORE_CHM + t * (CORE_CHM - AUTO_YOUNG_CORE_CHM)).astype(np.float32)
        self.veto_grid = (AUTO_YOUNG_VETO_CHM + t * (VETO_CHM - AUTO_YOUNG_VETO_CHM)).astype(np.float32)
        self._valid_mask = valid.astype(bool)

        sample = stand_h[valid] if valid.any() else stand_h.ravel()
        self._summary = {
            "young_share_pct": round(float((sample < 3.5).mean() * 100.0), 1),
            "mid_share_pct": round(float(((sample >= 3.5) & (sample < 6.0)).mean() * 100.0), 1),
            "mature_share_pct": round(float((sample >= 6.0).mean() * 100.0), 1),
            "core_range_m": [round(float(self.core_grid.min()), 2), round(float(self.core_grid.max()), 2)],
            "veto_range_m": [round(float(self.veto_grid.min()), 2), round(float(self.veto_grid.max()), 2)],
        }

    @classmethod
    def from_constant(cls, chm_path: str | Path, ortho_ds=None,
                      core_chm: float = CORE_CHM, veto_chm: float = VETO_CHM,
                      *, target_res_m: float = 2.0) -> "ChmThresholdField":
        """构造固定底值的阈值场（用于手动 CHM 模式下叠加人工树龄分区）。"""
        obj = cls.__new__(cls)
        obj.ortho_transform = getattr(ortho_ds, "transform", None)
        obj.ortho_crs = str(getattr(ortho_ds, "crs", None) or "EPSG:4326")
        with rasterio.open(chm_path) as cds:
            obj.chm_crs = str(cds.crs or obj.ortho_crs)
            src_tr = cds.transform
            deg_unit = abs(src_tr.a) < 0.01
            px_approx_m = abs(src_tr.a) * (111_000.0 if deg_unit else 1.0)
            factor = max(1, int(round(target_res_m / max(px_approx_m, 1e-6))))
            h = max(16, min(750, int(math.ceil(cds.height / factor))))
            w = max(16, min(750, int(math.ceil(cds.width / factor))))
            obj.grid_transform = src_tr * Affine.scale(cds.width / w, cds.height / h)
        obj.core_grid = np.full((h, w), float(core_chm), dtype=np.float32)
        obj.veto_grid = np.full((h, w), float(veto_chm), dtype=np.float32)
        obj._valid_mask = np.ones((h, w), dtype=bool)
        obj._summary = {
            "young_share_pct": 100.0 if core_chm < 2.6 else 0.0,
            "mid_share_pct": 100.0 if 2.6 <= core_chm < 4.6 else 0.0,
            "mature_share_pct": 100.0 if core_chm >= 4.6 else 0.0,
            "core_range_m": [round(float(core_chm), 2), round(float(core_chm), 2)],
            "veto_range_m": [round(float(veto_chm), 2), round(float(veto_chm), 2)],
        }
        return obj

    def apply_age_zones(self, age_zones: list[tuple[str, object]],
                        src_crs: str = "EPSG:4326") -> dict:
        """把人工树龄分区栅格化覆盖到世界坐标阈值场上（重叠时按顺序取首个命中的分区）。"""
        if not age_zones:
            return {"zones": 0, "cells": 0, "by_age": {}}
        from rasterio.features import rasterize
        from shapely.geometry import mapping as _mapping
        from shapely.ops import transform as _shp_tr

        h, w = self.core_grid.shape
        tr_fn = None
        if str(src_crs) != self.chm_crs:
            from pyproj import Transformer
            tr_fn = Transformer.from_crs(src_crs, self.chm_crs, always_xy=True).transform

        assigned = np.zeros((h, w), dtype=bool)
        by_age: dict[str, int] = {}
        n_used = 0
        for age, geom in age_zones:
            preset = AGE_ZONE_PRESETS.get(age)
            if preset is None or geom is None or geom.is_empty:
                continue
            g = _shp_tr(tr_fn, geom) if tr_fn is not None else geom
            mask = rasterize(
                [(_mapping(g), 1)],
                out_shape=(h, w),
                transform=self.grid_transform,
                fill=0,
                dtype=np.uint8,
                all_touched=False,
            ) > 0
            apply = mask & (~assigned)
            if apply.any():
                self.core_grid[apply] = float(preset[0])
                self.veto_grid[apply] = float(preset[1])
                assigned |= apply
            by_age[age] = by_age.get(age, 0) + 1
            n_used += 1

        if assigned.any():
            self._summary["core_range_m"] = [
                round(float(self.core_grid.min()), 2), round(float(self.core_grid.max()), 2),
            ]
            self._summary["veto_range_m"] = [
                round(float(self.veto_grid.min()), 2), round(float(self.veto_grid.max()), 2),
            ]
            self._summary["age_zones_count"] = n_used
        return {"zones": n_used, "cells": int(assigned.sum()), "by_age": by_age}

    def summary(self) -> dict:
        return dict(self._summary)

    def window(self, win: Window, shape: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
        """返回覆盖正射窗口 ``win`` 的逐像素 (core_map, veto_map)。"""
        from scipy import ndimage as _ndi

        if self.ortho_transform is None:
            raise ValueError("ChmThresholdField 需要 ortho_transform 才能采样窗口")
        h_d, w_d = shape
        dst_tr = win_transform(win, self.ortho_transform)
        if _cv2 is not None and self.chm_crs == self.ortho_crs:
            A = (~self.grid_transform) * dst_tr
            M = np.array([
                [A.a, A.b, A.a * 0.5 + A.b * 0.5 + A.c - 0.5],
                [A.d, A.e, A.d * 0.5 + A.e * 0.5 + A.f - 0.5],
            ], dtype=np.float64)
            flags = _cv2.INTER_LINEAR | _cv2.WARP_INVERSE_MAP
            core_map = _cv2.warpAffine(self.core_grid, M, (w_d, h_d), flags=flags, borderMode=_cv2.BORDER_REPLICATE)
            veto_map = _cv2.warpAffine(self.veto_grid, M, (w_d, h_d), flags=flags, borderMode=_cv2.BORDER_REPLICATE)
            return core_map.astype(np.float32, copy=False), veto_map.astype(np.float32, copy=False)

        b = win_bounds(win, self.ortho_transform)
        if self.chm_crs != self.ortho_crs:
            from pyproj import Transformer
            b = Transformer.from_crs(self.ortho_crs, self.chm_crs, always_xy=True).transform_bounds(*b)
        inv = ~self.grid_transform
        c0, r0 = inv * (b[0], b[3])
        c1, r1 = inv * (b[2], b[1])
        rows = np.linspace(r0 - 0.5, r1 - 0.5, h_d, dtype=np.float32)
        cols = np.linspace(c0 - 0.5, c1 - 0.5, w_d, dtype=np.float32)
        rr, cc = np.meshgrid(rows, cols, indexing="ij")
        core_map = _ndi.map_coordinates(self.core_grid, [rr, cc], order=1, mode="nearest").astype(np.float32)
        veto_map = _ndi.map_coordinates(self.veto_grid, [rr, cc], order=1, mode="nearest").astype(np.float32)
        return core_map, veto_map


class ElevationEvidence:
    """按需读取 CHM 与语义分割，返回与正射瓦片同形状的证据数组。

    坐标系约定：正射影像 / CHM / segment 三者同为 EPSG:4326 且范围一致，
    只是分辨率不同（3.3 cm / 26 cm / 24.9 cm）。因此用「正射窗口 → 经纬度
    bounds → 各自窗口」的方式对齐，再按目标形状重采样。
    """

    def __init__(self, chm_path: str | Path | None = None,
                 segment_path: str | Path | None = None,
                 ortho_transform=None,
                 segment_crs: str = "EPSG:4326"):
        self.chm = None
        self.seg = None
        self.ortho_transform = ortho_transform
        self.segment_crs = segment_crs

        if chm_path and Path(chm_path).exists():
            self.chm = rasterio.open(chm_path)
        if segment_path and Path(segment_path).exists():
            self.seg = rasterio.open(segment_path)

    # ------------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self.chm is not None or self.seg is not None

    def has_chm(self) -> bool:
        return self.chm is not None

    def has_segment(self) -> bool:
        return self.seg is not None

    # ------------------------------------------------------------------
    def _to_geo_bounds(self, win: Window):
        """把正射影像的像素窗口转成经纬度 bounds。"""
        if self.ortho_transform is None:
            raise ValueError("需要 ortho_transform 才能对齐窗口")
        return win_bounds(win, self.ortho_transform)

    def _read_aligned(self, ds, win: Window, shape: tuple[int, int],
                      resampling: Resampling, fill: float) -> np.ndarray | None:
        """把数据集重采样到"正射窗口的像素网格"上（逐像素按地理位置对齐）。

        ⚠️ 2026-11-04 改为 ``reproject``：旧实现先把源窗口**取整到整像素**（floor / ceil）
           再整体拉伸到目标形状 —— CHM / 分割的像素约 25 cm，于是证据相对影像错位最多约
           半个源像素（≈13 cm），且错位量取决于这块瓦片的边界落在源像素的哪个位置。
           换一种瓦片切法，所有空地边界都跟着抖：实测两种切法的空地并集总量只差 0.009%，
           对称差却有 12,682 m²、散成 5,375 片，且**不集中在瓦片缝附近**。
           现在每个目标像素按它的**中心坐标**去源栅格取值，结果只取决于地面位置，与窗口无关。
        """
        if ds is None:
            return None
        b = self._to_geo_bounds(win)
        try:
            w = from_bounds(*b, transform=ds.transform)
        except Exception:
            return None
        # 源窗口多取 2 个像素的边，保证双线性插值在边缘也有邻居；再裁到数据集范围内
        c0 = max(0, int(np.floor(w.col_off)) - 2)
        r0 = max(0, int(np.floor(w.row_off)) - 2)
        c1 = min(ds.width, int(np.ceil(w.col_off + w.width)) + 2)
        r1 = min(ds.height, int(np.ceil(w.row_off + w.height)) + 2)
        if c1 <= c0 or r1 <= r0:
            return None
        src = Window(c0, r0, c1 - c0, r1 - r0)
        try:
            from rasterio.warp import reproject
            from rasterio.windows import transform as _win_tr

            arr_src = ds.read(1, window=src)
            crs = ds.crs or self.segment_crs
            dst_tr = _win_tr(win, self.ortho_transform)

            # 同坐标系仿射快路径（cv2.warpAffine）：
            # 1) Nearest（seg）：逐像素与 GDAL reproject 完全一致（实测 0 / 5,308,416 差异），快 ~8×；
            # 2) Bilinear（chm）：仅当源窗口无 nodata/NaN 且完全覆盖目标窗时走快路径，避免边界 NaN 语义差。
            if _cv2 is not None and resampling in (Resampling.nearest, Resampling.bilinear):
                is_nearest = resampling == Resampling.nearest
                can_fast = is_nearest
                if not is_nearest:
                    arr_f = arr_src.astype(np.float32, copy=False)
                    nodata = ds.nodata
                    valid_ok = np.isfinite(arr_f) & (arr_f > -9000)
                    if nodata is not None and np.isfinite(nodata):
                        valid_ok &= arr_f != nodata
                    can_fast = bool(valid_ok.all())
                if can_fast:
                    src_tr = ds.window_transform(src)
                    A = (~src_tr) * dst_tr
                    h_d, w_d = shape
                    # 目标像素中心 (x_d+0.5, y_d+0.5) → 源子窗口像素中心坐标
                    # 校验目标四角均落在源子窗口有效内域，否则回退 GDAL 处理外扩边界
                    corners_x = np.array([0.5, w_d - 0.5, 0.5, w_d - 0.5])
                    corners_y = np.array([0.5, 0.5, h_d - 0.5, h_d - 0.5])
                    sx = A.a * corners_x + A.b * corners_y + A.c - 0.5
                    sy = A.d * corners_x + A.e * corners_y + A.f - 0.5
                    margin = 0.0 if is_nearest else 0.5
                    in_bounds = (
                        sx.min() >= margin and sx.max() <= arr_src.shape[1] - 1 - margin
                        and sy.min() >= margin and sy.max() <= arr_src.shape[0] - 1 - margin
                    )
                    if is_nearest or in_bounds:
                        M = np.array([
                            [A.a, A.b, A.a * 0.5 + A.b * 0.5 + A.c - 0.5],
                            [A.d, A.e, A.d * 0.5 + A.e * 0.5 + A.f - 0.5],
                        ], dtype=np.float64)
                        flags = (
                            (_cv2.INTER_NEAREST if is_nearest else _cv2.INTER_LINEAR)
                            | _cv2.WARP_INVERSE_MAP
                        )
                        src_in = arr_src if is_nearest else arr_src.astype(np.float32, copy=False)
                        bval = int(fill) if is_nearest else float("nan")
                        return _cv2.warpAffine(
                            src_in, M, (w_d, h_d),
                            flags=flags,
                            borderMode=_cv2.BORDER_CONSTANT,
                            borderValue=bval,
                        )

            out = np.full(shape, fill, dtype=np.float32 if np.isnan(fill) else arr_src.dtype)
            src_nodata = ds.nodata if ds.nodata is not None else (
                np.nan if np.issubdtype(arr_src.dtype, np.floating) else None)
            reproject(arr_src, out,
                      src_transform=ds.window_transform(src), src_crs=crs,
                      dst_transform=dst_tr, dst_crs=crs,
                      resampling=resampling, src_nodata=src_nodata,
                      dst_nodata=fill)
        except Exception:
            return None
        return out

    # ------------------------------------------------------------------
    def read(self, win: Window, shape: tuple[int, int]):
        """返回 (chm, seg) —— 与正射瓦片同形状。

        chm : float32，无效处为 NaN
        seg : uint8 或 None
        """
        chm_out = None
        seg_out = None

        a = self._read_aligned(self.chm, win, shape, Resampling.bilinear, np.nan)
        if a is not None:
            chm_out = a.astype(np.float32)
            # DSM 的 nodata 是 -9999；同时把非有限值置 NaN
            chm_out[chm_out <= -9000] = np.nan
            chm_out[~np.isfinite(chm_out)] = np.nan

        b = self._read_aligned(self.seg, win, shape, Resampling.nearest, SEG_NODATA)
        if b is not None:
            seg_out = b.astype(np.uint8)

        return chm_out, seg_out

    # ------------------------------------------------------------------
    def close(self) -> None:
        for ds in (self.chm, self.seg):
            if ds is not None:
                try:
                    ds.close()
                except Exception:
                    pass


def _dilate_mask(mask: np.ndarray, radius_px: int) -> np.ndarray:
    """用圆形核膨胀二值掩膜（优先 OpenCV，无则退回 SciPy）。"""
    if radius_px <= 0 or not mask.any():
        return mask.copy()
    ksize = 2 * radius_px + 1
    if _cv2 is not None:
        k = _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (ksize, ksize))
        return _cv2.dilate(np.ascontiguousarray(mask, dtype=np.uint8), k) > 0
    from scipy import ndimage as _ndi
    yy, xx = np.ogrid[-radius_px:radius_px + 1, -radius_px:radius_px + 1]
    k = (xx * xx + yy * yy) <= (radius_px * radius_px)
    return _ndi.binary_dilation(mask, structure=k)


def _upsample_bool(small_mask: np.ndarray, target_shape: tuple[int, int]) -> np.ndarray:
    H, W = target_shape
    if small_mask.shape == (H, W):
        return small_mask
    if _cv2 is not None:
        return _cv2.resize(small_mask.astype(np.uint8), (W, H), interpolation=_cv2.INTER_NEAREST) > 0
    sh, sw = small_mask.shape
    rows = np.minimum((np.arange(H) * sh) // H, sh - 1)
    cols = np.minimum((np.arange(W) * sw) // W, sw - 1)
    return small_mask[np.ix_(rows, cols)]


def fuse_canopy(base_canopy: np.ndarray | None,
                chm: np.ndarray | None,
                seg: np.ndarray | None,
                p: ElevationParams | None = None,
                *,
                core_map: np.ndarray | None = None,
                veto_map: np.ndarray | None = None,
                rgb: np.ndarray | None = None,
                px_m: float | None = None) -> tuple[np.ndarray, dict]:
    """把基础树冠掩膜与海拔证据融合（含 Layer 0 自动混龄 CHM、树心护叶与绿色幼苗补抓）。"""
    p = p or ElevationParams()
    has_chm = chm is not None
    has_seg = seg is not None and p.use_segment

    if base_canopy is None:
        if not (p.enabled and has_seg):
            raise ValueError("base_canopy 为 None 时必须同时启用并提供 seg")
        shape = seg.shape
        n = seg.size
    else:
        shape = base_canopy.shape
        n = base_canopy.size

    auto_active = bool(p.auto_chm and has_chm and core_map is not None and veto_map is not None)
    stats = {"total_px": int(n),
             "auto_chm": auto_active,
             "rescue_core": 0, "rescue_seg": 0,
             "veto_chm": 0, "seg_replaces_base": 0,
             "rescue_frond_px": 0, "rescue_seedling_px": 0}

    if not p.enabled or (not has_chm and not has_seg):
        stats["enabled"] = False
        return base_canopy.copy(), stats

    # --- 光学证据：有 seg 就用 seg（实测严格优于 ExG），否则用基础掩膜 ---
    if has_seg:
        optical = (seg == p.tree_class)
        if base_canopy is not None:
            stats["seg_replaces_base"] = int((optical != base_canopy).sum())
    else:
        optical = base_canopy.copy()

    # --- 高度救援与否决（支持 Layer 0 逐像素自适应阈值场 + 树心护叶 + 幼苗补抓） ---
    if has_chm:
        core_eff = core_map if auto_active else p.core_chm
        veto_eff = veto_map if auto_active else p.veto_chm
        finite_chm = np.isfinite(chm)
        hi = np.nan_to_num(chm, nan=-1e9) >= core_eff
        stats["rescue_core"] = int((hi & ~optical).sum())
        if base_canopy is not None:
            stats["rescue_seg"] = int((hi & ~base_canopy).sum())
        canopy = optical | hi

        lo = finite_chm & (chm < veto_eff)
        if auto_active and bool((core_eff < 4.6).any()):
            # 1) 树心种子护叶：仅在幼/中龄林区（core_eff < 4.6 m）保护「光学已判为树 + 离确认树心 <= 2.0 m
            #    + CHM >= 0.35 m」的幼树外缘低垂枝叶；成熟林区保持标定好的 5.2 / 1.2 m 基准，不误救树边矮草。
            core_seed = (optical & (~finite_chm | (chm >= veto_eff))) | hi
            eff_px_m = float(px_m) if px_m is not None and px_m > 0 else 0.033
            ds_f = 4 if min(shape) >= 128 else 1
            seed_s = core_seed[::ds_f, ::ds_f]
            r_px = max(1, int(round(2.0 / (eff_px_m * ds_f))))
            near_core = _upsample_bool(_dilate_mask(seed_s, r_px), shape)
            protected_frond = optical & near_core & lo & (chm >= FROND_MIN_CHM) & (core_eff < 4.6)
            stats["rescue_frond_px"] = int(protected_frond.sum())
            lo = lo & ~protected_frond

        stats["veto_chm"] = int((lo & canopy).sum())
        canopy = canopy & ~lo

        # 2) 幼林区绿色幼苗峰补抓：只在局部自适应阈值已下探至幼林区（core_eff < 3.6 m）时激活
        if auto_active and rgb is not None and px_m is not None and px_m > 0 and bool((core_eff < 3.6).any()):
            from scipy import ndimage as _ndi

            f_s = max(1, int(round(0.5 / px_m)))
            if shape[0] // f_s >= 12 and shape[1] // f_s >= 12:
                rgb_s = rgb[::f_s, ::f_s].astype(np.float32)
                chm_s = chm[::f_s, ::f_s].astype(np.float32)
                core_s = core_eff[::f_s, ::f_s]
                canopy_s = canopy[::f_s, ::f_s]
                px_s = px_m * f_s

                r_c, g_c, b_c = rgb_s[..., 0], rgb_s[..., 1], rgb_s[..., 2]
                mx_c = rgb_s.max(axis=2)
                mn_c = rgb_s.min(axis=2)
                with np.errstate(divide="ignore", invalid="ignore"):
                    sat_s = np.where(mx_c > 1e-6, (mx_c - mn_c) / np.maximum(mx_c, 1e-6), 0.0)
                exg_s = 2.0 * g_c - r_c - b_c
                chm_clean = np.nan_to_num(chm_s, nan=-1.0)
                win_sz = max(5, int(round(5.0 / px_s)) | 1)
                seed_peaks = (
                    (chm_clean == _ndi.maximum_filter(chm_clean, size=win_sz))
                    & (chm_clean >= 0.80)
                    & (exg_s >= 15.0)
                    & (sat_s >= 0.15)
                    & (core_s < 3.6)
                    & ~canopy_s
                )
                if seed_peaks.any():
                    r_grow = max(1, int(round(1.8 / px_s)))
                    grown = _dilate_mask(seed_peaks, r_grow) & (chm_clean >= FROND_MIN_CHM) & (exg_s >= 12.0)
                    rescued_full = _upsample_bool(grown, shape) & ~canopy & finite_chm & (chm >= FROND_MIN_CHM)
                    stats["rescue_seedling_px"] = int(rescued_full.sum())
                    canopy = canopy | rescued_full
    else:
        canopy = optical

    if has_chm:
        stats["chm_missing_px"] = int((~np.isfinite(chm)).sum())

    stats["enabled"] = True
    stats["canopy_before"] = int(base_canopy.sum()) if base_canopy is not None else int(optical.sum())
    stats["canopy_after"] = int(canopy.sum())
    return canopy, stats


__all__ = [
    "ElevationEvidence", "ElevationParams", "ChmThresholdField", "fuse_canopy",
    "CORE_CHM", "VETO_CHM", "AUTO_YOUNG_CORE_CHM", "AUTO_YOUNG_VETO_CHM", "FROND_MIN_CHM",
    "AGE_ZONE_PRESETS",
    "SEG_OTHER", "SEG_TREE", "SEG_BUILDING", "SEG_POLE",
    "SEG_GROUND", "SEG_WATER", "SEG_NODATA",
]

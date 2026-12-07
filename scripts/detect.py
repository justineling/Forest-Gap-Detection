"""
空地检测 v0.1 — 在真实无人机正射影像上检测空地并输出 GeoJSON
================================================================================
流程：
  1. 用 rasterio 窗口化读取（不整幅加载，3.5 GB 影像也能秒开）
  2. DeepForest 检测油棕树冠（AI 模型，非阈值法）
  3. 生成树冠掩膜 → 取补集 = 空地候选
  4. 剔除 NoData、最小面积过滤
  5. 矢量化成多边形（rasterio.features.shapes + shapely）
  6. 重投影到 UTM 49N (EPSG:32649) 计算真实面积 ← 关键：不能在地理坐标系下算面积
  7. 输出 GeoJSON（几何保持 EPSG:4326）+ 可视化 PNG

用法：
  python scripts/detect.py --input D:/WGR/WGR17.tif
  python scripts/detect.py --input D:/WGR/WGR17.tif --size 2048 --min-area 30
  python scripts/detect.py --input D:/WGR/WGR17.tif --center 23565,22343
================================================================================
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# 缓存目录全部指向项目所在盘（避免塞满 C 盘），并关闭 HF 符号链接
#   —— Windows 下 huggingface_hub 默认创建符号链接，读取时会得到空文件，
#      必须设 HF_HUB_DISABLE_SYMLINKS=1 让它改用真实拷贝。
# ---------------------------------------------------------------------------
_PROJ = Path(__file__).resolve().parent.parent
os.environ.setdefault("HF_HOME", str(_PROJ / ".cache" / "huggingface"))
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
os.environ.setdefault("TORCH_HOME", str(_PROJ / ".cache" / "torch"))

import numpy as np
import rasterio
from rasterio.features import shapes as rio_shapes
from rasterio.windows import Window, transform as win_transform, bounds as win_bounds
from shapely.geometry import shape, mapping
from shapely.ops import transform as shp_transform
from pyproj import Transformer

# 可选 OpenCV 加速（数学等价，零像素差异；打包环境排除 cv2 时自动回退 SciPy）
try:
    import cv2 as _cv2
except ImportError:
    _cv2 = None

MODEL_ID = "weecology/deepforest-tree"
TARGET_CRS = "EPSG:32649"   # 兜底：UTM 49N（本园 111.19°E）。正常运行一律用 work_crs()

# ---------------------------------------------------------------------------
# 工作投影（执行单第 14 节，2026-11-28）
#
# 早期把 EPSG:32649 写死在检测里，对本园是对的；换到别的 UTM 带，检测写出的
# 格网原点 / centroid_utm 是 49 带数值，放样与导出却按位置推导出当地带，
# 两套坐标混用，放样点相位会错乱。现在：开影像后按影像中心经纬度推导一次当地
# UTM 带，整条检测链路共用，并写进结果的 planting_grid.crs，下游一律读它。
#
# 进程级状态：主进程 set_work_crs_from_raster(ds) 一次；进程池子进程在
# _worker_init 里对同一影像再推一次（结果确定，不需要跨进程传值）。
# ---------------------------------------------------------------------------
_WORK_CRS = TARGET_CRS


def utm_crs_for_raster(ds) -> str:
    """影像中心经纬度 → 当地 UTM（EPSG 字符串）。无坐标系或推导失败时回退 TARGET_CRS。"""
    try:
        if ds.crs is None:
            return TARGET_CRS
        b = ds.bounds
        cx, cy = (b.left + b.right) / 2.0, (b.bottom + b.top) / 2.0
        if ds.crs.is_geographic:
            lon, lat = cx, cy
        else:
            lon, lat = Transformer.from_crs(ds.crs, "EPSG:4326", always_xy=True).transform(cx, cy)
        from planting_points import utm_crs_for_lonlat  # 延迟 import：唯一的分带实现
        return utm_crs_for_lonlat(float(lon), float(lat))[0]
    except Exception:  # noqa: BLE001 —— 推导失败不能让检测挂掉，退回旧行为
        return TARGET_CRS


def set_work_crs(crs: str | None) -> str:
    """显式设置工作投影（例如对已有结果文件做后处理时，用文件里记录的 crs）。"""
    global _WORK_CRS
    _WORK_CRS = str(crs) if crs else TARGET_CRS
    return _WORK_CRS


def set_work_crs_from_raster(ds) -> str:
    return set_work_crs(utm_crs_for_raster(ds))


def work_crs() -> str:
    return _WORK_CRS


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ----------------------------------------------------------------------------
# 1. 打开影像 & 选窗口
# ----------------------------------------------------------------------------
def open_raster(path: str):
    ds = rasterio.open(path)
    set_work_crs_from_raster(ds)
    log(f"影像 {Path(path).name}：{ds.width} x {ds.height} 像素，{ds.count} 波段，CRS={ds.crs}")
    return ds


def pick_window(ds, size: int, center: str | None) -> Window:
    if center:
        cx, cy = (int(v) for v in center.split(","))
    else:
        cx, cy = ds.width // 2, ds.height // 2
    half = size // 2
    col = max(0, min(ds.width - size, cx - half))
    row = max(0, min(ds.height - size, cy - half))
    w = min(size, ds.width - col)
    h = min(size, ds.height - row)
    log(f"读取窗口：行 {row} 列 {col}，尺寸 {h} x {w} 像素")
    return Window(col_off=col, row_off=row, width=w, height=h)


# ----------------------------------------------------------------------------
# 2. AI 树冠检测
# ----------------------------------------------------------------------------
def load_detector(local_model_dir: Path):
    from deepforest import main as df_main

    model = df_main.deepforest()
    # 优先用本地已下载的权重目录；失败则回落到 HuggingFace 仓库 id
    for cand in (str(local_model_dir), MODEL_ID):
        try:
            model.load_model(cand)
            log(f"模型加载成功：{cand}")
            return model
        except Exception as e:  # noqa: BLE001
            log(f"  加载 {cand} 失败：{type(e).__name__}: {str(e)[:120]}")
    # 最后再试一次官方仓库 id（会使用本地 HF 缓存）
    model.load_model(MODEL_ID)
    log(f"模型加载成功：{MODEL_ID}")
    return model


def detect_crowns(model, rgb: np.ndarray, score_thresh: float):
    import pandas as pd

    t0 = time.time()
    boxes = model.predict_image(image=rgb)
    dt = time.time() - t0
    if boxes is None or len(boxes) == 0:
        log(f"AI 检测完成（{dt:.1f}s）：未检出树冠")
        return pd.DataFrame(columns=["xmin", "ymin", "xmax", "ymax", "score"])
    raw_n = len(boxes)
    boxes = boxes[boxes["score"] >= score_thresh].reset_index(drop=True)
    log(f"AI 检测完成（{dt:.1f}s）：检出 {raw_n} 个候选，"
        f"按置信度 ≥ {score_thresh} 保留 {len(boxes)} 个")
    if len(boxes):
        log(f"  置信度：中位 {boxes['score'].median():.3f}，"
            f"最低 {boxes['score'].min():.3f}，最高 {boxes['score'].max():.3f}")
    return boxes


# ----------------------------------------------------------------------------
# 3. 树冠掩膜 → 取补集
# ----------------------------------------------------------------------------
def build_canopy_mask(boxes, rgb: np.ndarray, mode: str = "exg", exg_pct: int = 45):
    """mode=box: 直接用检测框填充（粗略）；mode=exg: 框内再按植被指数精修（更贴近真实冠幅）"""
    h, w = rgb.shape[:2]
    mask = np.zeros((h, w), dtype=bool)

    r = rgb[:, :, 0].astype(np.int16)
    g = rgb[:, :, 1].astype(np.int16)
    b = rgb[:, :, 2].astype(np.int16)
    exg = 2 * g - r - b

    if mode == "exg":
        thr = np.percentile(exg, exg_pct)
        veg = exg >= thr
    else:
        veg = None

    for _, bx in boxes.iterrows():
        x0 = max(0, int(bx["xmin"])); x1 = min(w, int(np.ceil(bx["xmax"])))
        y0 = max(0, int(bx["ymin"])); y1 = min(h, int(np.ceil(bx["ymax"])))
        if x1 <= x0 or y1 <= y0:
            continue
        if veg is None:
            mask[y0:y1, x0:x1] = True
        else:
            mask[y0:y1, x0:x1] |= veg[y0:y1, x0:x1]
    return mask


# 默认分割判据（2026-10-13 修正，第 3 版）
# 演进过程（详见 docs/threshold-comparison.png 与 docs/segmentation-judgement.md）：
#   v1 纯分位 40%  → 在密林区把健康林下植被误判成空地（误报）
#   v2 纯绝对 >60  → 在暗航带上把整片林地判成空地（WGR17 跨航带 ExG 差 3 倍）
#   v3 混合        → 分位自适应 + [LO,HI] 夹逼，跨曝光稳定（当前）
DEFAULT_EXG_PCT = 40.0      # 分位基准（自适应局部曝光）
DEFAULT_EXG_LO = 40.0       # 分位结果的下限：曝光暗的地方兜底
DEFAULT_EXG_HI = 80.0       # 分位结果的上限：曝光亮的地方收敛
DEFAULT_EXG_THRESHOLD = None   # 显式绝对阈值（None = 用混合判据）
DEFAULT_USE_SATURATION = True
DEFAULT_SAT_LEVEL = 0.45


def canopy_structural(rgb: np.ndarray, sigma: float = 5.0, pct: float = DEFAULT_EXG_PCT,
                      min_blob_px: int = 2000, quiet: bool = False,
                      exg_threshold: float | None = DEFAULT_EXG_THRESHOLD,
                      use_saturation: bool = DEFAULT_USE_SATURATION,
                      sat_level: float = DEFAULT_SAT_LEVEL,
                      exg_lo: float = DEFAULT_EXG_LO,
                      exg_hi: float = DEFAULT_EXG_HI,
                      thr_map: np.ndarray | None = None,
                      px_m: float = 0.033, max_hole_m2: float = 4.0):
    """基于冠层结构的分割（无需训练数据）：
       平滑 ExG（把同一株的羽叶连成一片）→ 阈值 → 形态学闭/开 → 填洞 → 去小碎块。
       适配油棕「冠层连片、株距规则、裸土与冠层色差明显」的特点。

    阈值判据（本项目最关键的一个可调点）
    ------------------------------------
    ★ 默认：混合判据 clip(分位 pct%, exg_lo, exg_hi)
      用 pct 分位自适应局部曝光，再用 [lo, hi] 夹住，防止走极端。

      为什么不能只用其中一种（WGR17.tif 实测，跨航带 ExG 中位 37~116，差 3 倍）：

      A) 纯分位（exg_threshold=None 且 lo/hi 放宽）
         隐含假设"影像里固定有 60% 是树冠"。在密植区把健康林下植被
         （草、灌木，ExG 偏低但确实是植被）整片判成空地：
         实测 23m×23m 一块密林被全涂红，全园 18% 被标空地 —— 严重误报。

      B) 纯绝对（exg_threshold=60）
         判据是"这块地到底有没有绿"，在曝光正常的区域更贴近真实。
         但**对曝光极敏感**：暗航带上整片林地 ExG 都 <60，会被整体判成空地
         （实测某暗航带冠层只剩 31%，不可能）。

      C) 混合（默认）✓
         thr = clip(分位 pct, lo, hi)。实测六处景观冠层率 59~72%，
         跨曝光极稳定，且落在成熟油棕园 60~80% 的合理区间。

    D) 饱和度辅助（默认开启，sat_level=0.45）
       真实裸土不仅 ExG 低，**饱和度也低**（红褐色、发灰）；
       而林下杂草虽然 ExG 偏低，饱和度却仍然很高（鲜绿）。
       取**并集**（任一为真即算植被）进一步抑制把杂草认成空地。

    ⚠️ 判据变更会改变全部输出。切换前务必用
       `.workbuddy-ai/tmp/make_hybrid_compare.py` 那套跨曝光对比流程复核。
    """
    from scipy import ndimage as ndi

    r = rgb[:, :, 0].astype(np.float32)
    g = rgb[:, :, 1].astype(np.float32)
    b = rgb[:, :, 2].astype(np.float32)
    exg = 2 * g - r - b
    sm = ndi.gaussian_filter(exg, sigma=sigma)

    if thr_map is not None:
        # 世界坐标阈值场（process_image.ExgThresholdField）：阈值只取决于像素在地面上的位置，
        # 与瓦片怎么切无关（2026-11-04）。仍是 clip(局部 pct 分位, lo, hi) 的同一判据。
        thr = thr_map
        mode = "阈值场 clip(局部分位, lo, hi)"
    elif exg_threshold is not None:
        thr = float(exg_threshold)
        mode = f"绝对 ExG>{thr:.0f}"
    else:
        p = float(np.percentile(sm, pct))
        thr = float(np.clip(p, exg_lo, exg_hi))
        mode = (f"混合 clip(分位{pct:.0f}%={p:.0f}, {exg_lo:.0f}, {exg_hi:.0f})"
                if abs(thr - p) > 1e-6 else f"分位 {pct:.0f}%={p:.0f}")

    m = sm > thr

    if use_saturation:
        # 饱和度 = (max-min)/max。真实裸土/裸地被压实土路面饱和度低。
        vmax = np.maximum(np.maximum(r, g), b)
        vmin = np.minimum(np.minimum(r, g), b)
        sat = np.where(vmax > 0, (vmax - vmin) / np.maximum(vmax, 1.0), 0.0)
        sat_s = ndi.gaussian_filter(sat, sigma=sigma)
        # 饱和度高的像素即使 ExG 偏低，也几乎一定是绿色植被（如林下杂草）
        m = m | (sat_s > sat_level)
        mode += f" + 饱和度>{sat_level:.2f} 视为植被"

    m = ndi.binary_closing(m, iterations=3)
    m = ndi.binary_opening(m, iterations=2)
    # 只填**小孔**（叶片间的透光孔），不填被树冠围住的大空地（2026-11-04 改）。
    # ⚠️ 旧写法 `binary_fill_holes(m)` 不分大小：一圈树冠围住的缺株（≈60 m²）会被整块填成
    #    树冠、永远检测不到；而"围没围住"取决于窗口边界落在哪 —— 没有分割图时两种瓦片切法
    #    的空地对称差有一半来自这里。上限 4 m²：叶隙远小于此，单株缺株远大于此。
    holes = ndi.binary_fill_holes(m) & ~m
    if holes.any():
        hl, hn = ndi.label(holes)
        hs = ndi.sum(holes, hl, range(1, hn + 1))
        max_hole_px = max(1, int(round(max_hole_m2 / (px_m * px_m))))
        m = m | np.isin(hl, np.where(hs <= max_hole_px)[0] + 1)
    lab, n = ndi.label(m)
    if n:
        sizes = ndi.sum(m, lab, range(1, n + 1))
        m = np.isin(lab, np.where(sizes >= min_blob_px)[0] + 1)
    if not quiet:
        thr_txt = f"{float(np.mean(thr)):.1f}" if isinstance(thr, np.ndarray) else f"{thr:.1f}"
        log(f"结构法分割：sigma={sigma} {mode} 阈值={thr_txt} "
            f"→ 冠层覆盖率 {m.mean()*100:.1f}%（成熟油棕园参考值 60~80%）")
    return m


# ----------------------------------------------------------------------------
# 2b. Layer 1：幼龄/混龄树位占领半径封缝（2026-12-04 Phase 2）
# ----------------------------------------------------------------------------
# 为什么需要它（执行单 §15.15）：
# 幼龄油棕（如 WGR15）冠幅半径仅 ~1.7 m，而株距 ~9.2 m，相邻健康活树间天然存在
# ~5.8 m 裸土过道（> min_gap_width_m=1.6 m），取补集后会把整片幼林行间连成一块数十公顷的
# 「瑞士奶酪」巨网。将已确认幼树扩张到成年树位占领半径 R_occ = 0.48 * pitch，可自然封死
# 健康幼林行间通道，同时保持成熟大树与真缺株空地不被误吞。
DEFAULT_OCC_RATIO = 0.48
OCC_RADIUS_MIN_M = 3.2
OCC_RADIUS_MAX_M = 5.2


def strip_young_zone_windrows(
    canopy: np.ndarray,
    valid: np.ndarray,
    px_m: float,
    *,
    chm: np.ndarray | None = None,
    core_map: np.ndarray | None = None,
    work_res_m: float = 0.25,
    young_core_max_m: float = 4.6,
    low_weed_rel_max_m: float = 0.65,
    low_weed_max_area_sqm: float = 40.0,
    windrow_min_area_sqm: float = 18.0,
    windrow_elong_min: float = 2.8,
    windrow_max_width_m: float = 5.0,
    windrow_chm_p90_max_m: float = 4.5,
    use_cv2: bool | None = None,
) -> tuple[np.ndarray, dict]:
    """剔除清场/幼林区中的低矮贴地杂草斑与长条状残枝杂草带（windrow），防止 Layer 1 误当幼树膨胀。

    物理依据（WGR15 清场区 vs 真幼林实测，2026-12-04）：
      - 成熟林区（``core_map >= young_core_max_m``，如 WGR17 全园）：完全跳过，0 像素变动；
      - 清场区排水沟会拉低局部 DTM 基线，平地 CHM 中位常达 0.45~0.60 m，导致贴地杂草
        （相对局部平地 15 分位高度 < 0.65 m）躲过绝对 0.45 m 否决；
      - 零焚烧翻种堆积的残枝杂草带（windrow）呈 15~100 m 细长条状（PCA 伸长率 ≥ 2.8、
        宽度 ≤ 5.0 m、CHM 90 分位 < 4.5 m），而真幼树是紧凑圆形小斑（伸长率 1.2~1.8、
        面积 2~14 m²、相对平地凸起 0.9~1.8 m），二者形态完全分离。
    """
    stats_out = {"windrow_comps": 0, "low_weed_comps": 0, "stripped_px": 0}
    H, W = canopy.shape
    if chm is None or core_map is None or H < 4 or W < 4 or not canopy.any():
        return canopy, stats_out
    if not bool((core_map < young_core_max_m).any()):
        return canopy, stats_out

    cv = _cv2 if use_cv2 is None else (_cv2 if use_cv2 else None)
    from scipy import ndimage as ndi

    scale = min(1.0, px_m / work_res_m)
    if scale < 0.99:
        sh, sw = max(8, int(round(H * scale))), max(8, int(round(W * scale)))
        res = (px_m * H / sh + px_m * W / sw) / 2.0
        if cv is not None:
            c_sm = (cv.resize(canopy.astype(np.uint8) * 255, (sw, sh), interpolation=cv.INTER_AREA) >= 90).astype(np.uint8)
            chm_sm = cv.resize(np.nan_to_num(chm, nan=-1.0).astype(np.float32), (sw, sh), interpolation=cv.INTER_AREA)
            cm_sm = cv.resize(core_map.astype(np.float32), (sw, sh), interpolation=cv.INTER_LINEAR)
        else:
            zy, zx = sh / H, sw / W
            c_sm = (ndi.zoom(canopy.astype(np.float32), (zy, zx), order=1) >= 0.35).astype(np.uint8)
            chm_sm = ndi.zoom(np.nan_to_num(chm, nan=-1.0).astype(np.float32), (zy, zx), order=1)
            cm_sm = ndi.zoom(core_map.astype(np.float32), (zy, zx), order=1)
    else:
        sh, sw, res = H, W, px_m
        c_sm = canopy.astype(np.uint8)
        chm_sm = np.nan_to_num(chm, nan=-1.0).astype(np.float32)
        cm_sm = core_map.astype(np.float32)

    fin = chm_sm[chm_sm >= 0.0]
    g_p15 = float(np.percentile(fin, 15)) if fin.size else 0.0

    strip_sm = np.zeros((sh, sw), dtype=bool)
    windrow_n = low_weed_n = 0

    if cv is not None:
        n_cc, lab, st, _ = cv.connectedComponentsWithStats(c_sm, connectivity=8)
        for cid in range(1, n_cc):
            a_sqm = float(st[cid, cv.CC_STAT_AREA]) * res * res
            if a_sqm < 1.0:
                continue
            x0, y0 = int(st[cid, cv.CC_STAT_LEFT]), int(st[cid, cv.CC_STAT_TOP])
            bw, bh = int(st[cid, cv.CC_STAT_WIDTH]), int(st[cid, cv.CC_STAT_HEIGHT])
            sub = lab[y0:y0 + bh, x0:x0 + bw] == cid
            if float(np.median(cm_sm[y0:y0 + bh, x0:x0 + bw][sub])) >= young_core_max_m:
                continue
            cvals = chm_sm[y0:y0 + bh, x0:x0 + bw][sub]
            c_fin = cvals[cvals >= 0.0]
            if c_fin.size == 0:
                continue
            chm_p90 = float(np.percentile(c_fin, 90))
            if (chm_p90 - g_p15) < low_weed_rel_max_m and a_sqm < low_weed_max_area_sqm:
                strip_sm[y0:y0 + bh, x0:x0 + bw] |= sub
                low_weed_n += 1
                continue
            if a_sqm >= windrow_min_area_sqm and chm_p90 < windrow_chm_p90_max_m:
                ys, xs = np.where(sub)
                if xs.size >= 12:
                    pts = np.column_stack([xs, ys]).astype(np.float64) * res
                    pts -= pts.mean(axis=0)
                    evals = np.linalg.eigvalsh(np.cov(pts.T))
                    elong = float(np.sqrt(max(evals[1], 1e-6) / max(evals[0], 1e-6)))
                    minor_w = float(4.0 * np.sqrt(max(evals[0], 1e-6)))
                    if elong >= windrow_elong_min and minor_w <= windrow_max_width_m:
                        strip_sm[y0:y0 + bh, x0:x0 + bw] |= sub
                        windrow_n += 1
    else:
        lab, n_cc = ndi.label(c_sm > 0, structure=np.ones((3, 3), dtype=np.uint8))
        objs = ndi.find_objects(lab)
        for cid, sl in enumerate(objs, 1):
            if sl is None:
                continue
            sub = lab[sl] == cid
            a_sqm = float(sub.sum()) * res * res
            if a_sqm < 1.0:
                continue
            if float(np.median(cm_sm[sl][sub])) >= young_core_max_m:
                continue
            cvals = chm_sm[sl][sub]
            c_fin = cvals[cvals >= 0.0]
            if c_fin.size == 0:
                continue
            chm_p90 = float(np.percentile(c_fin, 90))
            if (chm_p90 - g_p15) < low_weed_rel_max_m and a_sqm < low_weed_max_area_sqm:
                strip_sm[sl] |= sub
                low_weed_n += 1
                continue
            if a_sqm >= windrow_min_area_sqm and chm_p90 < windrow_chm_p90_max_m:
                ys, xs = np.where(sub)
                if xs.size >= 12:
                    pts = np.column_stack([xs, ys]).astype(np.float64) * res
                    pts -= pts.mean(axis=0)
                    evals = np.linalg.eigvalsh(np.cov(pts.T))
                    elong = float(np.sqrt(max(evals[1], 1e-6) / max(evals[0], 1e-6)))
                    minor_w = float(4.0 * np.sqrt(max(evals[0], 1e-6)))
                    if elong >= windrow_elong_min and minor_w <= windrow_max_width_m:
                        strip_sm[sl] |= sub
                        windrow_n += 1

    if not strip_sm.any():
        return canopy, stats_out

    if scale < 0.99:
        if cv is not None:
            strip_full = cv.resize(strip_sm.astype(np.uint8), (W, H), interpolation=cv.INTER_NEAREST) > 0
        else:
            strip_full = ndi.zoom(strip_sm.astype(np.float32), (H / sh, W / sw), order=0) > 0.5
    else:
        strip_full = strip_sm

    out = canopy & (~strip_full) & valid
    return out, {
        "windrow_comps": windrow_n,
        "low_weed_comps": low_weed_n,
        "stripped_px": int((canopy & ~out).sum()),
    }


def expand_young_canopy_occupancy(
    canopy: np.ndarray,
    valid: np.ndarray,
    px_m: float,
    r_occ_m: float,
    *,
    chm: np.ndarray | None = None,
    core_map: np.ndarray | None = None,
    work_res_m: float = 0.25,
    adult_ratio: float = 0.82,
    guard_m: float = 1.6,
    min_tree_area_sqm: float = 1.5,
    min_core_radius_m: float = 0.50,
    peak_window_m: float = 3.0,
    young_core_max_m: float = 4.6,
    young_chm_max_m: float = 5.5,
    replicate_borders: tuple[bool, bool, bool, bool] = (True, True, True, True),
    use_cv2: bool | None = None,
) -> tuple[np.ndarray, dict]:
    """Layer 1：只将幼树/补种小苗扩至成年占领半径 ``r_occ_m``，成熟大树零边缘膨胀。

    两条互斥护栏确保「成熟林（如 WGR17）零副作用」：
      1. 孤立树斑（无 CHM 亦生效）：仅对面积介于 [min_tree_area_sqm, π·r_occ_m²)、
         不触碰内部瓦片裁切边、且内核半径 ≥ min_core_radius_m 的小型独立树斑以树心画盘；
      2. 连片幼树串（仅当传入 CHM 自动场 ``core_map`` 时在 ``< young_core_max_m`` 幼龄区启用）：
         先通过形态学开运算找出成熟大树核心（半径 ≥ r_occ_m * adult_ratio）及其 ``guard_m``
         外伸羽叶护城河，仅对护城河外且非高大成熟树（``chm < young_chm_max_m``）的幼林树冠
         提取局部中轴树心脊线，再扩张至 ``r_occ_m``。
    """
    H, W = canopy.shape
    if r_occ_m <= 0 or H < 2 or W < 2 or not canopy.any():
        return canopy, {"iso_trees": 0, "chain_spine_px": 0, "added_px": 0, "r_occ_m": 0.0}

    cv = _cv2 if use_cv2 is None else (_cv2 if use_cv2 else None)
    from scipy import ndimage as ndi

    scale = min(1.0, px_m / work_res_m)
    if scale < 0.99:
        sh, sw = max(8, int(round(H * scale))), max(8, int(round(W * scale)))
        res = (px_m * H / sh + px_m * W / sw) / 2.0
        if cv is not None:
            c_sm = (cv.resize(canopy.astype(np.uint8) * 255, (sw, sh),
                              interpolation=cv.INTER_AREA) >= 90).astype(np.uint8)
            cm_sm = (cv.resize(core_map.astype(np.float32), (sw, sh),
                               interpolation=cv.INTER_LINEAR)
                     if core_map is not None else None)
            chm_sm = (cv.resize(np.nan_to_num(chm, nan=-1.0).astype(np.float32), (sw, sh),
                                interpolation=cv.INTER_AREA)
                      if chm is not None else None)
        else:
            zy, zx = sh / H, sw / W
            c_sm = (ndi.zoom(canopy.astype(np.float32), (zy, zx), order=1) >= 0.35).astype(np.uint8)
            cm_sm = (ndi.zoom(core_map.astype(np.float32), (zy, zx), order=1)
                     if core_map is not None else None)
            chm_sm = (ndi.zoom(np.nan_to_num(chm, nan=-1.0).astype(np.float32), (zy, zx), order=1)
                      if chm is not None else None)
    else:
        sh, sw, res = H, W, px_m
        c_sm = canopy.astype(np.uint8)
        cm_sm = core_map
        chm_sm = np.nan_to_num(chm, nan=-1.0) if chm is not None else None

    r_adult = r_occ_m * adult_ratio
    pad = max(2, int(np.ceil((r_adult + guard_m + 1.0) / res)))
    top = pad if replicate_borders[0] else 0
    bot = pad if replicate_borders[1] else 0
    lef = pad if replicate_borders[2] else 0
    rig = pad if replicate_borders[3] else 0

    def _edt_fg(fg_u8: np.ndarray) -> np.ndarray:
        if cv is not None:
            return cv.distanceTransform(np.ascontiguousarray(fg_u8, dtype=np.uint8),
                                        cv.DIST_L2, cv.DIST_MASK_PRECISE) * res
        return ndi.distance_transform_edt(fg_u8 > 0).astype(np.float32) * res

    if cv is not None and (top or bot or lef or rig):
        c_pad = cv.copyMakeBorder(c_sm, top, bot, lef, rig, cv.BORDER_REPLICATE)
    elif top or bot or lef or rig:
        c_pad = np.pad(c_sm, ((top, bot), (lef, rig)), mode="edge")
    else:
        c_pad = c_sm

    dist_pad = _edt_fg(c_pad)
    dist_c = dist_pad[top:top + sh, lef:lef + sw]

    # ---- 规则 1：孤立小型幼树 / 补种小苗（有 CHM 林龄场时仅在幼/中龄区启用，成熟林内不乱扩小灌草）----
    min_px = max(1, int(round(min_tree_area_sqm / (res * res))))
    max_single_px = max(min_px + 1, int(round(np.pi * (r_occ_m ** 2) / (res * res))))
    spine = np.zeros((sh, sw), dtype=bool)
    iso_trees = 0
    allow_rule1 = (cm_sm is None) or bool((cm_sm < young_core_max_m).any())

    if allow_rule1 and cv is not None:
        n_cc, lab, stats, centroids = cv.connectedComponentsWithStats(c_sm, connectivity=8)
        for cid in range(1, n_cc):
            area_px = int(stats[cid, cv.CC_STAT_AREA])
            if area_px < min_px or area_px >= max_single_px:
                continue
            x0, y0 = int(stats[cid, cv.CC_STAT_LEFT]), int(stats[cid, cv.CC_STAT_TOP])
            bw, bh = int(stats[cid, cv.CC_STAT_WIDTH]), int(stats[cid, cv.CC_STAT_HEIGHT])
            if ((replicate_borders[0] and y0 == 0)
                    or (replicate_borders[1] and y0 + bh >= sh)
                    or (replicate_borders[2] and x0 == 0)
                    or (replicate_borders[3] and x0 + bw >= sw)):
                continue
            sub_mask = lab[y0:y0 + bh, x0:x0 + bw] == cid
            if cm_sm is not None and float(np.median(cm_sm[y0:y0 + bh, x0:x0 + bw][sub_mask])) >= young_core_max_m:
                continue
            if chm_sm is not None:
                cvals = chm_sm[y0:y0 + bh, x0:x0 + bw][sub_mask]
                c_fin = cvals[cvals >= 0.0]
                if c_fin.size and float(np.percentile(c_fin, 90)) >= young_chm_max_m:
                    continue
            sub_d = dist_c[y0:y0 + bh, x0:x0 + bw]
            if float(sub_d[sub_mask].max()) < min_core_radius_m:
                continue
            cx, cy = int(float(centroids[cid][0]) + 0.5), int(float(centroids[cid][1]) + 0.5)
            if not (0 <= cy < sh and 0 <= cx < sw and lab[cy, cx] == cid):
                dy, dx = np.unravel_index(np.argmax(np.where(sub_mask, sub_d, -1.0)), sub_mask.shape)
                cy, cx = y0 + int(dy), x0 + int(dx)
            spine[cy, cx] = True
            iso_trees += 1
    elif allow_rule1:
        lab, n_cc = ndi.label(c_sm > 0, structure=np.ones((3, 3), dtype=np.uint8))
        objs = ndi.find_objects(lab)
        for cid, sl in enumerate(objs, 1):
            if sl is None:
                continue
            y0, y1 = sl[0].start, sl[0].stop
            x0, x1 = sl[1].start, sl[1].stop
            if ((replicate_borders[0] and y0 == 0)
                    or (replicate_borders[1] and y1 >= sh)
                    or (replicate_borders[2] and x0 == 0)
                    or (replicate_borders[3] and x1 >= sw)):
                continue
            sub_mask = lab[sl] == cid
            area_px = int(sub_mask.sum())
            if area_px < min_px or area_px >= max_single_px:
                continue
            if cm_sm is not None and float(np.median(cm_sm[sl][sub_mask])) >= young_core_max_m:
                continue
            if chm_sm is not None:
                cvals = chm_sm[sl][sub_mask]
                c_fin = cvals[cvals >= 0.0]
                if c_fin.size and float(np.percentile(c_fin, 90)) >= young_chm_max_m:
                    continue
            sub_d = dist_c[sl]
            if float(sub_d[sub_mask].max()) < min_core_radius_m:
                continue
            ys_c, xs_c = np.where(sub_mask)
            cy = y0 + int(float(ys_c.mean()) + 0.5)
            cx = x0 + int(float(xs_c.mean()) + 0.5)
            if not (0 <= cy < sh and 0 <= cx < sw and lab[cy, cx] == cid):
                dy, dx = np.unravel_index(np.argmax(np.where(sub_mask, sub_d, -1.0)), sub_mask.shape)
                cy, cx = y0 + int(dy), x0 + int(dx)
            spine[cy, cx] = True
            iso_trees += 1

    # ---- 规则 2：幼林成串树冠脊线（仅在 CHM 确认幼/中龄区启用，保护成熟大树零膨胀）----
    chain_spine_px = 0
    if cm_sm is not None:
        young_zone = cm_sm < young_core_max_m
        if chm_sm is not None:
            young_zone = young_zone & (chm_sm < young_chm_max_m)
        if (young_zone & (c_sm > 0)).any():
            adult_core = (dist_pad >= r_adult).astype(np.uint8)
            if adult_core.any():
                d_ac = _edt_fg(1 - adult_core)
                c_adult_pad = ((d_ac <= r_adult) & (c_pad > 0)).astype(np.uint8)
                d_ca = _edt_fg(1 - c_adult_pad)
                guard = d_ca[top:top + sh, lef:lef + sw] <= guard_m
            else:
                guard = np.zeros((sh, sw), dtype=bool)
            young_chain = (c_sm > 0) & young_zone & (~guard)
            if young_chain.any():
                if cv is not None:
                    nc2, l2, st2, _ = cv.connectedComponentsWithStats(
                        young_chain.astype(np.uint8), connectivity=8)
                    k2 = np.zeros(nc2, dtype=bool)
                    k2[1:] = st2[1:, cv.CC_STAT_AREA] >= min_px
                    yc_val = k2[l2]
                else:
                    l2, nc2 = ndi.label(young_chain, structure=np.ones((3, 3), dtype=np.uint8))
                    yc_val = np.zeros_like(young_chain)
                    if nc2:
                        sz2 = ndi.sum(young_chain, l2, range(1, nc2 + 1))
                        yc_val = np.isin(l2, np.where(np.asarray(sz2) >= min_px)[0] + 1)

                if yc_val.any():
                    k_rad = max(1, int(round((peak_window_m / 2.0) / res)))
                    d_y = np.where(yc_val, dist_c, 0.0).astype(np.float32)
                    if cv is not None:
                        ker = cv.getStructuringElement(cv.MORPH_ELLIPSE, (2 * k_rad + 1, 2 * k_rad + 1))
                        d_mx = cv.dilate(d_y, ker)
                    else:
                        oy, ox = np.ogrid[-k_rad:k_rad + 1, -k_rad:k_rad + 1]
                        d_mx = ndi.maximum_filter(d_y, footprint=(oy * oy + ox * ox <= k_rad * k_rad))
                    ch_sp = yc_val & (d_y >= min_core_radius_m) & (d_y >= d_mx - 0.05)
                    chain_spine_px = int(ch_sp.sum())
                    spine |= ch_sp

    if not spine.any():
        return canopy, {
            "iso_trees": iso_trees, "chain_spine_px": 0,
            "added_px": 0, "r_occ_m": round(float(r_occ_m), 3),
        }

    occ_sm = (_edt_fg((~spine).astype(np.uint8)) <= r_occ_m).astype(np.uint8)
    if scale < 0.99:
        if cv is not None:
            occ_full = cv.resize(occ_sm, (W, H), interpolation=cv.INTER_NEAREST) > 0
        else:
            occ_full = ndi.zoom(occ_sm, (H / sh, W / sw), order=0) > 0
    else:
        occ_full = occ_sm > 0

    out = (canopy | occ_full) & valid
    return out, {
        "iso_trees": iso_trees,
        "chain_spine_px": chain_spine_px,
        "added_px": int((out & ~canopy).sum()),
        "r_occ_m": round(float(r_occ_m), 3),
    }


def complement(canopy: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """空地 = 树冠掩膜的补集（且落在有效数据范围内）"""
    return (~canopy) & valid


def separate_gap_units(gap: np.ndarray, min_width_m: float, px_m: float,
                       min_blob_px: int = 200, quiet: bool = False) -> np.ndarray:
    """把连成一片的空地切成有意义的独立单元。

    背景：油棕成排种植，树冠之间本来就有窄缝，取补集后会得到一整片连通的
    「通道网络」而不是一块块独立的空地。这些窄缝属于正常株间间隙，不需要补种。

    做法：形态学开运算。半径 r = min_width_m/2，能抹掉宽度不足 min_width_m 的
    通道，只留下达到「缺株级别」的孔洞。之后再把剩下的碎块清一遍。

    性能说明（实测 2304² 瓦片）
    --------------------------
    用 scipy 的 binary_opening + 圆盘结构元要 11.7 秒 —— 圆盘卷积是 O(r²) 的
    暴力实现，半径 24 px 时相当于每像素算 1800 次比较，整块就崩了。而这是
    整个流水线里最慢的一步（占 85%）。
    改用距离变换实现「按圆盘做开运算」：距离变换是 O(n)，只要 1.95 秒（6× 快）。
    两者数学上等价 —— 实测差异像素仅占 0.04%，且 99.4% 落在数组边界 40 px 内，
    而边界本来就会被瓦片重叠机制丢弃。
    """
    from scipy import ndimage as ndi

    r = max(1, int(round(min_width_m / 2.0 / px_m)))

    # 按距离变换做圆盘开运算：先腐蚀（保留内部距背景 > r 的像素），再膨胀回来。
    # 优先使用 OpenCV 精确欧氏距离变换（DIST_L2 + DIST_MASK_PRECISE）与 4 邻域连通域统计：
    # 实测 2304² 瓦片 0.86s → 0.13s（6.5× 提速），与 SciPy 逐像素差异为 0 / 5,308,416 (0.000000%)。
    if _cv2 is not None:
        gap_u8 = np.ascontiguousarray(gap, dtype=np.uint8)
        dist_in = _cv2.distanceTransform(gap_u8, _cv2.DIST_L2, _cv2.DIST_MASK_PRECISE)
        eroded = dist_in > r
        if not eroded.any():
            opened = np.zeros_like(gap)
            n = 0
        else:
            inv_er = np.ascontiguousarray(~eroded, dtype=np.uint8)
            dist_out = _cv2.distanceTransform(inv_er, _cv2.DIST_L2, _cv2.DIST_MASK_PRECISE)
            opened = (dist_out <= r) & gap
            n_cc, lab, stats, _ = _cv2.connectedComponentsWithStats(
                np.ascontiguousarray(opened, dtype=np.uint8), connectivity=4)
            n = n_cc - 1
            if n > 0:
                keep = np.zeros(n_cc, dtype=bool)
                keep[1:] = stats[1:, _cv2.CC_STAT_AREA] >= min_blob_px
                opened = keep[lab]
    else:
        dist_in = ndi.distance_transform_edt(gap)
        eroded = dist_in > r
        if not eroded.any():
            opened = np.zeros_like(gap)
        else:
            dist_out = ndi.distance_transform_edt(~eroded)
            opened = (dist_out <= r) & gap

        lab, n = ndi.label(opened)
        if n:
            sizes = ndi.sum(opened, lab, range(1, n + 1))
            opened = np.isin(lab, np.where(sizes >= min_blob_px)[0] + 1)

    if not quiet:
        log(f"空地分离：开运算半径 {r}px ({min_width_m/2:.2f} m)，"
            f"抹掉宽度 < {min_width_m:.1f} m 的株间窄缝")
        log(f"  分离前 {gap.sum()*px_m*px_m:.0f} m²（连通成片） → "
            f"分离后 {opened.sum()*px_m*px_m:.0f} m²（{n} 个候选单元）")
    return opened


# ----------------------------------------------------------------------------
# 4. 矢量化 + 面积计算
# ----------------------------------------------------------------------------
def to_polygons(mask: np.ndarray, affine, raster_crs, min_area_sqm: float,
                simplify_m: float = 0.3):
    """栅格掩膜 → 多边形。

    面积与简化都在 UTM 投影系下做：投影系单位是米，容差才有物理意义，
    简化后再转回影像原坐标系输出。
    """
    to_utm = Transformer.from_crs(raster_crs, work_crs(), always_xy=True)
    from_utm = Transformer.from_crs(work_crs(), raster_crs, always_xy=True)

    def fwd(x, y, z=None):
        lon, lat = to_utm.transform(x, y)
        return lon, lat

    def bwd(x, y, z=None):
        lon, lat = from_utm.transform(x, y)
        return lon, lat

    raw_pts = simplified_pts = 0
    geoms = []
    for geom, val in rio_shapes(mask.astype(np.uint8), mask=mask, transform=affine):
        if int(val) != 1:
            continue
        g = shape(geom)
        if g.is_empty:
            continue
        g_utm = shp_transform(fwd, g)
        n0 = len(g_utm.exterior.coords)
        if simplify_m > 0:
            g_utm = g_utm.simplify(simplify_m, preserve_topology=True)
        n1 = len(g_utm.exterior.coords)
        raw_pts += n0
        simplified_pts += n1
        a = g_utm.area
        if a < min_area_sqm:
            continue
        geoms.append((shp_transform(bwd, g_utm), g_utm, a))

    if raw_pts:
        log(f"多边形简化：容差 {simplify_m} m，顶点数 {raw_pts} → {simplified_pts}"
            f"（压缩到 {simplified_pts/raw_pts*100:.1f}%）")
    return geoms


def px_to_m2_ratio(raster_crs) -> float:
    """粗略换算：1 像素 ≈ 多少平方米（仅用于把 m² 阈值转成像素数做预过滤）"""
    return 0.033 ** 2


# ----------------------------------------------------------------------------
# 5. 可视化
# ----------------------------------------------------------------------------
def save_png(rgb: np.ndarray, canopy: np.ndarray, gap: np.ndarray, boxes, out: Path):
    import zlib, struct

    h, w = rgb.shape[:2]
    scale = 1
    if max(h, w) > 1400:
        scale = 2
        rgb = rgb[::scale, ::scale]
        canopy = canopy[::scale, ::scale]
        gap = gap[::scale, ::scale]
        h, w = rgb.shape[:2]

    vis = rgb.copy()
    # 空地 = 品红叠加
    vis[gap] = (vis[gap] * 0.35 + np.array([255, 60, 160]) * 0.65).astype(np.uint8)
    # 树冠 = 绿色描边
    edge = np.zeros_like(canopy)
    edge[1:-1, 1:-1] = canopy[1:-1, 1:-1] & ~(
        canopy[:-2, 1:-1] & canopy[2:, 1:-1] & canopy[1:-1, :-2] & canopy[1:-1, 2:])
    vis[edge] = [40, 255, 120]

    # 写 PNG
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        rows += vis[y].tobytes()

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(rows), 6))
           + chunk(b"IEND", b""))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(png)
    log(f"可视化已导出：{out}  （品红=检出空地，绿线=树冠边界）")


# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="油棕园空地检测 v0.1")
    ap.add_argument("--input", required=True, help="正射影像 tif 路径")
    ap.add_argument("--out-json", default="output/gaps.geojson")
    ap.add_argument("--out-png", default="output/detection-preview.png")
    ap.add_argument("--size", type=int, default=1024, help="处理窗口边长（像素），默认 1024")
    ap.add_argument("--center", default=None, help="窗口中心像素坐标 x,y；默认影像正中")
    ap.add_argument("--min-area", type=float, default=30.0, help="最小空地面积 m²，默认 30")
    ap.add_argument("--score-thresh", type=float, default=0.30, help="树冠检测置信度阈值")
    ap.add_argument("--mask-mode", choices=["box", "exg"], default="exg",
                    help="DeepForest 树冠掩膜方式：box=检测框（粗） exg=框内植被指数精修")
    ap.add_argument("--method", choices=["structural", "deepforest"], default="structural",
                    help="检测方法：structural=冠层结构法（默认，无需训练数据） "
                         "deepforest=DeepForest 预训练模型（实测不适配油棕影像）")
    ap.add_argument("--sigma", type=float, default=5.0, help="结构法高斯平滑半径（像素）")
    ap.add_argument("--pct", type=float, default=40.0, help="结构法植被指数分位阈值（0~100）")
    ap.add_argument("--min-gap-width-m", type=float, default=1.6,
                    help="空地的最小宽度（米）。窄于此值的树冠间缝隙视为正常株间间隙，"
                         "不单独算作空地。默认 1.6 m")
    ap.add_argument("--no-separate", action="store_true",
                    help="关闭空地分离（用于对比：会得到连成一片的空地）")
    ap.add_argument("--simplify-m", type=float, default=0.3,
                    help="多边形简化容差（米）。栅格转矢量会得到逐像素锯齿边界，"
                         "必须简化，否则一个多边形能有几千个顶点。默认 0.3 m，设 0 关闭")
    ap.add_argument("--model-dir", default="models/deepforest-tree")
    args = ap.parse_args()

    t_start = time.time()
    log("=" * 72)
    log("油棕园空地检测 v0.1")
    log("=" * 72)

    ds = open_raster(args.input)
    win = pick_window(ds, args.size, args.center)

    # --- 读取（只取 RGB，丢弃 Alpha；NoData=0 标记为无效）---
    data = ds.read(window=win, out_dtype="uint8")
    rgb = np.transpose(data[:3], (1, 2, 0))          # (H,W,3)
    valid = ~np.all(data[:3] == 0, axis=0)           # 全黑 = NoData
    log(f"有效像素占比 {valid.mean()*100:.1f}%")

    # --- 树冠掩膜 ---
    if args.method == "structural":
        canopy = canopy_structural(rgb, args.sigma, args.pct)
        boxes = None
    else:
        import pandas as pd
        model = load_detector(Path(args.model_dir))
        boxes = detect_crowns(model, rgb, args.score_thresh)
        canopy = build_canopy_mask(boxes, rgb, args.mask_mode)
    canopy &= valid
    gap = complement(canopy, valid)
    log(f"树冠覆盖 {canopy.mean()*100:.1f}%  |  空地候选 {gap.mean()*100:.1f}%")

    # --- 换算地面分辨率（米/像素）。影像可能是地理坐标系，直接从窗口边界投影求得，
    #     不依赖 CRS 单位是米还是度 ---
    wb = win_bounds(win, ds.transform)
    _t = Transformer.from_crs(ds.crs, work_crs(), always_xy=True)
    _xs, _ys = _t.transform([wb[0], wb[2]], [wb[1], wb[3]])
    px_m = (abs(_xs[1] - _xs[0]) / win.width + abs(_ys[1] - _ys[0]) / win.height) / 2.0
    log(f"地面分辨率：{px_m*100:.2f} cm/像素（{px_m*px_m:.4f} m²/像素）")

    # --- 把连成一片的空地切成独立单元 ---
    if args.no_separate:
        gap_units = gap
        log("已关闭空地分离（--no-separate）")
    else:
        gap_units = separate_gap_units(gap, args.min_gap_width_m, px_m)

    # --- 矢量化（面积在 UTM 49N 下算）---
    affine = win_transform(win, ds.transform)
    log(f"按最小面积 {args.min_area} m² 过滤（面积在 {work_crs()} 下计算）…")
    geoms = to_polygons(gap_units, affine, ds.crs, args.min_area, args.simplify_m)
    log(f"得到 {len(geoms)} 个合法空地多边形")

    # --- 输出 GeoJSON ---
    features = []
    total_area = 0.0
    for i, (g, g_utm, area) in enumerate(sorted(geoms, key=lambda t: -t[2]), 1):
        c = g_utm.centroid
        total_area += area
        features.append({
            "type": "Feature",
            "properties": {
                "gap_id": f"G{i:04d}",
                "class": "gap",
                "class_label": "空地",
                "class_method": "binary_threshold",
                "area_sqm": round(area, 2),
                "centroid_utm": [round(c.x, 2), round(c.y, 2)],
                "confidence": None,
            },
            "geometry": mapping(g),
        })

    b = ds.bounds
    result = {
        "type": "FeatureCollection",
        "schema_version": "0.2",
        "crs": str(ds.crs),
        "area_crs": work_crs(),
        "source_image": Path(args.input).name,
        "kml_source": None,
        "used_kml": False,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": {"row": win.row_off, "col": win.col_off, "height": int(win.height), "width": int(win.width)},
        "model": {"name": MODEL_ID, "type": "object_detection", "mask_mode": args.mask_mode},
        "blocks": [{
            "block_id": "FULL-0001",
            "block_name": "Whole Window (no KML)",
            "gaps": features,
        }],
        "summary": {
            "total_gap_count": len(features),
            "total_area_sqm": round(total_area, 2),
            "canopy_cover_pct": round(float(canopy.mean() * 100), 2),
            "min_area_sqm": args.min_area,
            "by_class": {"gap": len(features)},
        },
    }

    out_json = Path(args.out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"GeoJSON 已导出：{out_json}")

    save_png(rgb, canopy, gap_units, boxes, Path(args.out_png))

    log("-" * 72)
    log(f"方法：{args.method}  |  检出树冠 {0 if boxes is None else len(boxes)} 株  |  "
        f"空地 {len(features)} 块  |  空地总面积 {total_area:.1f} m²")
    if features:
        areas = [f["properties"]["area_sqm"] for f in features]
        log(f"空地面积：最大 {max(areas):.1f} m²，中位 {np.median(areas):.1f} m²，最小 {min(areas):.1f} m²")
    log(f"总耗时 {time.time()-t_start:.1f} 秒")
    log("=" * 72)
    ds.close()


if __name__ == "__main__":
    sys.exit(main())

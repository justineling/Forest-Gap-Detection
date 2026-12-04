"""不可种植地物检测（土地覆盖分类）。

定位
----
识别三类**不属于种植网格、也不该被算作待补种空地**的地物：

* ``road``   —— 园区道路（用户：颜色偏白）
* ``water``  —— 河流 / 水塘
* ``office`` —— 办公生活区、堆料场等大面积硬化场地（用户描述：
  "工人上班/住宿的地方，特点之一是周围都是白色的土地"）

油棕树本身已经是 canopy 掩膜（见 ``detect.py:canopy_structural``），
因此天然不在空地补集里，本模块不需要再检测它。

实测依据（WGR17.tif，全图 18,743,382 有效像元普查，2026-10-13）
------------------------------------------------------------------
白色道路（规则 ``L>170 & S<0.18``，命中 4.92%）：
    最大两个连通域包围盒 706×1095 m 与 793×449 m，
    **填充率仅 0.013~0.014**（面状地物应 > 0.2）→ 典型线状网络。
    光谱签名 RGB≈(196-209, 175-206, 161-185)、L≈180~210、S<0.18、
    ExG≈-5~+39、**纹理 std 0.7~8.0（极平滑）**。

水体（规则 ``B≥G>R``，命中 0.42%）：
    深水会落进"暗区"（L<90 & ExG<10，占 3.51%），
    需按「暗 + 低 ExG + 极低纹理」补充识别。

办公/硬化场地（亮白 + 高填充率面状）：
    实测候选的填充率 0.12~0.55、尺寸 24×46 m ~ 151×65 m，
    与道路用**填充率**区分：道路细长（fill<0.25），office 成片（fill≥0.25）。

工程约束
--------
跨航带曝光差极大（ExG 中位 37→116，差 3 倍），**任何绝对阈值都必须配相对分位兜底**，
思路同 ``detect.py`` 的混合判据：``阈值 = clip(分位数, 下限, 上限)``。
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy import ndimage as ndi

# 可选 OpenCV 加速（数学等价，零像素差异；无 cv2 时自动回退 SciPy）
try:
    import cv2 as _cv2
except ImportError:
    _cv2 = None

__all__ = [
    "LandcoverParams",
    "detect_roads",
    "detect_water",
    "detect_office",
    "detect_unplantable",
    "UNPLANTABLE_CLASSES",
]

UNPLANTABLE_CLASSES: tuple[str, ...] = ("road", "water", "office")

_STRUCT8 = np.ones((3, 3), dtype=bool)
_STRUCT8_U8 = np.ones((3, 3), dtype=np.uint8)


def _morph_open8(mask: np.ndarray) -> np.ndarray:
    if _cv2 is not None:
        return _cv2.morphologyEx(
            np.ascontiguousarray(mask, dtype=np.uint8),
            _cv2.MORPH_OPEN,
            _STRUCT8_U8,
            borderType=_cv2.BORDER_CONSTANT,
            borderValue=0,
        ).astype(bool)
    return ndi.binary_opening(mask, structure=_STRUCT8)


def _morph_close8(mask: np.ndarray) -> np.ndarray:
    if _cv2 is not None:
        return _cv2.morphologyEx(
            np.ascontiguousarray(mask, dtype=np.uint8),
            _cv2.MORPH_CLOSE,
            _STRUCT8_U8,
            borderType=_cv2.BORDER_CONSTANT,
            borderValue=0,
        ).astype(bool)
    return ndi.binary_closing(mask, structure=_STRUCT8)


# ----------------------------------------------------------------------------
# 参数
# ----------------------------------------------------------------------------
@dataclass
class LandcoverParams:
    """三类地物的检测参数。

    默认值全部来自 WGR17.tif 实测，换影像时需重标定（思路同 ExG 判据）。
    """

    # --- 亮度/饱和度（道路与 office 共用"浅色低饱和"特征）---
    # 全图实测（L>170 & S<0.18）：命中 4.92%，共 64,689 m²，
    # 最大连通域 16,056 m²、bbox 1078×1111 m、fill 0.013 → 确认是路网结构。
    # 因此用**固定绝对阈值**作锚点（早期试过"瓦片内 88 分位自适应"，
    # 但在本身偏亮的瓦片里阈值被顶到 185，把 L=170~185 的路面全漏掉了 → 弃用）。
    # 只为暗航带保留一条按比例下调的兜底。
    bright_abs: float = 170.0       # 亮度绝对锚点（实测）
    bright_ref_median: float = 107.0  # 全图亮度中位数，作为"正常曝光"参照
    bright_abs_floor: float = 145.0  # 暗航带下调的底线
    sat_max: float = 0.20           # 饱和度上限（实测白路 S<0.18，留 0.02 余量）

    # --- 形态学：道路 vs office 的分界 ---
    # 全图实测的 fill 分布**完全分离**，用 0.30 一刀切开：
    #   道路/路网碎片：0.013 / 0.050 / 0.056 / 0.065 / 0.131 / 0.164 / 0.168 /
    #                 0.171 / 0.184 / 0.191 / 0.211 / 0.028  → 全部 < 0.30
    #   办公/硬化场地：0.317 / 0.328 / 0.445 / 0.478 / 0.491 / 0.546 / 0.454 / 0.548
    #                                                    → 全部 ≥ 0.30
    road_fill_max: float = 0.30     # fill 低于此值 → 线状 → 道路
    road_min_area_sqm: float = 12.0  # 面积过小的亮斑视为噪声
    # ⚠️ office 最小面积：2026-10-16 评审发现原来卡 400 m² 有**判据缝隙** ——
    #    「fill≥0.30（面状）但 12~400 m²」的亮白地物两个类都不收，会漏成需补种。
    #    实测该缝隙 2,925 m² / 107 块（最大仅 67 m²）；目视实例：水塘旁的**泵房**
    #    （约 80 m² 白屋顶）。油棕园里的水泵房 / 化肥棚 / 砂石堆场普遍只有
    #    20~150 m²，极少有 400 m² 以上的大办公楼 → 门槛下调到 25 m²。
    office_min_area_sqm: float = 25.0   # office 最小面积（泵房/棚屋量级）
    office_fill_min: float = 0.30   # fill 高于此值且面积达标 → 面状 → office

    # --- 水体 ---
    water_blue_margin: float = 0.0  # B 至少比 R 大多少才算水（0 表示只要 B≥G>R）
    # ⚠️ 亮度上限：`B≥G>R` 对**纯白像素**同样成立（实测白路面 RGB=(251,255,255)，
    #    因传感器噪声导致 R 略小于 G/B 就中招），必须把亮白地物排除。
    #    实测分离度极大：真水 L≈88（暗），白路 L≈253（极亮）。取 160 留足余量，
    #    且与道路检测的亮度锚点（L>170）互斥。
    water_lum_max: float = 160.0
    water_dark_lum: float = 90.0    # 深水的亮度上限
    water_dark_exg: float = 15.0    # 深水的 ExG 上限
    water_texture_max: float = 6.0  # 水面纹理上限（实测白路纹理 0.7~8.0，水面更平滑）
    water_min_area_sqm: float = 30.0  # 水体连通域最小面积（水体是成片地物，不是散点）
    # --- 语义分割水体证据（2026-10-17 新增，修正 92% 漏检）---
    # 实测：DJI 语义分割标注的 7,625 m² 水体里，**只有 7.9% 满足 B≥G>R** ——
    # 油棕园的蓄水塘常含藻类，呈灰绿/亮绿（L 中位 121.7、S 中位 0.20、ExG 中位 12），
    # 恰好落在上面两条 RGB 规则的空隙里。而 build_chm 又把水面置成 NaN，
    # fuse_canopy 里 `canopy &= isfinite(chm)`（无高度处不判树冠）让水面
    # **必然**落进空地候选 → 实测 5,691 m² 真水塘被算成「需补种」。
    # 故并入语义分割的水体掩码（再过同一最小面积门槛）。
    water_use_segment: bool = True
    # --- Layer 3：灰褐/泥沙平滑低洼水体（2026-12-04 新增）---
    # 实测 WGR15 许多浅灰褐色泥水塘亮度 95~155、S<0.16、ExG<10、tex<4.2，
    # 不满足 B≥G>R 也未落入 L<90 深水区，且 segment.tif 仅标出部分水体。
    # 用「CHM 近零平坦(<0.35 m 或 NaN) + 极平滑表面 + 低饱和低绿 + 中等亮度」补齐，
    # 在 WGR17 / WGR15 全图抽样仅占 0.002% / 0.014%，不误伤粗糙裸土与白路。
    water_muddy_chm: bool = True
    water_muddy_chm_max: float = 0.35
    water_muddy_sat_max: float = 0.16
    water_muddy_exg_max: float = 10.0
    water_muddy_tex_max: float = 4.2
    water_muddy_lum_max: float = 155.0
    # --- 高堤平滑水渠补检（2026-12-04 新增，针对 WGR15 堤岸抬高 CHM 至 1~2 m 的纯灰平滑水渠）---
    # 实测 WGR15 图 1 水渠核心 L=111、S=0.009、ExG=0.0、tex=1.15、CHM=1.6m；
    # 用极严格镜面纹理(<2.5) + 近无彩度(S<0.08) + 非绿(ExG<6) 补回，WGR17 成熟林实测误检 0%。
    water_banked_canal: bool = True
    water_banked_chm_max: float = 2.5
    water_banked_lum_min: float = 85.0
    water_banked_lum_max: float = 150.0
    water_banked_sat_max: float = 0.08
    water_banked_exg_max: float = 6.0
    water_banked_tex_max: float = 2.5
    # --- 道路带状判据与瓦片级规整（2026-12-04 新增，修复直路被 fill 误剔与锯齿千疮百孔）---
    road_ribbon_aspect_min: float = 3.0
    road_ribbon_max_width_m: float = 11.0
    road_close_m: float = 1.0
    road_open_m: float = 0.35
    road_fill_hole_sqm: float = 40.0
    # 带状放行（fill ≥ road_fill_max 但细长）的连通域，要求其中 CHM < 此值的像素占比 ≥ road_ribbon_low_frac，
    # 防止成排的亮色树冠被当成直路放行。只管这条**新放行路径**：老规则（fill < 0.30 的路网）不看 CHM ——
    # 12-04 WIP 版对全部道路候选按像素卡 CHM < 2.2，WGR15 主干道路堤上 CHM 中位 2.3~4.3 m，
    # 纵贯主路（7,214 m²）、T 字路口与渠边路整段丢失，道路总面积 4.00 → 2.60 ha。
    road_ribbon_chm_max: float = 2.2
    road_ribbon_low_frac: float = 0.5

    # --- 通用 ---
    min_blob_px: int = 200          # 连通域最小像素数，滤除孤立噪点

    # --- 草地 / 低矮鲜绿植被（可种植，不该被当成油棕树冠）---
    # 依据（2026-10-13 实测，1024² 区域中位值）：
    #   草地（亮绿低矮植被）：ExG 159、S 0.64、G-B 125、L 146
    #   油棕树冠（密林/东南/西北）：ExG 64~102、S 0.37~0.53、G-B 44~79、L 106~119
    # 物理原因：油棕是「立体的绿」——冠层内部阴影把绿度打折；草地是「平面的绿」，
    # 无阴影、更黄更亮。所以 **ExG 过高反而说明这里不是树**。
    # 为排除油棕受光面（亮绿小斑块）的误伤，再用形态学开运算只保留**连片**区域。
    # ⚠️ 阈值 2026-10-14 由 130/0.60 放宽到 110/0.50 —— 依据用户指认的草地真值点：
    #    点1 那片草地局部 ExG 中位 133 能过旧阈值，但**整片**（含边缘过渡带）
    #    过不了，命中率仅 8.59%；放宽到 110/0.50 后升到 13.08%，
    #    而两个纯油棕对照瓦片仍为 **0.00% 误报**（按 detect_grass 真实预处理链
    #    ——1/4 降采样 + 1m 高斯平滑——做的 A/B 验证）。
    #    再往下放（100/0.45 开 1m）草地 19.26%，但油棕开始出现 0.22~0.23% 误报。
    grass_exg_min: float = 110.0    # ExG 下限（实测最优工作点，见上）
    grass_sat_min: float = 0.50     # 饱和度下限
    grass_open_m: float = 2.0       # 开运算半径（米）：只保留成片草地，滤掉零散受光斑

    # --- 草地回检的第二道判据：株行距网格周期性（方案 B，见方案文档 §4）---
    # 原理：油棕按 8.35 m 株距规则网格种植，草皮是自然生长、无空间周期。
    # 实现分两步（2026-10-14 从"局部 nn 统计"改为"格点贴合"）：
    #   ① estimate_grid() 用**全瓦片树心**拟合种植网格。树心少、间距发散时
    #      网格质量自动不及格（quality < grass_grid_min_quality）→ 不判；
    #   ② 对每个候选连通域，算其像素到最近格点距离的中位数：
    #      ≤ grass_grid_node_tol_m（约半个冠幅）→ 斑块压在种植格上
    #      → 是油棕（受光面 / 幼林）→ 剔除；否则 → 草地 → 保留。
    # ⚠️ 为什么放弃"邻域最近邻比例"（第一版做法，两次实测失败）：
    #     失败 A —— frac ≥ 0.50 单闸门把南部稀疏林下草荒区整片误剔 96%
    #               （散树伪峰 nn 中位 5.54 m、frac 恰好压线）；
    #     失败 B —— 受光面连片区把树心位置整体覆盖成均匀亮绿，局部树心检测
    #               在斑块内部失效，环状邻域的 nn 统计被"洞效应"污染
    #               （实测中位从 8.45 掉到 6.43 m），规则林反判不出来。
    #     改全局格点拟合后，邻域外的树心仍能定出网格，"斑块是否坐在格点上"
    #     才是种植几何的直接证据。
    # 实测依据：密林树心 CV 0.118~0.136（规则）、南部草荒区树心稀散
    # （24 株/ha，网格质量否决）、随机泊松点过程 CV≈0.52。
    grass_grid: bool = True          # 是否启用网格周期性回检
    grass_grid_pitch_m: float = 8.45     # 种植间距先验（grid_prior.DEFAULT_PRIOR_PITCH_M）
    grass_grid_min_quality: float = 0.15  # 网格质量门槛（与 grid_prior.is_usable 一致）
    grass_grid_node_tol_m: float = 3.5    # 斑块像素距最近格点的中位上限（约半个冠幅）

    # --- 尺寸闸门（2026-10-14 新增，修复真值校验发现的误剔 bug）---
    # 背景：格点回检的判据是「连通域像素到最近格点距离的**中位数** ≤ 3.5 m」。
    # 但株距 8.45 m 的三角网格下，**任意均匀分布的大片区域**到最近格点的中位
    # 距离本来就 ≈ 3~4 m —— 于是该判据对"大块连片区域"必然命中，与它是不是
    # 树无关。实测：用户指认的草地真值区本可检出 305 m²，被此判据 100% 剔除。
    #
    # 修法：面积超过 grass_grid_max_blob_cells 个单位格的连通域**不做剔除**。
    # 单棵树的受光面不可能横跨两个以上种植单元。
    #
    # 实测依据（判据 ExG>110 & S>0.50，2048² 瓦片）：
    #   纯油棕候选斑块 max 面积 = 1.6 / 9.9 / 70.9 / 6.1 m²（仅 1 个 >60 m²）
    #   草地真值区候选斑块 max = **365.3 m²**
    # 取 2 个单位格 ≈ 122 m² 作闸门：油棕零误伤（max 70.9 < 122），草地保留。
    grass_grid_max_blob_cells: float = 2.0


# ----------------------------------------------------------------------------
# 基础特征
# ----------------------------------------------------------------------------
def _features(rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """返回 (亮度 L, 饱和度 S, ExG)。输入 RGB，shape (H, W, 3)。"""
    f = rgb.astype(np.float32)
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    lum = (r + g + b) / 3.0
    mx = f.max(axis=2)
    mn = f.min(axis=2)
    with np.errstate(divide="ignore", invalid="ignore"):
        sat = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
    exg = 2.0 * g - r - b
    return lum, sat, exg


def _texture_std(lum: np.ndarray, size: int = 5) -> np.ndarray:
    """局部亮度标准差（5×5 邻域），衡量粗糙度。

    实测最有区分力的特征，且**不依赖绝对亮度**，对跨航带曝光差天然鲁棒：
        株位空缺 8~15 / 连片空地 22~26 / 油棕 39~47 / 草地 46.3
    """
    if _cv2 is not None:
        lum_f = np.ascontiguousarray(lum, dtype=np.float32)
        m1 = _cv2.boxFilter(lum_f, _cv2.CV_32F, (size, size), normalize=True,
                            borderType=_cv2.BORDER_REFLECT)
        m2 = _cv2.boxFilter(lum_f * lum_f, _cv2.CV_32F, (size, size), normalize=True,
                            borderType=_cv2.BORDER_REFLECT)
        return np.sqrt(np.maximum(m2 - m1 * m1, 0.0))
    m1 = ndi.uniform_filter(lum, size=size)
    m2 = ndi.uniform_filter(lum * lum, size=size)
    return np.sqrt(np.maximum(m2 - m1 * m1, 0.0))


def _bright_mask(lum: np.ndarray, sat: np.ndarray, valid: np.ndarray,
                 p: LandcoverParams) -> np.ndarray:
    """浅色 + 低饱和掩膜。

    以全图实测的绝对阈值 ``L>170`` 作锚点（命中 4.92%、结构确认为路网）。
    只为**暗航带**留一条兜底：若整幅瓦片亮度中位数低于全图中位（107），
    按同比例下调阈值，避免暗航带里的白路低于 170 而漏检；
    但绝不低于 ``bright_abs_floor``，防止把普通阴影地面误判成白路。

    ⚠️ 不要改成"瓦片内高分位自适应"——实测那样会在本身偏亮的瓦片里
    把阈值顶到 185，反而漏掉 L=170~185 的路面像素（本轮踩过的坑）。
    """
    if not valid.any():
        return np.zeros(lum.shape, dtype=bool)
    med = float(np.median(lum[valid]))
    thr = p.bright_abs
    if med < p.bright_ref_median:
        thr = p.bright_abs * med / p.bright_ref_median
    thr = max(thr, p.bright_abs_floor)
    return (lum > thr) & (sat < p.sat_max) & valid


# ----------------------------------------------------------------------------
# 道路
# ----------------------------------------------------------------------------
def _component_metrics(comp: np.ndarray, sl, px_m: float) -> tuple[float, float, float, float]:
    """返回 (面积m², bbox宽m, bbox高m, fill)。"""
    area_sqm = float(comp.sum()) * px_m * px_m
    w_m = (sl[1].stop - sl[1].start) * px_m
    h_m = (sl[0].stop - sl[0].start) * px_m
    fill = area_sqm / max(w_m * h_m, 1e-9)
    return area_sqm, w_m, h_m, fill


def _filter_by_fill(cand: np.ndarray, px_m: float, min_px: int,
                    min_area_sqm: float, *, fill_max: float | None = None,
                    fill_min: float | None = None) -> np.ndarray:
    """按连通域面积与包围盒填充率筛选（道路 fill<thr / 办公区 fill>=thr）。

    优先使用 OpenCV connectedComponentsWithStats（一次算出所有连通域的 bbox 与像素数，
    无需逐域遍历 find_objects + 切片布尔比较），无 cv2 时退回 SciPy 等价实现。
    """
    px2 = px_m * px_m
    if _cv2 is not None:
        n_cc, lab, stats, _ = _cv2.connectedComponentsWithStats(
            np.ascontiguousarray(cand, dtype=np.uint8), connectivity=8)
        if n_cc <= 1:
            return np.zeros(cand.shape, dtype=bool)
        areas_px = stats[1:, _cv2.CC_STAT_AREA].astype(np.float64)
        w_px = stats[1:, _cv2.CC_STAT_WIDTH].astype(np.float64)
        h_px = stats[1:, _cv2.CC_STAT_HEIGHT].astype(np.float64)
        areas_sqm = areas_px * px2
        bbox_sqm = np.maximum(w_px * h_px * px2, 1e-9)
        fills = areas_sqm / bbox_sqm
        ok = (areas_px >= min_px) & (areas_sqm >= min_area_sqm)
        if fill_max is not None:
            ok &= fills < fill_max
        if fill_min is not None:
            ok &= fills >= fill_min
        if not ok.any():
            return np.zeros(cand.shape, dtype=bool)
        keep = np.zeros(n_cc, dtype=bool)
        keep[1:] = ok
        return keep[lab]

    lab, n = ndi.label(cand, structure=_STRUCT8)
    if n == 0:
        return np.zeros(cand.shape, dtype=bool)
    counts = np.bincount(lab.ravel(), minlength=n + 1)
    objs = ndi.find_objects(lab)
    out = np.zeros(cand.shape, dtype=bool)
    for i in range(1, n + 1):
        if int(counts[i]) < min_px:
            continue
        sl = objs[i - 1]
        sub = lab[sl] == i
        area_sqm, _w_m, _h_m, fill = _component_metrics(sub, sl, px_m)
        if area_sqm < min_area_sqm:
            continue
        if fill_max is not None and not (fill < fill_max):
            continue
        if fill_min is not None and not (fill >= fill_min):
            continue
        out[sl] |= sub
    return out


def _filter_road_components(cand: np.ndarray, px_m: float, min_px: int,
                            p: LandcoverParams, chm: np.ndarray | None = None) -> np.ndarray:
    """筛选道路连通域：支持低填充路网（fill < 0.30）与轴对齐细长直路（aspect ≥ 3.0 且均宽 ≤ 11 m）。

    给了 ``chm`` 时，只有"细长直路"这条放行路径额外要求连通域内低矮像素
    （CHM < road_ribbon_chm_max 或无高度）占比 ≥ road_ribbon_low_frac；低填充路网照旧不看 CHM。
    """
    px2 = px_m * px_m
    low = None if chm is None else ((~np.isfinite(chm)) | (chm < p.road_ribbon_chm_max))
    if _cv2 is not None:
        n_cc, lab, stats, _ = _cv2.connectedComponentsWithStats(
            np.ascontiguousarray(cand, dtype=np.uint8), connectivity=8)
        if n_cc <= 1:
            return np.zeros(cand.shape, dtype=bool)
        areas_px = stats[1:, _cv2.CC_STAT_AREA].astype(np.float64)
        w_m = stats[1:, _cv2.CC_STAT_WIDTH].astype(np.float64) * px_m
        h_m = stats[1:, _cv2.CC_STAT_HEIGHT].astype(np.float64) * px_m
        areas_sqm = areas_px * px2
        fills = areas_sqm / np.maximum(w_m * h_m, 1e-9)
        major = np.maximum(w_m, h_m)
        minor = np.maximum(np.minimum(w_m, h_m), 1e-6)
        aspect = major / minor
        mean_w = areas_sqm / np.maximum(major, 1e-6)
        is_ribbon = (aspect >= p.road_ribbon_aspect_min) & (mean_w <= p.road_ribbon_max_width_m)
        if low is not None:
            low_px = np.bincount(lab[low & (lab > 0)], minlength=n_cc)[1:].astype(np.float64)
            is_ribbon &= (low_px >= p.road_ribbon_low_frac * areas_px)
        ok = (areas_px >= min_px) & (areas_sqm >= p.road_min_area_sqm) & ((fills < p.road_fill_max) | is_ribbon)
        if not ok.any():
            return np.zeros(cand.shape, dtype=bool)
        keep = np.zeros(n_cc, dtype=bool)
        keep[1:] = ok
        return keep[lab]

    lab, n = ndi.label(cand, structure=_STRUCT8)
    if n == 0:
        return np.zeros(cand.shape, dtype=bool)
    counts = np.bincount(lab.ravel(), minlength=n + 1)
    objs = ndi.find_objects(lab)
    out = np.zeros(cand.shape, dtype=bool)
    for i in range(1, n + 1):
        if int(counts[i]) < min_px:
            continue
        sl = objs[i - 1]
        sub = lab[sl] == i
        area_sqm, w_m, h_m, fill = _component_metrics(sub, sl, px_m)
        if area_sqm < p.road_min_area_sqm:
            continue
        major = max(w_m, h_m)
        minor = max(min(w_m, h_m), 1e-6)
        is_ribbon = (major / minor >= p.road_ribbon_aspect_min) and (area_sqm / max(major, 1e-6) <= p.road_ribbon_max_width_m)
        if is_ribbon and low is not None:
            is_ribbon = int((sub & low[sl]).sum()) >= p.road_ribbon_low_frac * int(counts[i])
        if fill < p.road_fill_max or is_ribbon:
            out[sl] |= sub
    return out


def _edt(mask: np.ndarray) -> np.ndarray:
    """mask 内每个像素到最近 False 像素的欧氏距离（False 处为 0；数组外不算背景）。

    OpenCV 精确 L2（DIST_MASK_PRECISE）与 SciPy EDT 实测只差 float32 舍入（~1e-6），
    与整数半径比较时结果一致 —— 同 detect.separate_gap_units 的做法。
    调用方保证 mask 里既有 True 也有 False（全 True 时两个后端返回值不同）。
    """
    if _cv2 is not None:
        return _cv2.distanceTransform(np.ascontiguousarray(mask, dtype=np.uint8),
                                      _cv2.DIST_L2, _cv2.DIST_MASK_PRECISE)
    return ndi.distance_transform_edt(mask)


def _disk_dilate(mask: np.ndarray, r: int) -> np.ndarray:
    """按半径 r 像素的圆盘膨胀：到最近前景像素的距离 ≤ r。数组外按背景处理。"""
    if not mask.any() or mask.all():
        return mask.copy()
    return _edt(~mask) <= r


def _disk_erode(mask: np.ndarray, r: int) -> np.ndarray:
    """按半径 r 像素的圆盘腐蚀：到最近背景像素的距离 > r。数组外不算背景，瓦片边缘不被吃掉。"""
    if not mask.any() or mask.all():
        return mask.copy()
    return _edt(mask) > r


def _label4(mask: np.ndarray) -> tuple[np.ndarray, int]:
    """4 邻域连通域标号（0 = mask 为 False 的像素）。两个后端得到同一组连通域，只是编号可能不同。"""
    if _cv2 is not None:
        n_cc, lab = _cv2.connectedComponents(np.ascontiguousarray(mask, dtype=np.uint8), connectivity=4)
        return lab, int(n_cc) - 1
    lab, n = ndi.label(mask)
    return lab, int(n)


def _grid_starts(n_src: int, n_dst: int) -> tuple[np.ndarray, np.ndarray]:
    """源像素 → 工作网格的映射 idx[i] = floor(i·n_dst / n_src)，及每个工作格在源轴上的起点。

    n_dst ≤ n_src 时每个工作格至少分到 1 个源像素，起点数组可直接给 np.add.reduceat。
    """
    idx = (np.arange(n_src, dtype=np.int64) * n_dst) // n_src
    starts = np.searchsorted(idx, np.arange(n_dst, dtype=np.int64))
    return idx, starts


def _regularize_road_mask(road: np.ndarray, valid: np.ndarray, px_m: float,
                          p: LandcoverParams) -> np.ndarray:
    """在已确诊的道路掩膜上做米级闭运算 + 填内部小洞 + 轻量开运算去毛刺（绝不向裸土外溢）。

    ⚠️ OpenCV 与 SciPy 两个后端必须逐像素一致（test_accel_equiv）。所以这里不用
    ``cv2.resize`` / ``ndi.zoom``、``MORPH_ELLIPSE`` / 手写圆盘这类两边各写一套、
    细节对不上的实现（12-04 WIP 版因此差了 4 像素，且 SciPy 分支漏了开运算）：
      - 降 / 升采样：纯 NumPy，同一张"源像素 → 工作格"映射，覆盖率 ≥ 25% 记为道路；
      - 圆盘闭 / 开运算：距离变换实现，只有距离变换本身按后端切换；
      - 填洞：4 邻域背景连通域，不碰边框、面积 < road_fill_hole_sqm 的填上。
    """
    if not road.any() or p.road_close_m <= 0:
        return road
    H, W = road.shape
    work_res = 0.25
    scale = min(1.0, px_m / work_res)
    resample = scale < 0.99 and min(H, W) >= 32
    if resample:
        sh, sw = max(8, int(round(H * scale))), max(8, int(round(W * scale)))
        res = (px_m * H / sh + px_m * W / sw) / 2.0
        iy, sy = _grid_starts(H, sh)
        ix, sx = _grid_starts(W, sw)
        hit = np.add.reduceat(np.add.reduceat(road.astype(np.int32), sy, axis=0), sx, axis=1)
        tot = np.diff(np.append(sy, H))[:, None] * np.diff(np.append(sx, W))[None, :]
        work = hit * 4 >= tot                      # 覆盖率 ≥ 25%（整数运算，无舍入差）
    else:
        res = px_m
        work = road.astype(bool)

    r_cl = max(1, int(round(p.road_close_m / max(res, 1e-6))))
    closed = _disk_erode(_disk_dilate(work, r_cl), r_cl)

    if p.road_fill_hole_sqm > 0:
        lab, n = _label4(~closed)
        if n > 0:
            cnt = np.bincount(lab.ravel(), minlength=n + 1)
            small = (cnt * res * res) < p.road_fill_hole_sqm
            small[0] = False
            border = np.unique(np.concatenate([lab[0, :], lab[-1, :], lab[:, 0], lab[:, -1]]))
            small[border] = False
            if small.any():
                closed = closed | small[lab]

    r_op = int(round(p.road_open_m / max(res, 1e-6)))
    if r_op >= 1 and px_m < 0.25:
        closed = _disk_dilate(_disk_erode(closed, r_op), r_op) & closed

    out = closed[iy[:, None], ix[None, :]] if resample else closed
    return out & valid


def detect_roads(rgb: np.ndarray, valid: np.ndarray, px_m: float,
                 p: LandcoverParams | None = None,
                 feat: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None,
                 bright: np.ndarray | None = None,
                 chm: np.ndarray | None = None
                 ) -> np.ndarray:
    """白色道路网（含轴对齐直路保留与瓦片级填洞平滑）。"""
    p = p or LandcoverParams()
    if bright is not None:
        cand = bright
    else:
        lum, sat, _ = feat if feat is not None else _features(rgb)
        cand = _bright_mask(lum, sat, valid, p) & valid
    if not cand.any():
        return np.zeros(rgb.shape[:2], dtype=bool)

    cand = _morph_open8(cand)
    road = _filter_road_components(cand, px_m, max(1, p.min_blob_px), p, chm=chm)
    return _regularize_road_mask(road, valid, px_m, p)


# ----------------------------------------------------------------------------
# 办公 / 硬化场地
# ----------------------------------------------------------------------------
def detect_office(rgb: np.ndarray, valid: np.ndarray, px_m: float,
                  p: LandcoverParams | None = None,
                  feat: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None,
                  bright: np.ndarray | None = None
                  ) -> np.ndarray:
    """办公生活区、堆料场、泵房等**面状**硬化场地（含小型构筑物）。

    与道路共用"浅色低饱和"掩膜，反过来取**面状**连通域：
    ``fill ≥ office_fill_min`` 且面积 ≥ ``office_min_area_sqm``。

    实测候选（全图 top10 亮白域里的两个）：
        58×26 m，fill 0.454，689 m² → 办公区
        25×44 m，fill 0.548，597 m² → 办公区
    ⚠️ 全图白色地物共 64,689 m²，最大连通域是 16,056 m² 的路网，
    因此命中量天然不大——这与"园区以道路为主、办公区少"的预期一致。

    ⚠️ 2026-10-17 修正：面积门槛从 400 m² 下调到 **25 m²**。原因是原门槛留下
    一条**判据缝隙** ——「fill≥0.30（面状）但 12~400 m²」的亮白地物既不是
    道路（fill 太高）也不是 office（面积不够），会原样漏成「需补种」。
    实测该缝隙 2,925 m² / 107 块（最大 67 m²），目视实例是水塘旁的**泵房**。
    油棕园里的水泵房 / 化肥棚 / 砂石堆场普遍 20~150 m²，极少到 400 m²。
    """
    p = p or LandcoverParams()
    if bright is not None:
        cand = bright
    else:
        lum, sat, _ = feat if feat is not None else _features(rgb)
        cand = _bright_mask(lum, sat, valid, p) & valid
    if not cand.any():
        return np.zeros(rgb.shape[:2], dtype=bool)

    cand = _morph_close8(cand)
    cand = _morph_open8(cand)
    return _filter_by_fill(
        cand, px_m, max(1, p.min_blob_px), p.office_min_area_sqm,
        fill_min=p.office_fill_min,
    )


# ----------------------------------------------------------------------------
# 水体
# ----------------------------------------------------------------------------
def detect_water(rgb: np.ndarray, valid: np.ndarray, px_m: float,
                 p: LandcoverParams | None = None,
                 seg: np.ndarray | None = None,
                 seg_water_class: int = 5,
                 feat: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None,
                 chm: np.ndarray | None = None
                 ) -> np.ndarray:
    """河流 / 水塘（含灰褐泥水第四判据）。

    用户描述："河流颜色各异，不过看得出来是水"。因此不押注单一颜色，
    用三条互补规则：

    1. ``B ≥ G > R`` —— 水比陆地更偏蓝（实测命中 0.42%）
    2. 暗 + 低 ExG + 极低纹理 —— 深水会掉进"暗区"（3.51%），
       单靠亮度会同时抓到阴影，所以必须叠加"极平滑"这个纹理条件
       （水面纹理 std 远低于树冠与裸土）
    3. **语义分割标注的水体**（``seg == seg_water_class``，2026-10-17 新增）——
       前两条只覆盖 DJI 标注水体的 **7.9%**：油棕园的蓄水塘含藻类时呈
       灰绿/亮绿（实测 L 中位 121.7 / S 0.20 / ExG 中位 12），
       `B≥G>R` 对它天然不成立。第三条补上这个原理性盲区。

    三条规则之后统一过**最小连通域面积**门槛。
    实测必要性：裸用规则时命中处亮度仅 31~45、连通域最大 11 m²——
    那是密林阴影里的散点，不是水体；加上 30 m² 门槛后全部滤掉。
    """
    p = p or LandcoverParams()
    r = rgb[..., 0]
    g = rgb[..., 1]
    b = rgb[..., 2]
    lum, sat, exg = feat if feat is not None else _features(rgb)

    if p.water_blue_margin == 0.0:
        w1 = (b >= g) & (g > r) & valid & (lum < p.water_lum_max)
    else:
        w1 = ((b.astype(np.float32) >= g.astype(np.float32) - p.water_blue_margin)
              & (g > r) & valid & (lum < p.water_lum_max))

    dark = (lum < p.water_dark_lum) & valid & (exg < p.water_dark_exg)
    mud_cand = np.zeros_like(dark)
    banked_cand = np.zeros_like(dark)
    if chm is not None and p.water_muddy_chm:
        flat_chm = (~np.isfinite(chm)) | (chm < p.water_muddy_chm_max)
        mud_cand = (
            valid & flat_chm
            & (lum >= p.water_dark_lum) & (lum < p.water_muddy_lum_max)
            & (sat < p.water_muddy_sat_max) & (exg < p.water_muddy_exg_max)
        )
    if chm is not None and p.water_banked_canal:
        bank_chm = (~np.isfinite(chm)) | (chm < p.water_banked_chm_max)
        banked_cand = (
            valid & bank_chm
            & (lum >= p.water_banked_lum_min) & (lum < p.water_banked_lum_max)
            & (sat < p.water_banked_sat_max) & (exg < p.water_banked_exg_max)
        )

    w2 = np.zeros_like(dark)
    w4 = np.zeros_like(dark)
    w5 = np.zeros_like(dark)
    if dark.any() or mud_cand.any() or banked_cand.any():
        tex = _texture_std(lum, size=5)
        w2 = dark & (tex < p.water_texture_max)
        if mud_cand.any():
            w4 = mud_cand & (tex < p.water_muddy_tex_max)
        if banked_cand.any():
            w5 = banked_cand & (tex < p.water_banked_tex_max)

    out = w1 | w2 | w4 | w5

    # 第三条证据：语义分割水体（唯一能覆盖「含藻类灰绿色水塘」的判据）
    if seg is not None and p.water_use_segment:
        w3 = (seg == seg_water_class) & valid
        if w3.any():
            out = out | w3

    if not out.any():
        return out

    out = _morph_open8(out)
    # 水体是成片地物：连通域面积不达标的一律视为阴影/噪声，必须**移除**。
    if _cv2 is not None:
        n_cc, lab, stats, _ = _cv2.connectedComponentsWithStats(
            np.ascontiguousarray(out, dtype=np.uint8), connectivity=8)
        if n_cc <= 1:
            return np.zeros_like(out)
        areas_sqm = stats[:, _cv2.CC_STAT_AREA].astype(np.float64) * (px_m * px_m)
        small = areas_sqm < p.water_min_area_sqm
        small[0] = False
        removed = int(small.sum())
        if removed:
            out &= ~small[lab]
            log = getattr(detect_water, "_log", None)
            if log:
                log(f"water: 滤除 {removed} 个面积 <{p.water_min_area_sqm}m² 的散点连通域")
        return out

    lab, n = ndi.label(out, structure=_STRUCT8)
    if n == 0:
        return np.zeros_like(out)
    counts = np.bincount(lab.ravel(), minlength=n + 1)
    areas_sqm = counts.astype(np.float64) * (px_m * px_m)
    small = areas_sqm < p.water_min_area_sqm
    small[0] = False          # 0 号是背景标签，不参与剔除
    removed = int(small.sum())
    if removed:
        out &= ~small[lab]
        log = getattr(detect_water, "_log", None)
        if log:
            log(f"water: 滤除 {removed} 个面积 <{p.water_min_area_sqm}m² 的散点连通域")
    return out


# ----------------------------------------------------------------------------
# 草地（可种植的低矮鲜绿植被）
# ----------------------------------------------------------------------------
def detect_grass(rgb: np.ndarray, valid: np.ndarray, px_m: float,
                 p: LandcoverParams | None = None) -> np.ndarray:
    """林下草地 / 低矮鲜绿植被 —— 它们**是可种植土地，不该被当成油棕树冠**。

    这是全项目最大的算法缺陷（见 docs/03-算法教学/草地与油棕区分方案.html）：
    现有判据是「ExG > 阈值 = 树冠」，而实测**草地的 ExG 反而比油棕高 54%**
    （草地 159 vs 油棕 64~102）—— 于是草地被算成树，从空地候选里被扣掉，**漏检**。

    判据（三条串联，全部来自实测）：
      1. ``ExG > grass_exg_min`` —— 油棕是「立体的绿」，内部阴影把绿度打折，
         所以 ExG 过高反而说明不是树；
      2. ``饱和度 > grass_sat_min`` —— 草地鲜嫩饱和度高（0.64），油棕偏低（≤0.53）；
      3. **形态学开运算只保留连片区域** —— 油棕受光面（亮绿叶片）是零散小斑块，
         草地是成片的。这一条专治误伤；
      4. **株行距网格周期性回检**（``_grid_period_filter``，方案 B）——
         用全瓦片树心拟合种植网格后，剔除"坐在种植格点上"的候选连通域
         （油棕受光面 / 幼林）；偏离格点、或网格质量不及格（树心稀散，
         如草荒区）→ 保留为草地。
         前三层管"颜色像不像草"，这一层管"位置像不像树"。

    ⚠️ 已知局限（2026-10-14 实测确认）：
       1. ~~若"树没了的大片草荒"与密林同瓦片，且网格质量达标，草荒斑块
          可能因"坐在格点上"被误剔~~ —— **已在 2026-10-14 修复**：
          用户指认真值点后定位到该缺陷（草地 305 m² 被 100% 剔除），
          原因是格点距离中位数判据对"大块连片区域"必然命中。
          现加**尺寸闸门**（`grass_grid_max_blob_cells`，超 2 个单位格不剔除）。
       2. **浅色草地仍检不出**：实测本园区油棕 ExG 跨 1~112（跨航带曝光差 3 倍），
          与草地 ExG 83~95 **区间完全重叠**；纹理/梯度/局部动态范围也重叠
          （油棕-南部 tex5 19.8 / 梯度 111.4 vs 草地-点2 tex5 19.2 / 梯度 111.6）。
          用户指认的点2 就属这类，局部 ExG 仅 87，**任何颜色阈值都救不了**。
          径向功率谱的 8.45 m 周期性同样重叠（草地 8.7~15.1% vs 油棕 0~11.0%）。
          → 需要学习型方法，见 `docs/03-算法教学/草地与油棕区分方案.html`。
       3. 若某片油棕恰好整体处于强光下且无阴影（如极陡的向阳坡），
          仍可能被误判为草地。因此该步骤默认**只从树冠中剔除**，
          不直接断言「可种植」，最终仍由空地分类与人工复核把关。
    """
    p = p or LandcoverParams()

    # 性能优化（2026-10-13）：草地是「米级」成片地物，判据的物理尺度（1~2 m）
    # 远大于 4 个像素，因此可先在 1/4 分辨率上检测（快 ~16 倍），再上采样回原尺寸。
    # 实测保留率几乎不变（草地 94.6%、受光面 8.1%、密林 0%）。
    H, W = rgb.shape[:2]
    ds_factor = 4
    # ⚠️ 必须用**向上取整**：向下取整会让「放大回原尺寸」后少几列，
    #    与 valid/canopy 等原图尺寸的数组广播失败（实测 6 块边缘瓦片
    #    报 (2304,2202) vs (2304,2200) 的 ValueError）。
    h2 = -(-H // ds_factor)          # ceil(H/4)
    w2 = -(-W // ds_factor)          # ceil(W/4)
    if h2 < 32 or w2 < 32:
        ds_factor = 1
        h2, w2 = H, W
    small = rgb[::ds_factor, ::ds_factor][:h2, :w2]
    small_valid = valid[::ds_factor, ::ds_factor][:h2, :w2]
    px_s = px_m * ds_factor

    lum, sat, exg = _features(small)
    sigma = max(1.0, 1.0 / max(px_s, 1e-6))     # 平滑 1 m，抹掉叶片级细节
    exg_s = ndi.gaussian_filter(exg.astype(np.float32), sigma=sigma)
    sat_s = ndi.gaussian_filter(sat.astype(np.float32), sigma=sigma)

    raw = small_valid & (exg_s > p.grass_exg_min) & (sat_s > p.grass_sat_min)
    if not raw.any():
        return np.zeros((H, W), dtype=bool)

    # 按距离变换做圆盘开运算（O(n)，同 separate_gap_units 的做法）
    r = max(1, int(round(p.grass_open_m / max(px_s, 1e-6))))
    dist_in = ndi.distance_transform_edt(raw)
    eroded = dist_in > r
    if not eroded.any():
        return np.zeros((H, W), dtype=bool)
    dist_out = ndi.distance_transform_edt(~eroded)
    opened = (dist_out <= r) & raw

    # 第二道判据（方案 B）：剔除「坐在种植网格上」的候选连通域——
    # 那是油棕林（受光面 / 幼林），不是草地。在**低分辨率**上做
    # （此时 opened/small/small_valid 都是 1/4 尺寸，px_s = px_m·ds_factor）。
    if p.grass_grid:
        opened = _grid_period_filter(opened, raw, small, small_valid, px_s, p)

    if ds_factor == 1:
        return opened
    return np.repeat(np.repeat(opened, ds_factor, axis=0), ds_factor,
                     axis=1)[:H, :W]


def _grid_period_filter(opened: np.ndarray, raw: np.ndarray, rgb: np.ndarray,
                        valid: np.ndarray, px_m: float,
                        p: LandcoverParams) -> np.ndarray:
    """株行距网格周期性回检（草地判据的第二道闸，方案 B）。

    对 ``opened``（颜色+开运算后的草地候选）的每个连通域：

      1. 用**全瓦片**树心（ExG 局部极大）拟合种植网格
         （``grid_prior.estimate_grid``，先验株距 ``grass_grid_pitch_m``）。
         树心太少、间距发散 → 网格质量 < ``grass_grid_min_quality``
         → 结构判据不可用 → 整个函数直接返回，一个都不剔；
      2. 对每个连通域，算其全部像素到**最近种植格点**距离的中位数
         （向量化实现，等价 ``GridModel.xy_to_grid`` 第三返回值）：

         - 中位 ≤ ``grass_grid_node_tol_m``（约半个冠幅）→ 斑块坐在
           种植格上 → 是油棕（受光面 / 幼林）→ 剔除；
         - 否则 → 斑块偏离所有格点 → 无种植周期 → 保留为草地。

    ⚠️ 为什么不是"斑块内树心按 8.45 m 排列"（2026-10-14 两次实测失败后的
       修正，详见 LandcoverParams.grass_grid 注释）：受光面连片区会把树心
       位置整体覆盖成均匀亮绿，局部树心检测在斑块内部失效；稀疏草荒区又
       只有稀疏散树（nn 中位 5.54 m）冒充周期。"是否坐在格点上"绕开了
       这两个陷阱——它问的是斑块与**种植几何**的关系，不是斑块内部纹理。

    参数
    ----
    opened : 候选掩膜（已开运算，低分辨率）
    raw    : 开运算前的颜色候选掩膜，仅用于 estimate_grid 的折叠投影兜底
    rgb    : 低分辨率 RGB（树心检测用）
    valid  : 低分辨率有效掩膜
    px_m   : 低分辨率地面分辨率（米/像素）
    """
    if not opened.any():
        return opened

    from rasterio.transform import Affine
    from grid_prior import estimate_grid

    # 网格估计在低分辨率坐标里自洽进行（树心像素 × px_m = 斑块像素 × px_m），
    # 因此仿射传 identity 原点即可，无需引入瓦片地理坐标。
    aff = Affine(px_m, 0.0, 0.0, 0.0, -px_m, 0.0)
    grid = estimate_grid(raw, aff, px_m, rgb=rgb, valid=valid,
                         prior_pitch_m=p.grass_grid_pitch_m)

    log = getattr(detect_grass, "_log", None)
    if grid.quality < p.grass_grid_min_quality:
        if log:
            log(f"grass-grid: 网格质量 {grid.quality:.2f} < "
                f"{p.grass_grid_min_quality}（method={grid.method}，"
                f"树心 {grid.node_count} 个）→ 结构判据不可用，不剔除")
        return opened

    lab, n = ndi.label(opened)
    if n == 0:
        return opened
    objs = ndi.find_objects(lab)

    # --- 向量化「像素 → 最近格点距离」（等价 GridModel.xy_to_grid）---
    a = np.radians(grid.row_azimuth_deg)
    ux, uy = np.cos(a), np.sin(a)
    vx, vy = -np.sin(a), np.cos(a)
    plant, row, skew = (grid.plant_pitch_m, grid.row_pitch_m,
                        grid.skew_offset_m)

    def _node_dist(xs_px: np.ndarray, ys_px: np.ndarray) -> np.ndarray:
        X, Y = xs_px * px_m, ys_px * px_m
        dx, dy = X - grid.origin_x_m, Y - grid.origin_y_m
        gy = (dx * vx + dy * vy) / max(row, 1e-6)
        gx = (dx * ux + dy * uy - gy * skew) / max(plant, 1e-6)
        ix = np.round(gx)
        iy = np.round(gy)
        along_u = ix * plant + iy * skew
        nx = grid.origin_x_m + along_u * ux + iy * row * vx
        ny = grid.origin_y_m + along_u * uy + iy * row * vy
        return np.hypot(X - nx, Y - ny)

    kept = opened.copy()
    removed = removed_area = 0
    skipped_big = skipped_big_area = 0
    # 尺寸闸门：单位格面积 = 株距 × 行距（三角网格下即一个种植单元）
    cell_sqm = max(plant * row, 1e-6)
    max_blob_sqm = p.grass_grid_max_blob_cells * cell_sqm
    for i in range(1, n + 1):
        sl = objs[i - 1]
        if sl is None:
            continue
        sub = lab[sl] == i
        ys, xs = np.nonzero(sub)
        if ys.size == 0:
            continue
        area = float(ys.size) * px_m * px_m
        # ⚠️ 尺寸闸门必须放在"算格点距离"之前：大块连片区域的格点距离中位数
        #    天然落在 3~4 m，必然触发剔除，与它是不是树无关（详见参数注释）。
        if area > max_blob_sqm:
            skipped_big += 1
            skipped_big_area += area
            continue
        d = _node_dist(xs + sl[1].start, ys + sl[0].start)
        dmed = float(np.median(d))
        if dmed <= p.grass_grid_node_tol_m:
            kept[sl][sub] = False
            removed += 1
            removed_area += area

    if log:
        log(f"grass-grid: 网格质量 {grid.quality:.2f}，株距 "
            f"{grid.plant_pitch_m:.2f} m / 行距 {grid.row_pitch_m:.2f} m / "
            f"错行角 {grid.skew_angle_deg:.0f}°，树心 {grid.node_count} 个；"
            f"剔除 {removed} 个压在种植格上的候选连通域（{removed_area:.1f} m²），"
            f"尺寸闸门放行 {skipped_big} 个超 {max_blob_sqm:.0f} m² 的大块"
            f"（{skipped_big_area:.1f} m²，跨多株不可能是一棵树的受光面），"
            f"其余 {n - removed - skipped_big} 个保留为草地")
    return kept


# ----------------------------------------------------------------------------
# 汇总
# ----------------------------------------------------------------------------
def detect_unplantable(rgb: np.ndarray, valid: np.ndarray, px_m: float,
                       p: LandcoverParams | None = None,
                       seg: np.ndarray | None = None,
                       seg_water_class: int = 5,
                       chm: np.ndarray | None = None
                       ) -> dict[str, np.ndarray]:
    """三类不可种植地物掩膜汇总。

    返回 ``{"road": mask, "water": mask, "office": mask}``，均为 bool 数组。
    三者互不重叠：water 优先，然后 road，最后 office（按此优先级赋值），
    避免同一个亮斑同时被判成道路和办公区。

    ``seg`` 与 ``chm`` 为可选辅助证据：分别支撑第三（分割水体）与第四（泥水平坦水体）证据。
    """
    p = p or LandcoverParams()
    shape = rgb.shape[:2]
    # 三个检测器共用同一组基础特征（亮度 / 饱和度 / ExG）与浅色掩膜，只算一次
    feat = _features(rgb)
    bright = _bright_mask(feat[0], feat[1], valid, p) & valid
    water = detect_water(rgb, valid, px_m, p, seg=seg,
                         seg_water_class=seg_water_class, feat=feat, chm=chm)
    road = detect_roads(rgb, valid, px_m, p, feat=feat, bright=bright, chm=chm)
    office = detect_office(rgb, valid, px_m, p, feat=feat, bright=bright)

    # 去重叠：water 最可信，其次 road，最后 office
    road &= ~water
    office &= ~(water | road)
    return {"road": road, "water": water, "office": office}


# ----------------------------------------------------------------------------
# 自测
# ----------------------------------------------------------------------------
def _selftest(verbose: bool = True) -> int:
    """在合成图上验证三类掩膜的基本行为。"""
    # px_m=0.5：1 px = 50 cm，便于用像素数表达真实的米制尺寸
    px_m = 0.5
    H = W = 600
    rng = np.random.default_rng(20261013)

    # 绿色基底（模拟树冠/草地）
    base = np.zeros((H, W, 3), dtype=np.uint8)
    base[..., 0] = 90
    base[..., 1] = 130
    base[..., 2] = 60

    # 1) 道路网：多条 2 m 宽细线交叉，fill 极低（实测路网 fill=0.013）。
    #    不能画成实心亮带——实心高填充亮带属于"结实硬化场地"（= office）。
    ROAD_W = 4                                    # 4 px = 2 m
    for row in (120, 260, 400, 520):
        base[row:row + ROAD_W, 20:580] = (205, 205, 200)
    for col in (80, 200, 330, 560):
        base[60:560, col:col + ROAD_W] = (205, 205, 200)
    base[150:400, 240:244] = (205, 205, 200)      # 斜向主干

    # 2) 一片水体：左下角偏蓝方块
    base[430:520, 30:180] = (60, 100, 130)

    # 3) 一块办公区：右侧实心紧凑团块（20×20 m = 400 m²，fill 高）
    #    与最近的道路保持 30 m 以上间距，避免连通域合并摊薄 fill
    base[60:100, 380:460] = (200, 200, 196)

    valid = np.ones((H, W), dtype=bool)
    masks = detect_unplantable(base, valid, px_m)

    ok = True

    def check(name: str, mask: np.ndarray, expect_any: bool):
        nonlocal ok
        n = int(mask.sum())
        good = (n > 0) == expect_any
        ok &= good
        if verbose:
            print(f"  [{'OK ' if good else 'FAIL'}] {name}: "
                  f"{n} px（{n * px_m * px_m:.0f} m²）")
        return n

    if verbose:
        print("landcover 自测（合成图 600×600，px_m=0.5）")

    check("道路（横向亮带）", masks["road"], True)
    check("水体（左下蓝块）", masks["water"], True)
    check("办公区（右上大片亮白）", masks["office"], True)

    # 路堤上 CHM 偏高（WGR15 主干道中位 2.3~4.3 m）时，低填充路网不能因 CHM 丢失（12-04 晚 MSI 回归）
    high_chm = np.full((H, W), 3.5, dtype=np.float32)
    m_hi = detect_unplantable(base, valid, px_m, chm=high_chm)
    n0, n1 = int(masks["road"].sum()), int(m_hi["road"].sum())
    good = n0 > 0 and n1 >= 0.95 * n0
    ok &= good
    if verbose:
        print(f"  [{'OK ' if good else 'FAIL'}] 路堤 CHM 3.5 m 时路网仍保留: {n1} px（无 CHM 时 {n0} px）")

    # 交叉验证：办公区内部（远离道路的一个点）不应被 road 命中
    probe = (75, 410)          # 位于办公团 (60:100, 380:460) 内部，周围 30 m 无路
    if masks["road"][probe]:
        ok = False
        if verbose:
            print("  [FAIL] 办公区内部像素被 road 误命中")
    if verbose:
        inter_ro = int((masks["road"] & masks["office"]).sum())
        cover_ok = bool(masks["office"][probe])
        print(f"  [{'OK ' if inter_ro == 0 else 'FAIL'}] road/office 重叠 {inter_ro} px")
        print(f"  [{'OK ' if cover_ok else 'FAIL'}] 办公区内部被 office 正确覆盖")
        ok &= (inter_ro == 0) and cover_ok

    # 全绿图上三类都应为空
    green = np.dstack([np.full((H, W), 90, np.uint8),
                       np.full((H, W), 130, np.uint8),
                       np.full((H, W), 60, np.uint8)])
    m2 = detect_unplantable(green, np.ones((H, W), bool), px_m)
    for k, v in m2.items():
        if int(v.sum()) != 0:
            ok = False
            if verbose:
                print(f"  [FAIL] 纯绿图上 {k} 非空：{int(v.sum())} px")
    if verbose:
        print(f"  [{'OK ' if all(int(v.sum())==0 for v in m2.values()) else 'FAIL'}] "
              f"纯绿图上三类均为空")

    # 语义分割水体证据（2026-10-17）：**绿色浑浊水塘**（含藻类）不满足 B≥G>R，
    # 也不够暗 —— 纯 RGB 判据检不出，只有 seg 能救。这是实测 92% 漏检的主因。
    turbid = np.dstack([np.full((H, W), 110, np.uint8),
                        np.full((H, W), 140, np.uint8),
                        np.full((H, W), 100, np.uint8)])
    seg = np.zeros((H, W), np.uint8)
    seg[420:520, 60:220] = 5                       # DJI 标注的水体
    allv = np.ones((H, W), bool)
    m_no = detect_unplantable(turbid, allv, px_m)
    m_seg = detect_unplantable(turbid, allv, px_m, seg=seg)
    check("绿色浑浊水塘：不用 seg 检不出", m_no["water"], False)
    check("绿色浑浊水塘：用 seg 能检出", m_seg["water"], True)
    m_off = detect_unplantable(turbid, allv, px_m,
                               LandcoverParams(water_use_segment=False), seg=seg)
    check("绿色浑浊水塘：water_use_segment=False 时退回旧行为",
          m_off["water"], False)

    # Layer 3：灰褐色中等亮度平坦泥水沟（L=122, S≈0.12, ExG≈-1, 平滑+CHM=0.05m），不应漏检；
    #          而高纹理粗糙裸土（std≈14）即使低饱和也不能误判为水体
    muddy = np.dstack([np.full((H, W), 130, np.uint8),
                       np.full((H, W), 120, np.uint8),
                       np.full((H, W), 115, np.uint8)])
    noise_soil = rng.integers(-24, 25, size=(H, W, 3), dtype=np.int16)
    rough_bare = np.clip(muddy.astype(np.int16) + noise_soil, 0, 255).astype(np.uint8)
    rough_bare[420:520, 60:220] = muddy[420:520, 60:220]
    flat_chm = np.full((H, W), 0.05, dtype=np.float32)
    m_mud = detect_unplantable(rough_bare, allv, px_m, chm=flat_chm)
    check("灰褐平坦泥水区（Layer 3）被准确检出且不误伤粗糙裸土", m_mud["water"], True)
    bare_hits = int(m_mud["water"][:380, :].sum())
    if bare_hits != 0:
        ok = False
    if verbose:
        print(f"  [{'OK ' if bare_hits == 0 else 'FAIL'}] 粗糙裸土误检像素 = {bare_hits}")

    if verbose:
        print(f"自测结果：{'全部通过' if ok else '存在失败项'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(_selftest())

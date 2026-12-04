#!/usr/bin/env python3
"""Phase 2（Layer 1 幼龄/混龄树位占领半径封缝）单元与实景回归测试。

不修改 `output/_baseline/` 或既有任务产物；无原始大影像时实图探针优雅跳过，纯合成校验秒级通过。
"""
from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

import cv2
import numpy as np
import rasterio
from rasterio.windows import Window

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import detect as dt  # noqa: E402
import elevation as el  # noqa: E402

failures = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global failures
    tag = "OK  " if ok else "FAIL"
    print(f"  [{tag}] {label}{f'  ·  {detail}' if detail else ''}")
    if not ok:
        failures += 1


def _make_young_plantation(h: int, w: int, px_m: float, pitch_m: float = 9.0,
                           r_tree_m: float = 1.6, hole_center_rc: tuple[int, int] | None = None,
                           hole_r_m: float = 12.5) -> np.ndarray:
    """构造等边三角种植幼林（树冠小，天然行间全连通）并可挖出一块真缺株空地。"""
    canopy = np.zeros((h, w), dtype=bool)
    row_m = pitch_m * math.sqrt(3.0) / 2.0
    yy, xx = np.ogrid[:h, :w]
    r_px = r_tree_m / px_m
    y_m = 6.0
    r_idx = 0
    while y_m < h * px_m - 6.0:
        x_off = (pitch_m / 2.0) if (r_idx % 2 == 1) else 0.0
        x_m = 6.0 + x_off
        while x_m < w * px_m - 6.0:
            if hole_center_rc is not None:
                dy_h = y_m - hole_center_rc[0] * px_m
                dx_h = x_m - hole_center_rc[1] * px_m
                if math.hypot(dy_h, dx_h) < hole_r_m:
                    x_m += pitch_m
                    continue
            cy, cx = y_m / px_m, x_m / px_m
            canopy |= ((yy - cy) ** 2 + (xx - cx) ** 2) <= (r_px ** 2)
            x_m += pitch_m
        y_m += row_m
        r_idx += 1
    return canopy


def _synthetic_tests() -> None:
    print("\n1. 幼林三角格网封缝与真缺株保留")
    px_m = 0.25
    H = W = 400  # 100 m × 100 m
    valid = np.ones((H, W), dtype=bool)
    hole_rc = (H // 2, W // 2)
    c_young = _make_young_plantation(H, W, px_m, pitch_m=9.0, r_tree_m=1.6, hole_center_rc=hole_rc, hole_r_m=11.0)
    g0 = dt.separate_gap_units(dt.complement(c_young, valid), 1.6, px_m, min_blob_px=400, quiet=True)
    n0, _, _, _ = cv2.connectedComponentsWithStats(g0.astype(np.uint8), 4)

    c_l1, st1 = dt.expand_young_canopy_occupancy(c_young, valid, px_m, r_occ_m=4.32)
    g1 = dt.separate_gap_units(dt.complement(c_l1, valid), 1.6, px_m, min_blob_px=400, quiet=True)
    n1, lab1, stats1, _ = cv2.connectedComponentsWithStats(g1.astype(np.uint8), 4)
    hole_cid = int(lab1[hole_rc])
    hole_area = (int(stats1[hole_cid, cv2.CC_STAT_AREA]) * px_m * px_m) if hole_cid > 0 else 0.0
    check(g1.mean() < g0.mean() * 0.50 and hole_cid > 0 and 120.0 <= hole_area <= 700.0,
          "★ 幼林健康行间被封缝，人工真缺口完整独立留存",
          f"gap {g0.mean()*100:.1f}%->{g1.mean()*100:.1f}%, CCs {n0-1}->{n1-1}, hole={hole_area:.0f}m² ({st1['iso_trees']} iso)")

    print("\n2. 幼林成串粘连树冠（面积 > π·R_occ²，规则 2 沿中轴封缝）")
    chain_h, chain_w = 240, 360
    c_chain = np.zeros((chain_h, chain_w), dtype=bool)
    v_chain = np.ones((chain_h, chain_w), dtype=bool)
    yy, xx = np.ogrid[:chain_h, :chain_w]
    for cx_m in (15.0, 18.0, 21.0, 24.0, 27.0, 30.0):
        # 上下两排幼树串，行距 9.0 m
        c_chain |= ((yy - 40.0 / px_m) ** 2 + (xx - cx_m / px_m) ** 2) <= (1.7 / px_m) ** 2
        c_chain |= ((yy - 49.0 / px_m) ** 2 + (xx - cx_m / px_m) ** 2) <= (1.7 / px_m) ** 2
    core_young = np.full((chain_h, chain_w), 2.0, dtype=np.float32)
    chm_young = np.where(c_chain, 2.2, 0.1).astype(np.float32)
    c_ch_l1, st_ch = dt.expand_young_canopy_occupancy(
        c_chain, v_chain, px_m, r_occ_m=4.6, chm=chm_young, core_map=core_young)
    # 排间中线 y = 44.5 m / 0.25 = 178 在封缝前是空地，封缝后（距两排各 4.5 m < 4.6 m）应合拢
    mid_closed = bool(c_ch_l1[int(44.5 / px_m), int(22.5 / px_m)])
    check(st_ch["chain_spine_px"] > 0 and mid_closed,
          "★ 连片粘连幼林沿中轴脊线扩至成年占领宽并合拢行间",
          f"chain_spine_px={st_ch['chain_spine_px']}, mid_closed={mid_closed}")

    print("\n3. 成熟大树、外伸羽叶与瓦片边缘裁切树冠零边缘膨胀")
    mh = mw = 280
    c_mat = np.zeros((mh, mw), dtype=bool)
    v_mat = np.ones((mh, mw), dtype=bool)
    ym, xm = np.ogrid[:mh, :mw]
    # 完整成熟树 r=6.0 m + 带 1.0 m 细长外伸羽叶
    c_mat |= ((ym - 140) ** 2 + (xm - 120) ** 2) <= (6.0 / px_m) ** 2
    c_mat[138:143, 120:120 + int(7.2 / px_m)] = True
    # 右边界裁切的成熟树弧段（如果不做 replicate_borders 会显得很细！）
    c_mat |= ((ym - 140) ** 2 + (xm - (mw - 1)) ** 2) <= (5.5 / px_m) ** 2
    core_mat = np.full((mh, mw), 5.2, dtype=np.float32)
    chm_mat = np.where(c_mat, 9.0, 0.1).astype(np.float32)
    c_mat_l1, st_mat = dt.expand_young_canopy_occupancy(
        c_mat, v_mat, px_m, r_occ_m=4.1, chm=chm_mat, core_map=core_mat,
        replicate_borders=(True, True, True, True))
    check(st_mat["added_px"] == 0 and st_mat["chain_spine_px"] == 0,
          "★ 成熟大树与边界裁切树冠 0 像素膨胀", f"stats={st_mat}")

    print("\n4. 噪点杂草（< 1.5 m²）完全忽略")
    c_noise = np.zeros((160, 160), dtype=bool)
    v_noise = np.ones((160, 160), dtype=bool)
    c_noise[78:82, 78:82] = True  # 4×4 @ 0.25m = 1.0 m² < 1.5 m²
    c_n_l1, st_n = dt.expand_young_canopy_occupancy(c_noise, v_noise, px_m, r_occ_m=4.4)
    check(st_n["added_px"] == 0 and st_n["iso_trees"] == 0, "噪点杂草 0 扩张", f"stats={st_n}")

    print("\n5. 跨瓦片无缝性与 OpenCV vs SciPy 等价性")
    px2 = 0.20
    GH = GW = 640  # 128 m × 128 m
    v_full = np.ones((GH, GW), dtype=bool)
    c_full = _make_young_plantation(GH, GW, px2, pitch_m=9.0, r_tree_m=1.6, hole_center_rc=(320, 480), hole_r_m=11.0)
    # 右半侧设为成熟树（混合林）
    yg, xg = np.ogrid[:GH, :GW]
    c_full |= ((yg - 200) ** 2 + (xg - 480) ** 2) <= (6.0 / px2) ** 2
    xg_2d = np.broadcast_to(xg, (GH, GW))
    core_full = np.where(xg_2d < 340, 2.0, 5.2).astype(np.float32)
    chm_full = np.where(c_full, np.where(xg_2d < 340, 2.3, 9.5), 0.1).astype(np.float32)

    r_occ = 4.32
    ov = int(math.ceil((r_occ + 3.0) / px2))
    half = GH // 2

    # 5a) 原生分辨率下跨瓦片重叠裁剪应几乎完全无接缝（仅允许极微弱浮点边界抖动）
    ref_nat, _ = dt.expand_young_canopy_occupancy(
        c_full, v_full, px2, r_occ, chm=chm_full, core_map=core_full,
        work_res_m=px2, replicate_borders=(False, False, False, False))
    tiled_nat = np.zeros((GH, GW), dtype=bool)
    for r0 in (0, half):
        for c0 in (0, half):
            r_b0, r_b1 = max(0, r0 - ov), min(GH, r0 + half + ov)
            c_b0, c_b1 = max(0, c0 - ov), min(GW, c0 + half + ov)
            rep = (r_b0 > 0, r_b1 < GH, c_b0 > 0, c_b1 < GW)
            sub_l1, _ = dt.expand_young_canopy_occupancy(
                c_full[r_b0:r_b1, c_b0:c_b1], v_full[r_b0:r_b1, c_b0:c_b1],
                px2, r_occ, chm=chm_full[r_b0:r_b1, c_b0:c_b1],
                core_map=core_full[r_b0:r_b1, c_b0:c_b1], work_res_m=px2, replicate_borders=rep)
            cr0, cc0 = r0 - r_b0, c0 - c_b0
            tiled_nat[r0:r0 + half, c0:c0 + half] = sub_l1[cr0:cr0 + half, cc0:cc0 + half]
    diff_nat = float(np.mean(ref_nat != tiled_nat) * 100.0)
    check(diff_nat < 0.05, "★ 原生分辨率 4 块重叠裁剪 vs 整图零接缝", f"diff={diff_nat:.4f}%")

    # 5b) 默认 0.25 m 粗尺度加速下，整体覆盖率差异保持亚百分点级（仅存在重采样半格相移）
    ref_fast, _ = dt.expand_young_canopy_occupancy(
        c_full, v_full, px2, r_occ, chm=chm_full, core_map=core_full,
        replicate_borders=(False, False, False, False))
    tiled_fast = np.zeros((GH, GW), dtype=bool)
    for r0 in (0, half):
        for c0 in (0, half):
            r_b0, r_b1 = max(0, r0 - ov), min(GH, r0 + half + ov)
            c_b0, c_b1 = max(0, c0 - ov), min(GW, c0 + half + ov)
            rep = (r_b0 > 0, r_b1 < GH, c_b0 > 0, c_b1 < GW)
            sub_l1, _ = dt.expand_young_canopy_occupancy(
                c_full[r_b0:r_b1, c_b0:c_b1], v_full[r_b0:r_b1, c_b0:c_b1],
                px2, r_occ, chm=chm_full[r_b0:r_b1, c_b0:c_b1],
                core_map=core_full[r_b0:r_b1, c_b0:c_b1], replicate_borders=rep)
            cr0, cc0 = r0 - r_b0, c0 - c_b0
            tiled_fast[r0:r0 + half, c0:c0 + half] = sub_l1[cr0:cr0 + half, cc0:cc0 + half]
    cov_delta_pp = abs(float(ref_fast.mean()) - float(tiled_fast.mean())) * 100.0
    diff_fast = float(np.mean(ref_fast != tiled_fast) * 100.0)
    check(diff_fast < 3.0 and cov_delta_pp < 0.3,
          "0.25 m 粗尺度 4 块裁剪总体覆盖稳定（亚百分点漂移）",
          f"pixel_diff={diff_fast:.3f}%, cov_delta={cov_delta_pp:.3f} pp")

    c_cv_nat, _ = dt.expand_young_canopy_occupancy(
        c_full, v_full, px2, r_occ, chm=chm_full, core_map=core_full,
        work_res_m=px2, replicate_borders=(False, False, False, False), use_cv2=True)
    c_sp_nat, _ = dt.expand_young_canopy_occupancy(
        c_full, v_full, px2, r_occ, chm=chm_full, core_map=core_full,
        work_res_m=px2, replicate_borders=(False, False, False, False), use_cv2=False)
    iou_nat = float((c_cv_nat & c_sp_nat).sum()) / max(1, int((c_cv_nat | c_sp_nat).sum()))

    c_cv, st_cv = dt.expand_young_canopy_occupancy(
        c_full, v_full, px2, r_occ, chm=chm_full, core_map=core_full,
        replicate_borders=(False, False, False, False), use_cv2=True)
    c_sp, st_sp = dt.expand_young_canopy_occupancy(
        c_full, v_full, px2, r_occ, chm=chm_full, core_map=core_full,
        replicate_borders=(False, False, False, False), use_cv2=False)
    iou = float((c_cv & c_sp).sum()) / max(1, int((c_cv | c_sp).sum()))
    area_rel = abs(st_cv["added_px"] - st_sp["added_px"]) / max(1, st_cv["added_px"]) * 100.0
    check(iou_nat > 0.995 and iou > 0.95 and area_rel < 0.5,
          "OpenCV vs 纯 SciPy 后端高度等价",
          f"native_IoU={iou_nat:.5f}, fast_IoU={iou:.5f}, area_diff={area_rel:.3f}%")


def _find_wgr15_inputs() -> tuple[Path | None, Path | None]:
    env_tif = os.environ.get("FGD_WGR15_TIF")
    candidates: list[Path] = [Path(env_tif)] if env_tif else []
    candidates.append(ROOT / "drone data" / "WGR15.tif")
    tasks_file = ROOT / "tasks.json"
    if tasks_file.exists():
        try:
            raw = json.loads(tasks_file.read_text(encoding="utf-8"))
            items = raw.get("tasks", raw) if isinstance(raw, dict) else raw
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict) and str(it.get("job", "")).lower().startswith("wgr15"):
                        t = it.get("image") or it.get("tif_path") or it.get("ortho")
                        if t:
                            candidates.append(Path(t))
        except Exception:
            pass
    for tif_p in candidates:
        if tif_p.exists():
            seg_p = tif_p.parent / "segment.tif"
            return tif_p, (seg_p if seg_p.exists() else None)
    return None, None


def _real_tile_probes() -> None:
    print("\n6. 真实区块 Layer 1 封缝对比（WGR15 幼林 vs WGR17 成熟林）")
    wgr15_tif, wgr15_seg = _find_wgr15_inputs()
    wgr15_chm = ROOT / "output" / "wgr15" / "wgr15-chm.tif"
    wgr17_tif = ROOT / "drone data" / "WGR17.tif"
    wgr17_seg = ROOT / "drone data" / "segment.tif"
    wgr17_chm = ROOT / "output" / "wgr17" / "wgr17-chm.tif"

    if wgr15_tif is not None and wgr15_chm.exists():
        import pyproj
        with rasterio.open(wgr15_tif) as ds:
            field15 = el.ChmThresholdField(wgr15_chm, ds)
            b = ds.bounds
            xs, ys = pyproj.Transformer.from_crs(ds.crs, "EPSG:32649", always_xy=True).transform(
                [b.left, b.right], [b.bottom, b.top])
            px_m = (abs(xs[1] - xs[0]) / ds.width + abs(ys[1] - ys[0]) / ds.height) / 2.0
            win = Window(min(26624, ds.width - 2048), min(18432, ds.height - 2048), 2048, 2048)
            rgb = np.transpose(ds.read([1, 2, 3], window=win), (1, 2, 0))
            valid = rgb.sum(axis=2) > 0
            ev = el.ElevationEvidence(wgr15_chm, wgr15_seg if (wgr15_seg and wgr15_seg.exists()) else None,
                                      ortho_transform=ds.transform)
            chm_w, seg_w = ev.read(win, valid.shape)
            ev.close()
            base_c = dt.canopy_structural(rgb, px_m=px_m, quiet=True) & valid if seg_w is None else None
            cmap, vmap = field15.window(win, valid.shape)
            c0, _ = el.fuse_canopy(base_c, chm_w, seg_w, el.ElevationParams(auto_chm=True),
                                   core_map=cmap, veto_map=vmap, rgb=rgb, px_m=px_m)
            c0 &= valid
            c1, st15 = dt.expand_young_canopy_occupancy(c0, valid, px_m, 4.42, chm=chm_w, core_map=cmap)
            g0 = float((dt.complement(c0, valid) & valid).mean() * 100.0)
            g1 = float((dt.complement(c1, valid) & valid).mean() * 100.0)
            check(g1 < g0 - 10.0,
                  "★ WGR15 幼林瓦片：Layer 1 封死健康行间裸土通道",
                  f"gap {g0:.1f}% → {g1:.1f}% ({st15})")
    else:
        print("  [SKIP] WGR15 原始数据不在本机，跳过实图探针")

    if wgr17_tif.exists() and wgr17_chm.exists():
        with rasterio.open(wgr17_tif) as ds:
            field17 = el.ChmThresholdField(wgr17_chm, ds)
            win = Window(ds.width // 2 - 1024, ds.height // 2 - 1024, 2048, 2048)
            rgb = np.transpose(ds.read([1, 2, 3], window=win), (1, 2, 0))
            valid = rgb.sum(axis=2) > 0
            ev = el.ElevationEvidence(wgr17_chm, wgr17_seg if wgr17_seg.exists() else None,
                                      ortho_transform=ds.transform)
            chm_w, seg_w = ev.read(win, valid.shape)
            ev.close()
            base_c17 = dt.canopy_structural(rgb, px_m=0.033, quiet=True) & valid if seg_w is None else None
            cmap, vmap = field17.window(win, valid.shape)
            c0, _ = el.fuse_canopy(base_c17, chm_w, seg_w, el.ElevationParams(auto_chm=True),
                                   core_map=cmap, veto_map=vmap, rgb=rgb, px_m=0.033)
            c0 &= valid
            c1, st17 = dt.expand_young_canopy_occupancy(c0, valid, 0.033, 4.10, chm=chm_w, core_map=cmap)
            g0 = float((dt.complement(c0, valid) & valid).mean() * 100.0)
            g1 = float((dt.complement(c1, valid) & valid).mean() * 100.0)
            check(st17["chain_spine_px"] == 0 and abs(g0 - g1) < 1.5,
                  "★ WGR17 成熟林瓦片：零成串误扩且空地率漂移 < 1.5 pp",
                  f"gap {g0:.2f}% → {g1:.2f}% ({st17})")
    else:
        print("  [SKIP] WGR17 原始数据不在本机，跳过实图探针")


def main() -> int:
    _synthetic_tests()
    _real_tile_probes()
    print(f"\n{'✅ Phase 2 自测全部通过' if failures == 0 else f'❌ {failures} 项失败'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

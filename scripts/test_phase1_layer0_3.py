#!/usr/bin/env python3
"""Phase 1（Layer 0 混龄自动 CHM + 护叶/幼苗恢复 & Layer 3 泥水补检）单元与实测验证。

不修改 `output/_baseline/` 或任何既有检测结果；若本机存在 WGR15 / WGR17 原始数据，
额外抽取代表性 2048×2048 实景瓦片做定量对比。
"""
from __future__ import annotations

import pickle
import sys
import tempfile
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import detect as dt  # noqa: E402
import elevation as el  # noqa: E402
import landcover as lc  # noqa: E402
from data_paths import find_block_inputs  # noqa: E402

failures = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global failures
    tag = "OK  " if ok else "FAIL"
    print(f"  [{tag}] {label}{f'  ·  {detail}' if detail else ''}")
    if not ok:
        failures += 1


def _synthetic_tests() -> None:
    print("\n1. ChmThresholdField 混龄平滑映射、零接缝与多进程序列化")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_p = Path(tmp)
        chm_p = tmp_p / "mixed-chm.tif"
        ortho_p = tmp_p / "mixed-ortho.tif"
        # 构造 ~400 m × 200 m @ 1 m/px：左半幼林 1.6 m，右半成熟林 8.5 m
        H, W = 200, 400
        tr = from_origin(520000.0, 130000.0, 1.0, 1.0)
        chm = np.full((H, W), 1.6, dtype=np.float32)
        chm[:, 200:] = 8.5
        with rasterio.open(chm_p, "w", driver="GTiff", width=W, height=H, count=1,
                           dtype="float32", crs="EPSG:32649", transform=tr) as ds:
            ds.write(chm, 1)
        with rasterio.open(ortho_p, "w", driver="GTiff", width=W, height=H, count=3,
                           dtype="uint8", crs="EPSG:32649", transform=tr) as ds:
            ds.write(np.zeros((3, H, W), dtype=np.uint8))

        with rasterio.open(ortho_p) as ortho_ds:
            field = el.ChmThresholdField(chm_p, ortho_ds, target_res_m=2.0, window_m=40.0)
        # 多进程可 pickle
        field2 = pickle.loads(pickle.dumps(field))
        c_full, v_full = field2.window(Window(0, 0, W, H), (H, W))
        left_core = float(np.median(c_full[:, :80]))
        right_core = float(np.median(c_full[:, 320:]))
        left_veto = float(np.median(v_full[:, :80]))
        right_veto = float(np.median(v_full[:, 320:]))
        check(abs(left_core - 2.0) < 0.05 and abs(left_veto - 0.45) < 0.05,
              "幼林区自动下探至 ~2.0 / 0.45 m", f"{left_core:.2f} / {left_veto:.2f}")
        check(abs(right_core - 5.2) < 0.05 and abs(right_veto - 1.2) < 0.05,
              "成熟区自动保持 5.2 / 1.2 m", f"{right_core:.2f} / {right_veto:.2f}")

        # 两种切法在同一交界带采样必须逐像素一致
        c_sub, v_sub = field2.window(Window(120, 40, 160, 120), (120, 160))
        diff_max = float(np.max(np.abs(c_full[40:160, 120:280] - c_sub)))
        check(diff_max < 1e-4, "跨瓦片裁剪窗口采样零偏差", f"max_diff={diff_max:.2e}")

        # 1b) 成熟林内 100 m × 100 m 大片低矮草地空地 + 外缘 NoData 绝不能被误判为“幼林区”（2026-12-07）
        chm_clr_p = tmp_p / "mature-clearing-chm.tif"
        ortho_clr_p = tmp_p / "mature-clearing-ortho.tif"
        H2 = W2 = 400
        chm_clr = np.full((H2, W2), 9.0, dtype=np.float32)
        chm_clr[150:250, 150:250] = 0.5   # 1 ha 平坦草地空地
        chm_clr[:, :40] = np.nan          # 模拟倾斜影像左外缘 NoData
        with rasterio.open(chm_clr_p, "w", driver="GTiff", width=W2, height=H2, count=1,
                           dtype="float32", crs="EPSG:32649", transform=tr) as ds:
            ds.write(chm_clr, 1)
        with rasterio.open(ortho_clr_p, "w", driver="GTiff", width=W2, height=H2, count=3,
                           dtype="uint8", crs="EPSG:32649", transform=tr) as ds:
            ds.write(np.zeros((3, H2, W2), dtype=np.uint8))
        with rasterio.open(ortho_clr_p) as ortho_ds2:
            field_clr = el.ChmThresholdField(chm_clr_p, ortho_ds2, target_res_m=2.0, window_m=62.0)
        cc_clr, vv_clr = field_clr.window(Window(0, 0, W2, H2), (H2, W2))
        clr_core = float(np.median(cc_clr[170:230, 170:230]))
        clr_veto = float(np.median(vv_clr[170:230, 170:230]))
        edge_core = float(np.median(cc_clr[150:250, 45:65]))
        check(clr_core >= 4.8 and clr_veto >= 1.1 and edge_core >= 5.0,
              "★ 成熟林内 1 ha 草地空地与外缘 NoData 保持成熟基准（不误降幼林）",
              f"clearing={clr_core:.2f}/{clr_veto:.2f} m, edge={edge_core:.2f} m")

    print("\n2. Layer 0 树心护叶与绿色幼苗峰补抓（且不误伤草地/土堆）")
    H = W = 240
    px_m = 0.25  # 60 m × 60 m
    seg = np.zeros((H, W), dtype=np.uint8)
    chm = np.full((H, W), 0.2, dtype=np.float32)
    rgb = np.zeros((H, W, 3), dtype=np.uint8)
    rgb[..., 0], rgb[..., 1], rgb[..., 2] = 120, 105, 95  # 裸土背景 ExG≈-5

    yy, xx = np.ogrid[:H, :W]
    # ① 左侧：成熟/中龄树，树心 CHM=4.2 m + 贴边低叶环 CHM=0.55 m（半径 1.8 m = 7 px）
    d1 = np.hypot(yy - 80, xx - 60)
    seg[d1 <= 8] = el.SEG_TREE
    chm[d1 <= 4] = 4.2
    chm[(d1 > 4) & (d1 <= 8)] = 0.55

    # ② 右上：一棵矮草坪斑块 CHM=0.55 m（即使误标 seg=tree，远离任何树心 >5 m，不应受护叶保护）
    d2 = np.hypot(yy - 60, xx - 180)
    seg[d2 <= 6] = el.SEG_TREE
    chm[d2 <= 6] = 0.55

    # ③ 右下：新种植绿色小幼苗（seg=0 漏检，CHM 尖峰 1.10 m，半径 ~1.5 m=6 px 绿叶 ExG=40）
    d3 = np.hypot(yy - 170, xx - 160)
    chm[d3 <= 6] = np.maximum(chm[d3 <= 6], 1.15 - 0.1 * d3[d3 <= 6])
    rgb[d3 <= 6] = (70, 125, 65)  # ExG = 250 - 135 = 115, sat > 0.4

    # ④ 左下：非绿色土堆（seg=0, CHM=1.20 m, 灰土 ExG=0）—— 绝不能误当成幼苗！
    d4 = np.hypot(yy - 170, xx - 60)
    chm[d4 <= 5] = 1.20
    rgb[d4 <= 5] = (120, 118, 116)  # ExG = 0

    core_map = np.full((H, W), 2.2, dtype=np.float32)
    veto_map = np.full((H, W), 1.2, dtype=np.float32)
    c_auto, st_auto = el.fuse_canopy(
        None, chm, seg, el.ElevationParams(auto_chm=True),
        core_map=core_map, veto_map=veto_map, rgb=rgb, px_m=px_m,
    )
    c_man, st_man = el.fuse_canopy(
        None, chm, seg, el.ElevationParams(auto_chm=False, core_chm=5.2, veto_chm=1.2),
    )

    frond_auto = bool(c_auto[80, 66])   # 距树心 1.5 m 低叶
    frond_man = bool(c_man[80, 66])
    check(frond_auto and not frond_man, "★ 树心旁 1.5 m 低叶在 Layer 0 被保护（旧版被 veto=1.2m 砍掉）",
          f"auto={frond_auto}, manual={frond_man}, rescue_frond={st_auto['rescue_frond_px']}")
    check(not bool(c_auto[60, 180]), "★ 远离树心的低矮斑块仍被 veto 否决（不误放草地）")
    check(bool(c_auto[170, 160]) and not bool(c_man[170, 160]),
          "★ 绿色幼苗峰（1.15 m, seg 漏检）被 Layer 0 成功补抓",
          f"rescue_seedling={st_auto['rescue_seedling_px']}")
    check(not bool(c_auto[170, 60]), "★ 非绿色土堆（1.20 m, ExG=0）不被误认作幼苗")
    check(st_man["rescue_frond_px"] == 0 and st_man["rescue_seedling_px"] == 0,
          "auto_chm=False 时 100% 保持历史固定行为")

    print("\n2b. Layer 3 平坦光滑泥水补检（不误伤粗糙裸土）")
    mw_h = mw_w = 120
    mw_valid = np.ones((mw_h, mw_w), dtype=bool)
    mw_rgb = np.full((mw_h, mw_w, 3), (125, 118, 110), dtype=np.uint8)
    mw_chm = np.full((mw_h, mw_w), 0.12, dtype=np.float32)
    # 左侧 40 列构造粗糙裸土（高纹理明暗颗粒）
    rng = np.random.default_rng(7)
    noise = rng.integers(-22, 23, size=(mw_h, 40, 1))
    mw_rgb[:, :40] = np.clip(mw_rgb[:, :40].astype(np.int16) + noise, 0, 255).astype(np.uint8)
    # 右侧 45 列为平坦光滑灰褐泥水渠（亮度 ~115, tex ≈ 0, chm=0.05）
    mw_rgb[:, 60:] = (118, 114, 108)
    mw_chm[:, 60:] = 0.05
    w_mask = lc.detect_water(mw_rgb, mw_valid, px_m=0.5, chm=mw_chm)
    mud_cov = float(w_mask[:, 65:110].mean())
    soil_fp = int(w_mask[:, :35].sum())
    check(mud_cov > 0.85 and soil_fp == 0,
          "★ 平坦光滑灰褐泥水检出且粗糙裸土零误报",
          f"mud_cov={mud_cov * 100:.1f}%, rough_soil_fp={soil_fp}")


def _find_wgr15_inputs() -> tuple[Path | None, Path | None]:
    """WGR15 影像与语义图：统一走 data_paths（环境变量 / drone data/WGR15/ / 旧平铺 / tasks.json），不写死单机盘符。"""
    inp = find_block_inputs("WGR15")
    return inp.tif, inp.segment


def _real_tile_probes() -> None:
    print("\n3. 真实区块抽样对比（WGR15 混龄幼林 vs WGR17 成熟林冻结参考）")
    wgr15_tif, wgr15_seg = _find_wgr15_inputs()
    wgr15_chm = ROOT / "output" / "wgr15" / "wgr15-chm.tif"

    # 2026-12-04 起原始数据按区块分子文件夹（drone data/WGR17/），旧平铺放法也认
    _w17 = find_block_inputs("WGR17")
    wgr17_tif = _w17.tif or (ROOT / "drone data" / "WGR17" / "WGR17.tif")
    wgr17_seg = _w17.segment or (ROOT / "drone data" / "WGR17" / "segment.tif")
    wgr17_chm = ROOT / "output" / "wgr17" / "wgr17-chm.tif"

    if wgr15_tif is not None and wgr15_chm.exists():
        with rasterio.open(wgr15_tif) as ds:
            field15 = el.ChmThresholdField(wgr15_chm, ds)
            cs15 = field15.summary()
            print(f"  [INFO] WGR15 自动 CHM 场: {cs15}")
            check(cs15["young_share_pct"] >= 25.0 and cs15["mature_share_pct"] >= 30.0,
                  "WGR15 同时识别出大量幼林区与成熟区", f"young={cs15['young_share_pct']}%, mature={cs15['mature_share_pct']}%")
            # 取中部一块典型幼林瓦片（第 ~20000 行 ~28000 列附近）
            win = Window(min(26624, ds.width - 2048), min(18432, ds.height - 2048), 2048, 2048)
            rgb = np.transpose(ds.read([1, 2, 3], window=win), (1, 2, 0))
            valid = rgb.sum(axis=2) > 0
            b_ds = ds.bounds
            import pyproj
            xs, ys = pyproj.Transformer.from_crs(ds.crs, "EPSG:32649", always_xy=True).transform([b_ds.left, b_ds.right], [b_ds.bottom, b_ds.top])
            px_m = (abs(xs[1] - xs[0]) / ds.width + abs(ys[1] - ys[0]) / ds.height) / 2.0
            ev = el.ElevationEvidence(wgr15_chm, wgr15_seg if (wgr15_seg and wgr15_seg.exists()) else None, ortho_transform=ds.transform)
            chm_w, seg_w = ev.read(win, valid.shape)
            ev.close()
            base_c = dt.canopy_structural(rgb, px_m=px_m, quiet=True) & valid if seg_w is None else None
            c_old, _ = el.fuse_canopy(base_c, chm_w, seg_w, el.ElevationParams(auto_chm=False))
            cmap, vmap = field15.window(win, valid.shape)
            c_new, st_new = el.fuse_canopy(base_c, chm_w, seg_w, el.ElevationParams(auto_chm=True),
                                           core_map=cmap, veto_map=vmap, rgb=rgb, px_m=px_m)
            old_cov = float((c_old & valid).mean() * 100.0)
            new_cov = float((c_new & valid).mean() * 100.0)
            check(new_cov > old_cov,
                  "★ WGR15 幼林测试瓦片：Layer 0 恢复幼树外叶与矮幼苗冠层覆盖",
                  f"{old_cov:.1f}% → {new_cov:.1f}% (frond_px={st_new['rescue_frond_px']}, seedling_px={st_new['rescue_seedling_px']})")
            m_old = lc.detect_unplantable(rgb, valid, px_m, seg=seg_w, chm=None)
            m_new = lc.detect_unplantable(rgb, valid, px_m, seg=seg_w, chm=chm_w)
            print(f"  [INFO] WGR15 瓦片水体掩膜: old={int(m_old['water'].sum())} px -> Layer3={int(m_new['water'].sum())} px")
    else:
        print("  [SKIP] WGR15 原始数据不在本机，跳过实图探针")

    if wgr17_tif.exists() and wgr17_chm.exists():
        with rasterio.open(wgr17_tif) as ds:
            field17 = el.ChmThresholdField(wgr17_chm, ds)
            cs17 = field17.summary()
            print(f"  [INFO] WGR17 自动 CHM 场: {cs17}")
            check(cs17["mature_share_pct"] >= 90.0,
                  "WGR17 成熟林 >=90% 区域保持 5.2/1.2 m 基准", f"mature={cs17['mature_share_pct']}%")
            win = Window(ds.width // 2 - 1024, ds.height // 2 - 1024, 2048, 2048)
            rgb = np.transpose(ds.read([1, 2, 3], window=win), (1, 2, 0))
            valid = rgb.sum(axis=2) > 0
            ev = el.ElevationEvidence(wgr17_chm, wgr17_seg if wgr17_seg.exists() else None, ortho_transform=ds.transform)
            chm_w, seg_w = ev.read(win, valid.shape)
            ev.close()
            base_c17 = dt.canopy_structural(rgb, px_m=0.033, quiet=True) & valid if seg_w is None else None
            c_old, _ = el.fuse_canopy(base_c17, chm_w, seg_w, el.ElevationParams(auto_chm=False))
            cmap, vmap = field17.window(win, valid.shape)
            c_new, st_new = el.fuse_canopy(base_c17, chm_w, seg_w, el.ElevationParams(auto_chm=True),
                                           core_map=cmap, veto_map=vmap, rgb=rgb, px_m=0.033)
            old_cov = float((c_old & valid).mean() * 100.0)
            new_cov = float((c_new & valid).mean() * 100.0)
            diff_cov = abs(new_cov - old_cov)
            check(diff_cov < 2.5,
                  "★ WGR17 成熟林测试瓦片：树冠覆盖波动 < 2.5 pp（保持基线稳定）",
                  f"{old_cov:.2f}% → {new_cov:.2f}% (Δ={new_cov-old_cov:+.2f} pp, frond_px={st_new['rescue_frond_px']}, seed_px={st_new['rescue_seedling_px']})")
    else:
        print("  [SKIP] WGR17 原始数据不在本机，跳过实图探针")


def main() -> int:
    _synthetic_tests()
    _real_tile_probes()
    print(f"\n{'✅ Phase 1 自测全部通过' if failures == 0 else f'❌ {failures} 项失败'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

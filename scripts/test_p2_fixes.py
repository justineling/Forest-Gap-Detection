# -*- coding: utf-8 -*-
"""R5 / R6 / R7 / R15 / R16 / O1 工程 P2 修复回归测试（纯合成，秒级）。

跑法：.venv/Scripts/python.exe scripts/test_p2_fixes.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

sys.path.insert(0, str(Path(__file__).resolve().parent))
import process_image as PI  # noqa: E402
from detect import TARGET_CRS, set_work_crs  # noqa: E402
from grid_prior import GridModel, lattice_phase_origin  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
PY = str(Path(sys.executable))
failures = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global failures
    print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{'  ·  ' + detail if detail else ''}")
    if not ok:
        failures += 1


def _run_process_image(argv: list[str]) -> tuple[int, str]:
    """在当前进程内运行 PI.main()，避免每次启动 python/rasterio 子进程耗时。"""
    old_argv = sys.argv
    buf = io.StringIO()
    sys.argv = ["process_image.py", *argv]
    try:
        with contextlib.redirect_stdout(buf):
            rc = int(PI.main() or 0)
        return rc, buf.getvalue()
    finally:
        sys.argv = old_argv


def _write_ortho(path: Path, width: int = 256, height: int = 256, px_m: float = 0.5) -> None:
    """写一张含亮绿树冠块与棕色空地的合成正射图（EPSG:32649）。"""
    x0, y1 = 524000.0, 132000.0
    rng = np.random.default_rng(7)
    arr = np.zeros((3, height, width), dtype=np.uint8)
    arr[0] = 110 + rng.integers(0, 15, size=(height, width), dtype=np.uint8)
    arr[1] = 95 + rng.integers(0, 15, size=(height, width), dtype=np.uint8)
    arr[2] = 70 + rng.integers(0, 15, size=(height, width), dtype=np.uint8)
    # 铺规律绿点让结构法能看到树冠与空地（中留一块明显空地）
    yy, xx = np.mgrid[0:height, 0:width]
    for gy in range(16, height - 16, 24):
        for gx in range(16, width - 16, 24):
            if 90 <= gx <= 165 and 90 <= gy <= 165:
                continue
            m = ((xx - gx) ** 2 + (yy - gy) ** 2) <= 7 ** 2
            arr[0, m] = 45
            arr[1, m] = 165
            arr[2, m] = 40
    with rasterio.open(
        path, "w", driver="GTiff", width=width, height=height, count=3,
        dtype="uint8", crs=TARGET_CRS, transform=from_origin(x0, y1, px_m, px_m),
    ) as ds:
        ds.write(arr)


def _write_periodic_chm(path: Path, x0: float = 524000.0, y1: float = 132000.0,
                        shift_x: float = 0.0) -> None:
    """写一张规整三角网格冠高图（≥200 棵树，周期图对比度高）。"""
    px_m = 1.0
    width, height = 256, 256
    chm = np.full((height, width), 0.2, dtype=np.float32)
    pitch = 8.5
    row = pitch * np.sqrt(3.0) / 2.0
    yy, xx = np.mgrid[0:height, 0:width]
    xm = x0 + (xx + 0.5) * px_m
    ym = y1 - (yy + 0.5) * px_m
    j = 0
    y = y1 - 12.0
    while y > y1 - height + 12.0:
        x_off = (pitch / 2.0) if (j % 2 == 1) else 0.0
        x = x0 + 12.0 + x_off + shift_x
        while x < x0 + width - 12.0:
            # 留一小块缺树空地（用于局部相位测试）
            if not (x0 + 100 <= x <= x0 + 140 and y1 - 140 <= y <= y1 - 100):
                d2 = (xm - x) ** 2 + (ym - y) ** 2
                chm = np.maximum(chm, 11.0 * np.exp(-d2 / (2.0 * 1.4 ** 2)).astype(np.float32))
            x += pitch
        y -= row
        j += 1
    with rasterio.open(
        path, "w", driver="GTiff", width=width, height=height, count=1,
        dtype="float32", crs=TARGET_CRS, transform=from_origin(x0, y1, px_m, px_m),
    ) as ds:
        ds.write(chm, 1)


def main() -> int:
    set_work_crs(TARGET_CRS)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        ortho = tmp / "mini.tif"
        chm = tmp / "mini-chm.tif"
        seg = tmp / "mini-seg.tif"
        _write_ortho(ortho)
        _write_periodic_chm(chm)
        with rasterio.open(
            seg, "w", driver="GTiff", width=256, height=256, count=1,
            dtype="uint8", crs=TARGET_CRS, transform=from_origin(524000.0, 132000.0, 1.0, 1.0),
        ) as ds:
            ds.write(np.ones((1, 256, 256), dtype=np.uint8))

        # ---------------------------------------------------------------- R15
        print("[1] R15: 证据图（CHM / 分割图）指纹含内容签名")
        sig1 = PI.evidence_fingerprint_fields(str(chm), str(seg), enabled=True)
        fp1 = PI.fingerprint(str(ortho), sig1)
        time.sleep(0.02)
        chm.write_bytes(chm.read_bytes() + b"\x00")
        os.utime(chm, ns=(time.time_ns() + 1_000_000_000, time.time_ns() + 1_000_000_000))
        sig2 = PI.evidence_fingerprint_fields(str(chm), str(seg), enabled=True)
        fp2 = PI.fingerprint(str(ortho), sig2)
        check(fp1 != fp2, "同路径重写 CHM（改大小与 mtime）后指纹变化", f"{fp1} -> {fp2}")
        chm.unlink()
        sig3 = PI.evidence_fingerprint_fields(str(chm), str(seg), enabled=True)
        fp3 = PI.fingerprint(str(ortho), sig3)
        check(fp3 != fp2 and sig3["chm_sig"] is None, "删除 CHM 后指纹再变且 sig=None", f"{fp2} -> {fp3}")
        check(
            PI.evidence_fingerprint_fields(str(chm), str(seg), enabled=False) == {"chm_sig": None, "segment_sig": None},
            "--no-elevation 时证据图签名为 None",
        )
        # 重建干净 CHM 给后续测试
        _write_periodic_chm(chm)

        # ---------------------------------------------------------------- R7
        print("\n[2] R7: 纯 RGB 阈值场受外部 .ovr 影响，有分割图时不改指纹")
        ovr = tmp / "mini.tif.ovr"
        with rasterio.open(ortho) as ds:
            args_rgb = SimpleNamespace(no_elevation=True, segment="", exg_threshold=None)
            args_seg = SimpleNamespace(no_elevation=False, segment=str(seg), exg_threshold=None)
            f_rgb_0 = PI.exg_overview_fingerprint_fields(ds, ortho, args_rgb)
            f_seg_0 = PI.exg_overview_fingerprint_fields(ds, ortho, args_seg)
            ovr.write_bytes(b"fake-ovr-v1")
            f_rgb_1 = PI.exg_overview_fingerprint_fields(ds, ortho, args_rgb)
            f_seg_1 = PI.exg_overview_fingerprint_fields(ds, ortho, args_seg)
        check("exg_overview_sig" in f_rgb_0 and f_rgb_1 != f_rgb_0,
              "无分割图时，建外部 .ovr 前后指纹不同")
        check(f_seg_0 == {} and f_seg_1 == {},
              "有可用分割图时，外部 .ovr 不改变指纹")
        ovr.unlink()

        # ---------------------------------------------------------------- R5 + R6 + O1
        print("\n[3] R5: --grid-only 产出含 consensus，--grid-from 往返成功 & 异常提示明确")
        bad_json = tmp / "bad-grid.json"
        bad_json.write_text('{"foo": 123}', encoding="utf-8")
        got_val_err = False
        try:
            PI.load_grid_from_file(bad_json)
        except ValueError as e:
            got_val_err = "缺少必要网格字段" in str(e)
        except TypeError:
            got_val_err = False
        check(got_val_err, "缺失字段的网格文件给出明确 ValueError（非 TypeError）")

        cache_dir = tmp / "cache_r5"
        out_r5 = tmp / "out_r5.geojson"
        rc1, _out1 = _run_process_image([
            "--method", "structural",
            "--input", str(ortho), "--chm", str(chm),
            "--job", "p2_r5", "--cache-dir", str(cache_dir), "--grid-only",
        ])
        gs_path = cache_dir / "grid-survey.json"
        gs_data = json.loads(gs_path.read_text(encoding="utf-8")) if gs_path.exists() else {}
        check(rc1 == 0 and isinstance(gs_data.get("consensus"), dict),
              "★ --grid-only 生成的 grid-survey.json 含有 consensus", f"rc={rc1}")

        rc2, _out2 = _run_process_image([
            "--method", "structural",
            "--input", str(ortho), "--chm", str(chm),
            "--no-landcover", "--no-water-segment",
            "--job", "p2_r5_rt", "--cache-dir", str(tmp / "cache_r5_rt"),
            "--grid-from", str(gs_path), "--out", str(out_r5),
        ])
        check(rc2 == 0 and out_r5.exists(),
              "★ --grid-from 读取 --grid-only 的 grid-survey.json 往返跑通", f"rc={rc2}")

        print("\n[4] R6: --grid-from 仍执行局部相位重分类，无 CHM 时打日志")
        # 即便 grid.method 不是 PERIODOGRAM_METHOD（例如 global_consensus），有 _lattice_tops 时仍重算局部相位
        base_grid = GridModel(
            plant_pitch_m=8.5, row_pitch_m=8.5 * np.sqrt(3.0) / 2.0, skew_offset_m=4.25,
            origin_x_m=524000.0, origin_y_m=132000.0, row_azimuth_deg=0.0,
            quality=0.8, method="global_consensus", density_per_ha=160.0,
        )
        g_poly = box(524108.0, 131868.0, 524128.0, 131888.0)
        from pyproj import Transformer
        from shapely.geometry import mapping
        from shapely.ops import transform as shp_transform
        to_wgs = Transformer.from_crs(TARGET_CRS, "EPSG:4326", always_xy=True)
        g_wgs = shp_transform(lambda x, y, z=None: to_wgs.transform(x, y), g_poly)
        feat = {
            "type": "Feature",
            "geometry": mapping(g_wgs),
            "properties": {
                "gap_id": "T-G1", "class": "open_patch", "area_sqm": float(g_poly.area),
                "centroid_utm": [float(g_poly.centroid.x), float(g_poly.centroid.y)],
            },
        }
        args_r6 = SimpleNamespace(
            chm=str(chm), no_elevation=False,
            min_area=30.0, node_tol_ratio=0.35, elongate_ratio=2.2, min_coverage_for_slot=0.15,
        )
        set_work_crs(TARGET_CRS)
        tops = PI.load_chm_tops(args_r6, say=lambda _m: None)
        check(tops is not None and len(tops) >= 200,
              "load_chm_tops 独立加载并挂载 args._lattice_tops", f"{len(tops) if tops is not None else 0}")
        logs_r6: list[str] = []
        relabeled = PI.relabel_with_local_lattice([feat], base_grid, args_r6, "EPSG:4326", say=logs_r6.append)
        check(relabeled[0]["properties"].get("lattice_phase") == "local",
              "★ method=global_consensus 时仍按 CHM 顶点算出局部相位",
              str(relabeled[0]["properties"].get("lattice_phase")))
        logs_no_chm: list[str] = []
        args_no_chm = SimpleNamespace(
            _lattice_tops=None, min_area=30.0, node_tol_ratio=0.35,
            elongate_ratio=2.2, min_coverage_for_slot=0.15,
        )
        PI.relabel_with_local_lattice([feat], base_grid, args_no_chm, "EPSG:4326", say=logs_no_chm.append)
        check(any("沿用全局格网相位" in m for m in logs_no_chm),
              "无 CHM 顶点时打印「沿用全局格网相位」日志")

        # R2 × R6 防御：CHM 被模型检验拒绝或全局网格回落先验时，不能悄悄泄漏局部相位
        flat_chm = tmp / "flat-chm.tif"
        with rasterio.open(
            flat_chm, "w", driver="GTiff", width=256, height=256, count=1,
            dtype="float32", crs=TARGET_CRS, transform=from_origin(524000.0, 132000.0, 1.0, 1.0),
        ) as ds_flat:
            rng_f = np.random.default_rng(11)
            flat_arr = np.full((256, 256), 0.2, dtype=np.float32)
            for px_r, py_r in zip(rng_f.integers(8, 248, 260), rng_f.integers(8, 248, 260)):
                flat_arr[px_r, py_r] = 9.0
            ds_flat.write(flat_arr, 1)
        args_reject = SimpleNamespace(chm=str(flat_chm), no_elevation=False, prior_pitch_m=8.45)
        rej_res = PI.grid_from_chm(args_reject, say=lambda _m: None)
        check(rej_res is None and getattr(args_reject, "_lattice_tops", None) is None,
              "R2 × R6：CHM 被拒绝退回 RGB 时自动清空 args._lattice_tops")
        fallback_grid = GridModel(
            plant_pitch_m=8.5, row_pitch_m=8.5 * np.sqrt(3.0) / 2.0, skew_offset_m=4.25,
            origin_x_m=524000.0, origin_y_m=132000.0, row_azimuth_deg=0.0,
            quality=0.0, method=PI.METHOD_PRIOR_FALLBACK, density_per_ha=160.0,
        )
        logs_fb: list[str] = []
        relabeled_fb = PI.relabel_with_local_lattice([feat], fallback_grid, args_r6, "EPSG:4326", say=logs_fb.append)
        check("lattice_phase" not in relabeled_fb[0]["properties"] and any("已回落先验" in m for m in logs_fb),
              "R2 × R6：全局网格为 prior_fallback 时不启用局部相位")

        print("\n[5] O1: 同一任务名切换 --grid-from 不加 --force 会使瓦片缓存失效重算")
        gA = GridModel(plant_pitch_m=8.5, row_pitch_m=7.3612, skew_offset_m=4.25,
                       origin_x_m=524000.0, origin_y_m=132000.0, row_azimuth_deg=0.0,
                       quality=0.8, method="global_consensus", density_per_ha=160.0)
        gB = GridModel(plant_pitch_m=8.5, row_pitch_m=7.3612, skew_offset_m=4.25,
                       origin_x_m=524004.25, origin_y_m=132003.68, row_azimuth_deg=15.0,
                       quality=0.8, method="global_consensus", density_per_ha=160.0)
        gfA, gfB = tmp / "gridA.json", tmp / "gridB.json"
        gfA.write_text(json.dumps({"planting_grid": gA.to_dict()}), encoding="utf-8")
        gfB.write_text(json.dumps({"planting_grid": gB.to_dict()}), encoding="utf-8")
        o1_cache = tmp / "o1_cache"
        rc_a, _ = _run_process_image([
            "--method", "structural",
            "--input", str(ortho), "--no-elevation",
            "--no-landcover", "--no-water-segment",
            "--job", "o1job", "--cache-dir", str(o1_cache),
            "--grid-from", str(gfA), "--out", str(tmp / "o1A.geojson"),
        ])
        fp_a = json.loads((o1_cache / "grid-survey.json").read_text(encoding="utf-8"))["fingerprint"]
        rc_b, _ = _run_process_image([
            "--method", "structural",
            "--input", str(ortho), "--no-elevation",
            "--no-landcover", "--no-water-segment",
            "--job", "o1job", "--cache-dir", str(o1_cache),
            "--grid-from", str(gfB), "--out", str(tmp / "o1B.geojson"),
        ])
        fp_b = json.loads((o1_cache / "grid-survey.json").read_text(encoding="utf-8"))["fingerprint"]
        tile_fps = [json.loads(p.read_text(encoding="utf-8")).get("fingerprint")
                    for p in (o1_cache / "tiles").glob("*.json")]
        check(rc_a == 0 and rc_b == 0 and fp_a != fp_b
              and all(tfp == fp_b for tfp in tile_fps),
              "切换 --grid-from 文件后指纹改变、瓦片缓存重算并更新为新指纹", f"{fp_a} -> {fp_b}")

        # ---------------------------------------------------------------- R16
        print("\n[6] R16: survey_grid 按分辨率换算 min_blob_px 并透传 px_m")
        seen_calls: list[dict] = []
        orig_canopy = PI.canopy_structural

        def spy_canopy(rgb, **kwargs):
            seen_calls.append({"px_m": kwargs.get("px_m"), "min_blob_px": kwargs.get("min_blob_px")})
            return orig_canopy(rgb, **kwargs)

        PI.canopy_structural = spy_canopy
        try:
            with rasterio.open(ortho) as ds:
                tiles = PI.plan_tiles(ds.width, ds.height, 256, 32)
                PI.survey_grid(ds, tiles, px_m=0.10, sample_n=1, min_canopy_blob=2000, verbose=False)
        finally:
            PI.canopy_structural = orig_canopy
        expected_blob = PI.px_area_at(2000, 0.10)
        check(
            len(seen_calls) >= 1
            and seen_calls[0]["px_m"] == 0.10
            and seen_calls[0]["min_blob_px"] == expected_blob,
            "survey_grid 传入 px_m=0.10 与换算后 min_blob_px",
            f"got {seen_calls[0] if seen_calls else None}, expect min_blob_px={expected_blob}",
        )

        print("\n[7] D2 真值规则：O2 nearest_node、1.8m 窄核剔除（细狗/环形）与大斑块提升")
        from shapely.geometry import box as _sbox, Point as _SPoint
        from grid_prior import gap_geometry as _gp, classify_gaps as _cg, GapGeometry as _GG

        g_o2 = GridModel(
            plant_pitch_m=8.5, row_pitch_m=8.5 * np.sqrt(3.0) / 2.0, skew_offset_m=4.25,
            origin_x_m=524000.0, origin_y_m=132000.0, row_azimuth_deg=0.0,
            quality=0.85, method="chm_periodogram", density_per_ha=150.0,
        )
        # 取正好压在行 1 (y = origin_y + row_pitch) 格点上的 8×8m 空地，但给中心偏移让 xy_to_grid+round 与 nearest_node 可一致验证
        nx0, ny0 = g_o2.node_at(1, 1)
        poly_slot = _SPoint(nx0, ny0).buffer(4.2)
        lab_slot = _cg([_gp(poly_slot, "S_OK")], g_o2)[0]
        check(lab_slot["class"] == "vacant_slot", "正格点大空地 (r=4.2m, core18>10m²) → vacant_slot",
              f"got {lab_slot['class']}")

        # O2 斜交格点反例：点紧贴 (0,1) 格点仅 0.8 m，但因斜交 gy 接近 0.51 时旧 xy_to_grid+round 会选错行
        tx_wrong, ty_wrong = g_o2.node_at(0, 1)
        # 在 (tx_wrong, ty_wrong) 下方 0.6 m 放点：nearest_node 必命中 (0,1)，d=0.6 m
        gx_t, gy_t, d_xy = g_o2.xy_to_grid(tx_wrong - 1.9, ty_wrong - 3.55)
        nx_t, ny_t = g_o2.nearest_node(tx_wrong - 1.9, ty_wrong - 3.55)
        d_true = float(np.hypot((tx_wrong - 1.9) - nx_t, (ty_wrong - 3.55) - ny_t))
        gg_o2 = _GG(
            gap_id="S_O2", centroid_x=tx_wrong - 1.9, centroid_y=ty_wrong - 3.55,
            area_sqm=64.0, bbox_w=8.0, bbox_h=8.0, perimeter_m=32.0,
        )
        lab_o2 = _cg([gg_o2], g_o2)[0]
        check(
            abs(lab_o2["grid"]["node_distance_m"] - round(d_true, 2)) <= 0.02 and d_true <= d_xy + 1e-9,
            "O2 classify_gaps 采用 nearest_node 真最近格点距离（且缺省 core_18_sqm=-1 向后兼容）",
            f"d_true={d_true:.2f} vs d_xy={d_xy:.2f}, got={lab_o2['grid']['node_distance_m']}",
        )

        # 环形 / 细狗空地：面积 ~68 m²（满足单株面积），但带内洞导致内缩 1.8 m 核心 = 0 → 判 alley_gap
        ring_poly = _SPoint(nx0, ny0).buffer(5.8).difference(_SPoint(nx0, ny0).buffer(3.2))
        lab_ring = _cg([_gp(ring_poly, "S_RING")], g_o2)[0]
        check(
            lab_ring["class"] == "alley_gap" and "1.8 m" in lab_ring["class_reason"],
            "带内洞窄环 (area~75 m², core18<10 m²) → alley_gap",
            f"got {lab_ring['class']}: {lab_ring['class_reason']}",
        )

        # 宽阔跨格 uncertain 提升：面积 ~1.8 格、内切半径 >= 3.2 m、质心不在格点上 → 提升为 open_patch
        cx_mid = (g_o2.node_at(0, 0)[0] + g_o2.node_at(1, 0)[0]) * 0.5
        cy_mid = (g_o2.node_at(0, 0)[1] + g_o2.node_at(0, 1)[1]) * 0.5
        wide_poly = _sbox(cx_mid - 5.2, cy_mid - 5.2, cx_mid + 5.2, cy_mid + 5.2)  # 108 m², r=5.2 m
        lab_wide = _cg([_gp(wide_poly, "S_WIDE")], g_o2)[0]
        check(
            lab_wide["class"] == "open_patch",
            "宽阔跨格斑块 (cov≈1.7, max_r=5.2 m >= 3.2 m) → 提升为 open_patch",
            f"got {lab_wide['class']}: {lab_wide['class_reason']}",
        )

    print(f"\n{'✅ 全部通过' if failures == 0 else f'❌ {failures} 项失败'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

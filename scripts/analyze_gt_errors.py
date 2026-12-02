#!/usr/bin/env python3
"""D2 150 块真值几何与误报剖析脚本（2026-12-02）。

针对 150 块人工真值（`validation-gt-150.json`），对冻结测试基线中每个抽样地块计算：
- UTM 面积、周长、等效宽度 (4A/P)、内洞个数与内洞面积比；
- 负缓冲最大内切圆半径 `max_inscribed_r`（二分至 0.02 m 精度）；
- r = 1.2 m / 1.8 m / 2.2 m 负缓冲核心面积与核心占比；
- `class_reason`、`node_distance_m` 与严格对行 0.5 m 退让放样点数。

输出三张表供下一轮算法调参做客观 A/B 依据：
  1. L3_plantable 12 块误报（FP）vs 13 块真对（TP）+ 40 块 L1 TP；
  2. L2_uncertain 60 块按 class_reason 与几何分位数拆解（28 真需补 vs 32 不补）；
  3. 细长/环形几何筛选 A/B 扫描表（抓到多少 L3 FP vs 误伤多少 L1/L3 TP）。

用法：
    .venv/Scripts/python.exe scripts/analyze_gt_errors.py
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import shapely
from pyproj import Transformer
from shapely.geometry import shape

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from check_baseline import BASE_DIR, resolve_baseline_gaps  # noqa: E402
from eval_validation import resolve_gt  # noqa: E402
from grid_prior import GridModel  # noqa: E402
from planting_points import generate_planting_points  # noqa: E402


def _max_inscribed_radius(geom) -> float:
    """用 Shapely/GEOS 最大内切圆求半径（m，精度 0.05 m）。"""
    if geom.is_empty or geom.area <= 0:
        return 0.0
    try:
        line = shapely.maximum_inscribed_circle(geom, tolerance=0.05)
        return round(float(line.length), 2)
    except Exception:
        minx, miny, maxx, maxy = geom.bounds
        hi = min(maxx - minx, maxy - miny) * 0.55
        lo = 0.0
        for _ in range(14):
            mid = 0.5 * (lo + hi)
            if geom.buffer(-mid).is_empty:
                hi = mid
            else:
                lo = mid
            if hi - lo < 0.05:
                break
        return round(lo, 2)


def _median_q(vals: list[float]) -> str:
    if not vals:
        return "—"
    arr = np.asarray(vals, dtype=float)
    q25, q50, q75 = np.percentile(arr, [25, 50, 75])
    return f"{q50:.2f} [{q25:.2f}..{q75:.2f}]"


def _analyze_geom(geom, to_utm: Transformer) -> dict:
    g = shapely.transform(geom, lambda xy: np.column_stack(to_utm.transform(xy[:, 0], xy[:, 1])))
    if not g.is_valid:
        g = g.buffer(0)
    area = float(g.area)
    perim = float(g.length)
    eq_w = (4.0 * area / perim) if perim > 0 else 0.0

    polys = list(g.geoms) if g.geom_type == "MultiPolygon" else [g]
    hole_cnt = sum(len(p.interiors) for p in polys)
    hole_area = 0.0
    for p in polys:
        for ring in p.interiors:
            hole_area += abs(float(shapely.Polygon(ring).area))

    core12 = float(g.buffer(-1.2).area)
    core18 = float(g.buffer(-1.8).area)
    core22 = float(g.buffer(-2.2).area)
    max_r = _max_inscribed_radius(g)

    return {
        "utm_area": area,
        "perim": perim,
        "eq_w": eq_w,
        "hole_cnt": hole_cnt,
        "hole_ratio": (hole_area / (area + hole_area)) if (area + hole_area) > 0 else 0.0,
        "max_r": max_r,
        "core12": core12,
        "core12_ratio": (core12 / area) if area > 0 else 0.0,
        "core18": core18,
        "core18_ratio": (core18 / area) if area > 0 else 0.0,
        "core22": core22,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    gt_path = BASE_DIR / "validation-gt-150.json"
    if not gt_path.exists():
        print(f"❌ 找不到人工真值文件：{gt_path}", file=sys.stderr)
        return 2

    gaps_path = resolve_baseline_gaps(ROOT, warn=True)
    if gaps_path is None:
        print("❌ 找不到冻结测试基线 GeoJSON", file=sys.stderr)
        return 2

    gt_obj = json.loads(gt_path.read_text(encoding="utf-8"))
    base_obj = json.loads(gaps_path.read_text(encoding="utf-8"))

    feats = base_obj.get("features") or [
        g for b in base_obj.get("blocks", []) for g in b.get("gaps", [])
    ]
    by_id = {f["properties"]["gap_id"]: f for f in feats if f.get("properties", {}).get("gap_id")}

    area_crs = base_obj.get("area_crs") or "EPSG:32649"
    to_utm = Transformer.from_crs("EPSG:4326", area_crs, always_xy=True)

    # 算全园 0.5 m 严格对行放样点数，获取每个地块的真实可排坑株数
    pt_counts: dict[str, int] = {}
    pg = base_obj.get("planting_grid")
    if isinstance(pg, dict) and pg.get("plant_pitch_m"):
        gm = GridModel(
            plant_pitch_m=pg["plant_pitch_m"],
            row_pitch_m=pg["row_pitch_m"],
            skew_offset_m=pg["skew_offset_m"],
            origin_x_m=pg["origin_x_m"],
            origin_y_m=pg["origin_y_m"],
            row_azimuth_deg=pg["row_azimuth_deg"],
            quality=pg.get("quality", 0.0),
            method=pg.get("method", ""),
            density_per_ha=pg.get("density_per_ha", 0.0),
        )
        res = generate_planting_points(feats, gm, clearance_m=0.5, allow_off_row=False)
        for pt in res.get("points", []):
            gid = pt.get("gap_id")
            if gid:
                pt_counts[gid] = pt_counts.get(gid, 0) + 1

    records = gt_obj.get("records") or {}
    samples = gt_obj.get("samples") or []
    rows = []
    for s in samples:
        gid = s["gap_id"]
        feat = by_id.get(gid)
        if not feat:
            continue
        pr = feat.get("properties") or {}
        gt = resolve_gt(s, records)
        geom_metrics = _analyze_geom(shape(feat["geometry"]), to_utm)
        rows.append({
            "gap_id": gid,
            "stratum": s["stratum"],
            "algo_class": pr.get("class", s.get("algo_class")),
            "gt": gt,
            "reason": pr.get("class_reason", ""),
            "node_d": pr.get("node_distance_m"),
            "pts": pt_counts.get(gid, 0),
            **geom_metrics,
        })

    print("=" * 86)
    print(f"D2 150 块真值几何诊断 · 基线 {gaps_path.name} ({len(rows)}/{len(samples)})")
    print("=" * 86)

    # ---- 表 1：L3_plantable 12 FP vs 13 TP (+ L1 40 TP) ----
    l3p = [r for r in rows if r["stratum"] == "L3_plantable"]
    l3_fp = sorted([r for r in l3p if r["gt"] != 1], key=lambda x: x["max_r"])
    l3_tp = sorted([r for r in l3p if r["gt"] == 1], key=lambda x: x["max_r"])
    l1_tp = [r for r in rows if r["stratum"] == "L1_top_area" and r["gt"] == 1]

    print(f"\n[表 1] L3_其余可补种（共 {len(l3p)} 块：TP={len(l3_tp)} / FP={len(l3_fp)}）几何对照")
    print(
        f"  分组摘要（中位 [Q25..Q75]）：\n"
        f"    L1_TP (n={len(l1_tp):2d})  max_r={_median_q([r['max_r'] for r in l1_tp])} m"
        f" | eq_w={_median_q([r['eq_w'] for r in l1_tp])} m"
        f" | core18={_median_q([r['core18'] for r in l1_tp])} m²"
        f" | pts={_median_q([r['pts'] for r in l1_tp])}\n"
        f"    L3_TP (n={len(l3_tp):2d})  max_r={_median_q([r['max_r'] for r in l3_tp])} m"
        f" | eq_w={_median_q([r['eq_w'] for r in l3_tp])} m"
        f" | core18={_median_q([r['core18'] for r in l3_tp])} m²"
        f" | pts={_median_q([r['pts'] for r in l3_tp])}\n"
        f"    L3_FP (n={len(l3_fp):2d})  max_r={_median_q([r['max_r'] for r in l3_fp])} m"
        f" | eq_w={_median_q([r['eq_w'] for r in l3_fp])} m"
        f" | core18={_median_q([r['core18'] for r in l3_fp])} m²"
        f" | pts={_median_q([r['pts'] for r in l3_fp])}"
    )

    print("\n  L3_FP 明细（按 max_r 升序）：")
    print("  gap_id                   cls          gt  area_m2  eq_w_m  max_r  c12_m2  c18_m2  holes  pts  reason")
    for r in l3_fp:
        print(
            f"  {r['gap_id']:23s}  {r['algo_class']:11s}   {r['gt']}  "
            f"{r['utm_area']:7.1f}  {r['eq_w']:6.2f}  {r['max_r']:5.2f}  "
            f"{r['core12']:6.1f}  {r['core18']:6.1f}  {r['hole_cnt']:5d}  {r['pts']:3d}  {r['reason']}"
        )

    print("\n  L3_TP 明细（按 max_r 升序）：")
    print("  gap_id                   cls          gt  area_m2  eq_w_m  max_r  c12_m2  c18_m2  holes  pts  reason")
    for r in l3_tp:
        print(
            f"  {r['gap_id']:23s}  {r['algo_class']:11s}   {r['gt']}  "
            f"{r['utm_area']:7.1f}  {r['eq_w']:6.2f}  {r['max_r']:5.2f}  "
            f"{r['core12']:6.1f}  {r['core18']:6.1f}  {r['hole_cnt']:5d}  {r['pts']:3d}  {r['reason']}"
        )

    # ---- 表 2：L2_uncertain 60 块拆解 ----
    l2 = [r for r in rows if r["stratum"] == "L2_uncertain"]
    l2_plant = [r for r in l2 if r["gt"] == 1]
    l2_not = [r for r in l2 if r["gt"] != 1]
    print(f"\n[表 2] L2_待复核（共 {len(l2)} 块：真需补={len(l2_plant)} / 不需补={len(l2_not)}）")
    print(
        f"  真需补 (n={len(l2_plant):2d}): area={_median_q([r['utm_area'] for r in l2_plant])} m²"
        f" | eq_w={_median_q([r['eq_w'] for r in l2_plant])} m"
        f" | max_r={_median_q([r['max_r'] for r in l2_plant])} m"
        f" | node_d={_median_q([r['node_d'] for r in l2_plant if r['node_d'] is not None])} m"
        f" | pts={_median_q([r['pts'] for r in l2_plant])}\n"
        f"  不需补 (n={len(l2_not):2d}): area={_median_q([r['utm_area'] for r in l2_not])} m²"
        f" | eq_w={_median_q([r['eq_w'] for r in l2_not])} m"
        f" | max_r={_median_q([r['max_r'] for r in l2_not])} m"
        f" | node_d={_median_q([r['node_d'] for r in l2_not if r['node_d'] is not None])} m"
        f" | pts={_median_q([r['pts'] for r in l2_not])}"
    )

    by_reason: dict[str, Counter] = defaultdict(Counter)
    for r in l2:
        key = r["reason"].split("；")[0][:44] if r["reason"] else "(empty)"
        by_reason[key]["plant" if r["gt"] == 1 else "not_plant"] += 1
    print("\n  L2 按主判定理由分布：")
    for reason, cnt in sorted(by_reason.items(), key=lambda kv: -(kv[1]["plant"] + kv[1]["not_plant"])):
        print(f"    真补={cnt['plant']:2d} · 不补={cnt['not_plant']:2d}  |  {reason}")

    # ---- 表 3：窄环 / 细长几何门槛 A/B 扫描 ----
    pos_all = l1_tp + l3_tp  # 全部 53 块确认该补种样本
    print(f"\n[表 3] 细长/环形几何筛选 A/B 扫描（抓回 L3_FP={len(l3_fp)} vs 误伤 TP={len(pos_all)} [L1={len(l1_tp)}+L3={len(l3_tp)}]）")
    rules = [
        ("max_r < 1.4 m", lambda r: r["max_r"] < 1.4),
        ("max_r < 1.6 m", lambda r: r["max_r"] < 1.6),
        ("max_r < 1.8 m", lambda r: r["max_r"] < 1.8),
        ("max_r < 2.0 m", lambda r: r["max_r"] < 2.0),
        ("max_r < 2.2 m", lambda r: r["max_r"] < 2.2),
        ("core18 < 5.0 m²", lambda r: r["core18"] < 5.0),
        ("core18 < 10.0 m²", lambda r: r["core18"] < 10.0),
        ("core18 < 15.0 m²", lambda r: r["core18"] < 15.0),
        ("core18 / area < 0.08", lambda r: r["core18_ratio"] < 0.08),
        ("core18 / area < 0.12", lambda r: r["core18_ratio"] < 0.12),
        ("open_patch 且 core18 < 10.0 m²", lambda r: r["algo_class"] == "open_patch" and r["core18"] < 10.0),
        ("open_patch 且 max_r < 2.0 m", lambda r: r["algo_class"] == "open_patch" and r["max_r"] < 2.0),
        ("仅 0 放样点 (pts == 0)", lambda r: r["pts"] == 0),
        ("pts == 0 且 max_r < 2.0 m", lambda r: r["pts"] == 0 and r["max_r"] < 2.0),
    ]
    print("  规则                             抓回 L3_FP    误伤 L3_TP    误伤 L1_TP    净收益(FP-TP)")
    for label, pred in rules:
        fp_hit = sum(1 for r in l3_fp if pred(r))
        l3_hit = sum(1 for r in l3_tp if pred(r))
        l1_hit = sum(1 for r in l1_tp if pred(r))
        print(f"  {label:30s}  {fp_hit:4d} / {len(l3_fp):2d}    {l3_hit:4d} / {len(l3_tp):2d}    {l1_hit:4d} / {len(l1_tp):2d}    {fp_hit - l3_hit - l1_hit:+d}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
